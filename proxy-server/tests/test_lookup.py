"""Offline end-to-end contract tests with temporary SQLite files and a fake upstream."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import httpx
import pytest
import yaml

import db
import main
from cache import ResponseCache
from config import load_config
from lookup import DraftLoader
from tests.conftest import make_glossary
from tests.test_api import _req

MODEL = "starsector-story-draft"
REAL = "gemini-4-neon"
FILE = "data/campaign/rules.json"
SECOND = "data/campaign/rules/askoniaCrisis2.json"
KEY = ' rules.csv#A\\n\\"1$text \n '
ORIGINAL = '  Fleet\r\n$ship "A"\\n '
VERSION = "0.98.5a-RC10"
DIVIDER = "\n\n---\n\n"
NOTICE = "超出离线剧情译稿范围，"
UNSUPPORTED = "(本模型不支持显示思考过程)"
ORIGIN = "https://client.test"


def package(release="pilot-1"):
    return {
        "schema": "fossic-drafts-v1",
        "project_id": 3489,
        "game_version": VERSION,
        "entry_format": "v3",
        "release_id": release,
        "entries": [
            {
                "file": FILE,
                "key": KEY,
                "original": ORIGINAL,
                "translation": '  舰队\r\n$ship "A"\\n ',
                "review_info": {"scene": "谈判", "prerequisites": "已入港", "note": "核对称谓"},
            }
        ],
    }


def publish(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    if path.exists():
        tick = path.stat().st_mtime_ns + 1_000_000_000
        os.utime(tmp, ns=(tick, tick))
    tmp.replace(path)


def config(tmp_path, **changes):
    draft = {
        "id": MODEL,
        "kind": "draft_lookup",
        "draft_file": "draft.json",
        "project_id": 3489,
        "game_version": VERSION,
        "allowed_files": [FILE, SECOND],
        "fallback_model": REAL,
    }
    draft.update(changes)
    cfg = {
        "upstreams": [{"id": "google-main", "url": "https://upstream.invalid/chat", "api_key": "dummy"}],
        "models": [
            draft,
            {
                "id": REAL,
                "upstream_id": "google-main",
                "system_prompt": "SYS",
                "thinking_mode": "gemini_effort",
                "default_reasoning_effort": "medium",
                "include_thoughts": True,
                "default_max_tokens": 128,
            },
        ],
        "api_keys": [{"name": "test", "key": "dummy"}],
        "cache": {"db_path": str(tmp_path / "cache.db")},
        "limits": {"cors_origins": [ORIGIN], "allowed_referers": [ORIGIN + "/"], "max_chars": 512},
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return load_config(path)


@pytest.mark.parametrize(
    "changes",
    [
        {"kind": "other"},
        {"fallback_model": MODEL},
        {"fallback_model": "unknown"},
        {"fallback_model": None, "fallback_on_miss": True},
        {"fallback_on_stale": "false"},
        {"allowed_files": []},
        {"allowed_files": ["../rules.json"]},
        {"allowed_files": [FILE, FILE]},
        {"game_version": ""},
        {"draft_file": ""},
        {"project_id": True},
    ],
)
def test_reject_invalid_config(tmp_path, changes):
    with pytest.raises(ValueError, match=MODEL):
        config(tmp_path, **changes)


def test_reject_draft_chain(tmp_path):
    config(tmp_path)
    path = tmp_path / "config.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    raw["models"].insert(0, dict(raw["models"][0], id="second", fallback_model=MODEL))
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(ValueError, match="fallback_model"):
        load_config(path)


def test_reload_rejects_entire_bad_generation_and_recovers(tmp_path):
    loader = DraftLoader(tmp_path / "draft.json", 3489, VERSION, (FILE, SECOND))
    assert loader.load() is None
    loader.path.write_text("{", encoding="utf-8")
    assert loader.load() is None
    publish(loader.path, package())
    old = loader.load()
    assert old.release_id == "pilot-1"
    invalid = [
        dict(package(), **changes)
        for changes in (
            {"schema": "unknown"},
            {"project_id": 21794},
            {"game_version": "wrong"},
            {"entry_format": "v2"},
            {"release_id": "a\r\nb"},
            {"entries": {}},
        )
    ]
    for changes in (
        {},
        {"key": "B", "translation": "  "},
        {"key": "B", "original": None},
        {"file": "/bad"},
        {"key": "B", "review_info": {"scene": 1}},
    ):
        data = package("bad")
        data["entries"].append(dict(data["entries"][0], **changes))
        invalid.append(data)
    for data in invalid:
        publish(loader.path, data)
        with patch("lookup.log.warning") as warning:
            assert loader.load() is old
            assert loader.load() is old
            warning.assert_called_once()
    loader.path.unlink()
    assert loader.load() is old
    with ThreadPoolExecutor(max_workers=8) as pool:
        for release in ("pilot-2", "pilot-1"):
            publish(loader.path, package(release))
            with patch.object(loader, "_read", wraps=loader._read) as read:
                results = list(pool.map(lambda _: loader.lookup(FILE, KEY, ORIGINAL), range(32)))
                assert {r.release_id for r in results} == {release}
                read.assert_called_once()


def payload(file="rules.json", key=KEY, original=ORIGINAL, **options):
    return {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": f'The text is from the file "{file}".\nThe text\'s key is "{key}".'},
            {"role": "user", "content": original},
        ],
        **options,
    }


def request(body=None, **headers):
    headers = {"Authorization": "Bearer dummy", "Origin": ORIGIN, "Referer": ORIGIN + "/", **headers}
    if body is None:
        return asyncio.run(_req("GET", "/v1/models", headers))
    return asyncio.run(_req("POST", "/v1/chat/completions", headers, body))


def usage():
    with sqlite3.connect(db.DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute("SELECT * FROM requests ORDER BY id").fetchall()


def parts(response):
    if "text/event-stream" not in response.headers["content-type"]:
        choice = response.json()["choices"][0]["message"]
        return choice["content"], choice["reasoning_content"]
    frames = [line[6:] for line in response.text.splitlines() if line.startswith("data: ")]
    assert frames.pop() == "[DONE]"
    data = [json.loads(line) for line in frames]
    assert data[0]["id"] == "proxy-meta"
    assert data[0]["choices"][0]["delta"]["reasoning_content"].endswith(DIVIDER)
    deltas = [c["delta"] for frame in data for c in frame["choices"]]
    return tuple("".join(d.get(field, "") for d in deltas) for field in ("content", "reasoning_content"))


def check_cors(response):
    assert response.headers["access-control-allow-origin"] == ORIGIN
    assert set(response.headers["access-control-expose-headers"].split(", ")) == {
        "X-Cache",
        "X-Draft-Source",
        "X-Draft-Release",
    }


@pytest.fixture
def api(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    monkeypatch.setattr(main, "app_config", cfg)
    monkeypatch.setattr(main, "response_cache", ResponseCache(cfg.cache))
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "usage.db")
    db.init_db()
    calls = []

    async def upstream(self, request):
        body = json.loads(request.content)
        calls.append(body)
        if body.get("temperature") == 99:
            return httpx.Response(429, json={"error": {"message": "busy"}})
        text = "<thought>语境摘要</thought>实时" if body.get("extra_body") else "实时"
        choice = {
            "finish_reason": "stop",
            "index": 0,
            "delta" if body["stream"] else "message": {"content": text},
        }
        data = {"choices": [choice], "usage": {"prompt_tokens": 17, "completion_tokens": 3}}
        if body["stream"]:
            return httpx.Response(200, text=f"data: {json.dumps(data)}\n\ndata: [DONE]\n\n")
        return httpx.Response(200, json=data)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", upstream)
    return cfg.models[MODEL], calls


def test_discovery_auth_and_limits(api):
    model, calls = api
    assert {m["id"] for m in request().json()["data"]} == {MODEL, REAL}
    assert not model.fallback_on_miss and not model.fallback_on_stale
    assert request(payload(), Authorization="").status_code == 401
    assert request(payload(), Referer="").status_code == 403
    for changes in ({"n": 2}, {"tools": [{}]}, {"messages": None}, {"original": "x" * 513}):
        response = request(payload(**changes))
        assert response.status_code == 400
        check_cors(response)
    assert not calls


@pytest.mark.parametrize("stream", [False, True])
def test_hit_with_no_cache_access(api, stream):
    model, calls = api
    publish(model.draft_file, package())
    expected = (
        f"[译稿命中] 直接返回离线剧情译稿（模型「{MODEL}」，批次 pilot-1，未调用上游）。"
        + DIVIDER
        + "所属剧情：谈判\n\n前情线索：已入港\n\n审校说明：核对称谓"
    )
    counts = []
    with patch("main.compute_cache_key", side_effect=AssertionError):
        for file in (FILE, "rules.json", "rules.json"):
            body = payload(file, stream=stream, stream_options={"include_usage": True})
            counts.append(sum(len(m["content"]) for m in body["messages"]))
            response = request(body)
            assert response.status_code == 200
            assert parts(response) == (package()["entries"][0]["translation"], expected)
            assert response.headers["X-Cache"] == "DISABLED"
            assert response.headers["X-Draft-Source"] == "HIT"
            assert response.headers["X-Draft-Release"] == "pilot-1"
            assert '"total_tokens":0' in response.text.replace(" ", "")
            check_cors(response)
    assert not calls
    assert len(usage()) == 3
    for row, count in zip(usage(), counts, strict=True):
        assert row["model"] == MODEL and row["draft_result"] == "HIT"
        assert row["input_chars"] == count
        assert row["output_chars"] == len(parts(response)[0]) and row["elapsed_ms"] >= 0
        assert row["status"] == 200 and row["stream"] == stream
        assert row["cache_hit"] == row["prompt_tokens"] == row["completion_tokens"] == 0


@pytest.mark.parametrize("stream", [False, True])
def test_no_forwarding_for_failures(api, stream):
    model, calls = api
    for changes, status, source, code in [
        ({}, 503, "UNAVAILABLE", "draft_unavailable"),
        ({"key": KEY.strip()}, 404, "MISS", "draft_not_found"),
        ({"file": "askoniaCrisis2.json"}, 404, "MISS", "draft_not_found"),
        ({"original": ORIGINAL.replace("\r\n", "\n")}, 409, "STALE", "draft_source_mismatch"),
    ]:
        response = request(payload(**changes, stream=stream))
        assert response.status_code == status
        assert response.headers["X-Cache"] == "DISABLED"
        assert response.headers["X-Draft-Source"] == source
        assert response.headers.get("X-Draft-Release") == (None if status == 503 else "pilot-1")
        check_cors(response)
        assert set(response.json()) == {"error"} and response.json()["error"]["code"] == code
        row = usage()[-1]
        assert row["status"] == status and row["draft_result"] == source
        assert row["cache_hit"] == row["prompt_tokens"] == row["completion_tokens"] == row["output_chars"] == 0
        if status == 503:
            publish(model.draft_file, package())
    assert not calls


def test_second_file_and_empty_note(api):
    model, calls = api
    data = package()
    data["entries"].append(
        dict(
            data["entries"][0], file=SECOND, translation="第二份", review_info={"scene": "另一场景", "note": ""}
        )
    )
    publish(model.draft_file, data)
    for file in (SECOND, "askoniaCrisis2.json"):
        text, reasoning = parts(request(payload(file)))
        assert text == "第二份" and reasoning.endswith(DIVIDER + "所属剧情：另一场景")
    assert not calls


def test_invalid_metadata_and_short_name_ambiguity(api):
    model, calls = api
    system, user = payload("outside.json")["messages"]
    for messages in (
        [user],
        [system],
        [system, system, user],
        [system, user, user],
        [system, dict(user, content=[])],
        [dict(system, content='The text is from the file "other.json"'), user],
    ):
        assert request(payload(messages=messages)).status_code == 400
    for file in ("../other.json", "/bad.json", "bad//file", "", "C:\\a", 'other.json"junk'):
        assert request(payload(file)).status_code == 400
    model.draft_loader.allowed_files = (FILE, "other/rules.json")
    publish(model.draft_file, package())
    assert request(payload()).status_code == 400
    assert all(r["draft_result"] == "INVALID" and r["prompt_tokens"] == 0 for r in usage())
    assert request(payload(FILE)).status_code == 200
    assert not calls


def test_basename_allowlist_and_no_fallback(tmp_path):
    model = config(tmp_path, allowed_files=["rules.json"], fallback_model=None).models[MODEL]
    publish(model.draft_file, package())
    for file in ("rules.json", FILE):
        assert model.draft_loader.lookup(file, KEY, ORIGINAL).source == "HIT"
    assert model.draft_loader.lookup("other/rules.json", KEY, ORIGINAL).source != "HIT"


@pytest.mark.parametrize("stream", [False, True])
def test_outside_fallback_all_cache_states_and_direct_isolation(api, stream):
    model, calls = api
    real = main.app_config.models[REAL]
    real.glossary = make_glossary(("Fleet", "舰队", ""))
    with patch.object(model.draft_loader, "load", side_effect=AssertionError):
        for ip, status, label in [
            (1, "MISS", "缓存未命中"),
            (2, "HIT", "缓存命中"),
            (2, "REFRESH", "强制重译"),
            (3, "BYPASS", "跳过缓存"),
            (4, "DISABLED", "缓存未启用"),
        ]:
            headers = {"X-Forwarded-For": f"192.0.2.{ip}"}
            if status == "BYPASS":
                headers["Cache-Control"] = "no-cache"
            if status == "DISABLED":
                main.response_cache.config.enabled = False
            response = request(payload("other/rules.json", stream=stream), **headers)
            check_cors(response)
            assert response.headers["X-Draft-Source"] == "FALLBACK"
            assert response.headers["X-Cache"] == status
            text, reasoning = parts(response)
            assert text == "实时" and reasoning.endswith(DIVIDER + "语境摘要")
            assert reasoning.startswith(f"[{label}] " + NOTICE) and reasoning.count(NOTICE) == 1
            assert reasoning.count(DIVIDER) == reasoning.count("[") == 1
            row = usage()[-1]
            assert row["model"] == REAL and row["draft_result"] == "FALLBACK"
            assert row["cache_hit"] == (status == "HIT") and row["reasoning_effort"] == "medium"
            assert (row["prompt_tokens"], row["completion_tokens"]) == (17, 3)
    assert len(calls) == 4 and len(usage()) == 5
    assert calls[0]["model"] == REAL and calls[0]["max_tokens"] == 128
    assert calls[0]["extra_body"]["google"]["thinking_config"]["thinking_level"] == "medium"
    prompt = calls[0]["messages"][0]["content"]
    assert "SYS" in prompt and "舰队" in prompt and "The text" not in prompt
    main.response_cache.config.enabled = True
    response = request(payload(model=REAL, stream=not stream))
    assert response.headers["X-Cache"] == "HIT" and "X-Draft-Source" not in response.headers
    assert NOTICE not in parts(response)[1] and usage()[-1]["draft_result"] is None


def test_fallback_validation_and_http_errors(api):
    model, calls = api
    for changes, status in (
        ({"max_tokens": 129}, 400),
        ({"reasoning_effort": "none"}, 400),
        ({"temperature": 99}, 429),
    ):
        response = request(payload("descriptions.json", **changes))
        check_cors(response)
        assert response.status_code == status and response.headers["X-Draft-Source"] == "FALLBACK"
        assert usage()[-1]["model"] == REAL and usage()[-1]["status"] == status
    assert len(calls) == 1
    model.fallback_model = None
    assert request(payload("other.json")).status_code == 404
    assert len(calls) == 1


def test_explicit_opt_in_fallback(api):
    model, calls = api
    model.fallback_on_miss = model.fallback_on_stale = True
    assert request(payload()).status_code == 503
    publish(model.draft_file, package())
    for changes in ({"key": "missing"}, {"original": "new"}):
        response = request(payload(**changes))
        assert response.headers["X-Draft-Source"] == "FALLBACK"
        assert NOTICE not in parts(response)[1]
    assert len(calls) == 2


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("heartbeat", [False, True])
def test_no_native_thoughts_on_miss_and_replay(api, stream, heartbeat):
    _, calls = api
    real = main.app_config.models[REAL]
    real.thinking_mode = "openai_effort" if heartbeat else "none"
    real.include_thoughts = False
    real.thinking_heartbeat = heartbeat
    real.force_non_stream = not heartbeat
    main.response_cache.config.force_refresh_window_seconds = 0
    for index, mode in enumerate((stream, not stream)):
        response = request(payload(model=REAL, stream=mode))
        assert response.headers["X-Cache"] == ("MISS", "HIT")[index]
        assert parts(response)[1].split(DIVIDER)[1:] == [UNSUPPORTED]
    assert len(calls) == 1
    with sqlite3.connect(main.app_config.cache.db_path) as conn:
        assert conn.execute("SELECT reasoning_content FROM responses").fetchall() == [("",)]
