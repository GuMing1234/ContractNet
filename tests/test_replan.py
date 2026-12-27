"""W6 6.2：用可控的 Planner 和门控驱动真实竞标、调度与归档。"""

from threading import Barrier, Event
from unittest.mock import Mock

import pytest

from contractnet.config import ScoringWeights
from contractnet.core.agent import BaseAgent
from contractnet.core.auctioneer import Auctioneer
from contractnet.core.orchestrator import Orchestrator
from contractnet.core.planner import Planner
from contractnet.core.types import Artifact, QualityResult, Task, TaskDAG, TaskStatus
from contractnet.memory.store import StateStore


def graph(**dependencies):
    dag = TaskDAG(goal='重规划')
    for key, deps in dependencies.items():
        dag.add(Task(task_id=key, description=key, depends_on=deps, max_retries=1))
    return dag


def scheduler(dag, reject=('A',)):
    planner = Mock()
    planner.plan.return_value = dag
    gate = Mock()
    gate.review.side_effect = lambda artifact, contract: QualityResult(
        passed=contract.task_id not in reject, layer='semantic', feedback='缺少校验',
    )
    orch = Orchestrator(planner, Auctioneer(ScoringWeights()), gate, store=StateStore())
    orch.register(BaseAgent('coder', 'Coder', ['code']))
    return orch


def test_retry_then_replace_and_run_downstream():
    dag = graph(P=[], A=['P'], C=['A'], D=['C'])
    original = dag.tasks['A']
    original.max_retries = 2
    original.input_artifacts = ['source']
    original.depth = 1
    replacement = graph(B1=[], B2=['B1'])
    replacement.tasks['B1'].input_artifacts = ['source', 'extra']
    orch = scheduler(dag)
    for key in ('source', 'extra'):
        orch.store.save_artifact(Artifact(artifact_id=key, task_id='external', content=key))
    orch.planner.replan.return_value = replacement, ['B2']

    result = orch.run(dag.goal)

    assert result.success
    assert result.metrics['done'] == 5 and result.metrics['replanned'] == 1
    assert original.status is TaskStatus.REPLANNED
    assert original.output_artifact_id is None
    orch.planner.replan.assert_called_once()
    failed, reason = orch.planner.replan.call_args.args
    assert failed.status is TaskStatus.REVIEWING and failed.retry_count == 2
    assert 'semantic' in reason and '缺少校验' in reason
    contracts = [call.args[1] for call in orch.quality_gate.review.call_args_list]
    assert [c.task_id for c in contracts] == ['P', 'A', 'A', 'B1', 'B2', 'C', 'D']
    assert contracts[2].retry_attempt == 2
    assert contracts[2].retry_feedback.feedback == '缺少校验'
    assert contracts[3].retry_attempt == 1 and contracts[3].retry_feedback is None
    upstream_id = dag.tasks['P'].output_artifact_id
    assert failed.input_artifacts == ['source', upstream_id]
    assert contracts[3].input_artifacts == ['source', upstream_id, 'extra']
    assert contracts[5].input_artifacts == [dag.tasks['B2'].output_artifact_id]
    assert result.artifacts[0].provenance.consumed_by == [contracts[3].contract_id]
    assert dag.tasks['B1'].depends_on == ['P']
    assert dag.tasks['C'].depends_on == ['B2']
    assert [dag.tasks[k].depth for k in ('B1', 'B2', 'C', 'D')] == [2, 3, 4, 5]
    assert [a.task_id for a in result.artifacts] == ['P', 'B1', 'B2', 'C', 'D']
    assert [a for a in orch.store.all_artifacts() if a.task_id != 'external'] == result.artifacts


def test_all_leaves_replace_each_old_dependency_without_losing_other_parents():
    dag = graph(P=[], A=['P'], C=['P', 'A'], D=['A'])
    orch = scheduler(dag)
    orch.planner.replan.return_value = graph(B=[], X=['B'], Y=[]), ['Y', 'X']

    assert orch.run(dag.goal).success
    assert dag.tasks['C'].depends_on == ['P', 'Y', 'X']
    assert dag.tasks['D'].depends_on == ['Y', 'X']
    assert dag.tasks['B'].depends_on == dag.tasks['Y'].depends_on == ['P']


def test_planner_replan_runs_replacement_and_rewires_downstream():
    llm = Mock()
    llm.complete.side_effect = [
        '''[{"description":"P","task_type":"code","dependencies":[]},
            {"description":"A","task_type":"code","dependencies":[0]},
            {"description":"C","task_type":"code","dependencies":[1]}]''',
        '''{"tasks":[{"description":"B1","task_type":"code","dependencies":[]},
                      {"description":"B2","task_type":"code","dependencies":[0]}]}''',
    ]
    planner = Planner(llm=llm)
    dag = planner.plan('重规划集成')
    upstream, original, downstream = dag.tasks.values()
    original.max_retries = 1
    planner.plan = Mock(return_value=dag)
    orch = scheduler(dag, reject=(original.task_id,))
    orch.planner = planner

    result = orch.run(dag.goal)

    assert result.success and result.metrics['replanned'] == 1
    assert planner.last_replan_strategy == 'split' and llm.complete.call_count == 2
    assert original.status is TaskStatus.REPLANNED and original.output_artifact_id is None
    root, leaf = [task for task in dag.tasks.values() if task.description in ('B1', 'B2')]
    assert root.depends_on == [upstream.task_id] and leaf.depends_on == [root.task_id]
    assert downstream.depends_on == [leaf.task_id]
    assert [root.depth, leaf.depth, downstream.depth] == [2, 3, 4]
    assert downstream.input_artifacts == [leaf.output_artifact_id]
    assert [a.task_id for a in result.artifacts] == [upstream.task_id, root.task_id, leaf.task_id, downstream.task_id]
    assert orch.store.all_artifacts() == result.artifacts


@pytest.mark.parametrize(('replacement', 'leaves'), [
    (TaskDAG(), []),
    (graph(A=[]), ['A']),
    (graph(B=['missing']), ['B']),
    (graph(B=['X'], X=['B'], Y=[]), ['Y']),
    (graph(B=[], X=['B']), ['B']),
    (graph(B=[], X=[]), ['B']),
    (graph(B=[]), ['B', 'B']),
    (TaskDAG(tasks={'B': Task(task_id='X', description='错位')}), ['B']),
    (TaskDAG(tasks={'B': Task(task_id='B', description='已结束', status=TaskStatus.DONE)}), ['B']),
])
def test_invalid_plan_is_rejected_atomically(replacement, leaves):
    dag = graph(A=[], C=['A'])
    orch = scheduler(dag)
    orch.planner.replan.return_value = replacement, leaves

    result = orch.run(dag.goal)

    assert not result.success and not result.artifacts
    assert not orch.store.all_artifacts()
    assert set(dag.tasks) == {'A', 'C'}
    assert dag.tasks['A'].status is TaskStatus.FAILED
    assert dag.tasks['C'].status is TaskStatus.PENDING
    assert dag.tasks['C'].depends_on == ['A']


def test_planner_exception_does_not_change_inputs_or_lose_independent_work():
    def fail(task, reason):
        task.depends_on.append('unexpected')
        raise ValueError('无法规划')

    dag = graph(A=[], C=['A'], Z=[])
    orch = scheduler(dag)
    orch.planner.replan.side_effect = fail
    result = orch.run(dag.goal)

    assert not result.success and dag.tasks['A'].status is TaskStatus.FAILED
    assert dag.tasks['A'].depends_on == []
    assert [a.task_id for a in result.artifacts] == ['Z']


def test_repeated_gate_failure_stops_at_depth_limit():
    dag = graph(A=[], C=['A'])
    orch = scheduler(dag, reject=('A', 'B1', 'B2', 'B3'))
    orch.planner.replan.side_effect = [(graph(**{k: []}), [k]) for k in ('B1', 'B2', 'B3')]

    result = orch.run(dag.goal)

    assert not result.success and not result.artifacts
    assert orch.planner.replan.call_count == 3
    assert dag.tasks['B3'].status is TaskStatus.FAILED
    assert dag.tasks['B3'].depth == 3
    assert dag.tasks['C'].depends_on == ['B3']
    assert dag.tasks['C'].status is TaskStatus.PENDING


def test_unmatched_replacement_blocks_its_child():
    dag = graph(A=[], C=['A'])
    orch = scheduler(dag)
    replacement = graph(B=[])
    replacement.tasks['B'].task_type = 'analysis'
    orch.planner.replan.return_value = replacement, ['B']

    result = orch.run(dag.goal)

    assert not result.success and not result.artifacts
    assert dag.tasks['A'].status is TaskStatus.REPLANNED
    assert dag.tasks['B'].status is TaskStatus.IMPOSSIBLE
    assert dag.tasks['C'].status is TaskStatus.PENDING


def test_cancel_during_replan_discards_proposal():
    dag = graph(A=[], C=['A'])
    orch = scheduler(dag)

    def cancel_and_return(task, reason):
        orch.cancel()
        return graph(B=[]), ['B']

    orch.planner.replan.side_effect = cancel_and_return
    result = orch.run(dag.goal)

    assert not result.success and dag.tasks['A'].status is TaskStatus.FAILED
    assert set(dag.tasks) == {'A', 'C'}
    assert dag.tasks['C'].depends_on == ['A']


def test_parallel_replans_keep_both_edges_on_shared_child():
    barrier = Barrier(2, timeout=5)

    def replace(task, reason):
        barrier.wait()
        key = f'{task.task_id}_new'
        return graph(**{key: []}), [key]

    dag = graph(A=[], B=[], C=['A', 'B'])
    orch = scheduler(dag, reject=('A', 'B'))
    orch.register(BaseAgent('other', 'Other', ['code']))
    orch.planner.replan.side_effect = replace

    assert orch.run(dag.goal).success
    assert dag.tasks['C'].depends_on == ['A_new', 'B_new']
    assert dag.tasks['C'].status is TaskStatus.DONE


def test_timed_out_plan_cannot_modify_the_graph_after_run():
    release = Event()
    finished = Event()

    def late_plan(task, reason):
        release.wait(timeout=5)
        finished.set()
        return graph(B=[]), ['B']

    dag = graph(A=[], C=['A'])
    orch = scheduler(dag)
    orch._task_timeout = 0.2
    orch.planner.replan.side_effect = late_plan
    try:
        result = orch.run(dag.goal)
    finally:
        release.set()
    assert finished.wait(timeout=5)
    assert not result.success and dag.tasks['A'].status is TaskStatus.FAILED
    assert set(dag.tasks) == {'A', 'C'}
    assert dag.tasks['C'].depends_on == ['A']
