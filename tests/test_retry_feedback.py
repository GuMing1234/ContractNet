"""W6 6.4：调度器将上一次门控反馈交给下一次契约。"""

import json
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from contractnet.config import ScoringWeights
from contractnet.core.agent import BaseAgent
from contractnet.core.auctioneer import Auctioneer
from contractnet.core.orchestrator import Orchestrator
from contractnet.core.types import (
    Artifact,
    AuctionResult,
    Contract,
    LayerResult,
    NoBidReason,
    QualityResult,
    Task,
    TaskDAG,
)
from contractnet.llm.gateway import LLMGateway


def make_dag(*ids, max_retries=3):
    return TaskDAG(tasks={
        key: Task(task_id=key, description='完成任务', max_retries=max_retries)
        for key in ids
    })


def scheduler(dag, review):
    planner = Mock()
    planner.plan.return_value = dag
    gate = Mock()
    gate.review.side_effect = review
    return Orchestrator(planner, Auctioneer(ScoringWeights()), gate)


def rejection(layer, message):
    return QualityResult(
        passed=False, layer=layer, feedback=message,
        details=[LayerResult(layer=layer, passed=False, message=message)],
    )


def test_contract_retry_fields_defaults_and_round_trip():
    contract = Contract(task_id='a', description='任务')
    assert contract.retry_attempt == 1
    assert contract.retry_feedback is None

    feedback = rejection('semantic', '缺少验收断言')
    retried = Contract(task_id='a', description='任务', retry_attempt=2, retry_feedback=feedback)
    assert Contract.model_validate_json(retried.model_dump_json()) == retried
    with pytest.raises(ValidationError):
        Contract(task_id='a', description='任务', retry_attempt=0)


def test_feedback_and_attempt_drive_new_gateway_requests_and_replay(tmp_path):
    first = rejection('schema', '格式不完整')
    last = rejection('semantic', '缺少验收断言')
    reviews = [first, first, last, QualityResult(passed=True)]
    record = tmp_path / 'retry.jsonl'

    def execute(gateway):
        orch = scheduler(make_dag('a', max_retries=4), reviews)
        contracts = []
        responses = []
        agent = BaseAgent('coder', 'Coder', ['code'])

        def use_contract(contract):
            # 模拟 R4 消费契约的约定；Gateway 与其缓存及回放使用真实实现。
            contracts.append(contract)
            payload = {
                'task_id': contract.task_id,
                'retry_attempt': contract.retry_attempt,
                'retry_feedback': (
                    contract.retry_feedback.model_dump(mode='json')
                    if contract.retry_feedback is not None else None
                ),
            }
            response = gateway.chat([{'role': 'user', 'content': json.dumps(payload)}])
            responses.append(response)
            return Artifact(task_id=contract.task_id, content=response.content)

        agent.execute = use_contract
        orch.register(agent)
        result = orch.run('重试反馈')
        assert result.success and [a.content for a in result.artifacts] == ['accepted']
        assert orch.store.all_artifacts() == result.artifacts
        assert [c.retry_attempt for c in contracts] == [1, 2, 3, 4]
        assert [c.retry_feedback for c in contracts] == [None, first, first, last]
        assert all(c.constraints.quality_threshold == 0.8 for c in contracts)
        return contracts, responses

    client = Mock()
    client.chat.completions.create.side_effect = [
        SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])
        for content in ['rejected', 'rejected', 'rejected', 'accepted']
    ]
    gateway = LLMGateway(model='fake', client=client, record_path=record)
    contracts, responses = execute(gateway)
    assert all(not r.cached for r in responses)
    calls = client.chat.completions.create.call_args_list
    assert len(calls) == 4
    assert len({c.kwargs['messages'][0]['content'] for c in calls}) == 4
    assert len(record.read_text(encoding='utf-8').splitlines()) == 4
    assert contracts[1].retry_feedback is not first
    assert contracts[1].retry_feedback is not contracts[2].retry_feedback

    replay_client = Mock()
    _, replayed = execute(LLMGateway(model='fake', client=replay_client, replay_path=record))
    assert all(r.cached for r in replayed)
    replay_client.chat.completions.create.assert_not_called()


def test_parallel_tasks_and_next_run_keep_feedback_separate():
    barrier = Barrier(2, timeout=5)

    def review(artifact, contract):
        if contract.retry_attempt == 1:
            barrier.wait()
            return rejection('semantic', f'{contract.task_id} 的失败原因')
        return QualityResult(passed=True)

    orch = scheduler(make_dag('a', 'b'), review)
    for key in ('agent_a', 'agent_b'):
        orch.register(BaseAgent(key, key, ['code']))

    assert orch.run('并发重试').success
    contracts = [call.args[1] for call in orch.quality_gate.review.call_args_list]
    for key in ('a', 'b'):
        initial, retried = [c for c in contracts if c.task_id == key]
        assert initial.retry_attempt == 1 and initial.retry_feedback is None
        assert retried.retry_attempt == 2
        assert retried.retry_feedback.feedback == f'{key} 的失败原因'

    orch.planner.plan.return_value = make_dag('a', 'b')
    orch.quality_gate.review.reset_mock()
    orch.quality_gate.review.side_effect = [QualityResult(passed=True)] * 2
    assert orch.run('下一轮').success
    for call in orch.quality_gate.review.call_args_list:
        contract = call.args[1]
        assert contract.retry_attempt == 1 and contract.retry_feedback is None


def test_all_busy_between_retries_keeps_attempt_and_feedback(monkeypatch):
    feedback = rejection('semantic', '补上测试')
    orch = scheduler(make_dag('a'), [feedback, QualityResult(passed=True)])
    orch.register(BaseAgent('a', 'Coder', ['code']))
    auction = orch.auctioneer.auction
    bids = []

    def busy_once(contract, agents):
        bids.append(contract)
        if len(bids) == 2:
            return AuctionResult(contract_id=contract.contract_id, reason=NoBidReason.ALL_BUSY)
        return auction(contract, agents)

    monkeypatch.setattr(orch.auctioneer, 'auction', busy_once)
    assert orch.run('等待重试').success
    assert [c.retry_attempt for c in bids] == [1, 2, 2]
    assert [c.retry_feedback for c in bids] == [None, feedback, feedback]
    assert orch.quality_gate.review.call_count == 2


def test_exhausted_attempts_replan_with_latest_failure_or_terminate():
    initial = rejection('schema', '缺少字段')
    final = rejection('semantic', '断言失败')
    orch = scheduler(make_dag('a', max_retries=2), [initial, final])
    orch.register(BaseAgent('a', 'Coder', ['code']))
    orch.planner.replan.side_effect = ValueError('无法重规划')

    result = orch.run('重试耗尽')

    assert not result.success and not result.artifacts
    assert not orch.store.all_artifacts()
    failed, reason = orch.planner.replan.call_args.args
    assert failed.retry_count == 2 and reason == 'semantic: 断言失败'
    contracts = [call.args[1] for call in orch.quality_gate.review.call_args_list]
    assert [c.retry_attempt for c in contracts] == [1, 2]
    assert contracts[1].retry_feedback == initial
    assert result.metrics['failed'] == 1
