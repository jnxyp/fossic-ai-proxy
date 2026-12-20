import asyncio
import json
from unittest.mock import patch
import httpx
import pytest
from fastapi import HTTPException
from anthropic_adapter import request_body, response_body, translate_stream, forward_anthropic
from tests.conftest import make_agent, make_upstream


def agent():
    u=make_upstream();u.protocol='anthropic'
    return make_agent(u,model='claude-opus-5-5')


def test_plain_request_and_native_effort():
    result=request_body({'model':'opus','messages':[{'role':'system','content':'rules'},{'role':'system','content':'terms'},{'role':'user','content':'source'}], 'output_config':{'effort':'high'},'max_tokens':100,'stream':True,'enable_thinking':True})
    assert result['system']=='rules\n\nterms'
    assert result['messages']==[{'role':'user','content':'source'}]
    assert result['output_config']=={'effort':'high'}
    assert 'enable_thinking' not in result
    with pytest.raises(HTTPException):request_body({'model':'opus','messages':[{'role':'user','content':[{'type':'image'}]}]})


def test_nonstream_filters_thinking_and_preserves_limit_usage():
    d=response_body({'id':'msg1','content':[{'type':'thinking','thinking':'private'},{'type':'text','text':'译文'}], 'stop_reason':'max_tokens','usage':{'input_tokens':10,'cache_read_input_tokens':3,'cache_creation_input_tokens':2,'output_tokens':4}},agent())
    assert d['choices'][0]['message']['content']=='译文'
    assert d['choices'][0]['finish_reason']=='length'
    assert d['usage']['total_tokens']==19
    assert 'private' not in json.dumps(d)


def stream_events(stop='end_turn'):
    return [{'type':'message_start','message':{'id':'m','usage':{'input_tokens':5}}}, {'type':'content_block_delta','delta':{'type':'thinking_delta','thinking':'private'}}, {'type':'content_block_delta','delta':{'type':'text_delta','text':'译文'}}, {'type':'message_delta','delta':{'stop_reason':stop},'usage':{'output_tokens':3}}, {'type':'message_stop'}]


class Response:
    def __init__(self,ev):self.ev=ev
    async def aiter_lines(self):
        for event in self.ev:
            yield 'event: ignored'
            yield 'data: '+json.dumps(event)
            yield ''


def collect(events):
    async def run():return b''.join([c async for c in translate_stream(Response(events),agent(),True)])
    return asyncio.run(run()).decode()


def test_stream_finish_usage_and_thinking_filter():
    text=collect(stream_events('max_tokens'))
    assert '译文' in text and 'private' not in text
    assert '"finish_reason": "length"' in text
    assert '"total_tokens": 8' in text and text.endswith('data: [DONE]\n\n')


@pytest.mark.parametrize('events',[stream_events()[:-1],[{'type':'error','error':{'message':'failure'}}], [{'type':'message_stop'}]])
def test_interrupted_stream_does_not_signal_success(events):
    text=collect(events)
    assert '"error"' in text and '[DONE]' not in text


def test_http_auth_conversion_and_cleanup():
    captured=[]
    async def handler(req):
        captured.append(req)
        return httpx.Response(200,json={'id':'m','content':[{'type':'text','text':'译文'}],'stop_reason':'end_turn','usage':{}})
    client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async def run():
        with patch('anthropic_adapter.httpx.AsyncClient',return_value=client):
            r=await forward_anthropic({'model':'opus','messages':[{'role':'user','content':'source'}]},agent())
        assert json.loads(r.body)['choices'][0]['message']['content']=='译文'
        assert client.is_closed
    asyncio.run(run())
    assert captured[0].headers['x-api-key']=='upstream-key-123'
    assert 'authorization' not in captured[0].headers


@pytest.mark.parametrize('status,content,expected',[(429,b'{"error":"limited"}',429),(200,b'broken-json',502)])
def test_upstream_failures_and_cleanup(status,content,expected):
    client=httpx.AsyncClient(transport=httpx.MockTransport(lambda req:httpx.Response(status,content=content)))
    async def run():
        with patch('anthropic_adapter.httpx.AsyncClient',return_value=client):
            with pytest.raises(HTTPException) as e:
                await forward_anthropic({'model':'opus','messages':[{'role':'user','content':'x'}]},agent())
            assert e.value.status_code==expected
        assert client.is_closed
    asyncio.run(run())


def test_chat_stream_decompresses_gzip():
    import gzip
    from proxy import _stream_response
    raw=b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
    class Bytes(httpx.AsyncByteStream):
        async def __aiter__(self):yield gzip.compress(raw)
    client=httpx.AsyncClient(transport=httpx.MockTransport(lambda req:httpx.Response(200,headers={'content-encoding':'gzip'},stream=Bytes())))
    async def run():
        with patch('proxy.httpx.AsyncClient',return_value=client):
            r=await _stream_response('https://example.com',{}, {},agent())
            body=b''.join([part async for part in r.body_iterator])
            assert raw in body and client.is_closed
    asyncio.run(run())


def test_unknown_protocol_and_duplicate_keys_fail(tmp_path):
    import yaml
    from config import load_config
    c={'upstreams':[{'id':'u','url':'https://example.com','api_key':'test','protocol':'bad'}], 'agents':[], 'tenants':[]}
    p=tmp_path/'config.yaml';p.write_text(yaml.safe_dump(c),encoding='utf-8')
    with pytest.raises(ValueError,match='protocol'):load_config(str(p))
    c['upstreams'][0]['protocol']='anthropic';c['agents']=[{'id':'a','upstream_id':'u','model':'opus'}]
    c['tenants']=[{'name':'one','agent_id':'a','keys':['same']},{'name':'two','agent_id':'a','keys':['same']}]
    p.write_text(yaml.safe_dump(c),encoding='utf-8')
    with pytest.raises(ValueError,match='unique'):load_config(str(p))
