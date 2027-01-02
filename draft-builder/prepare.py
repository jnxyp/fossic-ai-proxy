"""Construct reproducible, human-readable units and the serial lanes for T3."""

import heapq
import itertools
import re
import sys
from collections import defaultdict
from pathlib import Path

from common import PROMPT, VERSION, digest, field_key, read, require, save

sys.path.append(str(Path(__file__).resolve().parents[1]))
from starsector_glossary import Glossary as Index
from starsector_glossary import parse_terms
from starsector_glossary.entities import FILENAME, from_repo


class Glossary(Index):
    """Only the manual glossary is eligible for highlight bindings."""

    def __init__(self, terms):
        super().__init__(parse_terms({"terms": terms}))

    def match(self, text):
        return [term.describe("：") for term in self.find_matches(text)]


def freeze_entities(run, repo, source=None):
    data = read(source) if source else from_repo(repo)
    parse_terms(data, virtual=True)
    path = run / FILENAME
    save(path, data)
    return path


def script_blocks(script):
    # Keep game text opaque, even when it looks like a heading or a slot marker.
    lines = iter(script.split("\n"))
    for line in lines:
        match = re.fullmatch(r"(~{3,})text", line)
        if not match:
            yield line, False
            continue
        block = [line]
        for line in lines:
            block.append(line)
            if line == match[1]:
                break
        else:
            raise ValueError("台本中的原文块未闭合")
        yield "\n".join(block), True


def fenced(text):
    fence = "~" * max(3, 1 + max(map(len, re.findall(r"~+", text)), default=0))
    return f"{fence}text\n{text}\n{fence}"


def clean(script, title="", drafts=None):
    main, downstream = [], []
    out = main
    refs = "### 前情与公共引用 · 只读"
    in_refs = False
    slot = None
    shown = set()
    for line, block in script_blocks(script):
        if block:
            out.append(line)
            if slot is not None:
                require(slot in drafts and slot not in shown, f"初译定位不符: {slot}")
                shown.add(slot)
                row = drafts[slot]
                out.extend(["", "**待审初译（Pass 1）**", "", fenced(row["translation"])])
                if row["note"].strip():
                    out.extend(["", "**初译注记（Pass 1，默认继承）**", "", fenced(row["note"])])
                slot = None
            continue
        if line.startswith("#"):
            in_refs = line == refs
            out = main
            if in_refs:
                continue
            if title and line.endswith(f"`{title}`"):
                if line.startswith(("# 第 ", "# 分段 ")):
                    line = line.rsplit(" · `", 1)[0]
                elif line == f"## `{title}`":
                    continue
        if in_refs and line.startswith("**引用**"):
            # The analyzer labels outgoing Shared links 公共正文, unlike incoming
            # choices/state writers. Move the whole reference, guards and scripts.
            if " · `公共正文 · " in line:
                out = downstream
            else:
                out = main
                if refs not in main:
                    main.extend([refs, ""])
        if drafts is not None:
            line = line.removeprefix("只翻译标有「待译」的原文块。")
            line = re.sub(r"^(本段 \d+ 处。)只译待译块。", r"\1", line)
            header = re.match(r"^\*\*待译 · .+?\*\*　(`+)(.+?)\1 · L\d+", line)
            if header:
                slot = header[2].removeprefix(" ").removesuffix(" ")
        if line.startswith(("<a id=", "**来源 ", "[阅读顺序]", "[完整台本]")):
            continue
        line = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", line)
        line = re.sub(r"`?(?:scene|term|memory|rule-edge|forest|chain|interaction):[\da-f]+`?", "", line)
        line = re.sub(r"\bL\d+(?:[–-]\d+)?\s*·?\s*", "", line)
        line = re.sub(r"\b[A-Za-z]:[\\/][^`\n]+", "", line)
        if line.strip(" ·") or (out and out[-1]):
            out.append(line.rstrip(" ·"))
    if drafts is not None:
        require(shown == drafts.keys(), "台本与初译槽位不符")
    if downstream:
        main.extend(["", "### 下游公共引用（只读，勿提前写入开场选项）", "", *downstream])
    return "\n".join(main).strip("\n")


def schedule(batch, missions, units):
    # Each step is a reading group, not an assertion that all routes occurred.
    ranks = {
        (m, chapter): i
        for m, groups in batch.steps.items()
        for i, group in enumerate(groups)
        for chapter in group
    }
    selected = {}
    lanes = defaultdict(list)
    priority = set()
    for i, (name, slots) in enumerate(batch.units.items()):
        c = batch.contexts[slots[0]["scene_id"]]
        ids = {t["mission"] for t in c["tasks"]}
        if missions and not ids.intersection(missions) or units and name not in units:
            continue
        path = slots[0]["packet"].split("/")
        flow = sorted(ids) or ["/".join(path[:2]) if path[0].startswith("03-") else c["scene_id"]]
        selected[name] = (i, flow)
        for lane in flow:
            lanes[lane].append((ranks.get((lane, c["chapter"]), i), i, name))
            if any(
                batch.entries[field_key(batch.rules[s["rule_id"]], s["field"])].stage == 0 for s in slots
            ):
                priority.add(lane)
    require(selected and not set(units) - selected.keys(), "没有匹配的完整单元")
    deps = defaultdict(set)
    nexts = defaultdict(list)
    for items in lanes.values():
        order = [n for _, _, n in sorted(items)]
        for a, b in itertools.pairwise(order):
            if a not in deps[b]:
                deps[b].add(a)
                nexts[a].append(b)
    ready = []

    def push(n):
        i, flow = selected[n]
        heapq.heappush(ready, (not priority.intersection(flow), i, n))

    remaining = {n: len(deps[n]) for n in selected}
    for n, count in remaining.items():
        if not count:
            push(n)
    order = []
    while ready:
        _, _, name = heapq.heappop(ready)
        order.append((name, sorted(deps[name])))
        for n in nexts[name]:
            remaining[n] -= 1
            if not remaining[n]:
                push(n)
    require(len(order) == len(selected), "任务阅读顺序冲突")
    return order


def routes(batch, sid, hops):
    incoming = batch.incoming
    for source, edges in incoming.get(sid, {}).items():
        yield (source, edges), None
        if hops == 2:
            for earlier, prior in incoming.get(source, {}).items():
                if earlier != sid:
                    yield (source, edges), (earlier, prior)


def references(batch, slots, blind, hops):
    sid = slots[0]["scene_id"]
    context = batch.contexts[sid]
    parts = []
    rolling = {}
    past = set()

    def quote(scene, ids):
        hidden = any(t["mission"] in blind for t in scene["tasks"])
        lines = []
        keys = set()
        for s in scene["slots"]:
            row = batch.slots[s["id"]]
            rid = row["rule_id"]
            if rid not in ids:
                continue
            key = field_key(batch.rules[rid], row["field"])
            if scene != context:
                lines.append(f"{s['role']} · {rid}：{s['original']}")
            if key in keys or hidden or key not in batch.entries:
                continue
            keys.add(key)
            entry = batch.entries[key]
            if re.search("[\u3400-\u9fff]", entry.translation):
                label = "草稿" if entry.stage == 0 else f"状态 {entry.stage}"
                lines.append(f"快照（{label}，只读）· {rid}：{entry.translation}")
        return lines

    for direct, prior in routes(batch, sid, hops):
        # A second-hop link is an alternative within its immediate entry route.
        if prior is None:
            label = chr(65 + len(past)) if len(past) < 26 else str(len(past) + 1)
            past.add(direct[0])
            parts.append(f"### 若从路线 {label} 进入（各入口独立，勿合并经历）")
        source, edges = prior or direct
        scene = batch.contexts[source]
        ids = {a for a, _, _, _ in edges}
        heading = ("更早的可能来路" if prior else "直接来路") + " · " + scene["name"]
        parts.append(heading)
        parts.extend(dict.fromkeys(f"{a} → {b} · {kind} {key}" for a, b, kind, key in edges))
        # Repeated shared ancestors need only one excerpt per task.
        included = rolling.setdefault(source, [])
        selected = [s["id"] for s in scene["slots"] if batch.slots[s["id"]]["rule_id"] in ids]
        if not selected:
            selected = [s["id"] for s in scene["slots"]]
        fresh = [k for k in selected if k not in included]
        included.extend(fresh)
        parts.extend(quote(scene, {batch.slots[k]["rule_id"] for k in fresh}))
    parts.extend(quote(context, {s["rule_id"] for s in slots}))
    return parts, rolling


def task(batch, name, blind, hops, terms, entities, drafts=None):
    slots = batch.units[name]
    sid = slots[0]["scene_id"]
    c = batch.contexts[sid]
    prepared = batch.review.prepare(batch.archive, name, slots)
    refs, rolling = references(batch, slots, blind, hops)
    title = c["name"]
    missions = sorted({t["mission"] for t in c["tasks"]})
    triggers = list(dict.fromkeys(batch.rules[s["rule_id"]]["trigger"] for s in slots))
    prior = [batch.contexts[k]["name"] for k in batch.incoming.get(sid, {})]
    info = "触发：" + "、".join(filter(None, triggers))
    if prior:
        info += "；可能入口：" + " / ".join(prior)
    lines = [f"# {title}"] if title else []
    if title or any(prior):
        lines.append("只读：场景名仅供开发定位，勿直接照搬进选项或台词。")
    if missions:
        lines.append("任务：" + ", ".join(missions))
    lines.append(info)
    evidence = []
    for subject in c["subjects"]:
        evidence.append(f"{subject['role']}：{subject['name']} · {subject['basis']}")
    for p in c["prerequisites"]:
        evidence.append(f"前置：{p['mission']} · {p['variable']} · {p['stages']}")
    for voice in prepared["scope"][0]["voices"]:
        evidence.append(f"{voice['slot']} · {voice['name']} · {voice['evidence']}")
    matches = terms.find_matches("\n".join(s["original"] for s in slots), entities)
    if evidence:
        lines += ["## 人物和场景依据（只读）", *evidence]
    if refs:
        lines += ["## 前情和对照（只读）", *refs]
    upstream_offset = len("\n\n".join(lines)) + 2
    manual = [t.describe("：") for t in matches if not t.virtual]
    if manual:
        lines += ["## 本单元术语（只读）", *manual]
    if any(t.virtual for t in matches):
        lines += [
            "## 虚拟实体术语（只读）",
            "仅在原文确指下列游戏实体时采用，普通词义、人名、地名和职衔不套用。",
            *(t.describe("：") for t in matches if t.virtual),
        ]
    lines += [
        "## 分支剧本",
        clean(prepared["script"], title, drafts),
        "## 待译清单",
    ]
    for item in prepared["slots"]:
        line = item["id"] + " · " + item["role"] + " · 变量：" + " ".join(item["tokens"])
        if item.get("highlights"):
            line += " · 高亮：" + " / ".join(item["highlights"])
        if item.get("display_only"):
            line += " · 仅显示，保留条件比较值：" + item["display_only"]["variable"]
        lines.append(line)
    return {
        "unit": name,
        "missions": missions,
        "scene": title,
        "prerequisites": info,
        "chapter": c["chapter"],
        "slots": [{k: s[k] for k in ("id", "original", "tokens")} for s in slots],
        "routes": rolling,
        "upstream_offset": upstream_offset,
    }, "\n\n".join(lines)


def plan(batch, options, run, *, write, pass1=None):
    known = {t["mission"] for c in batch.contexts.values() for t in c["tasks"]}
    unknown = (set(options["missions"]) | set(options["blind"])) - known
    require(not unknown, f"未知任务线: {sorted(unknown)}")
    terms = Glossary(read(Path(options["glossary"]))["terms"])
    entities = None
    if options.get("entities"):
        entities = Index(parse_terms(read(Path(options["entities"])), virtual=True))
    order = schedule(batch, options["missions"], options["units"])
    jobs = {}
    names = {}
    for name, deps in order:
        uid = digest(name)[:16]
        drafts = pass1[uid]["answers"] if pass1 is not None else None
        job, body = task(batch, name, set(options["blind"]), options["hops"], terms, entities, drafts)
        if drafts is not None:
            job["pass1_version"] = pass1[uid]["version"]
            for slot in job["slots"]:
                note = drafts[slot["id"]]["note"]
                if note.strip():
                    slot["initial_note"] = note
        names[name] = uid
        job["depends"] = [names[n] for n in deps]
        job["input"] = f"batches/{uid}/input.md"
        job["version"] = digest([body, job])
        job["result"] = f"batches/{uid}/{{revision}}/output.json"
        job["checkpoint"] = f"batches/{uid}/{{revision}}/checkpoint.json"
        if write:
            save(run / job["input"], body)
        jobs[uid] = job
    prompt = PROMPT if pass1 is None else PROMPT.with_name("story-polish-v3.txt")
    return {
        "schema": "draft-run-v1",
        "project_id": 3489,
        "game_version": VERSION,
        "entry_format": "v3",
        "prompt": prompt.read_text(encoding="utf-8"),
        "options": options,
        "jobs": jobs,
    }
