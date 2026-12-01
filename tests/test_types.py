'''数据结构的单元测试。这些是地基，必须稳。'''

import logging

from contractnet.core.types import Task, TaskDAG, TaskStatus


def _advance(dag: TaskDAG, task: Task, *statuses: TaskStatus) -> None:
    '''按合法路径推进，避免测试绕过状态机校验。'''
    for status in statuses:
        dag.update_status(task.task_id, status)


def test_ready_tasks_respects_dependencies():
    dag = TaskDAG(goal='g')
    a = Task(description='a')
    b = Task(description='b', depends_on=[a.task_id])
    dag.add(a)
    dag.add(b)

    assert dag.ready_tasks() == [a]          # b 依赖 a，现在只有 a 能跑

    _advance(
        dag, a,
        TaskStatus.BIDDING, TaskStatus.RUNNING,
        TaskStatus.REVIEWING, TaskStatus.DONE,
    )
    assert dag.ready_tasks() == [b]          # a 完成后 b 才就绪


def test_ready_tasks_missing_dependency_is_not_ready(caplog):
    '''依赖缺失必须视为不就绪并记 warning（§4.3），不能静默通过。'''
    dag = TaskDAG(goal='g')
    task = Task(description='x', depends_on=['missing_task_id'])
    dag.add(task)

    with caplog.at_level(logging.WARNING):
        assert dag.ready_tasks() == []

    assert '依赖不存在' in caplog.text


def test_all_terminal_includes_failed():
    '''all_terminal 必须把 FAILED / IMPOSSIBLE 也算终止。

    否则有任务失败时循环永远出不来 —— 这是参考实现踩过的坑。
    '''
    dag = TaskDAG(goal='g')
    t = Task(description='x')
    dag.add(t)
    assert dag.all_terminal() is False

    _advance(dag, t, TaskStatus.BIDDING, TaskStatus.RUNNING, TaskStatus.FAILED)
    assert dag.all_terminal() is True


def test_replanned_is_terminal():
    dag = TaskDAG(goal='g')
    t = Task(description='x')
    dag.add(t)
    _advance(
        dag, t,
        TaskStatus.BIDDING, TaskStatus.RUNNING,
        TaskStatus.REVIEWING, TaskStatus.REPLANNED,
    )
    assert dag.all_terminal() is True


def test_unscored_artifact_has_none_quality():
    '''没有评分时 quality 必须是 None，不能拿阈值冒充分数。'''
    from contractnet.core.agent import BaseAgent
    from contractnet.core.quality_gate import QualityGate
    from contractnet.core.types import Contract

    agent = BaseAgent('a1', 'A', ['*'])
    contract = Contract(task_id='t1', description='x')
    artifact = agent.execute(contract)
    result = QualityGate().review(artifact, contract)

    assert result.score is None
