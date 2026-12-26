"""W6：使用真实 Resolver 验证调度器应用方案，保持历史状态。"""

import json
from unittest.mock import Mock

import pytest

from contractnet.cli import build_orchestrator
from contractnet.config import ScoringWeights
from contractnet.core.agent import BaseAgent
from contractnet.core.auctioneer import Auctioneer
from contractnet.core.conflict import ConflictResolver
from contractnet.core.orchestrator import Orchestrator
from contractnet.core.quality_gate import QualityGate
from contractnet.core.types import Artifact, LLMResponse, Provenance, Task, TaskDAG, TaskStatus, ToolCall
from contractnet.memory.store import StateStore
from contractnet.tools.sandbox import ToolSandbox


def build(*tasks):
    dag = TaskDAG(tasks={task.task_id: task for task in tasks})
    planner = Mock(plan=Mock(return_value=dag))
    orch = Orchestrator(
        planner, Auctioneer(ScoringWeights()), QualityGate(),
        conflict_resolver=ConflictResolver(), store=StateStore(), max_concurrent=1,
    )
    return orch, dag


def test_file_collision_is_serialized_before_dispatching_downstream(tmp_path):
    assert isinstance(build_orchestrator().conflict_resolver, ConflictResolver)
    a = Task(task_id='A', description='A', created_at=1)
    b = Task(task_id='B', description='B', created_at=2)
    child = Task(task_id='C', description='C', depends_on=['B'])
    orch, dag = build(a, b, child)

    def chat(messages, tools):
        if messages[-1]['role'] == 'tool':
            assert messages[-1]['content'].startswith('OK')
            written = messages[-2]['tool_calls'][0]['function']['arguments']
            return LLMResponse(content=json.loads(written)['content'])
        prompt = messages[-1]['content']
        if '任务描述：C\n' in prompt:
            assert 'value = 3' in prompt
            return LLMResponse(content='已消费串行重跑产物')
        value = 1 if '任务描述：A\n' in prompt else 3 if 'value = 1' in prompt else 2
        return LLMResponse(content='', tool_calls=[ToolCall(
            id='write', name='file_write', args={'path': 'src/shared.py', 'content': f'value = {value}'},
        )])

    agent = BaseAgent(
        'coder', 'Coder', ['code'], llm=Mock(chat=chat), sandbox=ToolSandbox(tmp_path),
        tools=['file_read', 'file_write'],
    )
    agent.execute = Mock(wraps=agent.execute)
    orch.register(agent)

    result = orch.run('文件冲突')
    contracts = [call.args[0] for call in agent.execute.call_args_list]

    assert result.success
    assert [item.description for item in contracts] == ['A', 'B', 'B', 'C']
    rerun = dag.tasks[contracts[2].task_id]
    assert rerun.depends_on == ['A']
    assert rerun.input_artifacts == [a.output_artifact_id]
    assert b.status is TaskStatus.DONE
    assert rerun.task_id != 'B' and orch.store.get_artifact(b.output_artifact_id) is None
    assert [item.artifact_id for item in orch.store.retired_artifacts()] == [b.output_artifact_id]
    assert (tmp_path / 'B/src/shared.py').read_text() == 'value = 2'
    assert child.depends_on == [rerun.task_id] and child.input_artifacts == [rerun.output_artifact_id]
    assert (tmp_path / rerun.task_id / 'src/shared.py').read_text() == 'value = 3'
    assert result.artifacts == orch.store.all_artifacts()
    assert orch.conflict_resolver.detect(dag, orch.store) == []


def test_interface_mismatch_reruns_only_caller_and_passes_conflict_evidence():
    definition, caller = Task(task_id='A', description='定义'), Task(task_id='B', description='调用', depends_on=['A'])
    orch, dag = build(definition, caller)
    agent = BaseAgent('coder', 'Coder', ['code'])
    sources = {'A': 'def convert(value, base):\n    return value + base', 'B': 'answer = convert(2)'}
    agent.execute = Mock(side_effect=lambda contract: Artifact(
        task_id=contract.task_id, artifact_type='code',
        content=sources.get(contract.task_id, 'answer = convert(2, 10)'),
    ))
    orch.register(agent)

    result = orch.run('接口冲突')
    first, second, retry = [call.args[0] for call in agent.execute.call_args_list]

    assert result.success and (first.task_id, second.task_id) == ('A', 'B')
    assert dag.tasks[retry.task_id].depends_on == ['A'] and retry.input_artifacts == [definition.output_artifact_id]
    assert '接口不一致' in retry.description and 'convert' in retry.description
    assert result.artifacts[-1].content == 'answer = convert(2, 10)'
    assert orch.store.get_artifact(caller.output_artifact_id) is None
    assert orch.conflict_resolver.detect(dag, orch.store) == []


def test_serialization_refuses_to_rewire_a_downstream_that_has_started(caplog):
    a = Task(task_id='A', description='A', status=TaskStatus.DONE, output_artifact_id='art_a', created_at=1)
    b = Task(task_id='B', description='B', status=TaskStatus.DONE, output_artifact_id='art_b', created_at=2)
    child = Task(task_id='C', description='C', status=TaskStatus.DONE, depends_on=['B'])
    orch, dag = build(a, b, child)
    for task in (a, b):
        orch.store.save_artifact(Artifact(
            task_id=task.task_id, artifact_id=task.output_artifact_id, content='written', file_path='same.py',
        ))
    before = dag.model_dump()

    assert not orch.run('已消费旧成果物').success
    assert '下游任务 C 已开始' in caplog.text
    assert dag.model_dump() == before and orch.store.retired_artifacts() == []


def test_dependency_rollback_discards_only_own_output_and_waits_for_parent():
    upstream = Task(task_id='A', description='A', output_artifact_id='out_a_old')
    reader = Task(
        task_id='B', description='B', status=TaskStatus.REVIEWING, depends_on=['A'],
        input_artifacts=['out_a_old', 'external'], output_artifact_id='out_b_old',
    )
    orch, dag = build(upstream, reader)
    for aid, owner in (('out_a_old', 'A'), ('external', 'earlier_run'), ('out_b_old', 'B')):
        orch.store.save_artifact(Artifact(artifact_id=aid, task_id=owner, content='old'))
    orch.store.retire_artifact('out_a_old')
    candidate = Artifact(
        artifact_id='candidate', task_id='B', content='invalid',
        provenance=Provenance(produced_by='ctr', agent_id='coder'),
    )

    produced = []
    orch._collect_result(dag, reader, candidate, produced)

    assert reader.status is TaskStatus.PENDING and reader.retry_count == 1
    assert reader.output_artifact_id is None and reader.input_artifacts == ['external']
    assert [item.task_id for item in dag.ready_tasks()] == ['A']
    assert not produced and orch.store.get_artifact('candidate') is None
    assert orch.store.get_artifact('out_b_old') is None and orch.store.get_artifact('external') is not None

    orch.register(BaseAgent('coder', 'Coder', ['code']))
    result = orch.run('前置完成后重跑')
    assert result.success and reader.status is TaskStatus.DONE
    assert reader.input_artifacts == ['external', upstream.output_artifact_id]


@pytest.mark.parametrize('state, expected', [
    (TaskStatus.PENDING, TaskStatus.PENDING), (TaskStatus.REVIEWING, TaskStatus.FAILED),
])
def test_wait_cycle_terminates_run_according_to_existing_transitions(state, expected, caplog):
    a = Task(task_id='A', description='A', depends_on=['B'])
    b = Task(task_id='B', description='B', depends_on=['A'], retry_count=2, status=state)
    orch, _ = build(a, b)

    result = orch.run('死锁')

    assert not result.success and not result.metrics['stalled']
    assert '选定终止任务 B' in caplog.text
    assert a.status is TaskStatus.PENDING and b.status is expected


def test_all_busy_waits_and_then_awards_without_a_dependency_cycle(monkeypatch):
    import contractnet.core.orchestrator as orchestrator_module

    task = Task(task_id='A', description='A')
    orch, _ = build(task)
    agent = BaseAgent('coder', 'Coder', ['code'])
    agent.set_busy(True)
    orch.register(agent)
    monkeypatch.setattr(orchestrator_module.time, 'sleep', lambda _: agent.set_busy(False))

    result = orch.run('等待 Agent')

    assert result.success and task.status is TaskStatus.DONE
    assert task.retry_count == 0 and not result.metrics['stalled']
