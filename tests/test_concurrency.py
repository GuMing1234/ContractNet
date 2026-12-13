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
    '''记录同时在跑的数量；可用 Barrier 强制并发、用 sleep 拉长执行。'''

    def __init__(self, barrier=None, sleep_seconds: float = 0.0) -> None:
        self.agent_id = 'agent_a'
        self.name = 'Tracking'
        self.task_types = ['code']
        self.is_busy = False
        self._barrier = barrier
        self._sleep = sleep_seconds
        self._lock = threading.Lock()
        self.calls = 0
        self.current = 0
        self.peak = 0

    def execute(self, contract):  # noqa: ANN001 - 测试替身
        with self._lock:
            self.calls += 1
            self.current += 1
            self.peak = max(self.peak, self.current)
        try:
            if self._barrier is not None:
                self._barrier.wait(timeout=5)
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