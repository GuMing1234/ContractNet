# Tracer 接线说明（W3 定位置 ｜ W7 补 span 句柄与导出）

> owner：R8 朱亚全 ｜ 状态：W3 定位置 → W7 span 句柄（`span.set`）+ JSONL 导出/读回，指标聚合 W8
>
> 本文回答一个问题：**我要在自己模块的哪个位置、写哪一行、带哪些属性。**
> 照着抄就行，不改你的签名。

---

## 一、怎么用（这两种写法）

```python
from contractnet.observability import get_tracer

def 你的方法(...):
    with get_tracer().span('span名', 属性1=值1, 属性2=值2):
        ...原来的代码...

def 需要结束后才知道结果(...):
    with get_tracer().span('auction.round', candidates=len(agents)) as span:
        ...真正的计算...
        span.set('winner', winner)        # 退出前补写，进落盘记录
```

四条规则：

1. `span` 是**上下文管理器**，必须配 `with`。直接 `get_tracer().span(...)` 不会执行里面的代码。
2. **嵌套靠 `with` 套 `with`**，缩进由 `Tracer` 自己按深度算，不用你手动加空格。
3. 属性保持**基本类型**（str / int / float / bool / None）。复杂对象会被 `str()`，但**别塞整个 `TaskDAG` 或 `Artifact`**，日志会变成一坨。
4. **`span.set(key, value)`** 用于「进 `with` 时还不知道、算完才知道」的属性（如 `winner` / `score`）。补写的属性只进记录，**不改变控制台打印格式**；`winner` 为 `None` 也可以 `set`。

### 导出与读回（W7）

```python
from contractnet.observability import get_tracer, get_spans, save_spans, load_spans

get_tracer().spans(trace_id)            # 当前进程内的 span 记录；get_spans(trace_id) 等价
get_tracer().save_spans(path, trace_id) # 写成 JSONL，返回条数；save_spans(...) 等价
load_spans(path, trace_id)              # 读回 list[Span]，不写回内存
```

每条 span 记录：`trace_id` / `span_id` / `parent_span_id` / `name` / `attributes` /
`started_at` / `duration_ms`。

两条约定：`save_spans` 先写同目录临时文件、关闭后再 `os.replace` 原子替换，写失败保留旧文件并清理临时文件；
span 退出时保存独立快照，`spans()` 返回的也是独立副本（含嵌套属性），之后再改句柄或返回值不会污染历史记录。

---

## 二、接线清单（5 个必打模块）

| 模块 | 位置（文件.方法） | span 名 | 属性 | 备注 |
|---|---|---|---|---|
| Orchestrator | `orchestrator.py` `run(goal)` | `goal` | `goal_len` | 根 span，整个 trace 的最外层 |
| Orchestrator | `orchestrator.py` `_run_one(task, dag, relaxed)` | `task.run` | `task_id` | **✅ W3 已接**，见 `tests/test_tracer_integration.py` |
| Auctioneer | `auctioneer.py` `auction(contract, agents)` | `auction.round` | `candidates`, `winner` | 一个 contract 一轮；`winner` 无人中标时为 `None` |
| Auctioneer | `auctioneer.py` `_rank()` 里每个 bid | `auction.bid` | `agent_id`, `score` | 每个候选一条，用于算「平均竞标数」 |
| Planner | `planner.py` `plan(goal, context=None)` | `planner.plan` | `goal_len` | 首次分解 |
| Planner | `planner.py` `replan(failed_task, reason)` | `planner.replan` | `task_id`, `reason_len` | 重规划，`replan_rate` 的来源 |
| Agent | `agent.py` `execute()` 里每轮 `self.llm.chat()` | `llm_call` | `model`, `total_tokens`, `latency_ms` | **由 Agent 发起**，Gateway 只提供字段 |
| Agent | `agent.py` `_run_tool()` 里 `self.sandbox.execute()` | `tool_call` | `tool_name`, `duration_ms`, `truncated` | **由 Agent 发起**，Sandbox 只提供字段 |
| QualityGate | `quality_gate.py` `review(artifact, contract)` | `gate.review` | `passed`, `score` | 见下方「W5 待补」 |
| Orchestrator | 合并分解（W5 才有此逻辑） | `merge` | — | 现在代码里没有，留位 |

### 不发起 span 的模块（别加）

| 模块 | 为什么 |
|---|---|
| LLMGateway | 只返回 `usage` / `latency_ms` / `cached`，由 Agent 写进 `llm_call` |
| ToolSandbox | 只返回 `duration_ms` / `truncated`，由 Agent 写进 `tool_call` |
| StateStore / AgentMemory / EventBus / Eval | 内存操作或离线模块，打 span 只有噪声 |

### W5 待补：QualityGate 的三层

组长给的清单里有 `gate.schema` / `gate.semantic` / `gate.impact`。
**现在 `quality_gate.py` 只有 `review()` 一个方法，内部一律放行，L1/L2/L3 三层还没写**（W5 才做）。

三层实现后，在 `review()` 里各层各包一个 span：

```python
with get_tracer().span('gate.schema', artifact_id=artifact.artifact_id):
    ...
with get_tracer().span('gate.semantic', ...):
    ...
with get_tracer().span('gate.impact', ...):
    ...
```

这周清单里只填 `gate.review`，不是漏了。

---

## 三、命名规则

**点分层级，`父.子`**：

| 现在用 | W2 §5.10 树里的旧名 |
|---|---|
| `task.run` | `execute` |
| `auction.round` | `auction` |
| `gate.review` | `gate` |
| `gate.schema` | `schema`（`gate` 的子节点） |

组长 W3 的示例用的是点分名，本文跟着它；§5.10 的树还是短名，建议下一版同步改树，
否则 W7 八个人各写一套。**在改之前，以本文为准。**

---

## 四、注入方式（W3 定的）

**全局单例 `get_tracer()`，不走构造参数注入。**

| 方案 | 结论 |
|---|---|
| 构造参数注入（和 `judge` / `store` 一个风格） | ❌ 要给 5 个模块的 `__init__` 各加 `tracer` 参数 = 5 处 §6 冻结签名，每次都要走 RFC，与「不用改签名」的验收冲突 |
| **全局单例 `get_tracer()`** | ✅ 一行拿到，零签名改动 |

代价是全局状态，用 `reset_tracer()` 在测试里隔离。

> W7 若需要「一次实验一个 tracer、多 trace 并行」，再走 RFC 加注入，届时成本可算。

---

## 五、已知限制（现在不用管，但要知道）

| 限制 | 什么时候解决 |
|---|---|
| 控制台仍只 `print`（格式不变）；结构化记录在内存里，可 `save_spans` 导出 JSONL、`load_spans` 读回 | W7 已补（记录导出读回）；聚合树 / 回放 UI 在 Dashboard 7.3 |
| `record_metric` 是桩，调用会抛 `NotImplementedError` | W8（指标聚合在 Eval 里） |
| 本机代码页 936（GBK）时，`▶` / `◀` 在**输出被重定向**的场景会抛 `UnicodeEncodeError` | 临时规避：跑脚本加 `python -X utf8 xxx.py`（`TASKS.md` 1.3 原本就是这么要求） |

> 并发缩进已在 #126 修复：`_depth` 改为 `ContextVar`，任务线程用 `copy_context()` 继承根 span；
> `Span.parent_span_id` 同样走上下文栈，两任务并发时父 span 仍是 `goal`。

最后一条要留意：`span()` 第一行就是 `print`，一旦抛编码异常，**`with` 里的业务代码一行都不会执行**。
这不是「日志乱码」，是把被测代码挂掉。演示前务必确认命令带 `-X utf8`。
