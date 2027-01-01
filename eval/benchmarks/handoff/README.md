# W7 7.4 · 成果物交接题（R5 张哲闻）

本目录提供 2 道成果物交接基准题，供 ContractNet 与单 Agent 在**同题、同模型、同工具、同预算**下对照。

| 题 | 题面 | 固定输入 | 预期交付物 | 验收脚本 |
| --- | --- | --- | --- | --- |
| 1 | [task1_raw_to_report/PROMPT.md](task1_raw_to_report/PROMPT.md) | `task1_raw_to_report/input/sales.csv` | `artifacts/paid_rows.csv`、`artifacts/summary.json` | `task1_raw_to_report/verify.py` |
| 2 | [task2_config_to_result/PROMPT.md](task2_config_to_result/PROMPT.md) | `task2_config_to_result/input/` | `artifacts/config.json`、`artifacts/invoice.json` | `task2_config_to_result/verify.py` |

## 标准答案留在验收侧

- 交给 Agent 的只有 `PROMPT.md`（输入、计算规则、交付物名称与格式）和 `input/` 初始文件。
- 完整的预期 JSON、汇总值、发票明细放在各自 `expected/`，判分逻辑放在 `verify.py`；运行时不提供给 Agent。
- `verify.py` 从固定输入自行重算期望值，不依赖 `expected/` 文件。

## 统一评测入口（输入 / 输出路径对接）

`run.py` 负责把固定输入放到任务可读位置，并把实际导出的成果物整理成 `verify.py` 能直接读取的 `artifacts/` 结构：

```bash
export PYTHONPATH=src
python -X utf8 eval/benchmarks/handoff/run.py execute --task task1_raw_to_report --out <运行目录>
python -X utf8 eval/benchmarks/handoff/run.py export  --task task1_raw_to_report --out <运行目录>
python -X utf8 eval/benchmarks/handoff/run.py grade   --task task1_raw_to_report --out <运行目录>
```

- `execute`：先 `prepare` 把 `input/` 复制到 `<运行目录>/workspace/input/`，再由离线确定性 runner 经 `ToolSandbox` 生成交付物到 `<运行目录>/workspace/artifacts/`（只拿 `PROMPT.md` 与输入）。
- `export`：把执行产物整理到 `<运行目录>/artifacts/`，供 `verify.py --dir <运行目录>` 读取。真实 ContractNet 走 CLI `--out` 时，成果物按 `<task_id><ext>` 平铺在 `<out>/<trace_id>/`，用：

```bash
python -X utf8 eval/benchmarks/handoff/run.py export --task task1_raw_to_report --out <运行目录> \
  --from-export <out>/<trace_id> --map <导出文件名>:<交付物名> ...
```

  把平铺文件映射到约定交付物名；单 Agent 工作区若已是 `artifacts/`，直接 `export` 即可。

## 统一验收约定

1. ContractNet 按任务隔离沙箱，入口 `prepare` 把固定输入复制到 `<运行目录>/workspace/input/`，或按任务 `materialize_inputs` 注入 `inputs/`，确保执行任务可读。
2. 验收统一读 `<运行目录>/artifacts/` 下约定文件名，退出码 0 通过、非 0 失败并打印原因：

```bash
python -X utf8 eval/benchmarks/handoff/<task>/verify.py --dir <交付物根目录>
```

3. 成败只看最终交付物和验收脚本，不依赖执行路径；重试、重规划与交接记录留在 trace 里供复盘。
4. 验收脚本从固定输入重算期望值，逐项检查交付文件齐全、内容正确，并校验题内的交接一致性（题 1：报告与中间文件一致；题 2：结果由配置文件推导一致）。

## Token 与用量口径（两种配置统一）

结论来自 `LLMGateway.usage_by_module[module]` 与每次 `LLMResponse`，ContractNet 与单 Agent 用同一口径，避免把中间步骤或未知用量算重/算漏。

| 项 | 口径 |
| --- | --- |
| `calls` | 真实 provider 请求次数；缓存命中与回放**不计入** `calls`（`cached=True`，`latency_ms=0`） |
| `prompt_tokens` / `completion_tokens` / `total_tokens` | 供应商返回值；`total_tokens` 缺失但 prompt+completion 齐全时由网关求和推导 |
| `unknown_usage` | token 字段为 `None` 的请求次数；`None` 表示未知，**不能当 0** |
| 单次耗时 | `LLMResponse.latency_ms`，网关一次 `chat` / `complete` 的墙钟（含网关内部重试），缓存/回放为 0 |
| 端到端耗时 | 从运行入口到产物落盘的总墙钟，与上述模型耗时分列 |
| `tokens_per_task` | 已知总 token / 完成任务数；存在 `unknown_usage` 时标“不完整/下限”，不填 0 |

两种配置的取值方式：

- **ContractNet**：`cli.run` 装配 `planner` / `agent` / `judge` 三个 `LLMGateway(module=...)`，按模块分别汇总 `usage_by_module`，整题 token = 各模块 `total_tokens` 之和；`unknown_usage` 按模块相加。三份 trace 均保留 `llm_call` / `tool_call` span 便于核对交接与重试。
- **单 Agent**：单个 `LLMGateway(module='agent')`，整题 token = 该实例 `usage_by_module['agent']`；同样排除缓存/回放、单独记 `unknown_usage`。
- **对齐要求**：同模型、同 `max_tokens` 预算、同可用工具（`tools/schema.py` 的 5 个）、同验收脚本；两边都允许在预算内重试。首表把离线 Mock 与真实模型结果分开记录，缺测注明原因。

`usage_by_module` 当前为 read-modify-write（W4 已知并发下可能少记）；本对照按单题串行运行，必要时用 `llm_call` span 的 `total_tokens` 逐条累加交叉核对。
