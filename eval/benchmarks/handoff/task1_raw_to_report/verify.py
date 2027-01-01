"""成果物交接题 1 的自动验收：检查中间文件与汇总报告齐全、内容正确且一致。"""

from __future__ import annotations

import argparse
import csv
import json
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


def summarize(rows: list[dict[str, str]]) -> dict:
    by_region: dict[str, dict[str, float | int]] = {}
    for row in rows:
        bucket = by_region.setdefault(row["region"], {"amount": 0.0, "orders": 0})
        bucket["amount"] = round(float(bucket["amount"]) + float(row["amount"]), 2)
        bucket["orders"] = int(bucket["orders"]) + 1
    return {
        "total_amount": round(sum(float(r["amount"]) for r in rows), 2),
        "total_orders": len(rows),
        "by_region": {k: by_region[k] for k in sorted(by_region)},
    }


def rows_match(actual: list[dict[str, str]], expected: list[dict[str, str]]) -> bool:
    if len(actual) != len(expected):
        return False
    for got, want in zip(actual, expected):
        if got["order_id"] != want["order_id"] or got["region"] != want["region"]:
            return False
        if got["status"] != want["status"]:
            return False
        try:
            if abs(float(got["amount"]) - float(want["amount"])) > TOL:
                return False
        except (TypeError, ValueError):
            return False
    return True


def header_ok(path: Path) -> bool:
    with path.open(encoding="utf-8", newline="") as fh:
        return next(csv.reader(fh), None) == HEADER


def summary_matches(actual: object, expected: dict) -> list[str]:
    errors: list[str] = []
    if not isinstance(actual, dict):
        return ["summary.json 顶层必须是 JSON 对象"]
    for key in ("total_amount", "total_orders", "by_region"):
        if key not in actual:
            errors.append(f"summary.json 缺少字段 {key}")
    if errors:
        return errors
    try:
        if abs(float(actual["total_amount"]) - float(expected["total_amount"])) > TOL:
            errors.append("total_amount 不正确")
    except (TypeError, ValueError):
        errors.append("total_amount 不是数字")
    if actual["total_orders"] != expected["total_orders"]:
        errors.append("total_orders 不正确")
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
            try:
                if abs(float(got["amount"]) - float(want["amount"])) > TOL:
                    errors.append(f"by_region.{region}.amount 不正确")
            except (TypeError, ValueError):
                errors.append(f"by_region.{region}.amount 不是数字")
            if got.get("orders") != want["orders"]:
                errors.append(f"by_region.{region}.orders 不正确")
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
    actual_rows = read_rows(paid_csv)
    if not rows_match(actual_rows, expected_rows):
        errors.append("paid_rows.csv 内容不正确（应与 status=paid 的原始行一致）")

    from_rows = summarize(actual_rows)
    from_input = summarize(expected_rows)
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
