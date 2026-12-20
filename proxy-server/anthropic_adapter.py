"""Claude Messages adapter for text-only translation via Chat Completions."""
from __future__ import annotations

import json
import time
import httpx
from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from config import AgentConfig


def request_body(body: dict) -> dict:
    if any(body.get(k) for k in ('tools', 'functions', 'tool_choice')):
        raise HTTPException(400, 'Claude translation adapter supports text only.')
    messages, system = [], []
    for message in body.get('messages', []):
        role, text = message.get('role'), message.get('content')
        if not isinstance(text, str) or role not in ('system', 'user', 'assistant'):
            raise HTTPException(400, 'Claude translation adapter requires plain-text messages.')
        if role == 'system':
            system.append(text)
        else:
            messages.append({'role': role, 'content': text})
    if not messages:
        raise HTTPException(400, 'At least one message is required.')
    result = {'model': body['model'], 'messages': messages,
              'max_tokens': body.get('max_tokens', body.get('max_completion_tokens', 16384)),
              'stream': bool(body.get('stream', False))}
    if system:
        result['system'] = '\n\n'.join(system)
    for key in ('thinking', 'output_config'):
        if key in body:
            result[key] = body[key]
    if body.get('stop'):
        result['stop_sequences'] = [body['stop']] if isinstance(body['stop'], str) else body['stop']
    return result


def finish_reason(reason):
    mapping = {'end_turn': 'stop', 'stop_sequence': 'stop', 'max_tokens': 'length', 'refusal': 'content_filter'}
    if reason not in mapping:
        raise ValueError('Unexpected Claude stop reason')
    return mapping[reason]


def usage(raw):
    cached = raw.get('cache_read_input_tokens', 0)
    prompt = raw.get('input_tokens', 0) + cached + raw.get('cache_creation_input_tokens', 0)
    completion = raw.get('output_tokens', 0)
    return {'prompt_tokens': prompt, 'completion_tokens': completion, 'total_tokens': prompt + completion,
            'prompt_tokens_details': {'cached_tokens': cached}}


def response_body(data, agent):
    from proxy import _meta_text
    text = ''.join(block.get('text', '') for block in data['content'] if block.get('type') == 'text')
    return {'id': data['id'], 'object': 'chat.completion', 'created': int(time.time()),
            'model': data.get('model', agent.model),
            'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': text,
                         'reasoning_content': _meta_text(agent)}, 'finish_reason': finish_reason(data.get('stop_reason'))}],
            'usage': usage(data.get('usage', {}))}


def sse(data):
    return ('data: ' + json.dumps(data, ensure_ascii=False) + '\n\n').encode()


async def events(response):
    """Frame SSE by empty lines, not network chunks; support multiline data."""
    lines = []
    async for line in response.aiter_lines():
        if not line:
            if lines:
                yield json.loads('\n'.join(lines))
                lines = []
        elif line.startswith('data:'):
            lines.append(line[5:].lstrip(' '))
    if lines:
        yield json.loads('\n'.join(lines))


async def translate_stream(response, agent, include_usage=False):
    from proxy import _meta_sse_chunk
    identity = {'id': 'chatcmpl-claude', 'object': 'chat.completion.chunk',
                'created': int(time.time()), 'model': agent.model}
    raw_usage, reason = {}, None
    started = False
    def chunk(delta, finish=None):
        return sse({**identity, 'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}]})
    yield _meta_sse_chunk(agent)
    try:
        async for event in events(response):
            kind = event.get('type')
            if kind == 'error':
                yield sse({'error': {'type': 'upstream_error', 'message': 'Claude stream failed.'}})
                return
            if kind == 'message_start':
                started = True
                message = event['message']
                identity.update(id=message['id'], model=message.get('model', agent.model))
                raw_usage.update(message.get('usage', {}))
                yield chunk({'role': 'assistant', 'content': ''})
            elif kind == 'content_block_start':
                block = event.get('content_block', {})
                if block.get('type') == 'text' and block.get('text'):
                    yield chunk({'content': block['text']})
            elif kind == 'content_block_delta':
                delta = event.get('delta', {})
                if delta.get('type') == 'text_delta':
                    yield chunk({'content': delta['text']})
                # Thinking/signatures never become translated content.
            elif kind == 'message_delta':
                raw_usage.update(event.get('usage', {}))
                if event.get('delta', {}).get('stop_reason'):
                    reason = finish_reason(event['delta']['stop_reason'])
            elif kind == 'message_stop':
                if not started or reason is None:
                    raise ValueError('Incomplete Claude stream')
                yield chunk({}, reason)
                if include_usage:
                    yield sse({**identity, 'choices': [], 'usage': usage(raw_usage)})
                yield b'data: [DONE]\n\n'
                return
        raise ValueError('Claude stream ended without message_stop')
    except (ValueError, KeyError, TypeError, httpx.HTTPError):
        yield sse({'error': {'type': 'upstream_error', 'message': 'Claude stream interrupted or invalid.'}})


async def forward_anthropic(body: dict, agent: AgentConfig):
    from proxy import TIMEOUT
    payload = request_body(body)
    headers = {'x-api-key': agent.upstream.api_key, 'anthropic-version': '2023-06-01',
               'Content-Type': 'application/json'}
    client = httpx.AsyncClient(timeout=TIMEOUT)
    response = None
    try:
        request = client.build_request('POST', agent.upstream.url, headers=headers, json=payload)
        response = await client.send(request, stream=True)
        if response.status_code != 200:
            raise HTTPException(response.status_code, 'Claude upstream rejected the request.')
        if not payload['stream']:
            raw = await response.aread()
            try:
                data = json.loads(raw)
                return JSONResponse(response_body(data, agent))
            except (KeyError, TypeError, ValueError):
                raise HTTPException(502, 'Invalid Claude response.')
    except httpx.TimeoutException:
        raise HTTPException(504, 'Claude upstream timed out.')
    except httpx.HTTPError:
        raise HTTPException(502, 'Claude upstream connection failed.')
    finally:
        if response is None or response.status_code != 200 or not payload['stream']:
            if response is not None:
                await response.aclose()
            await client.aclose()
    async def stream():
        try:
            async for chunk in translate_stream(response, agent, bool(body.get('stream_options', {}).get('include_usage'))):
                yield chunk
        finally:
            await response.aclose()
            await client.aclose()
    return StreamingResponse(stream(), media_type='text/event-stream')
