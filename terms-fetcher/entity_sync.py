"""Public GitHub snapshots; this module never receives ParaTranz configuration."""

import json
import os
import re
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote

import httpx
from logger import get_logger

sys.path.append(str(Path(__file__).resolve().parents[1]))
from starsector_glossary import parse_terms  # noqa: E402
from starsector_glossary.entities import FILENAME, TABLES, generate  # noqa: E402

log = get_logger()


def write_atomic(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _cached(path, sha):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        parse_terms(data, virtual=True)
        return data["sourceCommit"] == sha
    except (OSError, ValueError, KeyError):
        return False


async def sync_entities(manual_path: Path):
    try:
        repo = os.getenv("ENTITIES_REPO", "TruthOriginem/Starsector-Localization-CN")
        branch = os.getenv("ENTITIES_BRANCH", "master")
        target = Path(os.getenv("ENTITIES_OUTPUT", manual_path.with_name(FILENAME)))
        if target.resolve() == manual_path.resolve() or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
            raise ValueError("invalid entity configuration")
        async with httpx.AsyncClient(timeout=30.0) as github:
            head = await github.get(f"https://api.github.com/repos/{repo}/commits/{quote(branch, safe='')}")
            sha = head.raise_for_status().json()["sha"]
            if not re.fullmatch("[0-9a-f]{40}", sha):
                raise ValueError("invalid commit")
            if _cached(target, sha):
                return
            snapshots = {}
            for path in TABLES:
                url = f"https://raw.githubusercontent.com/{repo}/{sha}/data/snapshots/{path}"
                response = await github.get(url)
                snapshots[path] = response.raise_for_status().json()
        data = generate(snapshots, sha)
        parse_terms(data, virtual=True)
        write_atomic(target, data)
        log.info(f"wrote {len(data['terms'])} entities at {sha} to {target}")
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError) as exc:
        log.warning(f"entity sync failed; keeping previous file ({type(exc).__name__})")
