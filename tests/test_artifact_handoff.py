"""W6 6.3：只向下游交付已归档、仍有效的输入。"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from unittest.mock import Mock

import pytest

from contractnet.config import ScoringWeights
from contractnet.core.agent import BaseAgent
from contractnet.core.auctioneer import Auctioneer
from contractnet.core.orchestrator import Orchestrator
from contractnet.core.quality_gate import QualityGate
from contractnet.core.types import Artifact, LLMResponse, Task, TaskDAG, TaskStatus, ToolCall
from contractnet.memory.store import StateStore
from contractnet.tools.sandbox import ToolSandbox


def scheduler(*tasks, store=None):
    dag = TaskDAG(tasks={task.task_id: task for task in tasks})
    planner = Mock()
    planner.plan.return_value = dag
    return Orchestrator(planner, Auctioneer(ScoringWeights()), QualityGate(), store=store)


@pytest.fixture
def root():
    with TemporaryDirectory() as workspace:
        yield ToolSandbox(workspace)


def test_downstream_imports_accepted_code_from_its_own_sandbox(root):
    source = Task(task_id='source', description='生成函数')
    test = Task(task_id='test', task_type='test', description='执行断言', depends_on=['source'])
    orch = scheduler(source, test)
    code = 'def handoff_probe(n):\n    return n * 37 + 5'
    coder = Mock()
    coder.chat.return_value = LLMResponse(content=code)
    tester = Mock()

    def chat(messages, tools):
        last = messages[-1]
        if last['role'] == 'tool':
            return LLMResponse(content=last['content'].strip())
        assert source.output_artifact_id in last['content']
        assert json.dumps(code, ensure_ascii=False) in last['content']
        assert f'inputs.{source.output_artifact_id}' in last['content']
        script = (
            f'from inputs.{source.output_artifact_id} import handoff_probe\n'
            'assert handoff_probe(11) == 412\nprint("handoff OK")'
        )
        return LLMResponse(content='', tool_calls=[ToolCall(
            id='probe', name='code_run', args={'language': 'python', 'code': script},
        )])

    tester.chat.side_effect = chat
    orch.register(BaseAgent('a', 'Coder', ['code'], llm=coder, sandbox=root))
    orch.register(BaseAgent('b', 'Tester', ['test'], llm=tester, sandbox=root,
                            tools=['file_read', 'code_run']))

    result = orch.run('成果物交接')

    assert result.success
    first, second = result.artifacts
    assert second.content == 'handoff OK'
    assert test.input_artifacts == [first.artifact_id] == second.provenance.parent_artifact_ids
    assert first.provenance.agent_id == 'a' and second.provenance.agent_id == 'b'
    assert first.provenance.consumed_by == [second.provenance.produced_by]
    assert first.quality is None
    workspace = Path(root.workspace)
    manifest = workspace / 'test/inputs/manifest.json'
    (entry,) = json.loads(manifest.read_text(encoding='utf-8'))['artifacts']
    assert entry['artifact_id'] == first.artifact_id and entry['task_id'] == 'source'
    assert entry['artifact_type'] == 'code'
    path = workspace / 'test' / entry['path']
    assert path.read_text(encoding='utf-8') == code
    assert not (workspace / 'source/inputs').exists() and not (workspace / 'inputs').exists()
    path.write_text('changed', encoding='utf-8')
    assert orch.store.get_artifact(first.artifact_id).content == code


def test_parallel_parents_archive_before_done_and_merge_explicit_inputs():
    tasks = [Task(task_id=k, description=k) for k in ('a', 'b')]
    child = Task(task_id='c', description='c', depends_on=['b', 'a'], input_artifacts=['x', 'x'])
    store = StateStore()
    store.save_artifact(Artifact(artifact_id='x', task_id='external', content='input'))
    orch = scheduler(*tasks, child, store=store)
    barrier = Barrier(2, timeout=5)
    observed = []
    save = store.save_artifact

    def observe(artifact):
        task = orch.planner.plan.return_value.tasks[artifact.task_id]
        observed.append((task.status, task.output_artifact_id))
        return save(artifact)

    store.save_artifact = observe

    def execute(contract):
        if contract.task_id != 'c':
            barrier.wait()
        else:
            assert contract.input_artifacts == ['x', 'out_b', 'out_a']
            assert all(store.get_artifact(key) for key in contract.input_artifacts)
        key = contract.task_id
        return Artifact(task_id=key, artifact_id=f'out_{key}', content='ok')

    for key in ('agent1', 'agent2'):
        agent = BaseAgent(key, key, ['code'])
        agent.execute = execute
        orch.register(agent)

    assert orch.run('汇合').success
    assert observed == [(TaskStatus.REVIEWING, None)] * 3
    assert child.output_artifact_id == 'out_c'


@pytest.mark.parametrize('key', ['missing', 'retired', 'wrong_source', '../escape', 'manifest'])
def test_invalid_input_does_not_reach_agent(root, key):
    parent = Task(task_id='a', description='上游', status=TaskStatus.DONE, output_artifact_id=key)
    child = Task(task_id='b', description='下游', depends_on=['a'])
    orch = scheduler(parent, child)
    if key != 'missing':
        producer = 'wrong' if key == 'wrong_source' else 'a'
        art = Artifact(artifact_id=key, task_id=producer, artifact_type='data', content='{}')
        orch.store.save_artifact(art)
    if key == 'retired':
        orch.store.retire_artifact(key)
    agent = BaseAgent('a', 'Coder', ['code'], sandbox=root)
    agent.execute = Mock()
    orch.register(agent)

    result = orch.run('无效来源')

    assert not result.success and not result.artifacts
    assert child.status in (TaskStatus.IMPOSSIBLE, TaskStatus.FAILED)
    assert not list(Path(root.workspace).rglob('*.json'))
    agent.execute.assert_not_called()


def test_partial_store_failure_keeps_child_blocked():
    parent = Task(task_id='a', description='a')
    child = Task(task_id='b', description='b', depends_on=['a'])
    orch = scheduler(parent, child)
    save = orch.store.save_artifact

    def fail_after_save(artifact):
        save(artifact)
        raise OSError('模拟归档失败')

    orch.store.save_artifact = fail_after_save
    orch.register(BaseAgent('a', 'Coder', ['code']))
    result = orch.run('归档失败')

    assert not result.success and not result.artifacts and not orch.store.all_artifacts()
    assert parent.status is TaskStatus.FAILED and parent.output_artifact_id is None
    assert child.status is TaskStatus.PENDING


@pytest.mark.parametrize('fail', [False, True])
def test_task_sandbox_receives_copies_and_is_restored(root, monkeypatch, fail):
    task = Task(description='下游', input_artifacts=['x'])
    orch = scheduler(task)
    orch.store.save_artifact(Artifact(artifact_id='x', task_id='external', content='original'))
    agent = BaseAgent('agent', 'Coder', ['code'], sandbox=root)
    agent.execute = Mock(wraps=agent.execute)
    orch.register(agent)
    calls = []

    def materialize(sandbox, inputs):
        calls.append((sandbox.workspace, inputs[0].content))
        inputs[0].content = 'changed'
        if fail:
            raise OSError('模拟文件写入失败')

    monkeypatch.setattr(ToolSandbox, 'materialize_inputs', materialize, raising=False)
    result = orch.run('物化输入')

    assert result.success == (not fail)
    assert calls == [(str(Path(root.workspace).resolve() / task.task_id), 'original')]
    assert orch.store.get_artifact('x').content == 'original'
    assert agent.execute.call_count == (0 if fail else 1)
    assert agent.sandbox is root and not agent.is_busy


@pytest.mark.parametrize('stop', ['cancel', 'timeout'])
def test_late_accepted_artifact_never_becomes_an_input(stop):
    task = Task(task_id='a', description='取消或超时')
    orch = scheduler(task)
    orch.register(BaseAgent('a', 'Coder', ['code']))
    release = Event()
    finished = Event()
    review = orch.quality_gate.review

    def wait_before_accepting(artifact, contract):
        if stop == 'cancel':
            orch.cancel()
        else:
            release.wait(timeout=5)
        finished.set()
        return review(artifact, contract)

    orch.quality_gate.review = wait_before_accepting
    orch._task_timeout = 0.2
    try:
        result = orch.run('迟到成果物')
    finally:
        release.set()
    assert finished.wait(timeout=5)
    assert not result.success and not result.artifacts and not orch.store.all_artifacts()
    assert task.status is TaskStatus.FAILED and task.output_artifact_id is None
