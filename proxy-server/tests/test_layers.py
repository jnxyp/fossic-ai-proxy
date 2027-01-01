import json

import pytest

from config import LimitsConfig
from glossary import LayeredGlossary
from injector import inject
from starsector_glossary.entities import SCHEMA
from tests.conftest import make_model


def write(path, terms, **metadata):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(dict(terms=terms, **metadata)), encoding="utf-8")
    tmp.replace(path)


def hint(name, target, kind="船级", sensitive=True):
    return {"term": name, "translation": target, "caseSensitive": sensitive, "note": f"[{kind}] 限定场景"}


@pytest.fixture
def layers(tmp_path):
    human, entities = tmp_path / "manual.json", tmp_path / "virtual.json"
    write(
        human,
        [
            {"term": "Title", "variants": ["Executor"], "translation": "首长"},
            {"term": "Star Fortress", "translation": "星际要塞"},
            {"term": "Goods", "variants": ["Fuel"], "translation": "燃料"},
            {"term": "Hammer-class Torpedo", "translation": "大锤级鱼雷"},
        ],
    )
    write(
        entities,
        [
            hint("Executor", "执行官"),
            hint("Star Fortress", "作战基地", "空间站", False),
            hint("Fuel", "燃料", "物品", False),
            hint("Wolf", "野狼"),
            hint("Wolf (P)", "野狼 (P)", sensitive=False),
            hint("Hammer-class Torpedo (Single)", "大锤级鱼雷 (单发)", "武器", False),
        ],
        schema=SCHEMA,
    )
    return LayeredGlossary(human, entities)


def test_longest_and_boundaries(layers):
    text = "wolf (p), Hammer-class Torpedo (Single)!"
    assert [m.chinese for m in layers.find_matches(text)] == ["野狼 (P)", "大锤级鱼雷 (单发)"]
    assert not layers.find_matches("xWolf (P), wolf (p)x, wolf,狼Wolf, WOLF-classic")
    assert [m.chinese for m in layers.find_matches("Wolf (P) and WOLF class")] == ["野狼", "野狼 (P)"]


@pytest.mark.parametrize("suffix", ["-class", " CLASS"])
def test_manual_priority_and_explicit_class(layers, suffix):
    assert [m.chinese for m in layers.find_matches("Executor, Star Fortress-class, Fuel")] == [
        "首长",
        "星际要塞",
        "燃料",
    ]
    assert [m.chinese for m in layers.find_matches("Executor and executor" + suffix)] == ["首长", "执行官"]
    body, _ = inject(
        {"messages": [{"role": "user", "content": "Executor" + suffix}]},
        make_model(glossary=layers),
        LimitsConfig(),
    )
    prompt = body["messages"][0]["content"]
    assert "Title / Executor → 首长" in prompt and "执行官（[船级] 限定场景）" in prompt


def test_independent_reload_and_recovery(tmp_path):
    human, entities = tmp_path / "manual.json", tmp_path / "virtual.json"
    write(human, [{"term": "Flux", "translation": "幅能"}])
    loader = LayeredGlossary(human, entities)

    def matched():
        return [m.chinese for m in loader.find_matches("Flux Wolf")]

    assert matched() == ["幅能"]
    human.write_text("{", encoding="utf-8")
    write(entities, [hint("Wolf", "狼")], schema=SCHEMA)
    assert matched() == ["幅能", "狼"]
    write(human, [{"term": "Flux", "translation": "幅能值"}])
    for invalid in [
        {"schema": "bad", "terms": [hint("Wolf", "错")]},
        {"schema": SCHEMA, "terms": []},
        {"schema": SCHEMA, "terms": [hint("Wolf", "错"), {}]},
        None,
    ]:
        entities.write_text(json.dumps(invalid), encoding="utf-8")
        assert matched() == ["幅能值", "狼"]
    write(entities, [hint("Wolf", "野狼")], schema=SCHEMA)
    assert matched() == ["幅能值", "野狼"]
