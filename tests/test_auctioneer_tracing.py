'''Auctioneer 的 span 接线（W7 7.1）。

验证 `auction.round` 包住整轮竞标、`auction.bid` 嵌在它下面，
结果属性（winner / score）在 span 退出前写入，并检查挂到 task.run 下的层级。
'''

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

from contractnet.core.agent import BaseAgent
from contractnet.core.auctioneer import Auctioneer
from contractnet.core.orchestrator import Orchestrator
from contractnet.core.quality_gate import QualityGate
from contractnet.core.types import Artifact, Contract, ContractConstraints, Task, TaskDAG
from contractnet.observability import get_spans, reset_tracer


def _contract() -> Contract:
    return Contract(
        task_id='task_x',
        task_type='code',
        description='随便一句描述，不含任何关键词',
        constraints=ContractConstraints(required_tools=[]),
    )


def test_auction_bid_attributes_and_round_winner():
    reset_tracer()
    agents = [BaseAgent('a1', 'Coder', ['code']), BaseAgent('a2', 'Coder', ['code'])]

    result = Auctioneer().auction(_contract(), agents)

    spans = get_spans()
    round_span, = [span for span in spans if span.name == 'auction.round']
    bid_spans = [span for span in spans if span.name == 'auction.bid']
    assert round_span.attributes['candidates'] == 2
    assert round_span.attributes['winner'] == result.winner.agent_id
    assert [span.attributes['agent_id'] for span in bid_spans] == ['a1', 'a2']
    assert all(0.0 <= span.attributes['score'] <= 1.0 for span in bid_spans)
    assert all(span.parent_span_id == round_span.span_id for span in bid_spans)


def test_round_span_closes_when_nobody_bids():
    reset_tracer()

    result = Auctioneer().auction(_contract(), [])

    assert result.winner is None
    spans = get_spans()
    assert len(spans) == 1
    assert spans[0].name == 'auction.round'
    assert spans[0].attributes == {'candidates': 0, 'winner': None}


def test_auction_round_nests_under_task_run():
    reset_tracer()
    dag = TaskDAG(goal='g')
    dag.add(Task(task_id='t1', description='d'))
    orch = Orchestrator(Mock(plan=Mock(return_value=dag)), Auctioneer(), QualityGate())
    agent = BaseAgent('a1', 'Coder', ['code'])
    agent.execute = lambda contract: Artifact(task_id=contract.task_id, content='ok')
    orch.register(agent)

    result = orch.run('g')

    assert result.success
    spans = get_spans()
    task_span, = [span for span in spans if span.name == 'task.run']
    round_span, = [span for span in spans if span.name == 'auction.round']
    assert round_span.parent_span_id == task_span.span_id
    assert all(
        span.parent_span_id == round_span.span_id
        for span in spans if span.name == 'auction.bid'
    )
