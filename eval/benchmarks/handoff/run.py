"""成果物交接题统一评测入口：准备输入 → 执行 → 导出整理 → 自动判分。

用法（题 1 三步，命令可逐步复跑）：
    python -X utf8 eval/benchmarks/handoff/run.py prepare --task task1_raw_to_report --out <运行目录>
    python -X utf8 eval/benchmarks/handoff/run.py execute --task task1_raw_to_report --out <运行目录>
    python -X utf8 eval/benchmarks/handoff/run.py export  --task task1_raw_to_report --out <运行目录>
    python -X utf8 eval/benchmarks/handoff/run.py grade   --task task1_raw_to_report --out <运行目录>

执行侧（离线确定性 runner）只拿题面 PROMPT.md 与初始输入 input/，
不接触 expected/ 与 verify.py；标准答案留在验收侧。

ContractNet 用 CLI --out 导出时，成果物按 <task_id><ext> 平铺在
<out>/<trace_id>/ 下，用 export --from-export <trace_id 目录> 并按
--map <导出文件名>:<交付物名> 整理成 <out>/artifacts/，供 verify.py 读取。
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import subprocess
import sys
from pathlib import Path

from contractnet.tools.sandbox import ToolSandbox

HANDOFF = Path(__file__).resolve().parent
TASKS = {
    "task1_raw_to_report": ["paid_rows.csv", "summary.json"],
    "task2_config_to_result": ["config.json", "invoice.json"],
}


def task_dir(task: str) -> Path:
    if task not in TASKS:
        raise SystemExit(f"未知任务: {task}")
    return HANDOFF / task


def prepare(task: str, out: Path) -> Path:
    workspace = out / "workspace"
    if workspace.exists():
        shutil.rmtree(workspace)
    workspace.mkdir(parents=True)
    shutil.copytree(task_dir(task) / "input", workspace / "input")
    print(f"PREPARE: 初始输入已就位 {workspace / 'input'}")
    return workspace


def exec_task1(sandbox: ToolSandbox) -> None:
    data = sandbox.execute("file_read", {"path": "input/sales.csv"})
    assert data.success, data.content
    rows = list(csv.DictReader(data.content.splitlines()))
    paid = [r for r in rows if r["status"] == "paid"]
    csv_lines = ["order_id,region,amount,status"] + [
        ",".join([r["order_id"], r["region"], r["amount"], r["status"]]) for r in paid
    ]
    mid = sandbox.execute(
        "file_write", {"path": "artifacts/paid_rows.csv", "content": "\n".join(csv_lines) + "\n"}
    )
    assert mid.success, mid.content

    intermediate = sandbox.execute("file_read", {"path": "artifacts/paid_rows.csv"})
    assert intermediate.success, intermediate.content
    kept = list(csv.DictReader(intermediate.content.splitlines()))
    by_region: dict[str, dict[str, float | int]] = {}
    for r in kept:
        bucket = by_region.setdefault(r["region"], {"amount": 0.0, "orders": 0})
        bucket["amount"] = round(float(bucket["amount"]) + float(r["amount"]), 2)
        bucket["orders"] = int(bucket["orders"]) + 1
    summary = {
        "total_amount": round(sum(float(r["amount"]) for r in kept), 2),
        "total_orders": len(kept),
        "by_region": {k: by_region[k] for k in sorted(by_region)},
    }
    report = sandbox.execute(
        "file_write",
        {
            "path": "artifacts/summary.json",
            "content": json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
        },
    )
    assert report.success, report.content


def exec_task2(sandbox: ToolSandbox) -> None:
    catalog = sandbox.execute("file_read", {"path": "input/catalog.json"})
    policy = sandbox.execute("file_read", {"path": "input/policy.json"})
    order = sandbox.execute("file_read", {"path": "input/order.txt"})
    assert catalog.success and policy.success and order.success
    prices = json.loads(catalog.content)
    rules = json.loads(policy.content)
    config = {
        "unit_prices": prices,
        "tax_rate": rules["tax_rate"],
        "bulk_threshold": rules["bulk_threshold"],
        "bulk_discount": rules["bulk_discount"],
    }
    w = sandbox.execute(
        "file_write",
        {
            "path": "artifacts/config.json",
            "content": json.dumps(config, ensure_ascii=False, indent=2) + "\n",
        },
    )
    assert w.success, w.content

    cfg = json.loads(sandbox.execute("file_read", {"path": "artifacts/config.json"}).content)
    lines = []
    subtotal = 0.0
    discount_total = 0.0
    for line in order.content.splitlines():
        if not line.strip():
            continue
        item, qty = line.split()
        qty = int(qty)
        unit = float(cfg["unit_prices"][item])
        sub = round(unit * qty, 2)
        disc = round(sub * cfg["bulk_discount"], 2) if qty >= cfg["bulk_threshold"] else 0.0
        lines.append(
            {
                "item": item,
                "qty": qty,
                "unit_price": unit,
                "subtotal": sub,
                "discount": disc,
                "line_total": round(sub - disc, 2),
            }
        )
        subtotal = round(subtotal + sub, 2)
        discount_total = round(discount_total + disc, 2)
    tax = round((subtotal - discount_total) * cfg["tax_rate"], 2)
    invoice = {
        "lines": lines,
        "subtotal": subtotal,
        "discount_total": discount_total,
        "tax": tax,
        "grand_total": round(subtotal - discount_total + tax, 2),
    }
    w = sandbox.execute(
        "file_write",
        {
            "path": "artifacts/invoice.json",
            "content": json.dumps(invoice, ensure_ascii=False, indent=2) + "\n",
        },
    )
    assert w.success, w.content


def execute(task: str, out: Path):
    workspace = prepare(task, out)
    sandbox = ToolSandbox(workspace=str(workspace))
    if task == "task1_raw_to_report":
        exec_task1(sandbox)
    else:
        exec_task2(sandbox)
    for name in TASKS[task]:
        path = workspace / "artifacts" / name
        assert path.is_file(), f"缺少执行产物 {path}"
    print(f"EXECUTE: 通过 ToolSandbox 生成 {len(TASKS[task])} 份产物于 {workspace / 'artifacts'}")


def export(task: str, out: Path, from_export: Path | None, maps: list[str]) -> int:
    target = out / "artifacts"
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    source = from_export if from_export is not None else out / "workspace" / "artifacts"

    required = TASKS[task]
    pairs: list[tuple[Path, str]] = []
    if maps:
        mapped = {}
        for item in maps:
            src_name, dst_name = item.split(":", 1)
            mapped[dst_name] = source / src_name
        missing = [name for name in required if name not in mapped]
        if missing:
            for name in missing:
                print(f"FAIL: 本轮缺少必需交付物映射 {name}")
            return 1
        pairs = [(mapped[name], name) for name in required]
    else:
        missing = [name for name in required if not (source / name).is_file()]
        if missing:
            for name in missing:
                print(f"FAIL: 本轮缺少必需交付物 {source / name}")
            return 1
        pairs = [(source / name, name) for name in required]

    for src, dst_name in pairs:
        if not src.is_file():
            print(f"FAIL: 本轮导出文件不存在 {src}")
            return 1
        shutil.copyfile(src, target / dst_name)
    print(f"EXPORT: 本轮独立产物 {sorted(p.name for p in target.iterdir())} -> {target}")
    return 0


def grade(task: str, out: Path) -> int:
    result = subprocess.run(
        [sys.executable, "-X", "utf8", str(task_dir(task) / "verify.py"), "--dir", str(out)],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    print(result.stdout.rstrip())
    if result.stderr.strip():
        print(result.stderr.rstrip(), file=sys.stderr)
    return result.returncode


def main() -> int:
    parser = argparse.ArgumentParser(description="成果物交接题统一评测入口")
    sub = parser.add_subparsers(dest="step", required=True)
    for step in ("prepare", "execute", "export", "grade"):
        p = sub.add_parser(step)
        p.add_argument("--task", required=True, choices=sorted(TASKS))
        p.add_argument("--out", type=Path, required=True)
        if step == "export":
            p.add_argument("--from-export", type=Path, help="CLI --out 下的 <trace_id> 导出目录")
            p.add_argument("--map", action="append", default=[], help="<导出文件名>:<交付物名>")
    args = parser.parse_args()

    if args.step == "prepare":
        prepare(args.task, args.out)
        return 0
    if args.step == "execute":
        execute(args.task, args.out)
        return 0
    if args.step == "export":
        return export(args.task, args.out, args.from_export, args.map)
    return grade(args.task, args.out)


if __name__ == "__main__":
    sys.exit(main())
