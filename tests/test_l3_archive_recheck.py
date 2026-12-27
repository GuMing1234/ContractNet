"""W6：验证共享 Store 的 L3 检查和并发归档。"""

import json
from threading import Barrier
from unittest.mock import Mock

import pytest

from contractnet.cli import build_orchestrator
from contractnet.config import ScoringWeights
from contractnet.core.agent import BaseAgent
from contractnet.core.auctioneer import Auctioneer
from contractnet.core.orchestrator import Orchestrator
from contractnet.core.quality_gate import QualityGate
from contractnet.core.types import Artifact, LLMResponse, Task, TaskDAG, ToolCall
from contractnet.memory.store import StateStore
from contractnet.tools.sandbox import ToolSandbox


def test_cli_shares_store_with_quality_gate():
    orch = build_orchestrator()
    assert orch.quality_gate.store is orch.store


@pytest.mark.parametrize('same_path, attempts', [(False, 1), (True, 1), (True, 2)])
def test_concurrent_impact_candidates_are_rechecked_before_store_write(same_path, attempts, monkeypatch):
    monkeypatch.setenv('CONTRACTNET_MODEL', 'offline-executor')
    barrier = Barrier(2, timeout=5)
    rehearsed = []

    class ConcurrentGate(QualityGate):
        def review(self, artifact, contract):
            result = super().review(artifact, contract)
            if contract.retry_attempt == 1:
                rehearsed.append((contract.task_id, result.passed))
                barrier.wait()
            return result

    class RecordingStore(StateStore):
        def __init__(self):
            super().__init__()
            self.writes = []

        def save_artifact(self, artifact):
            self.writes.append(artifact.artifact_id)
            return super().save_artifact(artifact)

    tasks = [Task(task_id=key, description=key, max_retries=attempts) for key in ('A', 'B')]
    dag = TaskDAG(tasks={task.task_id: task for task in tasks})
    planner = Mock(plan=Mock(return_value=dag))
    store = RecordingStore()
    judge = Mock(model='offline-l3-regression')
    judge.chat.return_value = '{"passed":true,"reason":"accepted","score":0.9}'
    orch = Orchestrator(
        planner, Auctioneer(ScoringWeights()), ConcurrentGate(judge=judge, store=store),
        store=store, max_concurrent=2,
    )
    retried = []

    def execute(contract):
        if contract.retry_attempt > 1:
            retried.append(contract)
        name = 'shared' if same_path else contract.task_id
        return Artifact(
            task_id=contract.task_id, artifact_id=f'{contract.task_id}_{contract.retry_attempt}',
            content=f'result for {contract.task_id}', file_path=f'src/{name}.py',
        )

    for key in ('coder_a', 'coder_b'):
        agent = BaseAgent(key, key, ['code'])
        agent.execute = execute
        orch.register(agent)

    result = orch.run('并发归档')

    assert sorted(rehearsed) == [('A', True), ('B', True)]
    assert judge.chat.call_count == 2 + len(retried)
    assert result.artifacts == store.all_artifacts()
    if not same_path:
        assert result.success and set(store.writes) == {'A_1', 'B_1'}
    elif attempts == 1:
        assert not result.success and result.metrics['failed'] == 1
        assert len(store.writes) == 1
    else:
        assert result.success and len(store.writes) == 2
        (retry,) = retried
        producer = result.artifacts[0]
        assert dag.tasks[retry.task_id].depends_on == [producer.task_id]
        assert retry.input_artifacts == [producer.artifact_id]
        assert retry.retry_feedback.layer == 'impact'
        assert retry.retry_feedback.score == 0.9
        assert f'{retry.task_id}_1' in retry.retry_feedback.conflicts[0].artifact_ids
        assert f'{retry.task_id}_1' not in store.writes



def test_actual_file_write_retries_after_impact_and_hands_off_to_child(tmp_path):
    a = Task(task_id='A', description='A')
    b = Task(task_id='B', description='B')
    c = Task(task_id='C', description='C', depends_on=['B'])
    dag = TaskDAG(tasks={task.task_id: task for task in (a, b, c)})
    planner = Mock(plan=Mock(return_value=dag))
    store = StateStore()
    orch = Orchestrator(planner, Auctioneer(ScoringWeights()), QualityGate(store=store),
                        store=store, max_concurrent=1)

    def chat(messages, tools):
        if messages[-1]['role'] == 'tool':
            assert messages[-1]['content'].startswith('OK')
            arguments = messages[-2]['tool_calls'][0]['function']['arguments']
            return LLMResponse(content=json.loads(arguments)['content'])
        prompt = messages[-1]['content']
        if '任务描述：C\n' in prompt:
            assert 'value = 3' in prompt
            return LLMResponse(content='已读取成果物')
        if '任务描述：A\n' in prompt:
            value = 1
        else:
            value = 3 if 'value = 1' in prompt else 2
        return LLMResponse(content='', tool_calls=[ToolCall(
            id='write', name='file_write', args={'path': 'src/shared.py', 'content': f'value = {value}'},
        )])

    agent = BaseAgent('coder', 'Coder', ['code'], llm=Mock(chat=chat),
                      sandbox=ToolSandbox(tmp_path), tools=['file_read', 'file_write'])
    orch.register(agent)
    result = orch.run('归档前冲突消解')

    assert result.success and b.depends_on == ['A'] and b.retry_count == 1
    assert c.input_artifacts == [b.output_artifact_id]
    assert [item.content for item in result.artifacts] == ['value = 1', 'value = 3', '已读取成果物']
    assert (tmp_path / 'B/src/shared.py').read_text() == 'value = 3'
    assert not store.retired_artifacts()
