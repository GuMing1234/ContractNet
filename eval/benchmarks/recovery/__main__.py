"""R6-01 失败恢复题命令行入口：prepare / grade。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .checks import PreparationError, grade, prepare


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog='python -m eval.benchmarks.recovery')
    subparsers = parser.add_subparsers(dest='command', required=True)
    for command in ('prepare', 'grade'):
        sub = subparsers.add_parser(command)
        sub.add_argument('case_id')
        sub.add_argument('--workdir', required=True, type=Path)
    return parser

def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == 'prepare':
            payload, code = prepare(args.case_id, args.workdir), 0
        else:
            payload = grade(args.case_id, args.workdir)
            code = 0 if payload['passed'] else 1
    except (PreparationError, OSError, ValueError) as exc:
        payload = {'case_id': args.case_id, 'phase': args.command, 'error': str(exc)}
        code = 2
    print(json.dumps(payload, ensure_ascii=False))
    return code

if __name__ == '__main__':
    sys.exit(main())
