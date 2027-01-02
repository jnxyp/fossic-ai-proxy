"""Executor-neutral receipts. Only validated, revision-bound outputs unlock a lane."""

import json
import os
import re
from collections import Counter
from urllib.request import Request, urlopen

from common import digest, read, require, safe_id, save, unique


def placeholders(text, expected):
    names = sorted({n for n in expected if n.startswith("$")}, key=len, reverse=True)
    prefix = ""
    if names:
        prefix = r"(?:" + "|".join(map(re.escape, names)) + r")(?![a-zA-Z0-9_]|[.:][a-zA-Z0-9_])|"
    return re.findall(prefix + r"\$\w+(?:[.:]\w+)*|%(?:\d+\$)?(?:\.\d+)?[sdf]", text)


def validate(slots, data):
    require(
        isinstance(data, dict)
        and set(data) == {"translations"}
        and isinstance(data["translations"], list),
        "需要 translations 数组",
    )
    expected = {s["id"]: s for s in slots}
    seen = {}
    for row in data["translations"]:
        require(
            isinstance(row, dict)
            and set(row) == {"id", "translation", "note"}
            and all(isinstance(v, str) for v in row.values()),
            "须且仅须 id、translation、note 字符串",
        )
        key = row["id"]
        text = row["translation"]
        note = row["note"]
        require(key in expected and key not in seen and text.strip(), f"未知、重复或空译: {key}")
        (text + note).encode("utf-8")
        require("…" not in text, f"禁用中文省略号，请用 ...: {key}")
        src = expected[key]["original"]
        tokens = json.loads(expected[key]["tokens"])
        require(Counter(tokens) == Counter(placeholders(text, tokens)), f"变量不符: {key}")
        require(
            not re.search("[“”]", text) and text.count('"') == project_quotes(src), f"直引号不符: {key}"
        )
        newlines = r"\r\n|\r|\n"
        # Vanilla escapes apostrophes in contractions such as can\'t.
        escapes = [e for e in re.findall(r"\\.", src) if e != r"\'"]
        require(
            re.findall(newlines, src) == re.findall(newlines, text)
            and escapes == re.findall(r"\\.", text),
            f"换行或转义不符: {key}",
        )
        # Preserve the raw output for receipt checks; only the effective answer inherits.
        if not note.strip() and expected[key].get("initial_note"):
            row = dict(row, note=expected[key]["initial_note"])
        seen[key] = row
    require(seen.keys() == expected.keys(), f"漏译: {sorted(expected.keys() - seen.keys())}")
    return seen


def project_quotes(text):
    return sum(text.count(c) for c in '"“”')


def api_request(endpoint, prompt, body, max_tokens):
    require(max_tokens >= 32768, "max_tokens 必须至少为 32768")
    require(endpoint.startswith("https://"), "API 必须使用 HTTPS")
    payload = {
        "model": "gemini-4-neon",
        "reasoning_effort": "high",
        "stream": False,
        "max_tokens": max_tokens,
        "messages": [{"role": "system", "content": prompt}, {"role": "user", "content": body}],
    }
    request = Request(
        endpoint,
        json.dumps(payload).encode(),
        {"Authorization": "Bearer " + os.environ["DRAFT_API_KEY"], "Content-Type": "application/json"},
    )
    with urlopen(request, timeout=900) as response:
        reply = json.load(response)
    choice = reply["choices"][0]
    content = choice.get("message", {}).get("content")
    require(
        choice.get("finish_reason") == "stop" and isinstance(content, str) and content.strip(),
        "API 截断、结束原因缺失或正文为空",
    )
    return json.loads(content, object_pairs_hook=unique), reply.get("usage")


def revision(run, manifest, uid, done):
    job = manifest["jobs"][uid]
    safe_id(uid)
    require(job["input"] == f"batches/{uid}/input.md", "任务路径不符")
    body = (run / job["input"]).read_bytes().decode("utf-8")
    original = {k: v for k, v in job.items() if k not in ("version", "checkpoint", "result")}
    require(digest([body, original]) == job["version"], f"任务输入被修改: {uid}")
    parents = {k: done[k]["version"] for k in job["depends"]}
    version = digest([manifest["prompt"], job["version"], parents])
    folder = run / "batches" / uid / version
    previous = set(job["depends"])
    for parent in job["depends"]:
        previous.update(done[parent]["ancestors"])
    refs = []
    for key in sorted(previous, key=lambda k: done[k]["order"]):
        prior = manifest["jobs"][key]
        ids = done[key]["answers"].keys()
        linked = {k for route in job["routes"].values() for k in route if k in ids}
        if key not in parents and not linked:
            continue
        label = f"第 {prior['chapter']} 章" if "chapter" in prior else prior["scene"]
        refs.append("### " + label + "（仅对应上述来路或相邻章节，勿视为共同经历）")
        refs.extend(
            f"{s['id']}：{done[key]['answers'][s['id']]['translation']}"
            for s in prior["slots"]
            if key in parents or s["id"] in linked
        )
    if refs:
        offset = job.get("upstream_offset")
        if offset is None:
            # Older inputs have no recorded boundary; allow a missing glossary.
            marker = re.search(
                r"^## (?:本单元术语（只读）|虚拟实体术语（只读）|分支剧本|待译清单)$", body, re.MULTILINE
            )
            offset = marker.start() if marker else 0
        section = [
            "## 本轮上游译文（只读）",
            "仅用于对齐术语、称呼与语气，不代表玩家在当前节点已得知后续分支内容。",
            *refs,
        ]
        body = body[:offset] + "\n\n".join(section) + "\n\n" + body[offset:]
    return folder, parents, previous, body


def collect(run, manifest, *, issue=False, target=None, api=None):
    jobs = manifest["jobs"]
    done = {}
    pending = {}
    ready = []
    required = set()
    if target:
        require(target in jobs, "未知任务")
        stack = [target]
        while stack:
            key = stack.pop()
            if key not in required:
                required.add(key)
                stack.extend(jobs[key]["depends"])
    for i, (uid, job) in enumerate(jobs.items()):
        if target and uid not in required:
            continue
        if not all(key in done for key in job["depends"]):
            pending[uid] = "等待上游"
            require(target != uid, "上游结果缺失或已失效")
            continue
        folder, parents, ancestors, body = revision(run, manifest, uid, done)
        output = folder / "output.json"
        checkpoint = folder / "checkpoint.json"
        task = folder / "task.md"
        content = manifest["prompt"] + "\n\n" + body
        if issue and (not task.exists() or task.read_bytes() != content.encode()):
            save(task, content)
        try:
            require(task.read_bytes() == content.encode("utf-8"), "任务版本不符，请重新领批")
            usage = None
            if target == uid and api:
                require(
                    not checkpoint.exists() or read(checkpoint).get("status") != "complete",
                    "已完成，不重复调用 API",
                )
                data, usage = api_request(prompt=manifest["prompt"], body=body, **api)
                validate(job["slots"], data)
                save(output, data)
            data = read(output)
            answers = validate(job["slots"], data)
            receipt = {
                "status": "complete",
                "input_version": folder.name,
                "upstream": parents,
                "output_version": digest(data),
            }
            if target == uid:
                save(checkpoint, dict(receipt, executor="api" if api else "antigravity", usage=usage))
            else:
                saved = read(checkpoint)
                require(all(saved.get(k) == v for k, v in receipt.items()), "结果已变更，需重新核验")
            done[uid] = {
                "version": digest(receipt),
                "answers": answers,
                "ancestors": ancestors,
                "order": i,
            }
        except (ValueError, KeyError, IndexError, TypeError, OSError) as exc:
            if target == uid:
                if not (api and checkpoint.exists() and read(checkpoint).get("status") == "complete"):
                    save(
                        checkpoint,
                        {
                            "status": "failed",
                            "input_version": folder.name,
                            "upstream": parents,
                            "executor": "api" if api else "antigravity",
                            "reason": str(exc),
                        },
                    )
                raise
            pending[uid] = str(exc) if not isinstance(exc, FileNotFoundError) else "等待交稿或自检"
            ready.append(
                {
                    "id": uid,
                    "unit": job["unit"],
                    "task": str(task),
                    "output": str(output),
                    "checkpoint": str(checkpoint),
                }
            )
        if target == uid:
            break
    return done, pending, ready
