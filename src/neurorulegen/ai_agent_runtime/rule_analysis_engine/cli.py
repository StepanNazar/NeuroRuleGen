"""Run one deterministic rule against a repository snapshot."""

import argparse
import importlib.util
import json
import sys
from pathlib import Path

from .models import Repo


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo-dir", required=True, type=Path)
    parser.add_argument("--rule-file", required=True, type=Path)
    args = parser.parse_args()

    files = {
        path.relative_to(args.repo_dir).as_posix(): path.read_text(encoding="utf-8")
        for path in args.repo_dir.rglob("*.py")
    }
    sys.path.insert(0, str(args.repo_dir))
    repo = Repo(files, args.repo_dir)
    spec = importlib.util.spec_from_file_location("deterministic_rule", args.rule_file)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load rule from {args.rule_file}")
    rule = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rule)
    findings = rule.check(repo)
    if findings is None:
        findings = repo.findings
    output = [item.__dict__ if hasattr(item, "__dict__") else item for item in findings]
    json.dump(output, sys.stdout, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
