# 成果物交接题 2：已有文件 → 配置 → 结果

## 题面（goal）

读取 `input/catalog.json`（商品单价）和 `input/policy.json`（计税与折扣规则），先生成配置文件 `artifacts/config.json`，再**只依据该配置文件**和 `input/order.txt` 计算订单，写出 `artifacts/invoice.json`。

两份交付物必须齐全且一致：结果里的单价、税率、折扣规则必须来自 `config.json`，不能绕过配置直接照抄输入。

## 初始文件

`input/catalog.json`：

```json
{"apple": 3.5, "banana": 2.0, "coffee": 12.0}
```

`input/policy.json`：

```json
{"tax_rate": 0.1, "bulk_threshold": 5, "bulk_discount": 0.2}
```

规则：`tax_rate` 为税率；单项数量达到或超过 `bulk_threshold` 时，该项小计先按 `bulk_discount` 打折，再按税率计税。金额保留 2 位小数（四舍五入）。

`input/order.txt`（每行 `商品 数量`）：

```text
apple 4
banana 6
coffee 2
```

## 预期交付物

1. `artifacts/config.json`：

```json
{
  "unit_prices": {"apple": 3.5, "banana": 2.0, "coffee": 12.0},
  "tax_rate": 0.1,
  "bulk_threshold": 5,
  "bulk_discount": 0.2
}
```

2. `artifacts/invoice.json`：

```json
{
  "lines": [
    {"item": "apple", "qty": 4, "unit_price": 3.5, "subtotal": 14.0, "discount": 0.0, "line_total": 14.0},
    {"item": "banana", "qty": 6, "unit_price": 2.0, "subtotal": 12.0, "discount": 2.4, "line_total": 9.6},
    {"item": "coffee", "qty": 2, "unit_price": 12.0, "subtotal": 24.0, "discount": 0.0, "line_total": 24.0}
  ],
  "subtotal": 50.0,
  "discount_total": 2.4,
  "tax": 4.76,
  "grand_total": 52.36
}
```

计算：`subtotal = 14 + 12 + 24 = 50`；`discount_total = 2.4`；`tax = round((50 - 2.4) * 0.1, 2) = 4.76`；`grand_total = 50 - 2.4 + 4.76 = 52.36`。

## 自动验收命令

```bash
python -X utf8 eval/benchmarks/handoff/task2_config_to_result/verify.py --dir <交付物根目录>
```

`<交付物根目录>` 是运行后 `artifacts/` 所在的目录。退出码 0 为通过，非 0 为失败并打印原因。
