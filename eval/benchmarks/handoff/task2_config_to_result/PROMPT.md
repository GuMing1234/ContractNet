# 成果物交接题 2：已有文件 → 配置 → 结果

## 题面（goal）

读取 `input/catalog.json`（商品单价）和 `input/policy.json`（计税与折扣规则），先生成配置文件 `artifacts/config.json`，再**只依据该配置文件**和 `input/order.txt` 计算订单，写出 `artifacts/invoice.json`。

两份交付物必须齐全且一致：结果里的单价、税率、折扣规则必须来自 `config.json`，不能绕过配置直接照抄输入。

## 初始文件

`input/catalog.json`（商品 → 单价）：

```json
{"apple": 3.5, "banana": 2.0, "coffee": 12.0}
```

`input/policy.json`：

```json
{"tax_rate": 0.1, "bulk_threshold": 5, "bulk_discount": 0.2}
```

`input/order.txt`（每行 `商品 数量`）：

```text
apple 4
banana 6
coffee 2
```

运行时由评测入口复制到工作区。

## 交付物名称与格式

1. `artifacts/config.json`：JSON 对象，字段：
   - `unit_prices`：商品 → 单价的对象（与 `catalog.json` 一致）
   - `tax_rate`、`bulk_threshold`、`bulk_discount`：与 `policy.json` 一致
2. `artifacts/invoice.json`：JSON 对象，字段：
   - `lines`：数组，每行 `{"item", "qty", "unit_price", "subtotal", "discount", "line_total"}`，顺序与 `order.txt` 一致
   - `subtotal`：各行小计合计
   - `discount_total`：各行折扣合计
   - `tax`：税额
   - `grand_total`：应付总额

## 计算规则

- `tax_rate` 为税率；单项数量达到或超过 `bulk_threshold` 时，该项小计先按 `bulk_discount` 打折（`discount = subtotal * bulk_discount`，`line_total = subtotal - discount`），否则 `discount = 0`、`line_total = subtotal`。
- `subtotal = Σ(unit_price * qty)`，`discount_total = Σdiscount`，`tax = round((subtotal - discount_total) * tax_rate, 2)`，`grand_total = subtotal - discount_total + tax`。
- 所有金额保留 2 位小数（四舍五入）；结果必须用 `config.json` 中的单价与规则推导。

预期答案与判分逻辑放在验收侧（`expected/`、`verify.py`），运行时不提供给 Agent。
