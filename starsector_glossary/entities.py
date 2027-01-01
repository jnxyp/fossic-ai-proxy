"""Snapshot-derived hints. No game files, network, or platform credentials required."""

import json
import re
import subprocess
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

SCHEMA = "starsector-entities-v1"
FILENAME = "starsector-entities.json"
SHIPS = "data/hulls/ship_data.json"
SKINS = "data/hulls/skins/skins_combined.json"
TABLES = {
    SHIPS: "船级",
    SKINS: "船级",
    "data/weapons/weapon_data.json": "武器",
    "data/campaign/commodities.json": "物品",
    "data/campaign/special_items.json": "物品",
    "data/hullmods/hull_mods.json": "船插",
}
SCOPES = {
    "船级": "对应舰船或船级",
    "战机": "对应战机联队或机型",
    "空间站": "对应空间站或基地",
    "模块": "对应舰船或空间站的工程模块",
    "武器": "对应舰载武器",
    "物品": "游戏内物资或物品",
    "船插": "对应舰船插件",
}
SPECIAL = {
    "Gargoyle": "仅指空间站防御无人机，不适用于名为 Gargoyle 的黑客角色",
    "Nova": "仅指该舰型，不用于地名 Nova Maxios 或天文现象",
    "Brilliant": "仅指该舰型，不用于普通形容词",
}
MODULE = re.compile(r"module_|derelict_mothership_|remnant_(?:armour|hangar|shield|weapon_platform)")


def _hull_kind(hull_id, fields):
    # 0.98.5a 的快照没有 .ship 舰体尺寸。先按工程件和站体 ID 区分，
    # 再用字段是否存在判断：有 name 无 designation 的是战机（含舰载无人机）。
    # Drone、Shuttle 等有 designation 的独立舰体仍按船级处理。皮肤表为船级变体。
    if MODULE.match(hull_id):
        return "模块"
    if hull_id.startswith(("station", "remnant_station")):
        return "空间站"
    if "name" in fields and "designation" not in fields:
        return "战机"
    return "船级"


def _extract(path, rows, include_modules):
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"空快照或格式错误: {path}")
    expected_table = Path(path).with_suffix(".csv").name
    groups = defaultdict(dict)
    for row in rows:
        if (
            not isinstance(row, dict)
            or type(row.get("stage")) is not int
            or not all(isinstance(row.get(k), str) for k in ("key", "original", "translation"))
        ):
            raise ValueError(f"快照记录格式错误: {path}")
        key, _, field = row["key"].rpartition("$")
        if path == SKINS:
            if not key.startswith("data/hulls/skins/") or not key.endswith(".skin"):
                raise ValueError(f"皮肤来源无效: {path}")
            ident = key
        else:
            table, _, ident = key.partition("#")
            if table != expected_table:
                raise ValueError(f"快照来源不符: {path}")
        if not ident or not field or field in groups[ident]:
            raise ValueError(f"快照键无效或重复: {path}")
        groups[ident][field] = row

    found = False
    for ident, fields in groups.items():
        kind = TABLES[path]
        field = ".hullName" if path == SKINS else "name"
        if path == SHIPS:
            if ident in {"station_small", "platform1"}:
                continue
            kind = _hull_kind(ident, fields)
            if kind == "模块" and not include_modules:
                continue
            if "name" not in fields:
                field = "designation"
        row = fields.get(field)
        if row is None or row["stage"] not in (1, 5):
            continue
        source, target = row["original"].strip(), row["translation"].strip()
        if source and target:
            found = True
            yield source, target, kind
    if not found:
        raise ValueError(f"快照无有效实体: {path}")


def generate(snapshots, commit, *, include_modules=False):
    grouped = defaultdict(list)
    for path in TABLES:
        for source, target, kind in _extract(path, snapshots[path], include_modules):
            kinds = grouped[source, target]
            if kind not in kinds:
                kinds.append(kind)
    terms = []
    for (source, target), kinds in sorted(grouped.items()):
        scope = "或".join(SCOPES[k] for k in kinds)
        note = SPECIAL.get(source, f"仅在原文指代{scope}时适用")
        terms.append(
            {
                "term": source,
                "translation": target,
                "note": f"[{'/'.join(kinds)}] {note}",
                "caseSensitive": len(source.split()) == 1 and kinds[0] in ("船级", "战机", "武器"),
            }
        )
    return {
        "schema": SCHEMA,
        "updatedAt": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sourceCommit": commit,
        "terms": terms,
    }


def from_repo(repo: Path, *, include_modules=False):
    root = repo / "data/snapshots"
    snapshots = {p: json.loads((root / p).read_text(encoding="utf-8")) for p in TABLES}
    commit = None
    if (repo / ".git").exists():
        commit = subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", "HEAD"], encoding="utf-8"
        ).strip()
    return generate(snapshots, commit, include_modules=include_modules)
