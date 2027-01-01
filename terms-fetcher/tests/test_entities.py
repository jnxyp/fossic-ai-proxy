import asyncio
import json
import os
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

import main
from config import Config
from entity_sync import sync_entities
from starsector_glossary import conflicts
from starsector_glossary.entities import FILENAME, SCHEMA, SHIPS, SKINS, TABLES, generate

SHA = "a" * 40


def row(key, original, translation, stage=5):
    return dict(key=key, original=original, translation=translation, stage=stage)


@pytest.fixture
def snapshots():
    return {
        SHIPS: [
            row("ship_data.csv#wolf$name", " Wolf ", " 狼 ", 1),
            row("ship_data.csv#wolf$designation", "Frigate", "护卫舰"),
            row("ship_data.csv#talon$name", "Talon", "爪"),
            row("ship_data.csv#remnant_station1$designation", "Remnant Station", "余辉空间站"),
            row("ship_data.csv#module_armour1$designation", "Station Armour", "装甲"),
            row("ship_data.csv#remnant_hangar1$designation", "Hangar", "机库"),
            row("ship_data.csv#platform1$name", "Test", "测试"),
            row("ship_data.csv#station_small$designation", "Test2", "测试"),
            row("ship_data.csv#bad$name", "Draft", "草稿", 0),
            row("ship_data.csv#bad$designation", "Cruiser", "巡洋舰"),
            row("ship_data.csv#aspect$designation", "Aspect", "位向"),
            row("ship_data.csv#gargoyle$name", "Gargoyle", "石像鬼"),
            row("ship_data.csv#nova$name", "Nova", "新星"),
            row("ship_data.csv#brilliant$name", "Brilliant", "辉煌"),
        ],
        SKINS: [row("data/hulls/skins/wolf.skin$.hullName", "Wolf (P)", "狼 (P)")],
        "data/weapons/weapon_data.json": [
            row("weapon_data.csv#a$name", "Laser (Fighter)", "激光 (战机)"),
            row("weapon_data.csv#b$name", "Gun", "炮"),
        ],
        "data/campaign/commodities.json": [row("commodities.csv#a$name", "Fuel", "燃料")],
        "data/campaign/special_items.json": [row("special_items.csv#lens$name", "Shrouded Lens", "镜")],
        "data/hullmods/hull_mods.json": [
            row("hull_mods.csv#lens$name", "Shrouded Lens", "镜"),
            row("hull_mods.csv#d$name", "Defect", "缺陷"),
            row("hull_mods.csv#empty$name", "Other", "  "),
            row("hull_mods.csv#blank$name", " ", "空"),
            row("hull_mods.csv#stage$name", "Bad", "跳过", 2),
        ],
    }


def test_generate_and_compare(snapshots):
    data = generate(snapshots, SHA)
    terms = {t["term"]: t for t in data["terms"]}
    assert len(terms) == len(data["terms"]) == 13
    for name, kind in [
        ("Wolf", "船级"),
        ("Talon", "战机"),
        ("Remnant Station", "空间站"),
        ("Aspect", "船级"),
        ("Laser (Fighter)", "武器"),
        ("Shrouded Lens", "物品/船插"),
        ("Defect", "船插"),
    ]:
        assert terms[name]["note"].startswith(f"[{kind}]")
    assert "黑客" in terms["Gargoyle"]["note"] and "Nova Maxios" in terms["Nova"]["note"]
    assert "形容词" in terms["Brilliant"]["note"]
    assert all(terms[k]["caseSensitive"] for k in ("Wolf", "Talon", "Gun"))
    assert not any(terms[k]["caseSensitive"] for k in ("Wolf (P)", "Laser (Fighter)", "Defect", "Fuel"))
    assert len(generate(snapshots, SHA, include_modules=True)["terms"]) == 15
    report = conflicts(
        {
            "terms": [
                {"term": "WOLF", "translation": "狼"},
                {"term": "Goods", "variants": ["Fuel"], "translation": "货物"},
            ]
        },
        data,
    )
    assert report["sameTranslation"] == 1 and [t["form"] for t in report["conflicts"]] == ["Fuel"]


@pytest.fixture
def github(snapshots, monkeypatch):
    for var in ("ENTITIES_REPO", "ENTITIES_BRANCH", "ENTITIES_OUTPUT", "ENTITIES_ENABLED"):
        monkeypatch.delenv(var, raising=False)
    requests = []

    async def handle(self, request):
        requests.append(request)
        if request.url.host == "api.github.com":
            return httpx.Response(200, json={"sha": SHA})
        return httpx.Response(200, json=snapshots[request.url.path.split("/data/snapshots/")[1]])

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    return requests


@pytest.mark.asyncio
async def test_pinned_commit_cache_atomic_and_no_token(tmp_path, github):
    manual, target = tmp_path / "terms.json", tmp_path / FILENAME
    cfg = Config(3489, "private-sentinel", "https://offline.invalid", str(manual), 90)
    with (
        patch("main.fetch_all_terms", AsyncMock(side_effect=RuntimeError)),
        patch("os.replace", wraps=os.replace) as replace,
    ):
        await asyncio.gather(main.fetch_and_write(cfg), sync_entities(manual))
        data = json.loads(target.read_text(encoding="utf-8"))
        assert data["schema"] == SCHEMA and data["sourceCommit"] == SHA and data["updatedAt"]
        await sync_entities(manual)
        assert replace.call_count == 1 and replace.call_args.args[0].parent == tmp_path
    repo = "TruthOriginem/Starsector-Localization-CN"
    head = f"https://api.github.com/repos/{repo}/commits/master"
    paths = [f"https://raw.githubusercontent.com/{repo}/{SHA}/data/snapshots/{p}" for p in TABLES]
    assert [str(r.url) for r in github] == [head, *paths, head]
    assert all("authorization" not in r.headers and "private-sentinel" not in str(r.url) for r in github)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", ["bad", "empty", "network", "replace"])
async def test_failure_preserves_old_file(tmp_path, snapshots, github, error, monkeypatch):
    manual, target = tmp_path / "terms.json", tmp_path / "custom.json"
    monkeypatch.setenv("ENTITIES_OUTPUT", str(target))
    old = json.dumps(generate(snapshots, "b" * 40))
    target.write_text(old, encoding="utf-8")
    if error == "network":
        monkeypatch.setattr(httpx.AsyncClient, "get", AsyncMock(side_effect=httpx.ConnectError("offline")))
    elif error == "replace":
        monkeypatch.setattr(os, "replace", Mock(side_effect=PermissionError))
    else:
        snapshots[SKINS] = [{}] if error == "bad" else []
    with patch("entity_sync.log.warning") as warning:
        await sync_entities(manual)
        warning.assert_called_once()
    assert target.read_text(encoding="utf-8") == old and list(tmp_path.iterdir()) == [target]


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_independent_schedules_and_switch(tmp_path, monkeypatch, enabled):
    manual = tmp_path / "terms.json"
    cfg = Config(3489, "unused", "https://offline.invalid", str(manual), 90)
    monkeypatch.setenv("ENTITIES_ENABLED", str(enabled))
    with patch("main.load_config", return_value=cfg), patch("main.periodic", AsyncMock()) as schedule:
        await main.main()
        schedule.assert_any_await(main.fetch_and_write, cfg, 90)
        assert schedule.await_count == 1 + int(enabled)
        if enabled:
            schedule.assert_any_await(sync_entities, manual, 90)


@pytest.mark.asyncio
async def test_repair_bad_cache_and_custom_branch(tmp_path, github, monkeypatch):
    monkeypatch.setenv("ENTITIES_REPO", "example/localization")
    monkeypatch.setenv("ENTITIES_BRANCH", "release/candidate")
    target = tmp_path / FILENAME
    target.write_text(json.dumps({"sourceCommit": SHA, "schema": SCHEMA, "terms": []}), encoding="utf-8")
    await sync_entities(tmp_path / "manual.json")
    assert len(github) == 7 and str(github[0].url).endswith(
        "/example/localization/commits/release%2Fcandidate"
    )
    assert json.loads(target.read_text(encoding="utf-8"))["terms"]
