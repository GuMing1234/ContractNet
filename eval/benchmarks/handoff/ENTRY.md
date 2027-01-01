# 成果物交接题 · 统一评测入口（run.py）

`run.py` 接好固定输入路径与实际导出路径，让「执行 → 导出 → 自动判分」可复跑。
依赖题目目录（PR #134 的 `task1_raw_to_report/`、PR #135 的 `task2_config_to_result/`）。

## 三步命令（题 1 为例）

```bash
export PYTHONPATH=src
python -X utf8 eval/benchmarks/handoff/run.py execute --task task1_raw_to_report --out <运行目录>
python -X utf8 eval/benchmarks/handoff/run.py export  --task task1_raw_to_report --out <运行目录>
python -X utf8 eval/benchmarks/handoff/run.py grade   --task task1_raw_to_report --out <运行目录>
```

- `execute` 内含 `prepare`：把 `input/` 复制到 `<运行目录>/workspace/input/`，再由离线确定性 runner 经 `ToolSandbox` 生成交付物到 `<运行目录>/workspace/artifacts/`。执行侧只拿题面与输入，不接触 `expected/` 与 `verify.py`。
- `export`：把产物整理到 `<运行目录>/artifacts/`，供 `verify.py --dir <运行目录>` 按约定文件名读取。
- `grade`：调用对应 `verify.py`，退出码 0 通过。

## 真实 ContractNet 的平铺导出对接

ContractNet 按任务隔离沙箱，CLI `--out` 把成果物平铺在 `<out>/<trace_id>/<task_id><ext>`。用 `--from-export` 和 `--map` 整理成验收脚本读取的结构：

```bash
python -X utf8 eval/benchmarks/handoff/run.py export --task task1_raw_to_report --out <运行目录> \
  --from-export <out>/<trace_id> \
  --map <导出文件名>:<交付物名> ...
```

单 Agent 工作区若已按 `artifacts/` 产出，直接 `export` 即可。固定输入由入口复制到任务可读位置；若走调度器成果物交接路径，也可由 `materialize_inputs` 注入 `inputs/`。

## 实测输出（题 1，合入 #134 后）

```text
PREPARE: 初始输入已就位 <运行目录>/workspace/input
EXECUTE: 通过 ToolSandbox 生成 2 份产物于 <运行目录>/workspace/artifacts
EXPORT: 已整理 ['paid_rows.csv', 'summary.json'] -> <运行目录>/artifacts
PASS: 中间文件 5 行，汇总总金额 260.0，报告与中间文件一致
```
