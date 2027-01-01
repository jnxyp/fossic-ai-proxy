"""Shared offline contracts. No platform or service configuration is loaded."""

import csv
import hashlib
import json
import re
import tempfile
from pathlib import Path, PureWindowsPath

ROOT = Path(__file__).resolve().parent
FILES = ("data/campaign/rules.json", "data/campaign/rules/askoniaCrisis2.json")
VERSION = "0.98.5a-RC10"
MODEL = "starsector-story-draft"
PROMPT = ROOT / "prompts/story-batch-v4.txt"
GLOSSARY = ROOT.parent / "proxy-server/glossary/starsector-terms.json"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def unique(pairs):
    out = {}
    for key, value in pairs:
        require(key not in out, f"重复字段: {key}")
        out[key] = value
    return out


def read(path):
    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    if not isinstance(data, str):
        data = json.dumps(data, ensure_ascii=False, indent=2)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
    try:
        tmp.write_bytes(data.encode("utf-8"))
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def digest(data):
    if isinstance(data, Path):
        with data.open("rb") as f:
            return hashlib.file_digest(f, "sha256").hexdigest()
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def rows(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        yield from csv.DictReader(f, strict=True)


def project(text):
    # Analyzer reads the stock tables as CP1252. Match the snapshot loader's
    # legacy smart-quote projection, without changing UTF-8 replacement offsets.
    return (
        text.translate(str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"'}))
        .replace("\\n", "^n")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
    )


def splice(raw, slots, translations):
    buf = raw.encode("utf-8")
    cursor = len(buf)
    for slot in sorted(slots, key=lambda s: int(s["start"]), reverse=True):
        a, b = int(slot["start"]), int(slot["end"])
        require(
            0 <= a < b <= cursor and buf[a:b] == slot["original"].encode("utf-8"),
            f"区间重叠、越界或原文不符: {slot['id']}",
        )
        cursor = a
        if translations is not None:
            buf = buf[:a] + translations[slot["id"]].encode("utf-8") + buf[b:]
    return buf.decode("utf-8")


def field_key(rule, field):
    return f"{PureWindowsPath(rule['source_path']).name}#{rule['id']}${field}"


def private_workspace(path, sources):
    require(
        not any(
            path.resolve().is_relative_to(Path(sources[k]).resolve()) for k in ("repo", "game", "inputs")
        ),
        "工作区不能位于只读输入内",
    )


def safe_id(value):
    require(re.fullmatch("[A-Za-z0-9][A-Za-z0-9_.-]*", value), "标识只能使用字母、数字和 ._-")
    return value
