"""Read the analyzer's three artifacts as one consistent batch."""

import csv
import importlib.util
import io
import json
import re
import sys
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace

from common import FILES, VERSION, digest, field_key, project, require, rows, splice


def localize(repo):
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(repo))
    from para_tranz.config import CONTEXT_HEADER, DEFAULT_PROJECT
    from ss_tool.paths import RepoPaths

    require(DEFAULT_PROJECT == 3489 and CONTEXT_HEADER == f"版本：{VERSION}/v3", "汉化项目或版本不符")
    return RepoPaths(repo).snapshot


def analysis(path, rules, contexts, slots, game, fmt):
    # The JSONL is ~1.6 GB. Skip unrelated graph/audit tables without decoding them.
    wanted = re.compile(rb'^\{"kind":"(rule|scene|chapter|mission_index|narrative_link|complete)"')
    ids, scenes, steps, edges = [], [], {}, []
    positions = set()
    complete = False
    with path.open("rb") as f:
        header = json.loads(next(f))
        data = header["data"]
        require(
            header["format"] == "starsector-rules-jsonl" and data["format_version"] == fmt, "分析格式不符"
        )
        hashes = {
            Path(r["path"].replace("\\", "/")).name: r["sha256"] for r in data["manifest"]["resources"]
        }
        for file in FILES:
            stock = game / "starsector-core" / Path(file).with_suffix(".csv")
            require(hashes[stock.name] == digest(stock), f"原版不符: {stock}")
        for line in f:
            if not wanted.match(line):
                continue
            record = json.loads(line)
            kind = record["kind"]
            if kind == "complete":
                complete = True
                break
            d = record["data"]
            if kind == "rule":
                raw = d["source_fields"]
                rid = raw["id"]
                row = rules[rid]
                require(
                    all(row[k] == raw[k] for k in ("trigger", "conditions", "script", "text", "options"))
                    and row["source_path"] == d["source"]["path"]
                    and int(row["source_line_start"]) == d["source"]["line_start"],
                    f"分析与聚类表不同批: {rid}",
                )
                ids.append(rid)
            elif kind == "scene":
                c = contexts[d["id"]]
                require(
                    c["chapter"] == len(scenes)
                    and c["tasks"] == d["tasks"]
                    and all(rules[ids[i]]["scene_id"] == d["id"] for i in d["rules"]),
                    "场景批次不符",
                )
                scenes.append(d["id"])
            elif kind == "chapter":
                sid = scenes[d["scene"]]
                require(contexts[sid]["markdown"] == d["markdown"], f"台本批次不符: {sid}")
                for item in d["lines"]:
                    k = item["id"]
                    s = slots[k]
                    require(
                        k not in positions
                        and s["scene_id"] == sid
                        and ids[item["rule"]] == s["rule_id"]
                        and all(str(item[x]) == s[x] for x in ("start", "end", "field")),
                        f"分析定位不符: {k}",
                    )
                    positions.add(k)
            elif kind == "mission_index":
                steps[d["id"]] = d["steps"]
            elif not d.get("cancelled") and d["kind"] != "candidate":
                # Generic dispatch/check candidates do not establish prior dialogue.
                edges.append((ids[d["source"]], ids[d["target"]], d["kind"], d["key"]))
    require(
        complete
        and set(ids) == rules.keys()
        and len(ids) == len(rules)
        and positions == slots.keys()
        and len(scenes) == len(contexts),
        "分析记录不完整",
    )
    incoming = defaultdict(dict)
    references = {sid: {ids[x["rule"]] for x in c["references"]} for sid, c in contexts.items()}
    missions = {sid: {t["mission"] for t in c["tasks"]} for sid, c in contexts.items()}
    for a, b, kind, key in edges:
        source, target = rules[a]["scene_id"], rules[b]["scene_id"]
        if contexts[source]["development"] or contexts[source]["inactive"]:
            continue
        # Global flags and shared menus can have hundreds of unrelated writers.
        # Only use weak links corroborated by the analyzer's own context index.
        if (
            kind in ("check", "dispatch", "condition", "shared")
            and a not in references[target]
            and (kind in ("check", "dispatch") or not missions[source].intersection(missions[target]))
        ):
            continue
        if source != target:
            incoming[target].setdefault(source, []).append((a, b, kind, key))
    return steps, incoming, ids


class Review:
    """Use the exact reviewed analyzer script, never execute code supplied only by a ZIP."""

    def __init__(self, archive, trusted, tmp, contexts):
        require(
            archive.read("review.py").replace(b"\r\n", b"\n")
            == trusted.read_bytes().replace(b"\r\n", b"\n"),
            "review.py 与本地可信版本不符",
        )
        spec = importlib.util.spec_from_file_location("workpack_review", trusted)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.mod = mod
        self.tmp = tmp
        mod.BASE = tmp
        # Index immutable large tables once instead of rescanning them for every unit.
        base_table = mod.table
        cache = {}
        for name, key in [
            ("queue.csv", "id"),
            ("reference/rules.terms.csv", "term_id"),
            ("reference/rules.memory.csv", "memory_id"),
        ]:
            path = tmp / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(archive.read(name))
            cache[path] = base_table(path, [], key)
        mod.table = lambda path, fields, key="id": (
            cache[path] if path in cache else base_table(path, fields, key)
        )
        mod.contexts = lambda wanted: (contexts[k] for k in sorted(wanted))

    def run(self, command, planned, translation=None):
        return self.mod.run(
            SimpleNamespace(
                command=command,
                original=planned,
                translation=translation,
                terms=None,
                memory=None,
                extra_terms=None,
            )
        )

    def prepare(self, archive, unit, slots):
        path = self.tmp / "planned.csv"
        path.write_bytes(archive.read(unit))
        path.with_suffix(".md").write_bytes(archive.read(unit[:-4] + ".md"))
        actual = list(rows(path))
        require(
            len(actual) == len(slots)
            and all(all(s[k] == v for k, v in r.items()) for r, s in zip(actual, slots)),
            f"分包与队列不一致: {unit}",
        )
        return self.run("prepare", path)

    def check(self, slots, answers):
        planned = self.tmp / "planned.csv"
        result = self.tmp / "translated.csv"
        for path, fields, records in [
            (planned, ["id", "scene_id", "original"], [slots[k] for k in answers]),
            (result, ["id", "translation"], answers.values()),
        ]:
            with path.open("w", encoding="utf-8", newline="") as f:
                writer = csv.DictWriter(f, fields, extrasaction="ignore")
                writer.writeheader()
                writer.writerows(records)
        return self.run("check", planned, result)


class Batch:
    def __init__(self, paths, archive, tmp):
        self.repo = Path(paths["repo"])
        self.game = Path(paths["game"])
        self.snapshot = localize(self.repo)
        from para_tranz.csv_loader.csv_preserve import projected_rows
        from ss_tool.snapshots import read_entries

        root = Path(paths["inputs"])
        self.archive = archive
        self.contexts = {
            c["scene_id"]: c for c in map(json.loads, archive.open("reference/rules.context.jsonl"))
        }
        self.review = Review(archive, Path(paths["review"]), tmp, self.contexts)
        self.rules = {}
        self.entries = {}
        self.files = {}
        self.fields = defaultdict(list)
        self.units = defaultdict(list)
        self.slots = {}
        for r in rows(root / "rules.clustered.csv"):
            rid = r["id"]
            require(rid not in self.rules, f"重复规则: {rid}")
            self.rules[rid] = r
        for file in FILES:
            stock = self.game / "starsector-core" / Path(file).with_suffix(".csv")
            physical = {r["id"]: r for r in projected_rows(stock.read_bytes())}
            for k, entry in read_entries(self.snapshot / file).items():
                require(
                    k.startswith(stock.name + "#") and entry.context.startswith(f"版本：{VERSION}/v3"),
                    f"快照版本或键不符: {k}",
                )
                rid, col = k.split("#", 1)[1].rsplit("$", 1)
                require(physical[rid][col] == entry.original, f"快照与原版不同: {k}")
                if rid in self.rules:
                    rule = self.rules[rid]
                    require(
                        field_key(rule, col) == k and project(rule[col]) == entry.original,
                        f"投影不符: {k}",
                    )
                self.entries[k] = entry
                self.files[k] = file
        for table in ("queue.csv", "separate.csv"):
            with io.TextIOWrapper(archive.open(table), encoding="utf-8-sig", newline="") as f:
                for s in csv.DictReader(f, strict=True):
                    rid = s["rule_id"]
                    r = self.rules[rid]
                    k = s["id"]
                    require(
                        k not in self.slots
                        and r["source_path"] == s["source_path"]
                        and r["scene_id"] == s["scene_id"]
                        and bool(s["unit"]) == (table == "queue.csv"),
                        f"队列不符: {k}",
                    )
                    self.slots[k] = s
                    self.fields[field_key(r, s["field"])].append(s)
                    if s["unit"]:
                        self.units[s["unit"]].append(s)
        for parts in self.fields.values():
            s = parts[0]
            splice(self.rules[s["rule_id"]][s["field"]], parts, None)
        meta = json.loads(archive.read("manifest.json"))
        require(
            meta["format"] == "rules-workpack-1"
            and meta["units"] == len(self.units)
            and meta["active"] == sum(map(len, self.units.values()))
            and meta["active"] + meta["separate"] == len(self.slots),
            "工作包数量不符",
        )
        require(
            all(k in self.entries for k, parts in self.fields.items() if any(s["unit"] for s in parts)),
            "常规槽位未映射到快照",
        )
        self.steps, self.incoming, self.ids = analysis(
            root / "rules.analysis.jsonl",
            self.rules,
            self.contexts,
            self.slots,
            self.game,
            meta["source_format"],
        )
        self.marks = defaultdict(list)
        self.assignments = {}
        indexed = set()
        for c in self.contexts.values():
            for s in c["slots"]:
                k = s["id"]
                row = self.slots[k]
                require(
                    k not in indexed
                    and row["scene_id"] == c["scene_id"]
                    and s["original"] == row["original"]
                    and s["tokens"] == json.loads(row["tokens"])
                    and self.ids[s["rule"]] == row["rule_id"],
                    f"上下文槽位不符: {k}",
                )
                indexed.add(k)
            for m in c["cues"]["highlights"]:
                self.marks[self.ids[m["rule"]]].append(m)
            for a in c["cues"]["assignments"]:
                self.assignments[a["slot"]] = a
        require(indexed == self.slots.keys(), "上下文缺少槽位")

    def coverage(self):
        out = {}
        for k, entry in self.entries.items():
            rid, col = k.split("#", 1)[1].rsplit("$", 1)
            slots = self.fields.get(k, [])
            state = "unmapped" if rid not in self.rules else "no_slots"
            if slots:
                state = "queued" if all(s["unit"] for s in slots) else "separate"
            out[k] = {
                "file": self.files[k],
                "stage": entry.stage,
                "scene": self.rules.get(rid, {}).get("scene_id"),
                "slots": [s["id"] for s in slots],
                "linked_script": col == "script"
                and not slots
                and any(
                    m["field"] == "script" and m["command"] in ("Highlight", "SetTextHighlights")
                    for m in self.marks.get(rid, [])
                ),
                "status": state,
                "units": sorted({s["unit"] for s in slots if s["unit"]}),
                "review": bool(
                    self.marks.get(rid)
                    or any(s["id"] in self.assignments for s in slots)
                    or rid == "ARCduringStandoffUnrest"
                ),
            }
        return out
