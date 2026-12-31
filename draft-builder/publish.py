"""Explicit operator action only. Never part of prepare, execution or verification."""

import json
import os
import re
import subprocess
from urllib.request import Request, urlopen

from common import MODEL, digest, read, require
from verify import package


def smoke(endpoint, release, entry, stream):
    metadata = f'''The text is from the file "{entry["file"]}".\nThe text's key is "{entry["key"]}".'''
    payload = {
        "model": MODEL,
        "stream": stream,
        "messages": [
            {"role": "system", "content": metadata},
            {"role": "user", "content": entry["original"]},
        ],
    }
    request = Request(
        endpoint,
        json.dumps(payload).encode(),
        {"Authorization": "Bearer " + os.environ["DRAFT_SMOKE_KEY"], "Content-Type": "application/json"},
    )
    with urlopen(request, timeout=60) as response:
        require(
            response.headers.get("X-Draft-Source") == "HIT"
            and response.headers.get("X-Draft-Release") == release,
            "冒烟未命中目标批次",
        )
        if stream:
            chunks = []
            for raw in response:
                if not raw.startswith(b"data:"):
                    continue
                data = raw[5:].strip()
                if data == b"[DONE]":
                    break
                for choice in json.loads(data)["choices"]:
                    chunks.append(choice["delta"].get("content") or "")
            else:
                raise ValueError("SSE 不完整")
            actual = "".join(chunks)
        else:
            actual = json.load(response)["choices"][0]["message"]["content"]
        require(actual == entry["translation"], "冒烟译文不符")


def publish(path, host, directory, endpoint, dry_run):
    require(
        re.fullmatch("[a-zA-Z0-9_][a-zA-Z0-9@_.-]*", host)
        and re.fullmatch(r"/[a-zA-Z0-9_./-]+", directory)
        and ".." not in directory.split("/"),
        "需要 SSH 别名和安全的绝对目录",
    )
    require(endpoint.startswith("https://"), "冒烟接口必须使用 HTTPS")
    data = read(path)
    release = data["release_id"]
    require(package(release, data["entries"]) == data, "包头或版本无效")
    sample = next(
        (r for r in data["entries"] if 0 < len(r["original"]) < 5000 and '"' not in r["key"]), None
    )
    require(sample, "没有适合冒烟的键")
    filename = MODEL + ".json"
    tmp = "." + filename + ".tmp"
    hashval = digest(path)
    lock = ["ssh", host, f"cd {directory} && mkdir .publish-lock"]
    upload = ["scp", str(path), f"{host}:{directory}/{tmp}"]
    script = f"""set -eu
cd {directory}
printf '%s  %s\\n' {hashval} {tmp} | sha256sum -c -
mkdir -p archive
if test -f {filename}; then
  old=$(python3 -c 'import json,re,sys; r=json.load(open(sys.argv[1],encoding="utf-8"))["release_id"]; sys.exit(1) if not re.fullmatch("[a-zA-Z0-9_.-]+",r) else print(r)' {filename})
  cp -p {filename} "archive/{MODEL}.$old.$(date +%s).json"
fi
mv -f {tmp} {filename}"""
    swap = ["ssh", host, script]
    unlock = ["ssh", host, f"cd {directory} && rmdir .publish-lock"]
    if dry_run:
        return {
            "commands": [lock, upload, swap, unlock],
            "smoke": ["JSON HIT", "SSE HIT"],
            "release": release,
        }
    require(os.environ.get("DRAFT_SMOKE_KEY"), "缺少 DRAFT_SMOKE_KEY")
    subprocess.run(lock, check=True)
    try:
        subprocess.run(upload, check=True)
        subprocess.run(swap, check=True)
        for stream in (False, True):
            smoke(endpoint, release, sample, stream)
    finally:
        subprocess.run(unlock, check=True)
    return {"release": release, "smoke": "passed"}
