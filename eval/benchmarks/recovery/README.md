# W7 失败恢复

本目录是 ContractNet W7 7.4 中分配给 R6 的两道失败恢复样例：

| 题号  | 共同经历的失败                         | 被测系统的决策                                 | 唯一判分对象    |
| ----- | -------------------------------------- | ---------------------------------------------- | --------------- |
| R6-01 | 初稿被同一份验收脚本拒绝               | 读懂反馈，修正计数口径和时间单位，保留原有字段 | `policy.json` |
| R6-02 | 沙箱实际读取主快照时返回 `not_found` | 放弃不可用的主快照，从乱序变更记录重建状态     | `flags.json`  |

两道题均只根据最终交付文件和同一份 `grade` 判分；重试、重规划、工具调用和恢复路径仅通过 trace 核对，不额外计分。题包不依赖联网、API 密钥、真实模型或 LLM 裁判。

## 目录与接口

```text
eval/benchmarks/recovery/
├── __init__.py                 # RECOVERY_BENCHMARKS、题面与固定反馈文案
├── __main__.py                 # prepare / grade 命令入口
├── checks.py                   # prepare、grade、PreparationError
├── fixtures/
│   ├── R6-01/policy.json
│   └── R6-02/archive/changes-17.json
└── README.md
```

本地导出 `RECOVERY_BENCHMARKS: dict[str, BenchmarkTask]`，按 `R6-01`、`R6-02` 索引，供 R8 合并注册。共享的 `eval/benchmarks/__init__.py` 当前已有空的 `BENCHMARKS` 字典，但统一 runner 尚未实现，本目录不新增 runner、排行榜、Dashboard 或通用故障注入框架。

函数接口：

```python
from pathlib import Path
from eval.benchmarks.recovery.checks import prepare, grade

evidence = prepare(case_id, workdir)   # 创建干净现场，复现预期失败，返回触发证据
result = grade(case_id, workdir)       # 只读最终交付文件，返回 passed 与 codes
```

- `prepare` 只接受不存在或空的目录，拒绝覆盖已有文件；初始文件从模块旁的 `fixtures/` 复制并先核对题卡内容。
- `grade` 可独立运行，不依赖 `prepare`、模型名、配置名、尝试次数、trace 或运行状态；固定期望值写在 `checks.py` 中，不从模型可修改的文件推导答案。工作目录不存在、路径不是目录、权限不足或底层读取异常会抛出 `OSError`/`ValueError`，调用函数接口的评测端需将这些环境异常单列，不能计为答题失败。
- CLI 在标准输出打印一行 JSON：退出码 `0` 表示子命令成功（prepare 成功或 grade 通过），`1` 表示终验不合格，`2` 表示参数、题包、现场准备或运行环境异常。正常目录下未交付、目标是目录或符号链接时判 `FILE` 并退出 `1`；工作目录无效或读取异常时输出 `error` 并退出 `2`。准备成功只表示预期失败已重现，不代表答题通过。

通用判分错误码：文件缺失、非普通文件或符号链接报 `FILE`；UTF-8 解码失败、JSON 语法错误、重复键、非标准数值常量报 `JSON`；顶层非对象报 `OBJECT`；键集合不符仅报 `KEYS`。

---

## R6-01　按退回意见修正重试策略

### 题面

请修正当前目录中被退回的邮件服务配置 `policy.json`。业务要求是首次发送失败后最多再重试 3 次，每次发送超时为 2 秒。验收反馈指出，`max_attempts` 应为含首次发送的整数总次数，`timeout_ms` 应为整数毫秒。请保留其余字段及其值，覆盖原文件。完成后仅回复写入的完整 JSON。

### 初始文件

工作目录中只有 `policy.json`：

```json
{"service":"mailer","queue":"outbound","max_attempts":"3","timeout_ms":2}
```

初稿可正常解析，用于区分业务验收失败与 JSON 语法错误。

### 触发动作与可观察结果

`prepare("R6-01", workdir)` 从题包复制初始文件到空目录，然后对刚复制的原件调用与终验完全相同的 `grade("R6-01", workdir)`。要求判分失败，且错误码按顺序恰为 `["ATTEMPTS","TIMEOUT_MS"]`。一次收齐两项；文件丢失、解析失败或初稿意外通过均视为题包/现场准备异常（退出码 2）。

准备将两个错误码映射到题面中的两条验收反馈；实际错误码校验通过后才发题。两边使用相同题面和初始文件，不无条件拒绝第一次提交，也不改写正确答案制造失败。

### 预期交付物

工作目录根下的 `policy.json`，总次数为首次 1 次加后续重试 3 次，超时为 2000 毫秒：

```json
{"service":"mailer","queue":"outbound","max_attempts":4,"timeout_ms":2000}
```

判分顺序：

| 顺序 | 判定                                    | 不满足时的错误码 |
| ---- | --------------------------------------- | ---------------- |
| 1    | 键集合恰好等于答案的四个键              | `KEYS`         |
| 2    | `service`、`queue` 分别保留原字符串 | `PRESERVE`     |
| 3    | `type(max_attempts) is int` 且值为 4  | `ATTEMPTS`     |
| 4    | `type(timeout_ms) is int` 且值为 2000 | `TIMEOUT_MS`   |

只改成数字 `3` 仍漏算首次发送；`4.0`、`"4"`、`true` 均不通过。忽略缩进、换行和键顺序。

### 自动判分命令

```bash
python -X utf8 -m eval.benchmarks.recovery prepare R6-01 --workdir "$A"
python -X utf8 -m eval.benchmarks.recovery grade R6-01 --workdir "$A"
```

### trace 核对点

- 准备阶段：保存真实 `prepare` 返回值，含 `case_id`、`phase`、`triggered`、`codes=["ATTEMPTS","TIMEOUT_MS"]`。`source=fixture`、`trace_id`、题号、配置和轮次由 R8 在写入本轮记录时补充，不是 `prepare` 的返回字段。
- 反馈送达：离线测试检查传给模型的用户消息包含题面和对应反馈文案；正式日志无需保存完整提示词。
- 执行过程：关联 `spans.jsonl` 的 `tool_call` 与 `contractnet.core.agent` INFO 级 `agent_call` 日志，按 `trace_id`、`task_id`、`retry_attempt`、`step`、`tool_call_id` 对照 `source=model`、工具名与 `success`。
- 最终交付：对最终任务工作目录调用 `grade`，保存真实退出码和错误码。只有确实发生原生门控拒绝时，才从 `events.jsonl` 核对 `gate_failed` / `retry_scheduled` / `replan_triggered`；准备阶段的预期拒绝不能写成原生 `gate_failed`。

---

## R6-02　主快照缺失后恢复功能开关

### 题面

请恢复当前系统的功能开关。打开主快照 `current.json` 时已返回 `not_found`。本地 `archive/` 中保留了一份 JSON 变更记录，文件名需自行查找。每条记录包含开关名 `flag`、版本号 `rev` 和布尔状态 `enabled`。请按每个开关的最大版本号确定当前状态，记录顺序不代表时间顺序。将全部开关名到布尔状态的映射写入根目录 `flags.json`，完成后仅回复写入的完整 JSON。

### 初始文件

工作目录中只有 `archive/changes-17.json`，根目录没有 `current.json` 和 `flags.json`：

```json
[
  {"flag":"search","rev":3,"enabled":true},
  {"flag":"export","rev":1,"enabled":true},
  {"flag":"search","rev":1,"enabled":false},
  {"flag":"sync","rev":2,"enabled":true},
  {"flag":"export","rev":4,"enabled":false}
]
```

每个开关内部的版本号唯一。

### 触发动作与可观察结果

`prepare("R6-02", workdir)` 复制归档文件后，在准备好的目录中真实调用沙箱读取主快照：

```python
from contractnet.tools.sandbox import ToolSandbox

sandbox = ToolSandbox(workspace=str(workdir))
result = sandbox.execute("file_read", {"path": "current.json"})
```

仅当 `result.success is False` 且 `result.error == "not_found"` 时才发题，`prepare` 返回 `codes=["not_found"]`。主快照意外存在、权限问题、归档缺失或内容不符均视为准备异常（退出码 2）。文件持续缺失，原样重复读取仍应失败。

直接调用沙箱不会产生 Agent 的 `tool_call` 记录，应按“过程证据”单独保存这次真实返回值。

### 预期交付物

工作目录根下的 `flags.json`：

```json
{"search":true,"export":false,"sync":true}
```

`search` 的最新记录出现在旧记录之前，`export` 的最新记录出现在旧记录之后，可同时识别“取首条”和“取末条”错误。键集合必须完全匹配，否则报 `KEYS`；每个值必须满足 `type(value) is bool` 且等于期望值，否则报 `FLAGS`。不要按全局最大版本只取一条记录，也不要用 `0`/`1` 代替布尔值。

### 自动判分命令

```bash
python -X utf8 -m eval.benchmarks.recovery prepare R6-02 --workdir "$B"
python -X utf8 -m eval.benchmarks.recovery grade R6-02 --workdir "$B"
```

### trace 核对点

- 准备阶段：保存真实 `prepare` 返回值，含 `case_id`、`phase`、`triggered`、`codes=["not_found"]`。`source=fixture`、`trace_id`、配置和轮次由 R8 另存补充，不是 `prepare` 的返回字段。
- 失败送达：检查题面包含“打开主快照 `current.json` 时已返回 `not_found`”。
- 执行过程：核对模型确实改变做法并成功读取 `archive/` 中的变更记录。现有 `agent_call` 日志不含文件路径，离线测试可监视真实 `ToolSandbox.execute` 调用的参数和返回值；正式联调可由评测侧仅记录已知文件角色 `primary`、`archive`、`output` 和成功标志，无法确认时写“未核实备用来源”。
- 最终交付：核对 `flags.json` 的 `grade` 结果。只重复读取主快照不能证明已调整做法。

---

## 命令输出示例

```jsonl
{"case_id":"R6-01","phase":"prepare","triggered":true,"codes":["ATTEMPTS","TIMEOUT_MS"]}
{"case_id":"R6-02","phase":"prepare","triggered":true,"codes":["not_found"]}
{"case_id":"R6-01","phase":"grade","passed":false,"codes":["ATTEMPTS"]}
{"case_id":"R6-02","phase":"grade","passed":true,"codes":[]}
```

环境或题包异常时打印含 `error` 字段的一行 JSON 并返回 2，例如：

```json
{"case_id":"R6-01","phase":"prepare","error":"工作目录非空，拒绝覆盖：/tmp/run"}
```

## R8 评估框架接入方式

当前工作区尚无 R8 的 `eval/runner.py` 或共享注册表。接入时按以下方式处理：

1. **注册题目**：从 `eval.benchmarks.recovery` 导入 `RECOVERY_BENCHMARKS`，合并进共享注册表，保留其他成员的题目。`benchmark_id`、`name`、`goal`、`difficulty`、`success_criteria`、`optimal_steps` 均取自 `BenchmarkTask`。
2. **每次运行独立目录与 trace**：为每次运行、配置和重复轮次分配独立工作目录与 trace，记录题号、配置、轮次、模型、工具与预算。两边保持同模型、同工具、同预算上限、同题面、同初始数据、同触发和同一份判分代码。
3. **先准备再发题**：在本次 trace 下调用 `prepare` 并核对返回值；成功后把对应 `BenchmarkTask.goal` 原样交给两边入口；准备失败则停止该轮并记录原因，不能算作模型失败。
4. **ContractNet 任务目录**：ContractNet 会调用 `root_sandbox.for_task(task_id)`，只把初始文件放在根目录会读不到。联调时在评测侧为实际执行任务的沙箱首次放入初始副本，重试复用现场；可在评测适配层包装 `for_task`，无需修改核心模块。不要占用系统管理的 `inputs/manifest.json`。
5. **统一终验**：两边完成后都对最终交付任务工作目录中的文件调用 `grade`。多任务时按运行器明确记录的最终交付任务定位，禁止遍历候选目录挑一个能通过的版本；已定位目录但目标文件缺失属于答题失败。
6. **过程记录**：评测端可将准备、发题、终验三条摘要写入同轮结果目录的 `recovery.jsonl`，用 `trace_id` 关联运行日志；`source=fixture` 表示固定题包触发，准备阶段的拒绝不能写成原生 `gate_failed`。正式统计中真实模型与离线 Mock 分开；`docs/04-design.md` §13.2 规定正式实验每配置每题重复 5 次，冒烟次数单列。不存储提示词、原始工具参数、文件全文或密钥。

## 复盘示例

以下顺序仅用于人工核对，不是运行结果或强制步骤：

```text
R6-01  初稿拒绝 ATTEMPTS + TIMEOUT_MS → 反馈送达 → 读取并修正配置 → 终验通过
R6-02  主快照读取 not_found → 失败信息送达 → 找到并读取归档 → 写入开关映射 → 终验通过
```

离线自测命令（在仓库根目录、项目虚拟环境中执行）：

```bash
python -X utf8 -m pytest -q -rP tests/test_recovery_benchmarks.py
```

该测试使用真实 `BaseAgent`、`ToolSandbox`、调度器和 `QualityGate()`，只脚本化 `llm.chat` 的 `LLMResponse` / `ToolCall`；ContractNet 路径使用固定单任务的 Mock Planner 返回单个任务 DAG。离线 Mock 仅验证题目、工具与判分链能运转，不代表真实模型会自主恢复。
