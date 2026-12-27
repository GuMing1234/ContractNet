"""调度器给中标 Agent 分配任务目录，并在再次授标前恢复根沙箱。"""

from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import Mock

import pytest

from contractnet.config import ScoringWeights
from contractnet.core.agent import BaseAgent
from contractnet.core.auctioneer import Auctioneer
from contractnet.core.conflict import ConflictResolver
from contractnet.core.orchestrator import Orchestrator
from contractnet.core.quality_gate import QualityGate
from contractnet.core.types import (
    Artifact,
    ConflictType,
    LLMResponse,
    QualityResult,
    Task,
    TaskDAG,
    ToolCall,
)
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


@pytest.mark.parametrize('second_path, reply, expected', [
    ('src/./app.py', 'source', 'src/app.py'),
    ('src/app.py', 'fenced', 'src/app.py'),
    ('other/app.py', 'source', 'other/app.py'),
    ('src/app.py', 'summary', None),
])
def test_archived_agent_writes_supply_logical_conflict_paths(root, second_path, reply, expected):
    first = Task(task_id='a', task_type='code', description='生成代码')
    second = Task(task_id='b', task_type='test', description='生成测试')
    orch = make_orch(first, second)
    for task, path in [(first, 'src/app.py'), (second, second_path)]:
        source = f'MARKER = {task.task_id!r}'
        answer = source
        calls = []
        if task is second and reply == 'fenced':
            log = Path(root.workspace) / task.task_id / 'trace.log'
            calls.append(ToolCall(
                id='log', name='file_write', args={'path': str(log), 'content': 'ok'},
            ))
            answer = f'```python\n{source}\n```'
            source += '\r\n'
        elif task is second and reply == 'summary':
            answer = '仅报告完成'
        calls.append(ToolCall(
            id='write', name='file_write', args={'path': path, 'content': source},
        ))
        gateway = Mock()
        gateway.chat.side_effect = [
            LLMResponse(content='', tool_calls=calls), LLMResponse(content=answer),
        ]
        orch.register(BaseAgent(
            task.task_id, task.task_id, [task.task_type], llm=gateway, sandbox=root,
            tools=['file_write'],
        ))

    result = orch.run('同一逻辑路径的文件写冲突')

    assert result.success
    for task, path in [(first, 'src/app.py'), (second, second_path)]:
        actual = Path(root.workspace) / task.task_id / path
        suffix = '\r\n' if task is second and reply == 'fenced' else ''
        assert actual.read_bytes() == f'MARKER = {task.task_id!r}{suffix}'.encode()
    if reply == 'fenced':
        assert (Path(root.workspace) / 'b/trace.log').read_bytes() == b'ok'
    assert orch.store.get_artifact(first.output_artifact_id).file_path == 'src/app.py'
    assert orch.store.get_artifact(second.output_artifact_id).file_path == expected
    dag = orch.planner.plan.return_value
    conflicts = [
        c for c in ConflictResolver().detect(dag, orch.store)
        if c.conflict_type == ConflictType.FILE_WRITE
    ]
    if expected == 'src/app.py':
        (conflict,) = conflicts
        assert conflict.file_path == 'src/app.py' and conflict.task_ids == ['a', 'b']
        assert conflict.artifact_ids == [first.output_artifact_id, second.output_artifact_id]
    else:
        assert not conflicts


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
