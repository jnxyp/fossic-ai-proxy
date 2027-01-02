"""Small synthetic fixtures; no external checkout, network, Java or credentials required."""

import io
import json
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from zipfile import ZipFile

import pytest

import builder
import executor
import publish
import verify
from common import (
    FILES,
    ROOT,
    VERSION,
    digest,
    field_key,
    project,
    read,
    rows,
    save,
    splice,
)
from executor import collect, validate
from prepare import Glossary, clean, freeze_entities, plan, schedule
from verify import highlights


@dataclass
class Entry:
    original: str
    translation: str
    stage: int


def slot(key, src, raw=None):
    raw = raw or src
    start = raw.encode().index(src.encode())
    return {"id": key, "original": src, "start": start, "end": start + len(src.encode()), "tokens": "[]"}


def result(k, text, note=""):
    return {"translations": [{"id": k, "translation": text, "note": note}]}


@pytest.fixture
def scene(tmp_path):
    b = SimpleNamespace(
        contexts={},
        slots={},
        rules={},
        fields=defaultdict(list),
        entries={},
        files={},
        marks={},
        assignments={},
        units={},
        archive=None,
        steps={"m": [[1], [2], [3]], "n": [[4]]},
        incoming={
            "c": {"b": [("b", "c", "route", "pick")], "d": [("d", "c", "stage", "alt")]},
            "b": {"a": [("a", "b", "handoff", "start")]},
        },
        review=Mock(),
    )
    for i, rid in enumerate("abcde", 1):
        file = FILES[int(rid in "bc")]
        rule = {
            "id": rid,
            "source_path": file[:-5] + ".csv",
            "trigger": "event",
            "text": "Threat " + rid,
            "script": "",
            "options": "",
        }
        b.rules[rid] = rule
        mission = "m" if rid in "abc" else "n" if rid == "d" else "unused"
        c = {
            "scene_id": rid,
            "chapter": i,
            "name": "剧情" + rid,
            "tasks": [{"mission": mission}],
            "subjects": [],
            "prerequisites": [],
            "slots": [],
        }
        b.contexts[rid] = c
        for col in ("text", "options") if rid == "a" else ("text",):
            if col == "options":
                rule[col] = "go:Go"
            k = rid + "." + col
            entry = field_key(rule, col)
            s = slot(k, rule[col].split(":")[-1], rule[col])
            s.update(
                rule_id=rid,
                scene_id=rid,
                role=col,
                field=col,
                packet=rid + ".csv",
                unit=rid + ".csv",
                command="",
            )
            c["slots"].append(s)
            b.slots[k] = s
            b.fields[entry].append(s)
            b.entries[entry] = Entry(rule[col], "旧译" + rid, 0 if rid == "b" or col == "options" else 1)
            b.files[entry] = file
        b.units[rid + ".csv"] = c["slots"]
    b.review.prepare.side_effect = lambda z, n, slots: {
        "scope": [{"voices": []}],
        "slots": [{"id": s["id"], "role": s["role"], "tokens": []} for s in slots],
        "script": (
            "`scene:abc123`\n只翻译标有「待译」的原文块。保留定位码。\n"
            + "".join(
                f"**待译 · `{s['role']}`**　`{s['id']}` · L10\n\n~~~text\n{s['original']}\n~~~\n"
                for s in slots
            )
        ),
    }
    b.review.check.return_value = {"errors": [], "review": [], "unresolved_highlights": []}
    b.coverage = lambda: {
        k: {"file": b.files[k], "stage": v.stage, "status": "queued"} for k, v in b.entries.items()
    }
    glossary = tmp_path / "terms.json"
    save(glossary, {"terms": [{"term": "Threat", "translation": "威胁", "caseSensitive": True}]})
    options = {"missions": ["m", "n"], "blind": ["m"], "units": [], "hops": 2, "glossary": str(glossary)}
    return b, options


@pytest.mark.parametrize("rid, title", [("a", "剧情a"), ("a", ""), ("b", "")])
def test_prompt_v4_and_scene_header(scene, tmp_path, rid, title):
    batch, options = scene
    batch.contexts[rid]["name"] = title
    options["units"] = [f"{rid}.csv"]
    manifest = plan(batch, options, tmp_path, write=True)
    assert manifest["entry_format"] == "v3"
    assert manifest["prompt"] == (ROOT / "prompts/story-batch-v4.txt").read_text(encoding="utf-8")
    (job,) = manifest["jobs"].values()
    assert job["scene"] == title
    text = (tmp_path / job["input"]).read_text(encoding="utf-8")
    note = "只读：场景名仅供开发定位，勿直接照搬进选项或台词。"
    if rid == "b":
        assert text.startswith(note) and "可能入口：剧情a" in text
    elif title:
        assert text.startswith(f"# {title}\n\n{note}\n\n任务：")
    else:
        assert text.startswith("任务：") and note not in text


def test_story_prompts():
    first, second = [
        (ROOT / "prompts" / name).read_bytes().decode("utf-8")
        for name in ("story-batch-v4.txt", "story-polish-v3.txt")
    ]
    for prompt in (first, second):
        assert not prompt.startswith("\ufeff")
        assert "..." in prompt.split("省略号", 1)[1].split("。", 1)[0]
        assert prompt.count("…") == 2 and "禁用 ……" in prompt
        assert "弯引号（“”‘’）" in prompt and "$变量" in prompt and "%s" in prompt
        assert '说道："如此甚好。"' in prompt and '"啊，" 他笑了笑。' in prompt
        assert '"你 —— 什么？"' in prompt and "典范-级" in prompt
        assert "庄重疏离感" in prompt
    for rule in (
        "不擅自给未敲定事项定性",
        "按中文搭配自然融入",
        "不拼凑累赘字面",
        "同条内顺中文语序",
        "高亮对应顺序",
        "出声连读（含代入 $变量 试读）",
        "修饰与时空挂靠",
    ):
        assert rule in first
    assert "才拆句" in second and "语气切换" in second and "直接保留" in second
    assert "初译附带 note" in second and "不得清空" in second


def test_script_layout_and_empty_sections(scene, tmp_path):
    batch, options = scene
    options["units"] = ["a.csv"]
    save(Path(options["glossary"]), {"terms": []})
    title = batch.contexts["a"]["name"] = "mission · intro"
    script = f"""# 第 1 章 · `{title}`
## `{title}`
### 前情与公共引用 · 只读
**引用**　`exit` · `公共正文 · leave` · `path`
适用条件　`choice`
~~~text
later
### 假标题
~~~
**引用**　`ask` · `选项前原文 · 一种可能的来路` · `path`
~~~text
before
~~~
### 称谓与动态替换 · 只读
actors
### 本章分支剧本
opening
"""
    batch.review.prepare.side_effect = None
    batch.review.prepare.return_value = {"script": script, "slots": [], "scope": [{"voices": []}]}
    (job,) = plan(batch, options, tmp_path, write=True)["jobs"].values()
    body = (tmp_path / job["input"]).read_text(encoding="utf-8")
    assert body.count(title) == 1 and body.startswith("# " + title)
    for label in ("人物和场景依据", "前情和对照", "本单元术语", "虚拟实体术语"):
        assert label not in body
    assert body.index("before") < body.index("actors") < body.index("opening")
    assert body.index("opening") < body.index("### 下游公共引用") < body.index("`exit`")
    assert body.index("`choice`") < body.index("later\n### 假标题") < body.index("## 待译清单")
    only_exit = script[: script.index("**引用**　`ask`")] + "### 本章分支剧本\nopening"
    assert "前情与公共引用" not in clean(only_exit)


def test_polish_segment_preserves_fenced_text():
    original = "只翻译标有「待译」的原文块。\n### 本章分支剧本\n~~~"
    script = (
        "# 分段 3 / 8 · `scene`\n本段 1 处。只译待译块。相邻文字仅供参考。\n"
        f"**待译 · `正文`**　`x` · L5\n\n~~~~text\n{original}\n~~~~\n"
    )
    polished = clean(script, "scene", {"x": {"translation": "测试\n~~~", "note": " "}})
    assert original in polished and "只译待译块" not in polished and "scene" not in polished
    assert "~~~~text\n测试\n~~~\n~~~~" in polished and "初译注记" not in polished
    with pytest.raises(ValueError, match="初译定位"):
        clean(script, "scene", {})


def test_unit_priority_selection_blind_and_routes(scene, tmp_path):
    batch, options = scene
    batch.units = dict(reversed(batch.units.items()))
    assert [n for n, _ in schedule(batch, ["m", "n"], [])] == ["a.csv", "b.csv", "c.csv", "d.csv"]
    m = plan(batch, options, tmp_path, write=True)
    a, b, c, d = m["jobs"].values()
    assert [s["id"] for s in a["slots"]] == ["a.text", "a.options"]
    assert len(b["depends"]) == len(c["depends"]) == 1 and not d["depends"]
    text = (tmp_path / c["input"]).read_text(encoding="utf8")
    assert "若从路线 A 进入" in text and "若从路线 B 进入" in text and "Threat a" in text
    assert "旧译a" not in text and "旧译b" not in text and "旧译c" not in text and "旧译d" in text
    assert "scene:" not in text and "Threat：威胁" in text
    options.update(blind=[], hops=1, units=["c.csv"])
    m = plan(batch, options, tmp_path, write=True)
    assert len(m["jobs"]) == 1
    text = (tmp_path / c["input"]).read_text(encoding="utf8")
    assert "旧译b" in text and "草稿" in text and "Threat a" not in text


def test_clean_long_and_sensitive_terms():
    original = "x" * 11000 + r'\n"hi"'
    assert original in clean(f"[阅读顺序](path)\n`term:aa` `memory:bb`\n~~~text\n{original}\n~~~\n")
    assert clean("`term:aa` `memory:bb`") == ""
    terms = Glossary(
        [
            {"term": "The Word", "translation": "圣言", "caseSensitive": True},
            {"term": "Threat", "translation": "威胁", "caseSensitive": True},
            {"term": "ship", "variants": ["ships"], "translation": "船"},
        ]
    )
    assert not terms.match("the Word threat Threats starships")
    assert len(terms.match("The Word Threat SHIPS")) == 3
    with pytest.raises(ValueError):
        Glossary([{"term": "A", "translation": "甲"}, {"term": "a", "translation": "乙"}])


def test_byte_splice_csv_projection(tmp_path):
    path = tmp_path / "rules.csv"
    path.write_bytes('id,text\r\n" id ","é：One\r\nOR\r\nTwo’s ""hi""\\n"\r\n'.encode())
    rule = next(rows(path))
    rule["source_path"] = "rules.csv"
    raw = rule["text"]
    assert field_key(rule, "text") == "rules.csv# id $text"
    slots = [slot("1", "One", raw), slot("2", "Two", raw)]
    assert project(splice(raw, slots, {"1": "一二三", "2": "二"})) == 'é：一二三\nOR\n二\'s "hi"^n'
    assert project("“Hi”") == '"Hi"'
    for invalid in [
        dict(slots[0], start=1),
        dict(slots[1], end=1000),
        dict(slots[1], original="TWO"),
        slots[0],
    ]:
        with pytest.raises(ValueError):
            splice(raw, [slots[0], invalid], None)


@pytest.mark.parametrize("command", ["AddText", "AddTextSmall", "SetTooltip"])
def test_script_splice(command):
    raw = f'{command} "Hello"\r\nFireAll Next'
    assert splice(raw, [slot("a", "Hello", raw)], {"a": "您好"}) == raw.replace("Hello", "您好")


@pytest.mark.parametrize("marker", ["## 本单元术语（只读）", "## 分支剧本", "## 待译清单"])
def test_legacy_upstream_placement(tmp_path, marker):
    body = "intro\n\n" + marker + "\n\nend"
    job = {"input": "batches/b/input.md", "depends": ["a"], "routes": {}}
    save(tmp_path / job["input"], body)
    job["version"] = digest([body, job])
    manifest = {"prompt": "prompt", "jobs": {"a": {"scene": "入口", "slots": []}, "b": job}}
    done = {"a": {"version": "v", "order": 0, "answers": {}, "ancestors": set()}}
    text = executor.revision(tmp_path, manifest, "b", done)[-1]
    assert text.index("intro") < text.index("## 本轮上游译文") < text.index(marker)
    assert text.endswith("end")


def test_resume_rolling_and_invalidation(scene, tmp_path):
    batch, options = scene
    m = plan(batch, options, tmp_path, write=True)
    _, pending, ready = collect(tmp_path, m, issue=True)
    a, d = ready
    assert len(pending) == 4 and a["unit"] == "a.csv" and d["unit"] == "d.csv"
    path = Path(a["output"])
    out = result("a.text", "上游新稿")
    save(path, out)
    with pytest.raises(ValueError, match="漏译"):
        collect(tmp_path, m, target=a["id"])
    assert read(Path(a["checkpoint"]))["status"] == "failed"
    out["translations"] += result("a.options", "去")["translations"]
    save(path, out)
    collect(tmp_path, m, target=a["id"])
    done, _, ready = collect(tmp_path, m, issue=True)
    b = ready[0]
    text = Path(b["task"]).read_text(encoding="utf8")
    assert len(done) == 1 and "不代表玩家在当前节点已得知后续分支内容" in text
    assert text.index("## 前情和对照") < text.index("## 本轮上游译文") < text.index("上游新稿")
    assert text.index("上游新稿") < text.index("## 本单元术语") < text.index("## 分支剧本")
    assert text.rstrip().endswith("b.text · text · 变量：")
    save(Path(b["output"]), result("b.text", "乙"))
    collect(tmp_path, m, target=b["id"])
    assert len(collect(tmp_path, m, issue=True)[0]) == 2
    out["translations"][0]["translation"] = "改译"
    save(path, out)
    assert not collect(tmp_path, m)[0]
    collect(tmp_path, m, target=a["id"])
    done, _, ready = collect(tmp_path, m, issue=True)
    assert len(done) == 1 and ready[0]["output"] != b["output"] and Path(b["checkpoint"]).exists()
    assert ready[-1] == d


@pytest.mark.parametrize(
    "text", ["", "$Ship", "$ship $ship", "$ship $other", "“$ship”", '"$ship', "\n$ship"]
)
def test_reject_malformed_translation(text):
    s = dict(slot("x", "$ship"), tokens='["$ship"]')
    with pytest.raises(ValueError):
        validate([s], result("x", text))
    assert validate([s], result("x", "$ship到达"))


def test_validate_drops_source_escaped_apostrophe():
    slots = [slot("s", r"You can\'t say \"no\".\n")]
    assert validate(slots, result("s", r"你不能说\"不\"。\n"))


@pytest.mark.parametrize(
    "text", [r"你不能说\'\"不\"。\n", r'你不能说"不"。\n', r"你不能说\"不\"。"]
)
def test_validate_rejects_changed_escapes(text):
    slots = [slot("s", r"You cannot say \"no\".\n")]
    with pytest.raises(ValueError, match="换行或转义不符: s"):
        validate(slots, result("s", text))


@pytest.mark.parametrize(
    "reason,content", [("length", "{}"), (None, "{}"), ("stop", "  "), ("stop", "bad json")]
)
def test_api_fail_closed(scene, tmp_path, monkeypatch, reason, content):
    batch, options = scene
    m = plan(batch, options, tmp_path, write=True)
    d = collect(tmp_path, m, issue=True)[2][-1]
    monkeypatch.setenv("DRAFT_API_KEY", "fake")
    choice = {"message": {"content": content}}
    if reason:
        choice["finish_reason"] = reason
    request = Mock(return_value=io.BytesIO(json.dumps({"choices": [choice]}).encode()))
    monkeypatch.setattr(executor, "urlopen", request)
    with pytest.raises(ValueError):
        executor.api_request("https://offline.invalid", "s", "u", 16000)
    request.assert_not_called()
    with pytest.raises(ValueError):
        collect(
            tmp_path, m, target=d["id"], api={"endpoint": "https://offline.invalid", "max_tokens": 32768}
        )
    assert read(Path(d["checkpoint"]))["status"] == "failed" and not Path(d["output"]).exists()
    assert json.loads(request.call_args.args[0].data)["max_tokens"] == 32768


@pytest.mark.parametrize("ellipsis", ["…", "……"])
def test_validate_ellipsis(ellipsis):
    slots = [slot("s", "Wait...")]
    with pytest.raises(ValueError, match=r"禁用中文省略号，请用 \.\.\.: s"):
        validate(slots, result("s", "等等" + ellipsis))
    assert validate(slots, result("s", "等等..."))


@pytest.mark.parametrize("stale", [[], ["$dist"]])
def test_highlights_and_order(stale):
    mark = {
        "field": "script",
        "field_line": 2,
        "command": "SetTooltipHighlights",
        "option": "x",
        "slots": ["s"],
        "fragments": ["fuel", *stale, "10"],
        "unmatched": stale,
    }
    glossary = Glossary([{"term": "fuel", "translation": "燃料"}])
    script = 'FireAll Next\nSetTooltipHighlights x "fuel" ' + " ".join([*stale, "10"])

    def rebuild(t):
        return highlights([mark], {"s": slot("s", "fuel 10")}, {"s": t}, script, glossary)

    assert rebuild("燃料 10") == script.replace("fuel", "燃料")
    for t in ["燃料燃料 10", "燃气 10", "10 燃料"]:
        with pytest.raises(ValueError):
            rebuild(t)
    mark["field"] = "conditions"
    with pytest.raises(ValueError, match="不可改写控制列高亮"):
        rebuild("燃料 10")


def test_unmatched_highlights_require_exact_source_and_command():
    mark = {
        "field": "script",
        "field_line": 1,
        "command": "SetTextHighlights",
        "option": None,
        "slots": ["s"],
        "fragments": ["$dist", "old name"],
        "unmatched": ["$dist", "old name"],
    }
    script = 'SetTextHighlights  $dist "old name"'
    slots = {"s": slot("s", "Hello"), "t": slot("t", "$dist")}
    glossary = Glossary([{"term": "old name", "translation": "旧名"}])

    def rebuild(m, text="你好", command=script, **others):
        return highlights([m], slots, {"s": text, **others}, command, glossary)

    assert rebuild(mark) == script
    with pytest.raises(ValueError, match="未匹配参数与原文不一致"):
        rebuild(dict(mark, slots=["s", "t"]), t="$dist")
    with pytest.raises(ValueError, match="未匹配参数与原文不一致"):
        rebuild(dict(mark, unmatched=[]))
    with pytest.raises(ValueError, match="新增原版未匹配高亮"):
        rebuild(mark, "你好 $dist")
    with pytest.raises(ValueError, match="命令与分析位置不一致"):
        rebuild(mark, command=script.replace("$dist", "$reward"))
    with pytest.raises(ValueError, match="高亮无可靠位置"):
        rebuild(dict(mark, slots=[]))
    with pytest.raises(ValueError, match="联审成员缺失"):
        rebuild(dict(mark, slots=["s", "t"]))


@pytest.mark.parametrize("bad_text", ["无目标", "威胁威胁", "Threat 威胁"])
def test_vanilla_highlights_report_and_isolation(scene, tmp_path, monkeypatch, bad_text):
    import sys

    batch, options = scene
    manifest = plan(batch, options, tmp_path, write=True)
    a, d = collect(tmp_path, manifest, issue=True)[2]
    for job, text in [(a, bad_text), (d, "威胁")]:
        rid = job["unit"].split(".")[0]
        out = result(rid + ".text", text)
        if rid == "a":
            out["translations"] += result("a.options", "去")["translations"]
        save(Path(job["output"]), out)
        collect(tmp_path, manifest, target=job["id"])
        raw = 'SetTextHighlights "$dist" Threat'
        key = field_key(batch.rules[rid], "script")
        batch.rules[rid]["script"] = raw
        batch.files[key] = FILES[0]
        batch.entries[key] = Entry(raw, "", 0)
        batch.marks[rid] = [
            {
                "field": "script",
                "field_line": 1,
                "command": "SetTextHighlights",
                "option": None,
                "slots": [rid + ".text"],
                "fragments": ["$dist", "Threat"],
                "unmatched": ["$dist"],
            }
        ]
    monkeypatch.setitem(sys.modules, "para_tranz", Mock())
    monkeypatch.setitem(sys.modules, "ss_tool", Mock(rules_highlights=SimpleNamespace(REVIEW_GROUPS={})))
    monkeypatch.setattr(verify, "render", Mock(return_value=set()))
    output = verify.verify(batch, manifest, tmp_path, "pilot", tmp_path)
    report = read(tmp_path / "validation_report.json")
    assert report["vanilla_unmatched_highlights"]["d"] == [
        {"field": "script", "field_line": 1, "fragments": ["$dist"]}
    ]
    assert report["quarantine"]["a"]["reason"] == "高亮目标缺失或重复: Threat"
    assert {e["key"]: e["translation"] for e in read(Path(output["package"]))["entries"]} == {
        "rules.csv#d$text": "威胁",
        "rules.csv#d$script": 'SetTextHighlights "$dist" 威胁',
    }


def entity_source(tmp_path):
    source = tmp_path / "provided.json"
    save(source, {"schema": "starsector-entities-v1", "terms": [
        {"term": "Wolf (P)", "translation": "狼 (P)", "note": "[船级] 限舰船"},
        {"term": "Threat", "translation": "危险", "note": "[武器] 限武器"},
    ]})
    return source


def test_frozen_entity_hints_only_for_selected_slots(scene, tmp_path):
    batch, options = scene
    source = entity_source(tmp_path)
    frozen = freeze_entities(tmp_path, tmp_path / "unused", source)
    options["entities"] = str(frozen)
    save(source, {})
    batch.slots["a.text"]["original"] = "Threat Wolf (P)"
    manifest = plan(batch, options, tmp_path, write=True)
    for job in manifest["jobs"].values():
        text = (tmp_path / job["input"]).read_text(encoding="utf-8")
        assert "## 本单元术语（只读）" in text and "Threat：威胁" in text and "危险" not in text
        if job["unit"] == "a.csv":
            assert "## 虚拟实体术语（只读）" in text and "狼 (P)（[船级] 限舰船）" in text
        else:
            assert "## 虚拟实体术语" not in text
    assert manifest == plan(batch, options, tmp_path, write=False)


def test_prepare_polish_cli_and_verify(scene, tmp_path, monkeypatch, capsys):
    batch, opts = scene
    batch.snapshot = tmp_path / "repo"
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    with ZipFile(inputs / "rules.workpack.zip", "w"):
        pass
    for table in ("rules.clustered.csv", "rules.analysis.jsonl"):
        save(inputs / table, "sample")
    for file in FILES:
        save(batch.snapshot / file, [])
    monkeypatch.setattr(builder, "Batch", Mock(return_value=batch))
    monkeypatch.setattr(
        verify,
        "assemble",
        lambda b, rid, tx, terms, *, notices: {
            field_key(b.rules[rid], s["field"]): splice(b.rules[rid][s["field"]], [s], tx)
            for s in b.units[rid + ".csv"]
        },
    )
    render = Mock(return_value=set())
    monkeypatch.setattr(verify, "render", render)

    def cli(*args):
        monkeypatch.setattr(sys, "argv", ["builder.py", *map(str, args)])
        builder.main()
        return json.loads(capsys.readouterr().out)

    first, second = tmp_path / "first", tmp_path / "second"
    cli(
        "prepare",
        first,
        "--repo",
        batch.snapshot,
        "--inputs",
        inputs,
        "--game",
        tmp_path / "stock",
        "--glossary",
        opts["glossary"],
        "--entities",
        entity_source(tmp_path),
        "--units",
        "a.csv",
        "b.csv",
    )
    (a,) = cli("ready", first)["ready"]
    data = result("a.text", "初译正文", "复核指代")
    data["translations"].extend(result("a.options", "去")["translations"])
    save(Path(a["output"]), data)
    cli("validate-unit", first, a["id"])
    with pytest.raises(ValueError, match="相互独立"):
        cli("prepare-polish", first, first)
    with pytest.raises(ValueError, match="初译未通过自检"):
        cli("prepare-polish", first, second)
    assert cli("prepare-polish", first, second, "--units", "a.csv")["units"] == 1
    (b,) = cli("ready", second)["ready"]
    text = Path(b["task"]).read_bytes().decode("utf-8")
    assert text.startswith((ROOT / "prompts/story-polish-v3.txt").read_text(encoding="utf-8"))
    assert "只翻译标有" not in text and text.count("**待审初译（Pass 1）**") == 2
    assert text.count("**初译注记（Pass 1，默认继承）**") == 1
    assert text.index("Threat a") < text.index("初译正文") < text.index("复核指代") < text.index("Go")
    final = result("a.text", "终稿", "  ")
    final["translations"].extend(result("a.options", "出发", "新增疑点")["translations"])
    save(Path(b["output"]), final)
    cli("validate-unit", second, b["id"])
    assert cli("ready", second)["completed"] == 1
    args = ("verify", second, "--release", "review", "--dest", tmp_path / "packages")
    report = cli(*args)
    batch.review.check.assert_called_once()
    render.assert_called_once()
    assert report["pending"] == report["quarantine"] == 0 and report["entries"] == 2
    entries = read(Path(report["package"]))["entries"]
    assert {e["translation"]: e["review_info"]["note"] for e in entries} == {
        "终稿": "复核指代",
        "go:出发": "新增疑点",
    }
    assert read(Path(b["output"])) == final and read(Path(a["output"])) == data
    data["translations"][0]["note"] = "变更"
    save(Path(a["output"]), data)
    with pytest.raises(ValueError, match="初译未通过自检"):
        cli(*args)
    cli("validate-unit", first, a["id"])
    with pytest.raises(ValueError, match="基线或任务版本变更"):
        cli(*args)


def test_pack_isolates_group_rechecks_and_loads(scene, tmp_path, monkeypatch):
    batch, options = scene
    options["entities"] = str(entity_source(tmp_path))
    m = plan(batch, options, tmp_path, write=True)
    a, d = collect(tmp_path, m, issue=True)[2]
    out = result("a.text", "主文")
    out["translations"] += result("a.options", "去")["translations"]
    save(Path(a["output"]), out)
    collect(tmp_path, m, target=a["id"])
    response = {
        "choices": [
            {
                "finish_reason": "stop",
                "message": {"content": json.dumps(result("d.text", "译稿", "复核"))},
            }
        ],
        "usage": {"total_tokens": 123},
    }
    monkeypatch.setenv("DRAFT_API_KEY", "fake")
    monkeypatch.setattr(executor, "urlopen", Mock(return_value=io.BytesIO(json.dumps(response).encode())))
    collect(tmp_path, m, target=d["id"], api={"endpoint": "https://offline.invalid", "max_tokens": 32768})
    assert read(Path(d["checkpoint"]))["usage"]["total_tokens"] == 123

    def assemble(b, rid, tx, terms, *, notices):
        assert terms.target("Threat") == "威胁" and terms.target("Wolf (P)") is None
        return {
            field_key(b.rules[rid], s["field"]): splice(b.rules[rid][s["field"]], [s], tx)
            for s in b.units[rid + ".csv"]
        }

    monkeypatch.setattr(verify, "assemble", assemble)
    render = Mock(side_effect=[{"rules.csv#a$options"}, set()])
    monkeypatch.setattr(verify, "render", render)
    report = verify.verify(batch, m, tmp_path, "pilot-1", tmp_path)
    assert report["entries"] == report["quarantine"] == 1 and render.call_count == 2
    assert (
        read(tmp_path / "validation_report.json")["coverage"]["rules.csv#a$text"]["status"]
        == "quarantine"
    )
    monkeypatch.syspath_prepend(str(ROOT.parent / "proxy-server"))
    from lookup import DraftLoader

    path = Path(report["package"])
    loader = DraftLoader(path, 3489, VERSION, FILES)
    hit = loader.lookup("rules.json", "rules.csv#d$text", "Threat d")
    assert hit.source == "HIT" and hit.draft.translation == "译稿" and "复核" in hit.draft.review
    assert loader.lookup("rules.json", "rules.csv#d$text", "changed").source == "STALE"
    assert loader.lookup("rules.json", "rules.csv#a$text", "Threat a").source == "MISS"
    assert DraftLoader(path, 3489, "bad", FILES).load() is None
    run = Mock()
    monkeypatch.setattr(publish.subprocess, "run", run)
    smoke = Mock()
    monkeypatch.setattr(publish, "smoke", smoke)
    commands = publish.publish(path, "example", "/worker/drafts", "https://offline.invalid", True)[
        "commands"
    ]
    run.assert_not_called()
    smoke.assert_not_called()
    assert commands[1][0] == "scp" and commands[1][-1].endswith(".tmp")
    script = commands[2][-1]
    assert script.index("sha256sum") < script.index("archive") < script.index("mv -f")


def test_display_only_arc_and_quality(scene, monkeypatch, tmp_path):
    import sys

    batch, _ = scene
    batch.snapshot = tmp_path
    script = "rules.csv#a$script"
    raw = 'SDR_CMD addSDInsurgentActivity 1 "ARC insurgent activity"'
    batch.rules["a"]["script"] = raw
    batch.entries[script] = Entry(raw, "旧稿", 0)
    s = slot("a.script", "ARC insurgent activity", raw)
    s["command"] = "SDR_CMD"
    batch.fields[script].append(s)
    translations = {"a.text": "新稿", "a.options": "走", "a.script": "ARC 叛乱活动"}
    arc = SimpleNamespace(
        SCRIPT_KEY=script,
        API="starfarer.api.json",
        ARC_UNREST="starfarer.api.jar#008199",
        effective=lambda jar, entry: jar if f'"{jar}"' in entry.translation else None,
    )
    quality = Mock()
    snapshots = Mock()
    snapshots.read_entries.return_value = {arc.ARC_UNREST: "ARC 叛乱活动"}
    monkeypatch.setitem(sys.modules, "para_tranz", SimpleNamespace(arc_unrest=arc))
    monkeypatch.setitem(
        sys.modules,
        "ss_tool",
        SimpleNamespace(
            quality=quality, rules_highlights=SimpleNamespace(REVIEW_GROUPS={}), snapshots=snapshots
        ),
    )
    assert verify.assemble(batch, "a", translations, None)[script].endswith('"ARC 叛乱活动"')
    assert all(call.args[0].stage == 1 for call in quality.check_entry.call_args_list)
    assert batch.entries[script].stage == 0 and batch.entries[script].translation == "旧稿"
    translations["a.script"] = "其他"
    with pytest.raises(ValueError, match="ARC"):
        verify.assemble(batch, "a", translations, None)
    s["command"] = "="
    batch.assignments[s["id"]] = {"checks": ["predicate"]}
    with pytest.raises(ValueError, match="显示赋值"):
        verify.assemble(batch, "a", translations, None)


def test_shadow_render_detects_derived_fallback(scene, tmp_path, monkeypatch):
    import sys

    batch, _ = scene
    batch.snapshot = tmp_path / "base"
    batch.repo = tmp_path
    batch.game = tmp_path / "stock"
    key = "rules.csv#a$text"
    for file in FILES:
        save(
            batch.snapshot / file,
            [{"key": key, "stage": 0, "translation": "旧稿"}] if file == FILES[0] else [],
        )

    def projected(raw):
        return [{"id": "a", "text": raw.decode(), "options": "", "script": ""}]

    def render(repo, game, snapshot, dest):
        assert read(snapshot / FILES[0])[0] == {"key": key, "stage": 1, "translation": "新稿"}
        for file in FILES:
            save(dest / Path(file).with_suffix(".csv"), "回退")

    mocks = SimpleNamespace(snapshots=Mock(), jars=Mock(), texts=SimpleNamespace(render_texts=render))
    monkeypatch.setitem(sys.modules, "ss_tool", mocks)
    monkeypatch.setitem(
        sys.modules,
        "para_tranz.csv_loader",
        SimpleNamespace(csv_preserve=SimpleNamespace(projected_rows=projected)),
    )
    assert verify.render(batch, {key: "新稿"}, tmp_path / "work") == {key}
    assert read(batch.snapshot / FILES[0])[0]["translation"] == "旧稿"
    mocks.jars.validate_jars.assert_called_once()
    mocks.snapshots.check_snapshot.assert_called_once()


def test_bad_result_and_unknown_blind_mission(scene, tmp_path):
    batch, opts = scene
    opts["blind"] = ["typo"]
    with pytest.raises(ValueError, match="未知任务线"):
        plan(batch, opts, tmp_path, write=True)
    for data in [
        result("other", "甲"),
        {"translations": result("k", "甲")["translations"] * 2},
        dict(result("k", "甲"), highlights=[]),
    ]:
        with pytest.raises(ValueError):
            validate([slot("k", "A")], data)


def test_analysis_mixed_batch_and_truncation(tmp_path):
    from common import digest
    from sources import analysis

    resources = []
    for file in FILES:
        path = tmp_path / "starsector-core" / Path(file).with_suffix(".csv")
        save(path, "stock")
        resources.append({"path": str(path), "sha256": digest(path)})
    fields = {
        "id": " r ",
        "text": "hello",
        "script": "",
        "trigger": "hook",
        "options": "",
        "conditions": "",
    }
    rule = dict(fields, scene_id="s", source_path="rules.csv", source_line_start="2")
    records = [
        {
            "kind": "analysis",
            "format": "starsector-rules-jsonl",
            "data": {"format_version": 10, "manifest": {"resources": resources}},
        },
        {
            "kind": "rule",
            "data": {"source_fields": fields, "source": {"path": "rules.csv", "line_start": 2}},
        },
        {"kind": "scene", "data": {"id": "s", "tasks": [], "rules": [0]}},
        {"kind": "chapter", "data": {"scene": 0, "lines": [], "markdown": "台本"}},
        {"kind": "complete"},
    ]

    def run(items):
        path = tmp_path / "rules.analysis.jsonl"
        save(path, "\n".join(json.dumps(x, separators=(",", ":")) for x in items))
        return analysis(
            path,
            {" r ": rule},
            {
                "s": {
                    "chapter": 0,
                    "tasks": [],
                    "markdown": "台本",
                    "references": [],
                    "development": False,
                    "inactive": False,
                }
            },
            {},
            tmp_path,
            10,
        )

    assert run(records)[2] == [" r "]
    with pytest.raises(ValueError, match="不完整"):
        run(records[:-1])
    rule["text"] = "changed"
    with pytest.raises(ValueError, match="不同批"):
        run(records)


@pytest.mark.parametrize("stream", [False, True])
def test_smoke_headers_and_body(monkeypatch, stream):
    monkeypatch.setenv("DRAFT_SMOKE_KEY", "offline")
    data = (
        'data: {"choices":[{"delta":{"reasoning_content":"元信息"}}]}\n\ndata: {"choices":[{"delta":{"content":"全文"}}]}\n\ndata: [DONE]\n'
        if stream
        else '{"choices":[{"message":{"content":"全文"}}]}'
    )
    entry = {"file": FILES[0], "key": "rules.csv# id $text", "original": "text", "translation": "全文"}
    for release in ("new", "old"):
        response = io.BytesIO(data.encode())
        response.headers = {"X-Draft-Source": "HIT", "X-Draft-Release": release}
        monkeypatch.setattr(publish, "urlopen", Mock(return_value=response))
        if release == "new":
            publish.smoke("https://offline.invalid", "new", entry, stream)
        else:
            with pytest.raises(ValueError, match="未命中"):
                publish.smoke("https://offline.invalid", "new", entry, stream)
