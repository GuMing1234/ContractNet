"""成果物交接题 2 的自动验收：检查配置与结果齐全、内容正确且结果由配置推导一致。"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

TASK_DIR = Path(__file__).resolve().parent
INPUT = TASK_DIR / "input"
TOL = 0.01
RATE_TOL = 1e-9


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def expected_config() -> dict:
    catalog = load_json(INPUT / "catalog.json")
    policy = load_json(INPUT / "policy.json")
    return {
        "unit_prices": catalog,
        "tax_rate": policy["tax_rate"],
        "bulk_threshold": policy["bulk_threshold"],
        "bulk_discount": policy["bulk_discount"],
    }


def order_lines() -> list[tuple[str, int]]:
    result = []
    for line in (INPUT / "order.txt").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            item, qty = line.split()
            result.append((item, int(qty)))
    return result


def finite_number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def compute_invoice(config: dict) -> dict:
    prices = config["unit_prices"]
    tax_rate = float(config["tax_rate"])
    threshold = int(config["bulk_threshold"])
    discount_rate = float(config["bulk_discount"])
    lines = []
    subtotal = 0.0
    discount_total = 0.0
    for item, qty in order_lines():
        unit = float(prices[item])
        line_sub = round(unit * qty, 2)
        discount = round(line_sub * discount_rate, 2) if qty >= threshold else 0.0
        line_total = round(line_sub - discount, 2)
        lines.append(
            {
                "item": item,
                "qty": qty,
                "unit_price": unit,
                "subtotal": line_sub,
                "discount": discount,
                "line_total": line_total,
            }
        )
        subtotal = round(subtotal + line_sub, 2)
        discount_total = round(discount_total + discount, 2)
    tax = round((subtotal - discount_total) * tax_rate, 2)
    grand_total = round(subtotal - discount_total + tax, 2)
    return {
        "lines": lines,
        "subtotal": subtotal,
        "discount_total": discount_total,
        "tax": tax,
        "grand_total": grand_total,
    }


def num_close(a, b, tol: float = TOL) -> bool:
    number = finite_number(a)
    if number is None:
        return False
    return abs(number - float(b)) <= tol


def config_errors(actual, expected: dict) -> list[str]:
    errors: list[str] = []
    if not isinstance(actual, dict):
        return ["config.json 顶层必须是 JSON 对象"]
    required = ("unit_prices", "tax_rate", "bulk_threshold", "bulk_discount")
    for key in required:
        if key not in actual or actual[key] is None:
            errors.append(f"config.json 缺少字段 {key}")
    if errors:
        return errors

    got_prices, want_prices = actual["unit_prices"], expected["unit_prices"]
    if not isinstance(got_prices, dict) or set(got_prices) != set(want_prices):
        errors.append("config.json unit_prices 商品集合不正确")
    else:
        for item, want in want_prices.items():
            if not num_close(got_prices[item], want, RATE_TOL):
                errors.append(f"config.json unit_prices.{item} 不是有限数值或不正确")
    for key in ("tax_rate", "bulk_discount"):
        if not num_close(actual[key], expected[key], RATE_TOL):
            errors.append(f"config.json {key} 不是有限数值或与输入不一致")
    threshold = actual["bulk_threshold"]
    if (
        isinstance(threshold, bool)
        or not isinstance(threshold, int)
        or threshold != expected["bulk_threshold"]
    ):
        errors.append("config.json bulk_threshold 不是正确的整数")
    return errors


def invoice_errors(actual, expected: dict) -> list[str]:
    errors: list[str] = []
    if not isinstance(actual, dict):
        return ["invoice.json 顶层必须是 JSON 对象"]
    for key in ("lines", "subtotal", "discount_total", "tax", "grand_total"):
        if key not in actual:
            errors.append(f"invoice.json 缺少字段 {key}")
    if errors:
        return errors
    got_lines, want_lines = actual["lines"], expected["lines"]
    if not isinstance(got_lines, list) or len(got_lines) != len(want_lines):
        errors.append("invoice.json lines 行数不正确")
    else:
        for idx, (got, want) in enumerate(zip(got_lines, want_lines)):
            if not isinstance(got, dict):
                errors.append(f"invoice.json lines[{idx}] 不是对象")
                continue
            for field in ("item", "qty"):
                if got.get(field) != want[field]:
                    errors.append(f"invoice.json lines[{idx}].{field} 不正确")
            for field in ("unit_price", "subtotal", "discount", "line_total"):
                if not num_close(got.get(field), want[field], TOL):
                    errors.append(f"invoice.json lines[{idx}].{field} 不是有限数值或不正确")
    for key in ("subtotal", "discount_total", "tax", "grand_total"):
        if not num_close(actual[key], expected[key], TOL):
            errors.append(f"invoice.json {key} 不是有限数值或不正确")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description="验收成果物交接题 2")
    parser.add_argument(
        "--dir", type=Path, default=Path("."), help="交付物根目录（其下应有 artifacts/）"
    )
    args = parser.parse_args()

    artifacts = args.dir / "artifacts"
    config_path = artifacts / "config.json"
    invoice_path = artifacts / "invoice.json"

    errors: list[str] = []
    if not config_path.is_file():
        errors.append("缺少配置文件 artifacts/config.json")
    if not invoice_path.is_file():
        errors.append("缺少结果文件 artifacts/invoice.json")
    if errors:
        for err in errors:
            print(f"FAIL: {err}")
        return 1

    try:
        config = load_json(config_path)
        invoice = load_json(invoice_path)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"FAIL: 无法解析 JSON: {exc}")
        return 1

    cfg_errors = config_errors(config, expected_config())
    if cfg_errors:
        for err in cfg_errors:
            print(f"FAIL: {err}")
        return 1

    errors.extend(invoice_errors(invoice, compute_invoice(config)))

    if errors:
        for err in errors:
            print(f"FAIL: {err}")
        return 1
    print(
        f"PASS: 配置 {len(config['unit_prices'])} 项商品，结果 {len(invoice['lines'])} 行，"
        f"应付 {invoice['grand_total']}，结果由配置推导一致"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
