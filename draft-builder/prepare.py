"""Construct reproducible, human-readable units and the serial lanes for T3."""

import heapq
import itertools
import re
from collections import defaultdict
from pathlib import Path

from common import PROMPT, VERSION, digest, field_key, read, require, save


class Glossary:
    def __init__(self, terms):
        self.items = []
        self.names = {}
        self.index = defaultdict(set)
        for t in terms:
            names = list(dict.fromkeys(x.strip() for x in [t["term"], *t.get("variants", [])]))
            sensitive = t.get("caseSensitive", False)
            for name in names:
                require(name and t["translation"].strip(), "术语或译名为空")
                key = (name if sensitive else name.casefold(), sensitive)
                require(
                    self.names.setdefault(key, t["translation"]) == t["translation"], f"术语冲突: {name}"
                )
                first = re.search(r"\w+", name)
                self.index[first[0].casefold() if first else ""].add(len(self.items))
            pattern = re.compile(
                r"(?<!\w)(?:" + "|".join(map(re.escape, names)) + r")(?!\w)",
                0 if sensitive else re.IGNORECASE,
            )
            self.items.append(
                (pattern, " / ".join(names) + "：" + t["translation"] + " " + t.get("note", ""))
            )

    def match(self, text):
        hits = set(self.index[""])
        for word in re.findall(r"\w+", text):
            hits.update(self.index.get(word.casefold(), ()))
        return list(
            dict.fromkeys(self.items[i][1] for i in sorted(hits) if self.items[i][0].search(text))
        )

    def target(self, text):
        return self.names.get((text, True), self.names.get((text.casefold(), False)))


def clean(script):
    # Leave game text (including its own escapes and Markdown) byte-for-byte intact.
    out = []
    fence = None
    for line in script.split("\n"):
        if fence:
            out.append(line)
            if line == fence:
                fence = None
            continue
        match = re.fullmatch(r"(~{3,})text", line)
        if match:
            fence = match[1]
        if line.startswith(("<a id=", "**来源 ", "[阅读顺序]", "[完整台本]")):
            continue
        line = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", line)
        line = re.sub(r"`?(?:scene|term|memory|rule-edge|forest|chain|interaction):[\da-f]+`?", "", line)
        line = re.sub(r"\bL\d+(?:[–-]\d+)?\s*·?\s*", "", line)
        line = re.sub(r"\b[A-Za-z]:[\\/][^`\n]+", "", line)
        out.append(line.rstrip(" ·"))
    return "\n".join(out)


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


def task(batch, name, blind, hops, terms):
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
    lines += ["任务：" + ", ".join(missions), info, "## 人物和场景依据（只读）"]
    for subject in c["subjects"]:
        lines.append(f"{subject['role']}：{subject['name']} · {subject['basis']}")
    for p in c["prerequisites"]:
        lines.append(f"前置：{p['mission']} · {p['variable']} · {p['stages']}")
    for voice in prepared["scope"][0]["voices"]:
        lines.append(f"{voice['slot']} · {voice['name']} · {voice['evidence']}")
    lines += [
        "## 前情和对照（只读）",
        *refs,
        "## 本章人工术语（只读）",
        *terms.match("\n".join(s["original"] for s in slots)),
        "## 分支剧本",
        clean(prepared["script"]),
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
    }, "\n\n".join(lines)


def plan(batch, options, run, *, write):
    known = {t["mission"] for c in batch.contexts.values() for t in c["tasks"]}
    unknown = (set(options["missions"]) | set(options["blind"])) - known
    require(not unknown, f"未知任务线: {sorted(unknown)}")
    terms = Glossary(read(Path(options["glossary"]))["terms"])
    order = schedule(batch, options["missions"], options["units"])
    jobs = {}
    names = {}
    for name, deps in order:
        job, body = task(batch, name, set(options["blind"]), options["hops"], terms)
        uid = digest(name)[:16]
        names[name] = uid
        job["depends"] = [names[n] for n in deps]
        job["input"] = f"batches/{uid}/input.md"
        job["version"] = digest([body, job])
        job["result"] = f"batches/{uid}/{{revision}}/output.json"
        job["checkpoint"] = f"batches/{uid}/{{revision}}/checkpoint.json"
        if write:
            save(run / job["input"], body)
        jobs[uid] = job
    return {
        "schema": "draft-run-v1",
        "project_id": 3489,
        "game_version": VERSION,
        "entry_format": "v3",
        "prompt": PROMPT.read_text(encoding="utf-8"),
        "options": options,
        "jobs": jobs,
    }
