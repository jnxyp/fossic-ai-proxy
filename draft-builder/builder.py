"""Offline story draft pipeline. Run from draft-builder with Python 3.14."""

import argparse
import json
import tempfile
from pathlib import Path
from zipfile import ZipFile

from common import GLOSSARY, ROOT, digest, private_workspace, read, require, save
from executor import collect
from prepare import freeze_entities, plan
from publish import publish
from sources import Batch
from verify import verify


def polish_inputs(source, units):
    first = read(source / "manifest.json")
    require("pass1" not in first["options"], "只能从初译目录准备润色")
    units = units or [job["unit"] for job in first["jobs"].values()]
    done, pending, _ = collect(source, first)
    for unit in units:
        uid = digest(unit)[:16]
        require(uid in done, f"初译未通过自检: {unit} · {pending.get(uid, '未知单元')}")
    options = dict(first["options"], pass1=str(source), units=units)
    return options, done, first["sources"]


def workflow(args):
    if args.command == "publish":
        return publish(args.package, args.host, args.directory, args.endpoint, args.dry_run)
    run = args.run.resolve()
    path = run / "manifest.json"
    preparing = args.command in ("prepare", "prepare-polish")
    pass1 = None
    if args.command == "prepare":
        options = {
            k: str(getattr(args, k).resolve()) for k in ("repo", "game", "inputs", "review", "glossary")
        }
        options.update(
            missions=args.missions, blind=args.blind_missions, units=args.units, hops=args.hops
        )
    elif args.command == "prepare-polish":
        source = args.pass1.resolve()
        require(not run.is_relative_to(source) and not source.is_relative_to(run), "两轮目录须相互独立")
        require(not run.exists() or not any(run.iterdir()), "润色目录须为空")
        options, pass1, baseline = polish_inputs(source, args.units)
    else:
        manifest = read(path)
        options = manifest["options"]
    private_workspace(run, options)
    if args.command in ("ready", "validate-unit", "api"):
        api = (
            {"endpoint": args.endpoint, "max_tokens": args.max_tokens} if args.command == "api" else None
        )
        done, pending, ready = collect(
            run, manifest, issue=args.command == "ready", target=getattr(args, "id", None), api=api
        )
        if args.command == "ready":
            return {"completed": len(done), "pending": len(pending), "ready": ready}
        return {"id": args.id, "status": "complete"}
    if args.command == "verify" and "pass1" in options:
        expected, pass1, baseline = polish_inputs(Path(options["pass1"]), options["units"])
        require(options == expected, "初译基线选项变更")
    run.mkdir(parents=True, exist_ok=True)
    if args.command == "prepare":
        options["entities"] = str(freeze_entities(run, Path(options["repo"]), args.entities))
    else:
        require(options.get("entities"), "缺少实体基线，请重新 prepare")
    root = Path(options["inputs"])
    with ZipFile(root / "rules.workpack.zip") as archive, tempfile.TemporaryDirectory(dir=run) as tmp:
        batch = Batch(options, archive, Path(tmp))
        sources = {
            p.name: digest(p)
            for p in [
                root / "rules.workpack.zip",
                root / "rules.clustered.csv",
                root / "rules.analysis.jsonl",
                Path(options["glossary"]),
                Path(options["entities"]),
                batch.snapshot / "data/campaign/rules.json",
                batch.snapshot / "data/campaign/rules/askoniaCrisis2.json",
            ]
        }
        if pass1 is not None:
            require(sources == baseline, "初译基线变更")
        current = plan(batch, options, run, write=preparing, pass1=pass1)
        current["sources"] = sources
        if preparing:
            coverage = batch.coverage()
            save(run / "coverage.json", coverage)
            save(path, current)
            done, pending, ready = collect(run, current, issue=True)
            return {
                "units": len(current["jobs"]),
                "keys": len(coverage),
                "completed": len(done),
                "ready": len(ready),
            }
        require(current == manifest, "基线或任务版本变更，请重新 prepare")
        private_workspace(args.dest, options)
        return verify(batch, manifest, run, args.release, args.dest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for cmd in ("prepare", "prepare-polish", "ready", "validate-unit", "api", "verify", "publish"):
        p = sub.add_parser(cmd)
        if cmd == "prepare-polish":
            p.add_argument("pass1", type=Path)
            p.add_argument("--units", nargs="+")
        if cmd != "publish":
            p.add_argument("run", type=Path)
        if cmd == "prepare":
            p.add_argument("--repo", type=Path, default=ROOT.parents[1] / "Starsector-Localization-CN")
            p.add_argument("--game", type=Path, required=True)
            p.add_argument("--inputs", type=Path, default=ROOT / "workpack")
            p.add_argument(
                "--review",
                type=Path,
                default=ROOT.parents[1]
                / "starsector-rules-analyzer/crates/analyzer/src/export/review.py",
            )
            p.add_argument("--glossary", type=Path, default=GLOSSARY)
            p.add_argument("--entities", type=Path)
            for opt in ("missions", "blind-missions", "units"):
                p.add_argument("--" + opt, nargs="+", default=[])
            p.add_argument("--hops", type=int, choices=(1, 2), default=2)
        if cmd in ("validate-unit", "api"):
            p.add_argument("id")
        if cmd in ("api", "publish"):
            p.add_argument("--endpoint", required=True)
        if cmd == "api":
            p.add_argument("--max-tokens", type=int, default=32768)
        if cmd == "verify":
            p.add_argument("--release", required=True)
            p.add_argument("--dest", type=Path, default=ROOT / "releases")
        if cmd == "publish":
            p.add_argument("package", type=Path)
            p.add_argument("--host", required=True)
            p.add_argument("--directory", required=True)
            p.add_argument("--dry-run", action="store_true")
    print(json.dumps(workflow(parser.parse_args()), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
