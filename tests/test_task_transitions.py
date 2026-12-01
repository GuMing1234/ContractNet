'''TaskDAG.update_status 的状态转移校验（§3.3）。'''

from __future__ import annotations

import pytest

from contractnet.core.types import (
    ALLOWED_TRANSITIONS,
    TERMINAL_STATUSES,
    Task,
    TaskDAG,
    TaskStatus,
)


def _make(status: TaskStatus) -> tuple[TaskDAG, Task]:
    '''按合法路径把任务推进到指定状态，避免测试自己绕过状态机。'''
    dag = TaskDAG(goal='g')
    task = Task(description='x')
    dag.add(task)
    paths = {
        TaskStatus.PENDING: (),
        TaskStatus.BIDDING: (TaskStatus.BIDDING,),
        TaskStatus.RUNNING: (TaskStatus.BIDDING, TaskStatus.RUNNING),
        TaskStatus.REVIEWING: (
            TaskStatus.BIDDING, TaskStatus.RUNNING, TaskStatus.REVIEWING
        ),
        TaskStatus.DONE: (
            TaskStatus.BIDDING, TaskStatus.RUNNING,
            TaskStatus.REVIEWING, TaskStatus.DONE,
        ),
        TaskStatus.FAILED: (
            TaskStatus.BIDDING, TaskStatus.RUNNING, TaskStatus.FAILED
        ),
        TaskStatus.REPLANNED: (
            TaskStatus.BIDDING, TaskStatus.RUNNING,
            TaskStatus.REVIEWING, TaskStatus.REPLANNED,
        ),
        TaskStatus.IMPOSSIBLE: (TaskStatus.BIDDING, TaskStatus.IMPOSSIBLE),
    }
    for next_status in paths[status]:
        dag.update_status(task.task_id, next_status)
    return dag, task


def test_legal_path_pending_to_done():
    dag, task = _make(TaskStatus.PENDING)

    for status in (
        TaskStatus.BIDDING,
        TaskStatus.RUNNING,
        TaskStatus.REVIEWING,
        TaskStatus.DONE,
    ):
        dag.update_status(task.task_id, status)

    assert task.status is TaskStatus.DONE


@pytest.mark.parametrize(
    ('start', 'target'),
    [
        (TaskStatus.PENDING, TaskStatus.DONE),
        (TaskStatus.PENDING, TaskStatus.IMPOSSIBLE),
        (TaskStatus.BIDDING, TaskStatus.FAILED),
        (TaskStatus.RUNNING, TaskStatus.DONE),
        (TaskStatus.REVIEWING, TaskStatus.RUNNING),
    ],
)
def test_illegal_transition_raises_and_keeps_state(start, target):
    dag, task = _make(start)

    with pytest.raises(ValueError):
        dag.update_status(task.task_id, target)

    assert task.status is start


@pytest.mark.parametrize('terminal', sorted(TERMINAL_STATUSES, key=lambda s: s.value))
def test_terminal_statuses_cannot_transition(terminal):
    dag, task = _make(terminal)

    with pytest.raises(ValueError):
        dag.update_status(task.task_id, TaskStatus.BIDDING)

    assert task.status is terminal


def test_unknown_task_raises_key_error():
    dag = TaskDAG(goal='g')

    with pytest.raises(KeyError):
        dag.update_status('missing_task', TaskStatus.BIDDING)


def test_terminal_statuses_match_empty_transitions():
    '''终态集合与“不可转出”必须一致，防止两处独立维护而漂移。'''
    empty = {
        status for status, allowed in ALLOWED_TRANSITIONS.items() if not allowed
    }
    assert empty == set(TERMINAL_STATUSES)


def test_allowed_transitions_cover_all_states():
    assert set(ALLOWED_TRANSITIONS) == set(TaskStatus)
