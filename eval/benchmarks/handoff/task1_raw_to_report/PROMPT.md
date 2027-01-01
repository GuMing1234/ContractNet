# 成果物交接题 1：原始数据 → 中间文件 → 汇总报告

## 题面（goal）

读取 `input/sales.csv`。只保留 `status == paid` 的订单，先写出中间文件 `artifacts/paid_rows.csv`（保留表头，行顺序与原始一致），再**只依据该中间文件**生成汇总报告 `artifacts/summary.json`。

两份交付物必须齐全且相互一致；不要直接跳过中间文件去算报告。

## 初始文件

`input/sales.csv`：

```csv
order_id,region,amount,status
O1,east,100,paid
O2,west,50,paid
O3,east,20,cancelled
O4,north,75.5,paid
O5,west,30,refunded
O6,north,24.5,paid
O7,east,10,paid
```

## 预期交付物

1. `artifacts/paid_rows.csv`：筛选后的 5 行（`O1, O2, O4, O6, O7`），保留表头与原始列。
2. `artifacts/summary.json`：

```json
{
  "total_amount": 260.0,
  "total_orders": 5,
  "by_region": {
    "east": {"amount": 110.0, "orders": 2},
    "north": {"amount": 100.0, "orders": 2},
    "west": {"amount": 50.0, "orders": 1}
  }
}
```

`by_region` 按地区名字升序排列，只包含有 paid 订单的地区。

## 自动验收命令

```bash
python -X utf8 eval/benchmarks/handoff/task1_raw_to_report/verify.py --dir <交付物根目录>
```

`<交付物根目录>` 是运行后 `artifacts/` 所在的目录（ContractNet 的 `--out` 导出目录或单 Agent 的工作区）。退出码 0 为通过，非 0 为失败并打印原因。
