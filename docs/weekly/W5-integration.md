# W5 集成测试方案

目标是用一次可追溯的运行串起任务拆分、竞标、工具执行、门控、内存归档和 CLI 导出。结果写回 [W5 周记录](W5.md)。接口以 [TASKS.md 的 W5 接口定稿](../../TASKS.md) 和 [设计文档](../04-design.md) 为准。

| 阶段 | 执行人 | 进入条件 | 结束条件 |
| --- | --- | --- | --- |
| 离线回归 | R1 | 在仓库根目录打开 PowerShell，使用已安装项目依赖的 Python 3.12 | 确认回归结果、连续导出与清单一致性 |
| 专项检查 | R4、R5、R6，R1 复核 | 使用对应 PR 或合入后的提交，记录 SHA | 权限与目录隔离有测试，长文本有正反例 |
| 真实调用 | R1，R4、R5 协助 | 5.1 两端已接通，工具预检、权限和隔离检查通过，模型与预算已确认 | 有模型请求、工具结果、回填、用量和导出证据 |
| 结论记录 | R1 | 每轮执行后 | 标注通过、失败或未验证，给出责任人和复测条件 |

5.1 缺失时先完成离线部分。5.3 未合入时仍可验证短输出的工具调用，长文本验收单独保留。更换提交后先重跑相关检查，不把不同提交的结果合并成一次成功。

## 一、离线回归

从本轮要验证的代码运行，先核对当前分支和提交。正式验收时确认要测的 PR 已包含在该提交中。以下命令均不调用付费模型。

```powershell
git status --short --branch
git rev-parse --short HEAD
python -X utf8 -m pytest -q -rs
if ($LASTEXITCODE) { throw '全量回归失败' }
python -X utf8 -m pytest -q tests/test_cli.py tests/test_store.py tests/test_agent.py tests/test_sandbox.py tests/test_quality_gate.py tests/test_gateway.py tests/test_interfaces.py tests/test_domain_model.py
if ($LASTEXITCODE) { throw '专项回归失败' }
python -X utf8 examples/quickstart.py
if ($LASTEXITCODE) { throw 'Quickstart 执行失败' }
```

全量回归无失败，跳过用例写明原因。Quickstart 应返回 4 个成果物，`failed=0`，`pending=0`，`stalled=False`。该数量只适用于当前离线模板。真实 Planner 可生成不同数量的任务。

### 连续两次导出并检查 Store

在同一 PowerShell 窗口整段执行。脚本通过 Click 调用 `run --offline --out workspace/out`，保留真实离线调度器以读取本轮 Store。两个固定目标使用现有模板，预期输出文本。脚本只校验本次生成的两个目录，旧目录原样保留。

```powershell
@'
import json
import re
from pathlib import Path
from unittest.mock import patch
from click.testing import CliRunner
from contractnet import cli

out = Path('workspace/out')
saved = {}
for goal in ('写一个 hello world', '实现二分查找并加一个单元测试'):
    orch = cli.build_orchestrator(use_llm=False)
    assert not orch.store.all_artifacts()
    # 保留本次 CLI 使用的调度器引用，运行结束后核对同一个内存 store。
    with patch.object(cli, 'build_orchestrator', return_value=orch):
        run = CliRunner().invoke(cli.main, ['run', '--offline', '--out', str(out), goal])
    assert run.exit_code == 0 and '离线假实现' in run.output, run.output
    trace = re.search(r'\[([0-9a-f]+)\].*task.run', run.output)[1]
    folder = out / trace
    assert folder not in saved
    data = json.loads((folder / 'manifest.json').read_text(encoding='utf-8'))
    assert data['trace_id'] == trace and data['success']
    stored = {a.artifact_id: a for a in orch.store.all_artifacts()}
    rows = data['artifacts']
    assert len(rows) == len(stored) == 4
    assert set(stored) == {r['artifact_id'] for r in rows}
    files = {r['filename'] for r in rows}
    assert len(files) == 4
    assert {p.name for p in folder.iterdir()} == files | {'manifest.json'}
    for row in rows:
        art = stored[row['artifact_id']]
        assert row['task_id'] == art.task_id and row['artifact_type'] == art.artifact_type
        assert art.artifact_type == 'text' and row['filename'] == art.task_id + '.txt'
        assert goal in art.content
        assert (folder / row['filename']).read_bytes() == art.content.encode('utf-8')
    saved[folder] = {p.name: p.read_bytes() for p in folder.iterdir()}
    print(trace, 'store=4 files=4 manifest=OK')
for folder, snapshot in saved.items():
    assert snapshot == {p.name: p.read_bytes() for p in folder.iterdir()}
print('no overwrite')
'@ | python -X utf8 -
if ($LASTEXITCODE) { throw '离线导出检查失败' }
```

两次都应输出 `store=4 files=4 manifest=OK`，最后出现 `no overwrite`。若目录存在但 `success=false`，按部分失败处理。CLI 允许保存部分成果物，不能只看退出码。

## 二、付费运行前的专项检查

### 5.1 工具声明、权限与工作目录

R5 合入后先检查工具集合和参数名。若提示缺少模块，记录提交并暂停真实调用。脚本只检查声明，权限和实际执行还要看下表。

```powershell
@'
from tempfile import TemporaryDirectory
from contractnet.tools.sandbox import ToolSandbox
try:
    from contractnet.tools.schema import TOOL_SCHEMAS, tool_schemas
except ModuleNotFoundError as exc:
    if exc.name != 'contractnet.tools.schema':
        raise
    raise SystemExit('BLOCKED: tools/schema.py 尚未合入')
with TemporaryDirectory() as d:
    names = set(ToolSandbox(workspace=d)._handlers())
assert set(TOOL_SCHEMAS) == names
specs = tool_schemas(sorted(names))
expected = {'file_read': {'path'}, 'file_write': {'path', 'content'},
            'list_dir': {'path'}, 'code_run': {'code', 'language'}, 'test_run': {'target'}}
assert all(s['type'] == 'function' for s in specs)
funcs = [s['function'] for s in specs]
assert len(funcs) == len(expected)
assert {f['name']: set(f['parameters']['properties']) for f in funcs} == expected
try:
    tool_schemas(['unknown_tool'])
except ValueError:
    print('schema OK')
else:
    raise AssertionError('未知工具必须抛 ValueError')
'@ | python -X utf8 -
if ($LASTEXITCODE) { throw '暂停付费运行，先核对 5.1' }
```

| 场景 | 操作 | 必须观察到的结果 |
| --- | --- | --- |
| 权限过滤（R4） | 用配置了 `file_write` 的 Agent，在契约里禁止该工具。让测试网关仍返回一次写请求 | 请求给模型的工具清单不含该工具。回填带原调用 ID 的错误消息，沙箱未执行，目标文件不存在 |
| 非法参数（R4） | 模拟无法解析的工具参数 | Agent 回填错误并跳过沙箱。见 [Agent 测试](../../tests/test_agent.py) |
| 同任务可见（R5） | 在任务 A 下写入 `solution.py`，用 `code_run` 导入并断言函数结果，再用 `test_run` 运行目录内测试 | 写入、导入、测试均成功，工作目录为 A 的任务目录 |
| 不同任务隔离（R4、R5） | 并行任务 A、B 各自写同名文件和不同标记，再分别读回。让 B 尝试读取 A 目录中的文件 | 各自只读到自己的标记，跨目录访问被拒绝。记录两份任务 ID 和工作目录 |
| 工具异常与上限（R5） | 执行 [沙箱测试](../../tests/test_sandbox.py)，检查越界路径、超长输出、非零退出码 | 错误或截断可识别，失败工具不得被登记为成功 |

### 5.3 长文本边界

用下列输入复现旧行为，关闭语义裁判以隔离 L1。观察 5,000 和 5,001 个字符处的差异。字符数不能直接确定 token 数。

```powershell
@'
from contractnet.core.quality_gate import QualityGate
from contractnet.core.types import Artifact, Contract

c = Contract(task_id='w5_probe', description='检查文本长度')
for n in (5000, 5001):
    a = Artifact(task_id=c.task_id, content='a' * n)
    r = QualityGate().review(a, c)
    print(n, r.passed, r.layer, r.feedback)
'@ | python -X utf8 -
```

R6 提交修复时给出预算依据和可重复的用例。至少覆盖一份字符数超过 5,000、实际仍在预算内的合法输出，以及一份按所选规则确实超限的输出。前者应通过 L1，后者应由负责执行该限制的层明确拦截。记录使用的计量方式、阈值、实际值和失败原因。仅移除旧判断无法证明超限仍受控。

## 三、真实工具调用与成果物导出

**本节会产生费用。** 在隔离且无敏感文件的测试环境运行，仅配置测试所需凭据。仓库根目录的 `.env` 需提供 `CONTRACTNET_API_KEY`、`CONTRACTNET_BASE_URL`、`CONTRACTNET_MODEL`，可另配 `CONTRACTNET_JUDGE_MODEL`。确认所选低成本模型支持工具调用。先确认可用额度和本轮预算，首轮只跑一个目标。

默认每个任务有 15 步。5 个任务各执行一遍时，Agent 循环可能发起 75 次请求，另需考虑规划、裁判、重试与放宽重发。提示词里的工具次数只是建议。若出现连续重复调用、预算告警或配置降级，停止追加运行，先查日志。

### 运行前准备证据

当前 CLI 摘要没有打印工具明细和模块用量。优先使用 5.1 提供的日志。若日志不全，在 IDE 中将启动模块设为 `contractnet.cli`，工作目录设为仓库根目录，参数取下方命令的 `run` 及其后全部内容。用日志断点采集下表字段，命令行与 IDE 任选其一，避免重复计费。只记录元数据，不改返回值，不把密钥、请求头、原始消息或完整响应贴进 PR。

| 观察点 | 记录内容 |
| --- | --- |
| [BaseAgent.execute](../../src/contractnet/core/agent.py) 每次收到回复和下一轮请求前 | `contract.task_id`、`resp.cached`、工具名、调用 ID，以及回填消息的 `tool_call_id` |
| [ToolSandbox.execute](../../src/contractnet/tools/sandbox.py) 返回前 | 工作目录末级、工具名、`success`、`exit_code`、`error`、耗时和 `content` 中的验证标记。按任务目录和调用顺序与 Agent 对应 |
| [LLMGateway._account](../../src/contractnet/llm/gateway.py) 读取用量后 | 每次实际响应的模块、输入、输出和总 token。缺失时标为未知。独立汇总后与模块计数对比 |
| [cli.run](../../src/contractnet/cli.py) 导出完成后 | `trace_id`、`result.metrics`、`result.artifacts` 与 `orch.store.all_artifacts()` 的 ID。查看 `orch.planner.llm`、有模型的 Agent 的 `llm`、`orch.quality_gate.judge` 各自的 `usage_by_module`，共享网关只计一次 |

### 单目标验证

```powershell
python -X utf8 -m contractnet.cli run --out workspace/out "实现 Python 函数 add(a, b)。请让同一个编码任务先用 file_write 写 solution.py，再用 code_run 导入它，断言 add(2, 3) == 5，并打印 W5_OK。工具调用不超过 3 次。编码任务最终仅返回完整 Python 源码。"
```

1. **模型**　确认模式为真实 LLM，规划未回落模板，Agent 有未命中缓存的工具请求。检查 planner、agent、judge 的调用数和 token，用量缺失时记录 `unknown_usage`。总数为零或无用量证据时保留为未验证。
2. **工具**　同一任务内观察到先写文件再导入执行，两次沙箱结果成功，执行结果含 `W5_OK`，工具回填 ID 对得上。模型自行输出的成功字样不能替代沙箱记录。若只调用其他工具，记录实际覆盖范围。
3. **门控**　区分任务执行、L1 格式和 L2 语义失败。记录重试次数、失败反馈及最后状态。L3 在 W6 处理。
4. **导出**　按控制台给出的运行目录检查清单。日志、目录与清单的 trace 一致，任务完成数、清单条目数、Store 和返回结果数量一致，ID 集合相同。逐项核对文件名、类型和内容。代码用 `compile` 检查语法，JSON 用 `json.loads` 解析，Markdown 保留报告中的代码块。不要直接执行未经审查的导出文件。
5. **用量**　按模块核对独立记录和网关汇总。缺失用量或发现差异时记录模块、并发度、两边数字和缓存情况，交 R5 排查。一次一致只能说明本次未观察到少记。

## 四、单独检查上下游成果物传递

以下离线探针记录真正交给 Agent 的输入 ID。保持原有执行和验收逻辑。这个检查用于定位 W6 需要处理的依赖问题，单独记录结论。

```powershell
@'
from unittest.mock import patch
from contractnet.cli import build_orchestrator
from contractnet.core.agent import BaseAgent

orch = build_orchestrator(use_llm=False)
goal = '实现二分查找并加一个单元测试'
dag = orch.planner.plan(goal)
execute = BaseAgent.execute
received = {}
def observe(agent, contract):
    received[contract.task_id] = list(contract.input_artifacts)
    return execute(agent, contract)
with patch.object(orch.planner, 'plan', return_value=dag), patch.object(BaseAgent, 'execute', observe):
    result = orch.run(goal)
assert result.success and any(t.depends_on for t in dag.tasks.values())
for task in dag.tasks.values():
    if task.depends_on:
        parents = [dag.tasks[p].output_artifact_id for p in task.depends_on]
        print(task.task_type, 'parents=', parents, 'inputs=', received[task.task_id])
'@ | python -X utf8 -
```

对于需要上游产出的任务，依次确认前置任务已完成、契约带有所需 ID、下游能获取正文。若 `parents` 非空且 `inputs=[]`，记录缺失的传递环节。即使 ID 对上，仍需用上游独有的函数名或数据标记验证下游确实读取了内容。

## 五、记录与复测

- 将提交 SHA、运行模式、目标、trace、关键输出和失败原因写回 [W5 周记录](W5.md)。每条真实工具证据至少保留任务 ID、调用 ID、工具、成功标记、退出码及脱敏结果摘要。
- 运行目录和原始日志留在本地。提交前检查 `git status --short`，只将脱敏后的记录纳入文档。
- 失败后先定位最早出错的一层。工具声明和工作目录找 R5，权限、回填、类型找 R4，门控找 R6，存储找 R7，调度或 CLI 找 R1。先跑对应离线回归，再按需重测付费场景。
