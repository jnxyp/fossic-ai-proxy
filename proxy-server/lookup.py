"""Read-only, per-project draft index. No prompt injection or upstream calls here."""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

from errors import OpenAIHTTPError
from logger import get_logger

log = get_logger()
_QUOTED = re.compile(r'"((?:[^"\\]|\\.)+)"(?=$|[\s.,;:!?])', re.DOTALL)


def valid_file(name: object) -> bool:
    return (
        isinstance(name, str)
        and name == name.strip()
        and not re.search(r'[\\:\x00-\x1f"?#]', name)
        and all(part not in ("", ".", "..") for part in name.split("/"))
    )


def parse_request(messages: list[dict]) -> tuple[str, str, str]:
    """Extract literal values from the client prompt, before system messages are removed."""
    systems = [m["content"] for m in messages if m["role"] == "system"]

    def field(marker: str) -> str:
        values = [part for text in systems for part in text.split(marker)[1:]]
        match = _QUOTED.match(values[0]) if len(values) == 1 else None
        if not match or match[1].isspace():
            raise OpenAIHTTPError(400, "Missing or ambiguous draft metadata.", code="invalid_draft_metadata")
        return match[1]

    file = field("The text is from the file ")
    key = field("The text's key is ")
    if not valid_file(file):
        raise OpenAIHTTPError(400, "Invalid draft file path.", code="invalid_draft_file")
    original = next(m["content"] for m in messages if m["role"] == "user")
    return file, key, original


@dataclass(frozen=True, slots=True)
class Draft:
    original: str
    translation: str
    review: str


@dataclass(frozen=True)
class DraftIndex:
    release_id: str
    files: dict[str, dict[str, Draft]]


@dataclass(frozen=True)
class DraftResult:
    source: str
    release_id: str | None = None
    draft: Draft | None = None


def _resolve(file: str, files: Collection[str]) -> str | None:
    if "/" in file:
        return file if file in files else None
    matches = [path for path in files if path.rsplit("/", 1)[-1] == file]
    if len(matches) > 1:
        raise OpenAIHTTPError(400, "Ambiguous draft file name.", code="invalid_draft_file")
    return matches[0] if matches else None


def _text(value: object, *, required: bool = False) -> str:
    if not isinstance(value, str) or (required and (not value or value.isspace())):
        raise ValueError("Invalid draft text field")
    value.encode("utf-8")  # Reject unpaired surrogates before serving any entry.
    return value


def _review(info: dict) -> str:
    if not isinstance(info, dict):
        raise TypeError("Invalid review_info")
    lines = []
    for field, title in (("scene", "所属剧情"), ("prerequisites", "前情线索"), ("note", "审校说明")):
        value = _text(info.get(field, ""))
        if value.strip():
            lines.append(f"{title}：{value}")
    return "\n\n".join(lines)


class DraftLoader:
    def __init__(self, path: Path, project_id: int, game_version: str, allowed_files: tuple[str, ...]):
        self.path = path
        self.project_id = project_id
        self.game_version = game_version
        self.allowed_files = allowed_files
        self._lock = threading.Lock()
        self._signature: tuple[int, int] | None = None
        self._index: DraftIndex | None = None
        self._missing = False

    def _read(self) -> DraftIndex:
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if (
            not isinstance(data, dict)
            or data.get("schema") != "fossic-drafts-v1"
            or type(data.get("project_id")) is not int
            or data["project_id"] != self.project_id
            or data.get("game_version") != self.game_version
            or data.get("entry_format", "v3") != "v3"
            or not isinstance(data.get("entries"), list)
        ):
            raise ValueError("Invalid draft package or version")
        release = _text(data.get("release_id"), required=True)
        if not re.fullmatch(r"[!-~]+", release):
            raise ValueError("Invalid release_id for HTTP header")
        files: dict[str, dict[str, Draft]] = {}
        for entry in data["entries"]:
            if not isinstance(entry, dict) or not valid_file(entry.get("file")):
                raise ValueError("Invalid draft file")
            file = entry["file"]
            key = _text(entry.get("key"), required=True)
            rows = files.setdefault(file, {})
            if key in rows:
                raise ValueError("Duplicate draft key")
            rows[key] = Draft(
                _text(entry.get("original")),
                _text(entry.get("translation"), required=True),
                _review(entry.get("review_info", {})),
            )
        return DraftIndex(release, files)

    def load(self) -> DraftIndex | None:
        # Stat inside the lock so concurrent readers never publish an older generation last.
        with self._lock:
            try:
                stat = self.path.stat()
                signature = (stat.st_mtime_ns, stat.st_size)
                if signature != self._signature:
                    self._signature = signature
                    self._index = self._read()
                self._missing = False
            except OSError as exc:
                self._signature = None  # retry even when a restored file has the same timestamp
                if not self._missing:
                    log.warning(
                        "Draft package unavailable (%s); retaining last valid index", type(exc).__name__
                    )
                self._missing = True
            except (ValueError, TypeError, RecursionError) as exc:
                log.warning("Rejected draft package (%s); retaining last valid index", type(exc).__name__)
            return self._index

    def lookup(self, file: str, key: str, original: str) -> DraftResult:
        # Only a configured short name needs the package to resolve a canonical path.
        allowed = _resolve(file, self.allowed_files)
        basename = file.rsplit("/", 1)[-1]
        if allowed is None and basename not in self.allowed_files:
            return DraftResult("OUTSIDE")
        index = self.load()
        if index is None:
            return DraftResult("UNAVAILABLE")
        path = allowed or file
        if "/" not in path:
            path = _resolve(path, index.files) or path
        draft = index.files.get(path, {}).get(key)
        if draft is None:
            return DraftResult("MISS", index.release_id)
        if draft.original != original:
            return DraftResult("STALE", index.release_id)
        return DraftResult("HIT", index.release_id, draft)
