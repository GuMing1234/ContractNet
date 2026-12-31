'''一次真实调度及其门控失败、重试、重规划、改接的离线事件回放。'''

import json
from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from contractnet import cli
from contractnet.config import ScoringWeights
from contractnet.core.agent import BaseAgent
from contractnet.core.auctioneer import Auctioneer
from contractnet.core.orchestrator import MAX_REPLAN_DEPTH, Orchestrator
from contractnet.core.replay import replay_tasks
from contractnet.core.types import Event, EventType, QualityResult, Task, TaskDAG, TaskStatus
from contractnet.memory.store import StateStore
from contractnet.observability import Tracer, get_tracer, reset_tracer


def test_replay_rejection_retry_replan_and_downstream_rewire(tmp_path, monkeypatch):
    original = Task(task_id='A', description='原任务', depends_on=['P'], max_retries=2)
    downstream = Task(task_id='C', description='下游', depends_on=['A', 'P'])
    upstream = Task(task_id='P', description='前置任务')
    dag = TaskDAG(
        goal='失败恢复', tasks={task.task_id: task for task in (upstream, original, downstream)},
    )
    first = Task(task_id='B1', description='替代起点')
    leaf = Task(task_id='B2', description='替代叶子', depends_on=['B1'])
    replacement = TaskDAG(tasks={task.task_id: task for task in (first, leaf)})
    planner = Mock(plan=Mock(return_value=dag), replan=Mock(return_value=(replacement, ['B2'])))

    def review(artifact, contract):
        if contract.task_id == 'A':
            return QualityResult(
                passed=False, layer='semantic', feedback=f'第 {contract.retry_attempt} 次缺少校验',
            )
        return QualityResult(passed=True)

    gate = Mock(review=Mock(side_effect=review))
    agent = BaseAgent('coder', 'Coder', ['code'])
    agent.execute = Mock(wraps=agent.execute)
    orch = Orchestrator(planner, Auctioneer(ScoringWeights()), gate, max_concurrent=1)
    orch.register(agent)
    orch.store.log_event(Event(
        trace_id='unrelated', task_id='A', event_type=EventType.TASK_CREATED,
        payload={'depends_on': ['unrelated']},
    ))

    monkeypatch.setattr(cli, 'build_orchestrator', lambda use_llm: orch)
    out = tmp_path / 'out'
    result = CliRunner().invoke(cli.main, ['run', '--offline', '--out', str(out), dag.goal])
    assert result.exit_code == 0, result.output
    assert 'replanned: 1' in result.output
    directory, = out.iterdir()
    trace_id = directory.name
    manifest = json.loads((directory / 'manifest.json').read_text(encoding='utf-8'))
    assert manifest['trace_id'] == trace_id and manifest['success'] is True
    assert original.status is TaskStatus.REPLANNED
    calls_before_replay = (planner.replan.call_count, gate.review.call_count, agent.execute.call_count)
    assert calls_before_replay == (1, 6, 6)
    recorded = orch.store.events()
    events = StateStore().load_events(directory / 'events.jsonl')
    assert events == orch.store.events(trace_id)
    assert len(events) + 1 == len(recorded)
    spans = Tracer.load_spans(directory / 'spans.jsonl')
    assert {span.trace_id for span in spans} == {trace_id}
    goal_span, = [span for span in spans if span.name == 'goal']
    task_spans = [span for span in spans if span.name == 'task.run']
    assert goal_span.parent_span_id is None
    assert len(task_spans) == 6 and {span.parent_span_id for span in task_spans} == {goal_span.span_id}
    assert sorted(span.attributes['task_id'] for span in task_spans) == ['A', 'A', 'B1', 'B2', 'C', 'P']
    recovery = [event for event in events if event.task_id == 'A']
    assert [event.event_type for event in recovery] == [
        EventType.TASK_CREATED, EventType.GATE_FAILED, EventType.RETRY_SCHEDULED,
        EventType.GATE_FAILED, EventType.REPLAN_TRIGGERED,
    ]
    assert all(event.payload['layer'] == 'semantic' for event in (recovery[1], recovery[3]))
    before_replan = replay_tasks(iter(events[:events.index(recovery[-1])]), trace_id=trace_id)
    assert before_replan['C'].depends_on == ['A', 'P']

    replayed = replay_tasks(iter(events), trace_id=trace_id)

    assert replayed['A'].status is TaskStatus.REPLANNED
    assert replayed['A'].failures == [(1, '第 1 次缺少校验'), (2, '第 2 次缺少校验')]
    assert replayed['A'].retry_attempts == [2]
    assert replayed['A'].replacement_leaves == ['B2']
    assert replayed['B1'].depends_on == ['P'] and replayed['B2'].depends_on == ['B1']
    assert replayed['C'].depends_on == ['B2', 'P']
    assert replayed['C'].input_artifacts == [
        replayed['B2'].artifact_id, replayed['P'].artifact_id,
    ]
    assert {key: task.status for key, task in replayed.items()} == {
        key: task.status for key, task in dag.tasks.items()
    }
    assert replayed['C'].artifact_id == downstream.output_artifact_id
    assert orch.store.events() == recorded
    assert (
        planner.replan.call_count, gate.review.call_count, agent.execute.call_count,
    ) == calls_before_replay


@pytest.mark.parametrize('failure', ['invalid-plan', 'planner-error', 'depth-limit'])
def test_replay_failed_recovery_keeps_original_dependencies(failure):
    reset_tracer()
    trace_id = get_tracer().trace_id
    original = Task(task_id='A', description='原任务', max_retries=1)
    downstream = Task(task_id='C', description='下游', depends_on=['A'])
    dag = TaskDAG(goal='无法恢复', tasks={'A': original, 'C': downstream})
    planner = Mock(plan=Mock(return_value=dag), replan=Mock(return_value=(TaskDAG(), [])))
    if failure == 'planner-error':
        planner.replan.side_effect = RuntimeError('规划服务失败')
    if failure == 'depth-limit':
        original.depth = MAX_REPLAN_DEPTH
    gate = Mock(review=Mock(return_value=QualityResult(passed=False, feedback='门控拒绝')))
    orch = Orchestrator(planner, Auctioneer(ScoringWeights()), gate)
    orch.register(BaseAgent('coder', 'Coder', ['code']))

    result = orch.run(dag.goal)
    replayed = replay_tasks(orch.store.events(trace_id), trace_id=trace_id)

    assert not result.success
    assert replayed['A'].status is original.status is TaskStatus.FAILED
    assert replayed['A'].failures == [(1, '门控拒绝')]
    assert replayed['A'].replan_failure == {
        'invalid-plan': '替代图为空或类型错误', 'planner-error': '规划服务失败', 'depth-limit': None,
    }[failure]
    assert replayed['A'].replacement_leaves == []
    assert replayed['C'].depends_on == downstream.depends_on == ['A']
    assert replayed['C'].status is TaskStatus.PENDING


@pytest.mark.parametrize(('layer', 'error', 'reason'), [
    ('execute', RuntimeError('Agent 执行中断'), 'RuntimeError: Agent 执行中断'),
    ('gate', ValueError('门控服务不可用'), 'ValueError: 门控服务不可用'),
], ids=['agent-exception', 'gate-exception'])
def test_replay_attempt_exception_restores_failed_status_and_reason(layer, error, reason):
    reset_tracer()
    trace_id = get_tracer().trace_id
    original = Task(task_id='A', description='原任务', max_retries=2)
    downstream = Task(task_id='C', description='下游', depends_on=['A'])
    dag = TaskDAG(goal='异常回放', tasks={'A': original, 'C': downstream})
    planner = Mock(plan=Mock(return_value=dag))
    gate = Mock(review=Mock(return_value=QualityResult(passed=True)))
    agent = BaseAgent('coder', 'Coder', ['code'])
    agent.execute = Mock(wraps=agent.execute)
    if layer == 'execute':
        agent.execute.side_effect = error
    else:
        gate.review.side_effect = error
    orch = Orchestrator(planner, Auctioneer(ScoringWeights()), gate)
    orch.register(agent)

    result = orch.run(dag.goal)
    events = [
        Event.model_validate_json(event.model_dump_json()) for event in orch.store.events(trace_id)
    ]
    replayed = replay_tasks(events, trace_id=trace_id)

    assert not result.success and result.metrics['failed'] == 1
    assert original.status is replayed['A'].status is TaskStatus.FAILED
    assert replayed['A'].failures == [(1, reason)]
    assert replayed['A'].retry_attempts == []
    assert replayed['C'].status is TaskStatus.PENDING
    assert replayed['C'].depends_on == ['A']
    failed, = [event for event in events if event.event_type is EventType.GATE_FAILED]
    assert failed.task_id == 'A'
    assert failed.payload == {'status': 'failed', 'layer': layer, 'attempt': 1, 'reason': reason}
    agent.execute.assert_called_once()
    assert gate.review.call_count == (layer == 'gate')
    planner.replan.assert_not_called()
