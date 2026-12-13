'''Orchestrator 的「无人应标」三路处理与放宽契约（§4.2 / §3.13）。

Auctioneer 只负责给结论（reason + relax_hints），真正决定「等 / 放宽重发 / 判死」的是这里，
所以这一段必须单独测：判错就会把「都忙着」的健康任务永久做成 IMPOSSIBLE。
'''

from __future__ import annotations

import contractnet.core.orchestrator as orchestrator_module

from contractnet.core.auctioneer import Auctioneer
from contractnet.core.orchestrator import Orchestrator
from contractnet.core.types import (
    Artifact,
    AuctionResult,
    Bid,
    NoBidReason,
    QualityResult,
    RelaxHint,
    Task,
    TaskDAG,
    TaskStatus,
)


def make_orch() -> Orchestrator:
    '''只测 _handle_no_bid / _make_contract，三个协作者可以留空。'''
    return Orchestrator(planner=None, auctioneer=Auctioneer(), quality_gate=None)


def make_dag() -> tuple[TaskDAG, Task]:
    task = Task(description='随便一句描述', status=TaskStatus.BIDDING)
    dag = TaskDAG(goal='g')
    dag.add(task)
    return dag, task


def no_bid(reason: NoBidReason, hints: list[RelaxHint] | None = None) -> AuctionResult:
    return AuctionResult(contract_id='ctr_x', reason=reason, relax_hints=hints or [])


# ──────────────────────────────────────────────
# 第一路：ALL_BUSY —— 等，不放宽、不判死
# ──────────────────────────────────────────────
def test_all_busy_goes_back_to_pending_and_is_counted():
    orch = make_orch()
    dag, task = make_dag()
    relaxed: set[str] = set()

    orch._handle_no_bid(task, dag, no_bid(NoBidReason.ALL_BUSY), relaxed)

    assert task.status is TaskStatus.PENDING
    assert task.task_id in orch._busy_since
    assert relaxed == set(), '等空闲不该消耗「放宽一次」的额度'


def test_all_busy_stalls_after_max_wait(monkeypatch):
    '''等空闲有上限：超限不伪造终态，但主循环必须退出，不能永远等。'''
    monkeypatch.setattr(orchestrator_module, 'MAX_BUSY_WAIT_SECONDS', 0.0)
    orch = make_orch()
    dag, task = make_dag()
    relaxed: set[str] = set()

    orch._handle_no_bid(task, dag, no_bid(NoBidReason.ALL_BUSY), relaxed)

    assert task.status is TaskStatus.PENDING
    assert task.task_id in orch._busy_since
    assert orch._stalled is True


def test_run_returns_when_all_busy_exceeds_max_wait(monkeypatch):
    '''全忙超过上限时 run() 必须返回 success=False，而不是挂住。'''
    class _Planner:
        def plan(self, goal):
            dag = TaskDAG(goal=goal)
            dag.add(Task(description='x'))
            return dag

    class _AllBusyAuctioneer:
        def auction(self, contract, agents):
            return AuctionResult(contract_id=contract.contract_id, reason=NoBidReason.ALL_BUSY)

    monkeypatch.setattr(orchestrator_module, 'MAX_BUSY_WAIT_SECONDS', 0.0)
    monkeypatch.setattr(orchestrator_module, 'RETRY_BACKOFF_SECONDS', 0)
    orch = Orchestrator(planner=_Planner(), auctioneer=_AllBusyAuctioneer(), quality_gate=None)

    result = orch.run('g')

    assert result.success is False
    assert result.metrics['stalled'] is True
    assert result.metrics['pending'] == 1
    assert orch._stalled is True


# ──────────────────────────────────────────────
# 第二路：有放宽建议 —— 只放宽一次
# ──────────────────────────────────────────────
def test_relax_hint_resends_once_then_impossible():
    orch = make_orch()
    dag, task = make_dag()
    relaxed: set[str] = set()
    award = no_bid(NoBidReason.DECLINED, [RelaxHint(field='deadline_steps', value=1.5)])

    orch._handle_no_bid(task, dag, award, relaxed)
    assert task.status is TaskStatus.PENDING
    assert task.task_id in relaxed, '放宽一次要记在 relaxed 里，否则会无限放宽'

    task.status = TaskStatus.BIDDING
    orch._handle_no_bid(task, dag, award, relaxed)
    assert task.status is TaskStatus.IMPOSSIBLE, '放宽过仍无人 → 才允许判 IMPOSSIBLE'


# ──────────────────────────────────────────────
# 第三路：没有可放宽之处 —— 直接判死，别白烧一轮
# ──────────────────────────────────────────────
def test_no_match_goes_straight_to_impossible():
    orch = make_orch()
    dag, task = make_dag()
    relaxed: set[str] = set()

    orch._handle_no_bid(task, dag, no_bid(NoBidReason.NO_MATCH), relaxed)

    assert task.status is TaskStatus.IMPOSSIBLE
    assert relaxed == set(), '无建议可放宽，不该花额度'


def test_tools_missing_goes_straight_to_impossible():
    '''缺工具是能力门槛问题，不自动削 required_tools（§3.13）。'''
    orch = make_orch()
    dag, task = make_dag()
    relaxed: set[str] = set()

    orch._handle_no_bid(task, dag, no_bid(NoBidReason.TOOLS_MISSING), relaxed)

    assert task.status is TaskStatus.IMPOSSIBLE
    assert relaxed == set()


def test_drop_only_hint_does_not_consume_relax_slot():
    '''drop 类建议需人工确认；不能消耗「放宽一次」额度再白跑一轮。'''
    orch = make_orch()
    dag, task = make_dag()
    relaxed: set[str] = set()
    award = no_bid(
        NoBidReason.TOOLS_MISSING,
        [RelaxHint(field='required_tools.code_run', action='drop', value=0.0)],
    )

    orch._handle_no_bid(task, dag, award, relaxed)

    assert task.status is TaskStatus.IMPOSSIBLE
    assert relaxed == set()


# ──────────────────────────────────────────────
# 放宽契约：只放大资源，不动及格线
# ──────────────────────────────────────────────
def test_make_contract_relax_only_scales_resources():
    task = Task(description='随便一句描述', task_type='code')

    plain = Orchestrator._make_contract(task, relax=False)
    wide = Orchestrator._make_contract(task, relax=True)

    assert plain.task_type == 'code' == wide.task_type, 'task_type 必须原样带下去'
    assert wide.deadline_steps > plain.deadline_steps
    assert wide.constraints.max_tokens > plain.constraints.max_tokens
    assert wide.constraints.quality_threshold == plain.constraints.quality_threshold, (
        'quality_threshold 是及格线，任何情况下都不许放宽'
    )


# ──────────────────────────────────────────────
# 执行 / 门控抛异常：只影响本任务，不得拖垮整个 run（§4.6）
#
# 2026-12-04 的真实故障：agent.execute 内 LLM 调用重试耗尽后抛 LLMError，
# _run_one 没有 try/except，异常一路冒到 run()，已完成的成果物一起丢失。
# 表现为「第一个任务成功、最后什么都没交」。
# ──────────────────────────────────────────────
class _WinnerAuctioneer:
    '''固定把契约判给第一个 Agent，用来隔离 _run_one 的异常分支。'''

    def auction(self, contract, agents):  # noqa: ANN001 - 测试替身
        winner = Bid(
            contract_id=contract.contract_id,
            agent_id=agents[0].agent_id,
            capability=0.9,
            estimated_cost=100,
            confidence=0.8,
        )
        return AuctionResult(contract_id=contract.contract_id, winner=winner)


class _RaiseAgent:
    agent_id = 'boom'
    name = 'Boom'
    task_types = ['code']
    is_busy = False

    def set_busy(self, busy: bool) -> None:  # noqa: ANN001 - 测试替身
        self.is_busy = busy

    def execute(self, contract):  # noqa: ANN001, ARG002
        raise RuntimeError('模型超时（模拟）')


class _OkAgent:
    agent_id = 'ok'
    name = 'Ok'
    task_types = ['code']
    is_busy = False

    def set_busy(self, busy: bool) -> None:  # noqa: ANN001 - 测试替身
        self.is_busy = busy

    def execute(self, contract):  # noqa: ANN001
        return Artifact(task_id=contract.task_id, content='做完了', artifact_type='text')


class _PassGate:
    def review(self, artifact, contract):  # noqa: ANN001, ARG002
        return QualityResult(passed=True, score=None)


class _RaiseGate:
    def review(self, artifact, contract):  # noqa: ANN001, ARG002
        raise RuntimeError('裁判不可用（模拟）')


def _pending_dag() -> tuple[TaskDAG, Task]:
    task = Task(description='随便一句描述')
    dag = TaskDAG(goal='g')
    dag.add(task)
    return dag, task


def test_execute_exception_marks_task_failed():
    orch = Orchestrator(planner=None, auctioneer=_WinnerAuctioneer(), quality_gate=_PassGate())
    orch.register(_RaiseAgent())
    dag, task = _pending_dag()

    assert orch._run_one(task, dag, set()) is None
    assert dag.tasks[task.task_id].status is TaskStatus.FAILED


def test_review_exception_marks_task_failed():
    orch = Orchestrator(planner=None, auctioneer=_WinnerAuctioneer(), quality_gate=_RaiseGate())
    orch.register(_OkAgent())
    dag, task = _pending_dag()

    assert orch._run_one(task, dag, set()) is None
    assert dag.tasks[task.task_id].status is TaskStatus.FAILED
