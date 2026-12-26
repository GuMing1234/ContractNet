'''ConflictResolver 确定性三类冲突检测与消解单测（W6 6.5）。'''

from __future__ import annotations

from contractnet.core.conflict import ConflictResolver
from contractnet.core.types import (
    Artifact,
    ConflictType,
    Provenance,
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
    assert dv[0].artifact_ids == ['art_missing']   # 输入 ID 保留为证据
    assert res.discard_artifact_ids == []          # 违规任务还没归档，退役列表为空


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

def test_rollback_wait_discards_only_own_output():
    task = Task(
        task_id='task_b', description='B', status=TaskStatus.REVIEWING,
        input_artifacts=['art_missing'], output_artifact_id='art_b_old',
    )
    dag = make_dag(task)
    dv = [
        c for c in ConflictResolver().detect(dag, StateStore())
        if c.conflict_type == ConflictType.DEPENDENCY_VIOLATION
    ]
    assert len(dv) == 1 and dv[0].artifact_ids == ['art_missing']
    res = ConflictResolver().resolve(dv[0], dag)
    assert res.strategy == 'rollback_wait'
    assert res.discard_artifact_ids == ['art_b_old']
    assert res.retry_task_ids == ['task_b']


def test_input_artifact_source_not_done_is_violation():
    source = Task(
        task_id='task_a', description='A', status=TaskStatus.RUNNING,
        output_artifact_id='art_a',
    )
    consumer = Task(
        task_id='task_b', description='B', status=TaskStatus.RUNNING,
        input_artifacts=['art_a'],
    )
    dag = make_dag(source, consumer)
    store = StateStore()
    store.save_artifact(make_artifact('task_a', 'art_a'))
    dv = [
        c for c in ConflictResolver().detect(dag, store)
        if c.conflict_type == ConflictType.DEPENDENCY_VIOLATION
    ]
    assert [(c.task_ids, c.artifact_ids) for c in dv] == [
        (['task_b'], ['art_a'])
    ]


def test_input_artifact_id_not_current_output_is_violation():
    source = Task(
        task_id='task_a', description='A', status=TaskStatus.DONE,
        output_artifact_id='art_new',
    )
    consumer = Task(
        task_id='task_b', description='B', status=TaskStatus.REVIEWING,
        input_artifacts=['art_old'],
    )
    dag = make_dag(source, consumer)
    store = StateStore()
    store.save_artifact(make_artifact('task_a', 'art_old'))
    dv = [
        c for c in ConflictResolver().detect(dag, store)
        if c.conflict_type == ConflictType.DEPENDENCY_VIOLATION
    ]
    assert len(dv) == 1 and dv[0].artifact_ids == ['art_old']


def test_valid_input_artifact_passes():
    source = Task(
        task_id='task_a', description='A', status=TaskStatus.DONE,
        output_artifact_id='art_a',
    )
    consumer = Task(
        task_id='task_b', description='B', status=TaskStatus.RUNNING,
        depends_on=['task_a'], input_artifacts=['art_a'],
    )
    dag = make_dag(source, consumer)
    store = StateStore()
    store.save_artifact(make_artifact('task_a', 'art_a'))
    assert not [
        c for c in ConflictResolver().detect(dag, store)
        if c.conflict_type == ConflictType.DEPENDENCY_VIOLATION
    ]


def test_file_write_conflict_converges_after_serialized_rerun():
    a = Task(
        task_id='task_a', description='A', status=TaskStatus.DONE,
        output_artifact_id='art_a', created_at=1.0,
    )
    b = Task(
        task_id='task_b', description='B', status=TaskStatus.DONE,
        output_artifact_id='art_b_old', created_at=2.0,
    )
    dag = make_dag(a, b)
    store = StateStore()
    art_a = make_artifact('task_a', 'art_a', 'src/app.py')
    art_a.provenance = Provenance(produced_by='ctr_a', agent_id='agent_a')
    art_b = make_artifact('task_b', 'art_b_old', 'src/app.py')
    art_b.provenance = Provenance(produced_by='ctr_b', agent_id='agent_b')
    store.save_artifact(art_a)
    store.save_artifact(art_b)

    first = [
        c for c in ConflictResolver().detect(dag, store)
        if c.conflict_type == ConflictType.FILE_WRITE
    ]
    assert len(first) == 1
    plan = ConflictResolver().resolve(first[0], dag)
    assert plan.strategy == 'serialize'
    assert [(e.task_id, e.depends_on) for e in plan.dependency_edges] == [
        ('task_b', 'task_a')
    ]
    assert plan.retry_task_ids == ['task_b']

    # 模拟 Orchestrator 应用方案：加依赖、退役旧产物、B 重跑并消费 A 的成果物
    b.depends_on.append('task_a')
    store.retire_artifact('art_b_old')
    art_a.provenance.consumed_by.append('ctr_b')
    new_b = make_artifact('task_b', 'art_b_new', 'src/app.py')
    new_b.provenance = Provenance(
        produced_by='ctr_b', agent_id='agent_b', parent_artifact_ids=['art_a']
    )
    store.save_artifact(new_b)
    b.output_artifact_id = 'art_b_new'

    again = [
        c for c in ConflictResolver().detect(dag, store)
        if c.conflict_type == ConflictType.FILE_WRITE
    ]
    assert again == []


def test_file_write_resolve_does_not_repeat_existing_reverse_edge():
    a = Task(
        task_id='task_a', description='A', created_at=1.0,
        depends_on=['task_b'],
    )
    b = Task(task_id='task_b', description='B', created_at=2.0)
    dag = make_dag(a, b)
    store = StateStore()
    store.save_artifact(make_artifact('task_a', 'art_a', 'src/app.py'))
    store.save_artifact(make_artifact('task_b', 'art_b', 'src/app.py'))
    conflict = next(
        c for c in ConflictResolver().detect(dag, store)
        if c.conflict_type == ConflictType.FILE_WRITE
    )
    res = ConflictResolver().resolve(conflict, dag)
    assert res.strategy == 'serialize'
    assert res.dependency_edges == []
    assert res.retry_task_ids == ['task_a']

def test_historical_input_artifact_passes():
    task = Task(task_id='task_b', description='B', status=TaskStatus.REVIEWING,
                input_artifacts=['art_hist'])
    dag = make_dag(task)
    store = StateStore()
    store.save_artifact(make_artifact('old_task_x', 'art_hist'))
    assert not [
        c for c in ConflictResolver().detect(dag, store)
        if c.conflict_type == ConflictType.DEPENDENCY_VIOLATION
    ]


def test_interface_mismatch_detected_and_define_first():
    a = Task(task_id='task_a', description='A', status=TaskStatus.DONE,
             output_artifact_id='art_a')
    b = Task(task_id='task_b', description='B', status=TaskStatus.DONE,
             output_artifact_id='art_b', depends_on=['task_a'])
    dag = make_dag(a, b)
    store = StateStore()
    def_art = make_artifact('task_a', 'art_a')
    def_art.content = 'def add(x, y):\n    return x + y\n'
    call_art = make_artifact('task_b', 'art_b')
    call_art.content = 'from inputs.art_a import add\nresult = add(1)\n'
    store.save_artifact(def_art)
    store.save_artifact(call_art)
    im = [
        c for c in ConflictResolver().detect(dag, store)
        if c.conflict_type == ConflictType.INTERFACE_MISMATCH
    ]
    assert len(im) == 1
    assert im[0].task_ids == ['task_a', 'task_b']
    assert im[0].artifact_ids == ['art_a', 'art_b']
    res = ConflictResolver().resolve(im[0], dag)
    assert res.strategy == 'define_first'
    assert res.dependency_edges == []
    assert res.retry_task_ids == ['task_b']


def test_interface_mismatch_via_input_artifact_adds_edge():
    a = Task(task_id='task_a', description='A', status=TaskStatus.DONE,
             output_artifact_id='art_a')
    b = Task(task_id='task_b', description='B', status=TaskStatus.DONE,
             output_artifact_id='art_b', input_artifacts=['art_a'])
    dag = make_dag(a, b)
    store = StateStore()
    def_art = make_artifact('task_a', 'art_a')
    def_art.content = 'def f(x, y):\n    return x + y\n'
    call_art = make_artifact('task_b', 'art_b')
    call_art.content = 'result = f(1)\n'
    store.save_artifact(def_art)
    store.save_artifact(call_art)
    im = [
        c for c in ConflictResolver().detect(dag, store)
        if c.conflict_type == ConflictType.INTERFACE_MISMATCH
    ]
    assert len(im) == 1
    res = ConflictResolver().resolve(im[0], dag)
    assert res.strategy == 'define_first'
    edges = [(e.task_id, e.depends_on) for e in res.dependency_edges]
    assert edges == [('task_b', 'task_a')]
    assert res.retry_task_ids == ['task_b']


def test_same_name_interface_without_relation_not_conflict():
    a = Task(task_id='task_a', description='A', status=TaskStatus.DONE,
             output_artifact_id='art_a')
    b = Task(task_id='task_b', description='B', status=TaskStatus.DONE,
             output_artifact_id='art_b')
    dag = make_dag(a, b)
    store = StateStore()
    def_art = make_artifact('task_a', 'art_a')
    def_art.content = 'def f(x, y):\n    return x + y\n'
    call_art = make_artifact('task_b', 'art_b')
    call_art.content = 'def f(x):\n    return x\n\nresult = f(1)\n'
    store.save_artifact(def_art)
    store.save_artifact(call_art)
    assert not [
        c for c in ConflictResolver().detect(dag, store)
        if c.conflict_type == ConflictType.INTERFACE_MISMATCH
    ]


def test_interface_compatible_call_passes():
    a = Task(task_id='task_a', description='A', status=TaskStatus.DONE,
             output_artifact_id='art_a')
    b = Task(task_id='task_b', description='B', status=TaskStatus.DONE,
             output_artifact_id='art_b', depends_on=['task_a'])
    dag = make_dag(a, b)
    store = StateStore()
    def_art = make_artifact('task_a', 'art_a')
    def_art.content = 'def add(x, y=1):\n    return x + y\n'
    call_art = make_artifact('task_b', 'art_b')
    call_art.content = 'result = add(1)\n'
    store.save_artifact(def_art)
    store.save_artifact(call_art)
    assert not [
        c for c in ConflictResolver().detect(dag, store)
        if c.conflict_type == ConflictType.INTERFACE_MISMATCH
    ]