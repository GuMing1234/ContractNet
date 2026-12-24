'''ConflictResolver 确定性三类冲突检测与消解单测（W6 6.5）。'''

from __future__ import annotations

from contractnet.core.conflict import ConflictResolver
from contractnet.core.types import (
    Artifact,
    ConflictType,
    Task,
    TaskDAG,
    TaskStatus,
)
from contractnet.memory.store import StateStore


def make_dag(*tasks: Task) -> TaskDAG:
    dag = TaskDAG(goal='g')
    for task in tasks:
        dag.add(task)
    return dag


def make_artifact(task_id: str, artifact_id: str, file_path: str | None = None) -> Artifact:
    return Artifact(
        task_id=task_id, artifact_id=artifact_id, content='x = 1',
        artifact_type='code', file_path=file_path,
    )


def test_file_write_detected_and_serialized():
    a = Task(task_id='task_a', description='A', status=TaskStatus.REVIEWING, created_at=1.0)
    b = Task(task_id='task_b', description='B', status=TaskStatus.REVIEWING, created_at=2.0)
    dag = make_dag(a, b)
    store = StateStore()
    store.save_artifact(make_artifact('task_a', 'art_a', 'src/./app.py'))
    store.save_artifact(make_artifact('task_b', 'art_b', 'src\\app.py'))
    conflict = next(
        c for c in ConflictResolver().detect(dag, store)
        if c.conflict_type == ConflictType.FILE_WRITE
    )
    assert conflict.task_ids == ['task_a', 'task_b']
    assert conflict.artifact_ids == ['art_a', 'art_b']
    assert conflict.file_path == 'src/app.py'
    res = ConflictResolver().resolve(conflict, dag)
    assert res.strategy == 'serialize'
    edges = [(e.task_id, e.depends_on) for e in res.dependency_edges]
    assert edges == [('task_b', 'task_a')]
    assert res.retry_task_ids == ['task_b'] and b.depends_on == []


def test_same_task_or_missing_path_is_not_file_conflict():
    a, b = Task(task_id='task_a', description='A'), Task(task_id='task_b', description='B')
    dag = make_dag(a, b)
    store = StateStore()
    store.save_artifact(make_artifact('task_a', 'art_1', 'a/./x.py'))
    store.save_artifact(make_artifact('task_a', 'art_2', 'a/x.py'))
    store.save_artifact(make_artifact('task_b', 'art_3', None))
    found = [
        c for c in ConflictResolver().detect(dag, store)
        if c.conflict_type == ConflictType.FILE_WRITE
    ]
    assert found == []


def test_dependency_violation_detected_and_rollback_wait():
    dep = Task(task_id='task_a', description='A', status=TaskStatus.PENDING)
    run = Task(task_id='task_b', description='B', status=TaskStatus.RUNNING,
               depends_on=['task_a'])
    dag = make_dag(dep, run)
    dv = [
        c for c in ConflictResolver().detect(dag)
        if c.conflict_type == ConflictType.DEPENDENCY_VIOLATION
    ]
    assert [c.task_ids for c in dv] == [['task_b', 'task_a']]
    res = ConflictResolver().resolve(dv[0], dag)
    assert res.strategy == 'rollback_wait' and res.retry_task_ids == ['task_b']


def test_dependency_violation_invalid_input_artifact():
    task = Task(task_id='task_b', description='B', status=TaskStatus.REVIEWING,
                input_artifacts=['art_missing'])
    dag = make_dag(task)
    dv = [
        c for c in ConflictResolver().detect(dag, StateStore())
        if c.conflict_type == ConflictType.DEPENDENCY_VIOLATION
    ]
    assert len(dv) == 1 and dv[0].artifact_ids == ['art_missing']
    res = ConflictResolver().resolve(dv[0], dag)
    assert res.strategy == 'rollback_wait'
    assert res.discard_artifact_ids == ['art_missing']


def test_deadlock_detected_and_victim_is_highest_retry():
    a = Task(task_id='task_a', description='A', depends_on=['task_b'], retry_count=1)
    b = Task(task_id='task_b', description='B', depends_on=['task_a'], retry_count=3)
    dag = make_dag(a, b)
    dl = [
        c for c in ConflictResolver().detect(dag)
        if c.conflict_type == ConflictType.DEADLOCK
    ]
    assert len(dl) == 1 and set(dl[0].task_ids) == {'task_a', 'task_b'}
    res = ConflictResolver().resolve(dl[0], dag)
    assert res.strategy == 'terminate' and res.terminate_task_ids == ['task_b']
    assert a.status == TaskStatus.PENDING and b.status == TaskStatus.PENDING
    assert a.depends_on == ['task_b']


def test_deadlock_tie_breaks_by_smaller_task_id():
    a = Task(task_id='task_a', description='A', depends_on=['task_b'])
    b = Task(task_id='task_b', description='B', depends_on=['task_a'])
    dag = make_dag(a, b)
    dl = next(
        c for c in ConflictResolver().detect(dag)
        if c.conflict_type == ConflictType.DEADLOCK
    )
    res = ConflictResolver().resolve(dl, dag)
    assert res.strategy == 'terminate' and res.terminate_task_ids == ['task_a']


def test_waiting_busy_agent_without_cycle_is_not_deadlock():
    waiting = Task(task_id='task_a', description='A', status=TaskStatus.PENDING,
                   depends_on=['task_b'])
    running = Task(task_id='task_b', description='B', status=TaskStatus.RUNNING)
    dag = make_dag(waiting, running)
    assert not [
        c for c in ConflictResolver().detect(dag)
        if c.conflict_type == ConflictType.DEADLOCK
    ]
