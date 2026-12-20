"""调度器给中标 Agent 分配任务目录，并在再次授标前恢复根沙箱。"""

from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import Mock

import pytest

from contractnet.config import ScoringWeights
from contractnet.core.agent import BaseAgent
from contractnet.core.auctioneer import Auctioneer
from contractnet.core.orchestrator import Orchestrator
from contractnet.core.quality_gate import QualityGate
from contractnet.core.types import Artifact, LLMResponse, QualityResult, Task, TaskDAG, ToolCall
from contractnet.tools.sandbox import ToolSandbox


@pytest.fixture
def root():
    # 避开 Windows 沙箱中 pytest 临时路径过长的问题。
    with TemporaryDirectory() as workspace:
        yield ToolSandbox(workspace=workspace)


def make_orch(*tasks):
    dag = TaskDAG(goal='任务目录隔离')
    for task in tasks:
        dag.add(task)
    planner = Mock()
    planner.plan.return_value = dag
    return Orchestrator(planner, Auctioneer(ScoringWeights()), QualityGate())


class _ToolGateway:
    """两个任务都完成写入后才执行 import，保证共享目录时能复现覆盖。"""

    def __init__(self, marker, written):
        self.marker = marker
        self.written = written

    def chat(self, messages, tools=None):
        last = messages[-1]
        if last['role'] == 'user':
            return LLMResponse(content='', tool_calls=[ToolCall(
                id='write', name='file_write',
                args={'path': 'solution.py', 'content': f'MARKER = {self.marker!r}\n'},
            )])
        if last['tool_call_id'] == 'write':
            self.written.wait(timeout=5)
            return LLMResponse(content='', tool_calls=[ToolCall(
                id='run', name='code_run',
                args={'code': 'import solution\nprint(solution.MARKER)', 'language': 'python'},
            )])
        return LLMResponse(content=last['content'].strip())


def test_parallel_agents_import_their_own_file(root):
    tasks = [
        Task(task_id='task_a', task_type='code', description='生成代码'),
        Task(task_id='task_b', task_type='test', description='生成测试'),
    ]
    orch = make_orch(*tasks)
    written = Barrier(2)
    for task in tasks:
        orch.register(BaseAgent(
            task.task_id, task.task_type, [task.task_type],
            llm=_ToolGateway(task.task_id, written), sandbox=root,
            tools=['file_write', 'code_run'],
        ))

    result = orch.run('并行写入同名文件')

    assert result.success
    assert {a.task_id: a.content for a in result.artifacts} == {t.task_id: t.task_id for t in tasks}
    workspace = Path(root.workspace)
    assert not (workspace / 'solution.py').exists()
    for task in tasks:
        assert (workspace / task.task_id / 'solution.py').is_file()


def test_retry_reuses_task_directory_and_next_task_starts_at_root(root):
    first = Task(task_id='first', description='重试一次')
    second = Task(task_id='second', description='复用同一个 Agent', depends_on=['first'])
    orch = make_orch(first, second)
    agent = BaseAgent('coder', 'Coder', ['code'], sandbox=root)
    observed = []

    def execute(contract):
        observed.append(Path(agent.sandbox.workspace).resolve())
        return Artifact(task_id=contract.task_id, content='完成')

    agent.execute = execute
    orch.register(agent)
    orch.quality_gate.review = Mock(side_effect=[
        QualityResult(passed=passed) for passed in (False, True, True)
    ])

    assert orch.run('重试和复用').success
    base = Path(root.workspace).resolve()
    assert observed == [base / 'first', base / 'first', base / 'second']
    assert agent.sandbox is root and not agent.is_busy


@pytest.mark.parametrize('fail_setup', [True, False], ids=['for_task', 'execute'])
def test_failure_restores_root_before_releasing_agent(root, fail_setup):
    task = Task(task_id='../invalid' if fail_setup else 'valid', description='失败路径')
    orch = make_orch(task)
    agent = BaseAgent('coder', 'Coder', ['code'], sandbox=root)
    released = []
    set_busy = agent.set_busy

    def observe_busy(busy):
        if not busy:
            released.append(agent.sandbox)
        set_busy(busy)

    agent.set_busy = observe_busy
    agent.execute = Mock(side_effect=RuntimeError('模拟执行异常'))
    orch.register(agent)

    result = orch.run('失败路径')

    assert not result.success and result.metrics['failed'] == 1
    assert result.artifacts == []
    assert released == [root] and agent.sandbox is root and not agent.is_busy
    if fail_setup:
        agent.execute.assert_not_called()
    else:
        agent.execute.assert_called_once()
        assert (Path(root.workspace) / 'valid').is_dir()
