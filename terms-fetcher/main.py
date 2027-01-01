from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime
from pathlib import Path

from config import load_config
from entity_sync import sync_entities, write_atomic
from fetcher import fetch_all_terms
from logger import get_logger

log = get_logger()


def _to_output(terms: list[dict]) -> dict:
    return {
        "updatedAt": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "terms": [
            {
                "term": t["term"],
                "translation": t["translation"],
                "note": t.get("note") or "",
                "variants": t.get("variants") or [],
                "caseSensitive": t.get("caseSensitive", False),
            }
            for t in terms
            if (t.get("term") or "").strip() and (t.get("translation") or "").strip()
        ],
    }


async def fetch_and_write(cfg) -> None:
    log.info(f"fetching terms for project {cfg.project_id}")
    try:
        terms = await fetch_all_terms(cfg.project_id, cfg.api_key, cfg.base_url)
        data = _to_output(terms)

        if not data["terms"]:
            raise ValueError("empty human glossary")
        write_atomic(Path(cfg.output_path), data)
        log.info(f"wrote {len(data['terms'])} terms to {cfg.output_path}")
    except Exception as e:
        log.error(f"fetch failed: {type(e).__name__}")


async def periodic(job, arg, interval):
    while True:
        await job(arg)
        await asyncio.sleep(interval)


async def main() -> None:
    cfg = load_config()
    log.info(f"starting: project={cfg.project_id} interval={cfg.interval_seconds}s output={cfg.output_path}")
    jobs = [periodic(fetch_and_write, cfg, cfg.interval_seconds)]
    if os.getenv("ENTITIES_ENABLED", "true").lower() not in {"0", "false", "no", "off"}:
        jobs.append(periodic(sync_entities, Path(cfg.output_path), cfg.interval_seconds))
    await asyncio.gather(*jobs)


if __name__ == "__main__":
    asyncio.run(main())
