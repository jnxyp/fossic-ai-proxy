"""Fail-closed field reconstruction, group isolation, and full physical readback."""

import re
import shutil
import tempfile
from collections import Counter, defaultdict
from dataclasses import replace
from pathlib import Path

from common import (
    FILES,
    MODEL,
    VERSION,
    field_key,
    project,
    read,
    require,
    safe_id,
    save,
    splice,
)
from executor import collect
from prepare import Glossary


def highlights(marks, slots, translations, script, glossary, *, notices=None):
    """Only bind unchanged fragments or unique human glossary matches at their source location."""
    lines = script.split("\n")
    for mark in marks:
        require(
            mark["slots"] and mark["fragments"] and all(k in slots for k in mark["slots"]),
            "高亮无可靠位置",
        )
        require(all(k in translations for k in mark["slots"]), "高亮联审成员缺失")
        # The analyzer lists all arguments in command order, including stale ones.
        unmatched = [
            f for f in mark["fragments"] if not any(f in slots[k]["original"] for k in mark["slots"])
        ]
        require(unmatched == mark["unmatched"], "高亮未匹配参数与原文不一致")
        if unmatched and notices is not None:
            notices.append(
                {"field": mark["field"], "field_line": mark["field_line"], "fragments": unmatched}
            )
        targets = []
        for fragment in mark["fragments"]:
            if fragment in unmatched:
                require(
                    all(fragment not in translations[k] for k in mark["slots"]),
                    "译文新增原版未匹配高亮: " + fragment,
                )
                targets.append(fragment)
                continue
            possible = {fragment, glossary.target(fragment)} - {None}
            used = set()
            for k in mark["slots"]:
                src = slots[k]["original"]
                zh = translations[k]
                if fragment not in src:
                    continue
                hits = [x for x in possible if x in zh]
                require(
                    len(hits) == 1 and zh.count(hits[0]) == src.count(fragment) == 1,
                    "高亮目标缺失或重复: " + fragment,
                )
                used.update(hits)
            require(len(used) == 1, "高亮对应不唯一: " + fragment)
            targets.append(used.pop())
        for k in mark["slots"]:
            src = slots[k]["original"]
            zh = translations[k]
            offsets = [zh.index(t) for f, t in zip(mark["fragments"], targets) if f in src]
            require(offsets == sorted(set(offsets)), "高亮顺序或数量不符")
        if mark["field"] != "script":
            require(targets == mark["fragments"], "不可改写控制列高亮")
            continue
        n = mark["field_line"] - 1
        require(0 <= n < len(lines), "高亮行号无效")
        line = lines[n]
        tokens = list(re.finditer(r'"[^"\r\n]*"|\S+', line))
        expected = [mark["command"]] + ([mark["option"]] if mark["option"] else []) + mark["fragments"]
        require([m[0].strip('"') for m in tokens] == expected, "高亮命令与分析位置不一致")
        for token, target in reversed(list(zip(tokens[-len(targets) :], targets))):
            require(not re.search(r'["\\\r\n]', target), "高亮参数含控制字符")
            if token[0].strip('"') == target:
                continue
            if token[0].startswith('"') or " " in target:
                target = '"' + target + '"'
            line = line[: token.start()] + target + line[token.end() :]
        lines[n] = line
    return "\n".join(lines)


def assemble(batch, rid, translations, glossary, *, notices=None):
    from para_tranz import arc_unrest
    from ss_tool import quality, rules_highlights, snapshots

    rule = batch.rules[rid]
    result = {}
    for col in ("text", "options", "script"):
        k = field_key(rule, col)
        slots = batch.fields.get(k, [])
        if not slots:
            continue
        require(k in batch.entries and all(s["id"] in translations for s in slots), "联审成员缺失: " + k)
        for s in slots:
            if s["command"] == "=":
                assignment = batch.assignments.get(s["id"])
                require(
                    assignment and (not assignment["checks"] or translations[s["id"]] == s["original"]),
                    "显示赋值参与条件比较，不可直接改写",
                )
        result[k] = project(splice(rule[col], slots, translations))
    marks = batch.marks.get(rid, [])
    script = field_key(rule, "script")
    if marks and rid not in rules_highlights.REVIEW_GROUPS:
        command = highlights(
            marks,
            batch.slots,
            translations,
            result.get(script, project(rule["script"])),
            glossary,
            notices=notices,
        )
        if script in batch.entries:
            result[script] = command
        else:
            require(command == project(rule["script"]), "高亮脚本不在快照范围")
    if rid in rules_highlights.REVIEW_GROUPS:
        # Run the same special paired projection as the actual renderer. The
        # stock briefing has two resetting commands; only its merged form is valid.
        body, command = rules_highlights.REVIEW_GROUPS[rid]
        require(body in result, "联审正文缺失")
        pair = {
            body: replace(batch.entries[body], translation=result[body], stage=1),
            command: replace(batch.entries[command], translation="", stage=0),
        }
        warnings = []
        result.update(rules_highlights.projected(pair, warn=warnings.append))
        require(not warnings, "; ".join(warnings))
    for k, text in result.items():
        require(text.strip(), f"空字段: {k}")
        candidate = replace(batch.entries[k], translation=text, stage=1)
        quality.check_entry(candidate)
        if k == arc_unrest.SCRIPT_KEY:
            jar = snapshots.read_entries(batch.snapshot / arc_unrest.API)[arc_unrest.ARC_UNREST]
            require(arc_unrest.effective(jar, candidate) is not None, "ARC 双侧未同时生效")
    return result


def render(batch, values, work):
    from para_tranz.csv_loader import csv_preserve
    from ss_tool import jars, snapshots, texts

    temp = work / "snapshots"
    dest = work / "rendered"
    shutil.copytree(batch.snapshot, temp)
    for file in FILES:
        path = temp / file
        data = read(path)
        for row in data:
            if row["key"] in values:
                row.update(stage=1, translation=values[row["key"]])
        save(path, data)
    snapshots.check_snapshot(temp)
    jars.validate_jars(batch.repo, temp, work / "jar")
    # render_texts calls CsvFile.save_file -> validate_before_save and csv_preserve.render.
    texts.render_texts(batch.repo, batch.game, temp, dest)
    actual = {}
    for file in FILES:
        path = dest / Path(file).with_suffix(".csv")
        for row in csv_preserve.projected_rows(path.read_bytes()):
            for col in ("script", "options", "text"):
                key = f"{path.name}#{row['id']}${col}"
                if key in values:
                    require(key not in actual, f"重复回读: {key}")
                    actual[key] = row[col]
    return {k for k, v in values.items() if actual.get(k) != v}


def package(release, entries):
    require(entries, "无合格译稿")
    seen = set()
    for item in entries:
        file = item["file"]
        k = item["key"]
        require(
            file in FILES and (file, k) not in seen and k.strip() and item["translation"].strip(),
            "重复或无效的译稿",
        )
        require(
            isinstance(item["review_info"], dict)
            and set(item["review_info"]) <= {"scene", "prerequisites", "note"},
            "无效的审校信息",
        )
        require(
            set(item)
            <= {"file", "file_basename", "key", "original", "translation", "batches", "review_info"},
            "稿件包含非发布字段",
        )
        seen.add((file, k))
        require(
            all(isinstance(x, str) for x in [item["original"], *item["review_info"].values()]),
            "审校信息无效",
        )
    return {
        "schema": "fossic-drafts-v1",
        "project_id": 3489,
        "game_version": VERSION,
        "entry_format": "v3",
        "release_id": safe_id(release),
        "entries": entries,
    }


def verify(batch, manifest, run, release, dest):
    done, pending, _ = collect(run, manifest)
    jobs = manifest["jobs"]
    coverage = batch.coverage()
    answers = {}
    groups = defaultdict(list)
    origins = {}
    for uid, record in done.items():
        for k, row in record["answers"].items():
            answers[k] = row
            groups[batch.slots[k]["rule_id"]].append(k)
            origins[k] = uid
    report = {
        "pending": pending,
        "coverage": coverage,
        "quarantine": {},
        "vanilla_unmatched_highlights": {},
        "review": [],
        "release": None,
    }
    path = run / "validation_report.json"
    save(path, report)
    require(answers, "未收到通过即时自检的结果")
    review = batch.review.check(batch.slots, answers)
    report["review"] = review
    errors = {r["id"]: r["issue"] for r in review["errors"]}
    require(errors.keys() <= answers.keys(), "工作包回收结果异常")
    translations = {k: v["translation"] for k, v in answers.items()}
    glossary = Glossary(read(Path(manifest["options"]["glossary"]))["terms"])
    candidates = {}
    owner = {}

    def isolate(rid, reason):
        report["quarantine"][rid] = {"reason": reason, "retry": sorted({origins[k] for k in groups[rid]})}
        for col in ("script", "options", "text"):
            k = field_key(batch.rules[rid], col)
            candidates.pop(k, None)
            if k in coverage:
                coverage[k].update(status="quarantine", reason=reason)

    for rid, ids in groups.items():
        notices = []
        try:
            for k in ids:
                require(k not in errors, errors.get(k, ""))
            fields = assemble(batch, rid, translations, glossary, notices=notices)
            candidates.update(fields)
            owner.update(dict.fromkeys(fields, rid))
        except ValueError as e:
            isolate(rid, str(e))
        if notices:
            report["vanilla_unmatched_highlights"][rid] = notices
    save(path, report)
    # Fail closed on unlocalized checker failures. For identified keys remove
    # their entire linked rule, then start all gates again with a fresh copy.
    while candidates:
        with tempfile.TemporaryDirectory(dir=run) as work:
            try:
                bad = render(batch, candidates, Path(work))
            except ValueError as exc:
                bad = {k for k in candidates if k in str(exc)}
                if not bad:
                    raise
                reason = str(exc)
            else:
                reason = "物理回读不符，检查派生或回退"
        if not bad:
            break
        for rid in {owner[k] for k in bad}:
            isolate(rid, reason)
        save(path, report)
    entries = []
    for key, text in sorted(candidates.items()):
        rid = owner[key]
        ids = groups[rid]
        file = batch.files[key]
        unit_ids = sorted({origins[k] for k in ids})
        job = jobs[unit_ids[0]]
        related = [s["id"] for s in batch.fields.get(key, [])] or ids
        notes = "；".join(dict.fromkeys(answers[k]["note"] for k in related if answers[k]["note"]))
        entries.append(
            {
                "file": file,
                "file_basename": Path(file).name,
                "key": key,
                "original": batch.entries[key].original,
                "translation": text,
                "batches": unit_ids,
                "review_info": {
                    "scene": job["scene"],
                    "prerequisites": job["prerequisites"],
                    "note": notes,
                },
            }
        )
        coverage[key]["status"] = "passed"
    counts = Counter((v["file"], v["stage"], v["status"]) for v in coverage.values())
    report["summary"] = [
        {"file": f, "stage": s, "status": t, "count": n} for (f, s, t), n in sorted(counts.items())
    ]
    save(path, report)
    data = package(release, entries)
    target = dest / f"{MODEL}.{release}.json"
    require(not target.exists() or read(target) == data, "发布标识已用于其他内容")
    save(target, data)
    report["release"] = target.name
    save(path, report)
    return {
        "package": str(target),
        "entries": len(entries),
        "quarantine": len(report["quarantine"]),
        "pending": len(pending),
    }
