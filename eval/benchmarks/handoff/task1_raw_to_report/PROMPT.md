# 成果物交接题 1：原始数据 → 中间文件 → 汇总报告

## 题面（goal）

读取 `input/sales.csv`。只保留 `status == paid` 的订单，先写出中间文件 `artifacts/paid_rows.csv`（保留表头，行顺序与原始一致），再**只依据该中间文件**生成汇总报告 `artifacts/summary.json`。

两份交付物必须齐全且相互一致；不要直接跳过中间文件去算报告。

## 初始文件

`input/sales.csv`（列为 `order_id,region,amount,status`），运行时由评测入口复制到工作区。

## 交付物名称与格式

1. `artifacts/paid_rows.csv`：与输入同表头、同列的 CSV，只保留 `status == paid` 的原始行，顺序不变。
2. `artifacts/summary.json`：JSON 对象，字段如下：
   - `total_amount`：金额合计（数值，保留 2 位小数）
   - `total_orders`：订单笔数（整数）
   - `by_region`：对象，键为地区名，值为 `{"amount": 该地区金额合计, "orders": 该地区笔数}`；按地区名升序排列，只包含有 paid 订单的地区。

## 计算规则

- 只统计 `status == paid` 的行，其余行忽略。
- 金额合计与 `by_region` 必须依据中间文件 `artifacts/paid_rows.csv` 计算，与中间文件保持一致。
- 所有金额保留 2 位小数。

预期答案与判分逻辑放在验收侧（`expected/`、`verify.py`），运行时不提供给 Agent。
