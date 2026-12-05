'''Tracer 接线验证（W3）。

W3 的验收是「别人照清单加一行 span，不报错、不用改签名」，
所以这里测的不是 Tracer 内部实现，而是：接上 `get_tracer()` 之后，
输出里确实出现了那条 span，名字和属性都对得上。
'''

from __future__ import annotations

from contractnet.core.orchestrator import Orchestrator
from contractnet.core.types import AuctionResult, NoBidReason, Task, TaskDAG
from contractnet.observability import Tracer, get_tracer, reset_tracer


class _NoMatchAuctioneer:
    '''总是判定「没人会」：让 _run_one 走完 span，又不需要构造 Agent / Gate。'''

    def auction(self, contract, agents) -> AuctionResult:
        return AuctionResult(contract_id=contract.contract_id, reason=NoBidReason.NO_MATCH)


def _make_dag() -> tuple[TaskDAG, Task]:
    task = Task(description='随便一句描述')      # 默认 PENDING，_run_one 会推到 BIDDING
    dag = TaskDAG(goal='g')
    dag.add(task)
    return dag, task


# ──────────────────────────────────────────────
# 注入方式：全局单例
# ──────────────────────────────────────────────
def test_get_tracer_is_a_process_wide_singleton():
    reset_tracer()

    assert isinstance(get_tracer(), Tracer)
    assert get_tracer() is get_tracer(), (
        '同一进程里各模块必须拿到同一个 tracer，否则 trace_id 对不上，span 拼不成一棵树'
    )


def test_reset_tracer_starts_a_new_trace():
    reset_tracer()
    old = get_tracer().trace_id

    reset_tracer()

    assert get_tracer().trace_id != old, 'reset 后必须是新的 trace_id，否则测试之间会串味'


# ──────────────────────────────────────────────
# 接线验收：_run_one 外面那层 span 真的打出来了
# ──────────────────────────────────────────────
def test_run_one_emits_task_run_span(capsys):
    reset_tracer()
    orch = Orchestrator(planner=None, auctioneer=_NoMatchAuctioneer(), quality_gate=None)
    dag, task = _make_dag()

    orch._run_one(task, dag, set())

    out = capsys.readouterr().out
    assert f'task.run task_id={task.task_id}' in out, 'span 名或属性没传进去'
    # 开始一行 + 结束一行；只有一行说明 span 没正常闭合（异常被吞或 finally 没跑）
    assert out.count('task.run') == 2
