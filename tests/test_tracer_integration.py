'''验证调度器的 span 接线，以及同一轮并发任务的 trace 层级。'''

from __future__ import annotations

from threading import Barrier
from types import SimpleNamespace

from contractnet.config import ScoringWeights
from contractnet.core.agent import BaseAgent
from contractnet.core.auctioneer import Auctioneer
from contractnet.core.orchestrator import Orchestrator
from contractnet.core.quality_gate import QualityGate
from contractnet.core.types import Artifact, AuctionResult, NoBidReason, Task, TaskDAG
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


def test_run_groups_overlapping_task_spans_under_goal(capsys):
    reset_tracer()
    trace_id = get_tracer().trace_id
    goal = '并发追踪'
    dag = TaskDAG(goal=goal)
    task_ids = ('a', 'b')
    for task_id in task_ids:
        dag.add(Task(task_id=task_id, description=task_id))

    def plan(goal):
        with get_tracer().span('planner.plan', goal_len=len(goal)):
            return dag

    execution = Barrier(2, timeout=5)

    def execute(contract):
        with get_tracer().span('execute', task_id=contract.task_id):
            execution.wait()
        return Artifact(task_id=contract.task_id, content='ok')

    orch = Orchestrator(
        SimpleNamespace(plan=plan), Auctioneer(ScoringWeights()), QualityGate(), max_concurrent=2,
    )
    for name in ('worker_a', 'worker_b'):
        agent = BaseAgent(name, name, ['*'])
        agent.execute = execute
        orch.register(agent)

    result = orch.run(goal)

    assert result.success and result.metrics['done'] == 2
    lines = capsys.readouterr().out.splitlines()
    prefix = f'[{trace_id}]'
    assert all(line.startswith(prefix) for line in lines)
    assert lines[0] == f'{prefix} ▶ goal goal_len={len(goal)}'
    assert lines[1] == f'{prefix}   ▶ planner.plan goal_len={len(goal)}'
    assert lines[-1].startswith(f'{prefix} ◀ goal ')
    for task_id in task_ids:
        task_span = lines.index(f'{prefix}   ▶ task.run task_id={task_id}')
        nested_span = lines.index(f'{prefix}     ▶ execute task_id={task_id}')
        closing_span, = [
            index for index, line in enumerate(lines)
            if line.startswith(f'{prefix}   ◀ task.run ') and line.endswith(f' task_id={task_id}')
        ]
        assert task_span < nested_span < closing_span < len(lines) - 1
