"""成果物交接题 1 的自动验收：检查中间文件与汇总报告齐全、内容正确且一致。"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from pathlib import Path

TASK_DIR = Path(__file__).resolve().parent
INPUT = TASK_DIR / "input" / "sales.csv"
HEADER = ["order_id", "region", "amount", "status"]
TOL = 0.01


def read_rows(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def expected_paid_rows() -> list[dict[str, str]]:
    return [row for row in read_rows(INPUT) if row["status"] == "paid"]


def finite_number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def csv_amount(value) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def summarize(rows: list[dict[str, str]]) -> dict:
    by_region: dict[str, dict[str, float | int]] = {}
    total = 0.0
    for row in rows:
        amount = csv_amount(row.get("amount"))
        if amount is None:
            raise ValueError(f"金额不是有限数值: {row.get('amount')!r}")
        bucket = by_region.setdefault(row["region"], {"amount": 0.0, "orders": 0})
        bucket["amount"] = round(float(bucket["amount"]) + amount, 2)
        bucket["orders"] = int(bucket["orders"]) + 1
        total = round(total + amount, 2)
    return {
        "total_amount": total,
        "total_orders": len(rows),
        "by_region": {k: by_region[k] for k in sorted(by_region)},
    }


def rows_match(actual: list[dict[str, str]], expected: list[dict[str, str]]) -> bool:
    if len(actual) != len(expected):
        return False
    for got, want in zip(actual, expected):
        if got.get("order_id") != want["order_id"] or got.get("region") != want["region"]:
            return False
        if got.get("status") != want["status"]:
            return False
        got_amount = csv_amount(got.get("amount"))
        want_amount = csv_amount(want["amount"])
        if got_amount is None or want_amount is None or abs(got_amount - want_amount) > TOL:
            return False
    return True


def header_ok(path: Path) -> bool:
    with path.open(encoding="utf-8", newline="") as fh:
        return next(csv.reader(fh), None) == HEADER


def int_matches(actual, expected: int) -> bool:
    return isinstance(actual, int) and not isinstance(actual, bool) and actual == expected


def num_matches(actual, expected: float) -> tuple[bool, str | None]:
    number = finite_number(actual)
    if number is None:
        return False, "不是有限数值"
    if abs(number - expected) > TOL:
        return False, "数值不正确"
    return True, None


def summary_matches(actual: object, expected: dict) -> list[str]:
    errors: list[str] = []
    if not isinstance(actual, dict):
        return ["summary.json 顶层必须是 JSON 对象"]
    for key in ("total_amount", "total_orders", "by_region"):
        if key not in actual:
            errors.append(f"summary.json 缺少字段 {key}")
    if errors:
        return errors
    ok, reason = num_matches(actual["total_amount"], float(expected["total_amount"]))
    if not ok:
        errors.append(f"total_amount {reason}")
    if not int_matches(actual["total_orders"], expected["total_orders"]):
        errors.append("total_orders 不是正确的整数")
    got_region = actual["by_region"]
    want_region = expected["by_region"]
    if not isinstance(got_region, dict) or set(got_region) != set(want_region):
        errors.append("by_region 地区集合不正确")
    else:
        for region, want in want_region.items():
            got = got_region[region]
            if not isinstance(got, dict):
                errors.append(f"by_region.{region} 不是对象")
                continue
            ok, reason = num_matches(got.get("amount"), float(want["amount"]))
            if not ok:
                errors.append(f"by_region.{region}.amount {reason}")
            if not int_matches(got.get("orders"), want["orders"]):
                errors.append(f"by_region.{region}.orders 不是正确的整数")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description="验收成果物交接题 1")
    parser.add_argument(
        "--dir", type=Path, default=Path("."), help="交付物根目录（其下应有 artifacts/）"
    )
    args = parser.parse_args()

    artifacts = args.dir / "artifacts"
    paid_csv = artifacts / "paid_rows.csv"
    summary_json = artifacts / "summary.json"

    errors: list[str] = []
    if not paid_csv.is_file():
        errors.append("缺少中间文件 artifacts/paid_rows.csv")
    if not summary_json.is_file():
        errors.append("缺少汇总报告 artifacts/summary.json")
    if errors:
        for err in errors:
            print(f"FAIL: {err}")
        return 1

    expected_rows = expected_paid_rows()
    if not header_ok(paid_csv):
        errors.append("paid_rows.csv 表头不正确")
    try:
        actual_rows = read_rows(paid_csv)
    except (OSError, csv.Error, UnicodeError) as exc:
        print(f"FAIL: 无法解析 paid_rows.csv: {exc}")
        return 1
    if not rows_match(actual_rows, expected_rows):
        errors.append("paid_rows.csv 内容不正确（应为有限数值且等于 status=paid 的原始行）")

    try:
        from_rows = summarize(actual_rows)
        from_input = summarize(expected_rows)
    except ValueError as exc:
        print(f"FAIL: paid_rows.csv 金额无效: {exc}")
        return 1
    if from_rows != from_input:
        errors.append("中间文件与原始输入的统计不一致")
    try:
        actual_summary = json.loads(summary_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"FAIL: 无法解析 summary.json: {exc}")
        return 1
    errors.extend(summary_matches(actual_summary, from_rows))

    if errors:
        for err in errors:
            print(f"FAIL: {err}")
        return 1
    print(
        f"PASS: 中间文件 {len(actual_rows)} 行，汇总总金额 {from_rows['total_amount']}，报告与中间文件一致"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
