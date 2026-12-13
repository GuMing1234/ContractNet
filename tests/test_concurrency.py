'''并发参数常量化（TASKS 2.5）+ W4 线程池的行为测试。

参数部分只把 §2.5 的默认值落成命名常量并用测试钉住；
行为部分验证线程池真的并发、并发上限生效。
'''

from __future__ import annotations

import threading
import time

from contractnet.core.agent import BaseAgent
from contractnet.core.auctioneer import Auctioneer
from contractnet.core.orchestrator import (
    DEFAULT_MAX_CONCURRENT,
    DEFAULT_TASK_TIMEOUT_SECONDS,
    Orchestrator,
)
from contractnet.core.planner import Planner
from contractnet.core.quality_gate import QualityGate
from contractnet.core.types import (
    Artifact,
    AuctionResult,
    Bid,
    NoBidReason,
    QualityResult,
    Task,
    TaskDAG,
)


def _make_orchestrator(**kwargs) -> Orchestrator:
    return Orchestrator(
        planner=Planner(),
        auctioneer=Auctioneer(),
        quality_gate=QualityGate(),
        **kwargs,
    )


def test_default_max_concurrent_is_constant():
    '''默认并发数来自常量，不是散落在签名里的魔法数字。'''
    assert DEFAULT_MAX_CONCURRENT == 4
    assert _make_orchestrator().max_concurrent == DEFAULT_MAX_CONCURRENT


def test_max_concurrent_can_be_overridden():
    '''常量只是默认值，调用方仍可显式配置。'''
    assert _make_orchestrator(max_concurrent=2).max_concurrent == 2


def test_task_timeout_constant_matches_design():
    '''单任务 wall-clock 超时与 §2.5 一致（W4 使用）。'''
    assert DEFAULT_TASK_TIMEOUT_SECONDS == 180


def test_agent_busy_defaults_false():
    '''Agent 互斥标志：新建时为 False，且以只读属性暴露。'''
    agent = BaseAgent('agent_coder', 'Coder', ['code'])
    assert agent.is_busy is False


# ──────────────────────────────────────────────
# W4：线程池的行为
# ──────────────────────────────────────────────
class _FirstAgentAuctioneer:
    '''固定把契约判给第一个 Agent，把并发行为和竞标逻辑隔离开。'''

    def auction(self, contract, agents):  # noqa: ANN001 - 测试替身
        winner = Bid(
            contract_id=contract.contract_id,
            agent_id=agents[0].agent_id,
            capability=0.9,
            estimated_cost=100,
            confidence=0.8,
        )
        return AuctionResult(contract_id=contract.contract_id, winner=winner)


class _PassGate:
    def review(self, artifact, contract):  # noqa: ANN001, ARG002 - 测试替身
        return QualityResult(passed=True, score=None)


class _FlatPlanner:
    '''N 个互不依赖的任务，保证它们在同一轮就绪。'''

    def __init__(self, count: int) -> None:
        self.count = count

    def plan(self, goal: str, context=None) -> TaskDAG:  # noqa: ANN001 - 测试替身
        dag = TaskDAG(goal=goal)
        for index in range(self.count):
            dag.add(Task(description=f'任务 {index}', task_type='code'))
        return dag


class _TrackingAgent:
    '''记录同时在跑的数量；可用 Barrier 强制并发、用 sleep 拉长执行、用 Event 卡住执行。'''

    def __init__(self, barrier=None, sleep_seconds: float = 0.0, hold=None) -> None:
        self.agent_id = 'agent_a'
        self.name = 'Tracking'
        self.task_types = ['code']
        self.is_busy = False
        self._barrier = barrier
        self._sleep = sleep_seconds
        self._hold = hold
        self._lock = threading.Lock()
        self.calls = 0
        self.current = 0
        self.peak = 0
        self.entered = threading.Event()

    def set_busy(self, busy: bool) -> None:
        self.is_busy = busy

    def execute(self, contract):  # noqa: ANN001 - 测试替身
        with self._lock:
            self.calls += 1
            self.current += 1
            self.peak = max(self.peak, self.current)
        self.entered.set()
        try:
            if self._barrier is not None:
                self._barrier.wait(timeout=5)
            if self._hold is not None:
                self._hold.wait(timeout=5)
            if self._sleep:
                time.sleep(self._sleep)
        finally:
            with self._lock:
                self.current -= 1
        return Artifact(task_id=contract.task_id, content='做完了', artifact_type='text')


def _make_pool_orchestrator(count: int, agent, **kwargs) -> Orchestrator:
    orch = Orchestrator(
        planner=_FlatPlanner(count),
        auctioneer=_FirstAgentAuctioneer(),
        quality_gate=_PassGate(),
        **kwargs,
    )
    orch.register(agent)
    return orch


def test_two_independent_tasks_run_in_parallel():
    '''两个任务必须同时进入 execute：Barrier(2) 在串行下会超时，任务会被置 FAILED。'''
    agent = _TrackingAgent(barrier=threading.Barrier(2, timeout=5))
    orch = _make_pool_orchestrator(2, agent, max_concurrent=2)

    result = orch.run('g')

    assert result.success is True, '串行时 Barrier 超时，任务会被置 FAILED'
    assert len(result.artifacts) == 2
    assert agent.peak == 2


def test_max_concurrent_caps_parallel_workers():
    '''max_concurrent=2：4 个任务同时在跑的数量不得超过 2，且确实并发过。'''
    agent = _TrackingAgent(sleep_seconds=0.05)
    orch = _make_pool_orchestrator(4, agent, max_concurrent=2)

    result = orch.run('g')

    assert result.success is True
    assert len(result.artifacts) == 4
    assert agent.peak <= 2, f'并发上限应为 2，实际峰值 {agent.peak}'
    assert agent.peak == 2, '应当真的并发过，而不是退化成串行'


# ──────────────────────────────────────────────
# W4：超时与 cancel
# ──────────────────────────────────────────────
def test_task_timeout_marks_failed_and_ignores_late_writes():
    '''超时只标记、不终止线程：任务被置 FAILED，线程后续写状态不再生效。'''
    agent = _TrackingAgent(sleep_seconds=1.0)
    orch = _make_pool_orchestrator(1, agent)
    orch._task_timeout = 0.2

    result = orch.run('g')

    assert result.success is False
    assert result.metrics['failed'] == 1
    assert result.artifacts == [], '超时任务的成果物不应被回收'


def test_cancel_stops_tasks_that_have_not_started():
    '''cancel() 后：已在跑的任务跑完，未开始的任务不再进入 execute。'''
    hold = threading.Event()
    agent = _TrackingAgent(hold=hold)
    orch = _make_pool_orchestrator(3, agent, max_concurrent=1)

    box: dict[str, object] = {}

    def _run() -> None:
        box['result'] = orch.run('g')

    runner = threading.Thread(target=_run)
    runner.start()
    assert agent.entered.wait(timeout=5), '第一个任务应已进入 execute'
    orch.cancel()
    hold.set()
    runner.join(timeout=10)

    assert not runner.is_alive(), 'run() 应在 cancel() 后退出'
    assert agent.calls == 1, f'cancel 后未开始的任务不应执行，实际执行 {agent.calls} 次'


# ──────────────────────────────────────────────
# W4：Agent 互斥（ADR-10）
# ──────────────────────────────────────────────
class _BusyAwareAuctioneer:
    '''和真 Auctioneer 一样在竞标阶段过滤 busy 的 Agent。'''

    def auction(self, contract, agents):  # noqa: ANN001 - 测试替身
        idle = [a for a in agents if not a.is_busy]
        if not idle:
            return AuctionResult(contract_id=contract.contract_id, reason=NoBidReason.ALL_BUSY)
        winner = Bid(
            contract_id=contract.contract_id,
            agent_id=idle[0].agent_id,
            capability=0.9,
            estimated_cost=100,
            confidence=0.8,
        )
        return AuctionResult(contract_id=contract.contract_id, winner=winner)


def test_same_agent_never_runs_two_tasks_at_once():
    '''ADR-10：同一 Agent 同时只能跑一个 Task，busy 的在竞标阶段就被过滤。'''
    agent = _TrackingAgent(sleep_seconds=0.1)
    orch = Orchestrator(
        planner=_FlatPlanner(3),
        auctioneer=_BusyAwareAuctioneer(),
        quality_gate=_PassGate(),
        max_concurrent=3,
    )
    orch.register(agent)

    result = orch.run('g')

    assert result.success is True, '等空闲后应能接上，不能死锁'
    assert len(result.artifacts) == 3
    assert agent.peak == 1, f'同一 Agent 不应并行跑两个任务，实际峰值 {agent.peak}'


def test_busy_is_released_when_execute_raises():
    '''execute 抛异常时也必须释放 busy，否则该 Agent 会永久不可用。'''

    class _BoomAgent:
        agent_id = 'agent_boom'
        name = 'Boom'
        task_types = ['code']

        def __init__(self) -> None:
            self.is_busy = False

        def set_busy(self, busy: bool) -> None:
            self.is_busy = busy

        def execute(self, contract):  # noqa: ANN001, ARG002 - 测试替身
            raise RuntimeError('模型超时（模拟）')

    agent = _BoomAgent()
    orch = Orchestrator(
        planner=_FlatPlanner(1),
        auctioneer=_BusyAwareAuctioneer(),
        quality_gate=_PassGate(),
    )
    orch.register(agent)

    result = orch.run('g')

    assert result.success is False
    assert agent.is_busy is False, '异常路径也必须释放 busy'