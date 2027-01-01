"""Generate a local entity file and optionally compare it with the human glossary."""

import argparse
import json
from pathlib import Path

from . import conflicts
from .entities import from_repo


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--include-modules", action="store_true")
    parser.add_argument("--glossary", type=Path)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    if bool(args.glossary) != bool(args.report):
        parser.error("--glossary 和 --report 需同时指定")
    outputs = [args.output] + ([args.report] if args.report else [])
    paths = {p.resolve() for p in outputs}
    if (
        len(paths) != len(outputs)
        or any(p.is_relative_to(args.repo.resolve()) for p in paths)
        or (args.glossary and args.glossary.resolve() in paths)
    ):
        parser.error("输出文件不得重名、覆盖人工表或写入快照仓库")
    data = from_repo(args.repo, include_modules=args.include_modules)
    if args.report:
        report = conflicts(json.loads(args.glossary.read_text(encoding="utf-8")), data)
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    args.output.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"{len(data['terms'])} 条实体")


if __name__ == "__main__":
    main()
