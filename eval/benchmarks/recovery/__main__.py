"""R6 失败恢复题命令行入口：prepare / grade。

标准输出固定一行 JSON；退出码 0=成功或通过，1=终验不合格，2=环境或题包异常。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import RECOVERY_BENCHMARKS
from .checks import PreparationError, grade, prepare


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog='python -m eval.benchmarks.recovery')
    subparsers = parser.add_subparsers(dest='command', required=True)
    for command in ('prepare', 'grade'):
        sub = subparsers.add_parser(command)
        sub.add_argument('case_id')
        sub.add_argument('--workdir', required=True, type=Path)
    return parser


def _emit(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False))


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.case_id not in RECOVERY_BENCHMARKS:
        _emit({
            'case_id': args.case_id,
            'phase': args.command,
            'error': f'未知题号：{args.case_id}',
        })
        return 2

    try:
        if args.command == 'prepare':
            payload = prepare(args.case_id, args.workdir)
            _emit(payload)
            return 0
        payload = grade(args.case_id, args.workdir)
        _emit(payload)
        return 0 if payload['passed'] else 1
    except (PreparationError, OSError, ValueError) as exc:
        _emit({
            'case_id': args.case_id,
            'phase': args.command,
            'error': str(exc),
        })
        return 2


if __name__ == '__main__':
    sys.exit(main())
