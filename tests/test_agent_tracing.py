"""W7 7.1：Agent 调用追踪，离线验证实际调用、结果归属和并发层级。"""

from functools import partial
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from contractnet.config import ScoringWeights
from contractnet.core.agent import BaseAgent
from contractnet.core.auctioneer import Auctioneer
from contractnet.core.orchestrator import Orchestrator
from contractnet.core.quality_gate import QualityGate
from contractnet.core.types import (
    Artifact,
    Contract,
    LLMResponse,
    QualityResult,
    Task,
    TaskDAG,
    ToolCall,
    ToolResult,
)
from contractnet.llm.gateway import LLMError, LLMGateway
from contractnet.observability import get_tracer, reset_tracer
from contractnet.tools.sandbox import ToolSandbox


@pytest.fixture(autouse=True)
def fresh_trace():
    reset_tracer()
    yield
    reset_tracer()


def test_trace_covers_each_turn_and_each_actual_tool_call(capsys):
    contract = Contract(task_id='t', description='private-prompt', retry_attempt=2)
    calls = [
        ToolCall(id=key, name='file_read', args={'path': 'private-path'}) for key in ('x', 'y')
    ]
    llm = Mock()
    llm.chat.side_effect = [
        LLMResponse(content='', model='first', total_tokens=7, latency_ms=42, tool_calls=calls),
        LLMResponse(content='private-answer', model='last', total_tokens=0),
    ]
    sandbox = Mock()
    sandbox.execute.side_effect = [
        ToolResult(tool_name='file_read', success=True, content='private-file',
                   duration_ms=12, truncated=True),
        ToolResult(tool_name='file_read', success=False, content='private-error', duration_ms=3),
    ]
    agent = BaseAgent('a', 'A', ['code'], llm=llm, sandbox=sandbox, tools=['file_read'])
    assert agent.execute(contract).content == 'private-answer'
    out = capsys.readouterr().out
    assert 'private-' not in out
    lines = out.splitlines()
    assert [line.split()[1:3] for line in lines] == [
        ['▶', 'llm_call'], ['◀', 'llm_call'], ['▶', 'tool_call'], ['◀', 'tool_call'],
        ['▶', 'tool_call'], ['◀', 'tool_call'], ['▶', 'llm_call'], ['◀', 'llm_call'],
    ]
    assert all('task_id=t' in line for line in lines)
    assert all('retry_attempt=2' in line for line in lines[::2])
    assert 'step=1' in lines[0] and 'step=2' in lines[6]
    assert 'model=first total_tokens=7 latency_ms=42 cached=False' in lines[1]
    assert all('tool_name=file_read source=model' in line for line in (lines[2], lines[4]))
    assert 'status=ok success=True duration_ms=12 truncated=True' in lines[3]
    assert 'status=error success=False duration_ms=3 truncated=False' in lines[5]
    assert 'model=last total_tokens=0' in lines[7]


def test_no_span_for_offline_or_rejected_tools(capsys):
    contract = Contract(task_id='t', description='no sandbox calls')
    BaseAgent('offline', 'A', ['code']).execute(contract)
    assert not capsys.readouterr().out
    llm, sandbox = Mock(), Mock()
    llm.chat.side_effect = [
        LLMResponse(content='', tool_calls=[
            ToolCall(id='x', name='file_write'),
            ToolCall(id='y', name='file_read', args_error='bad JSON'),
        ]),
        LLMResponse(content='done'),
    ]
    BaseAgent('a', 'A', ['code'], llm=llm, sandbox=sandbox, tools=['file_read']).execute(contract)
    sandbox.execute.assert_not_called()
    out = capsys.readouterr().out
    assert 'tool_call' not in out and out.count('▶ llm_call') == 2
    assert 'total_tokens=None' in out


def test_tool_exception_returns_to_model_and_model_exception_propagates(capsys, caplog):
    contract = Contract(task_id='t', description='exception')
    llm, sandbox = Mock(), Mock()
    sandbox.execute.side_effect = RuntimeError('sensitive tool detail')
    llm.chat.side_effect = [
        LLMResponse(content='', tool_calls=[ToolCall(id='x', name='list_dir')]),
        LLMError('sensitive model detail'),
    ]
    agent = BaseAgent('a', 'A', ['code'], llm=llm, sandbox=sandbox, tools=['list_dir'])
    with pytest.raises(LLMError, match='sensitive model detail'):
        agent.execute(contract)
    assert llm.chat.call_args.args[0][-1]['content'] == 'Error: sensitive tool detail'
    next_llm = Mock()
    next_llm.chat.return_value = LLMResponse(content='ok')
    next_agent = BaseAgent('b', 'B', ['code'], llm=next_llm)
    next_agent.execute(Contract(task_id='after', description='next'))
    out = capsys.readouterr().out
    assert 'sensitive' not in out + caplog.text
    assert out.count('◀ tool_call') == 1 and out.count('◀ llm_call') == 3
    assert 'status=error error_type=RuntimeError task_id=t' in out
    assert 'status=error error_type=LLMError task_id=t' in out
    assert f'[{get_tracer().trace_id}] ▶ llm_call task_id=after' in out


def test_input_reads_are_traced_before_first_turn(tmp_path, capsys):
    sandbox = ToolSandbox(tmp_path)
    sandbox.materialize_inputs([
        Artifact(artifact_id='art_input', task_id='parent', content='private-data'),
    ])
    contract = Contract(task_id='child', description='read', input_artifacts=['art_input'])
    llm = Mock()
    llm.chat.return_value = LLMResponse(content='ok')
    agent = BaseAgent('a', 'A', ['code'], llm=llm, sandbox=sandbox, tools=['file_read'])
    agent.execute(contract)
    out = capsys.readouterr().out
    assert 'private-data' not in out
    reads, model = out.split('▶ llm_call')
    assert reads.count('tool_name=file_read source=input') == 2
    assert reads.count('◀ tool_call') == 2
    assert 'task_id=child retry_attempt=1 step=1' in model


def test_cache_and_replay_trace_reported_usage_without_extra_requests(tmp_path, capsys):
    path = tmp_path / 'chat.jsonl'
    client, offline = Mock(), Mock()
    client.chat.completions.create.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content='ok'))],
        usage=SimpleNamespace(prompt_tokens=3, completion_tokens=4, total_tokens=7),
        model='served',
    )
    contract = Contract(task_id='t', description='cache')
    gateway = LLMGateway(model='requested', client=client, record_path=path)
    agent = BaseAgent('a', 'A', ['code'], llm=gateway)
    agent.execute(contract)
    agent.execute(contract)
    agent.llm = LLMGateway(model='requested', client=offline, replay_path=path)
    agent.execute(contract)
    client.chat.completions.create.assert_called_once()
    offline.chat.completions.create.assert_not_called()
    out = capsys.readouterr().out
    assert out.count('model=served total_tokens=7') == 3
    assert out.count('cached=False') == 1
    assert out.count('latency_ms=0 cached=True') == 2


def test_gate_retry_restarts_step_count_and_keeps_task_trace(tmp_path, capsys):
    dag = TaskDAG()
    dag.add(Task(task_id='job', description='retry'))
    gate = Mock()
    gate.review.side_effect = [
        QualityResult(passed=False, layer='semantic', feedback='private-reason'),
        QualityResult(passed=True),
    ]
    orch = Orchestrator(Mock(plan=Mock(return_value=dag)), Auctioneer(ScoringWeights()), gate)
    llm = Mock()
    llm.chat.side_effect = [
        LLMResponse(content='first'),
        LLMResponse(content='', tool_calls=[ToolCall(id='check', name='list_dir')]),
        LLMResponse(content='second'),
    ]
    orch.register(BaseAgent(
        'a', 'A', ['code'], llm=llm, sandbox=ToolSandbox(tmp_path), tools=['list_dir'],
    ))
    assert orch.run('retry').success
    out = capsys.readouterr().out
    assert 'private-reason' not in out
    starts = [line for line in out.splitlines() if '▶ llm_call' in line or '▶ tool_call' in line]
    assert len(starts) == 4
    assert all(line.startswith(f'[{get_tracer().trace_id}]     ▶ ') for line in starts)
    assert 'llm_call task_id=job retry_attempt=1 step=1' in starts[0]
    assert 'llm_call task_id=job retry_attempt=2 step=1' in starts[1]
    assert 'tool_call task_id=job retry_attempt=2' in starts[2]
    assert 'llm_call task_id=job retry_attempt=2 step=2' in starts[3]


def test_parallel_agent_spans_belong_to_their_own_task(tmp_path, capsys):
    trace_id = get_tracer().trace_id
    barrier = Barrier(2, timeout=5)
    dag = TaskDAG(goal='parallel')
    orch = Orchestrator(
        Mock(plan=Mock(return_value=dag)), Auctioneer(ScoringWeights()), QualityGate(),
        max_concurrent=2,
    )
    sandbox = ToolSandbox(tmp_path)

    def chat(name, messages, tools):
        if messages[-1]['role'] == 'tool':
            return LLMResponse(content='done', model=name, total_tokens=4)
        barrier.wait()
        return LLMResponse(content='', model=name, total_tokens=7, tool_calls=[ToolCall(
            id='list', name='list_dir', args={'path': '.'},
        )])

    for name in ('code', 'test'):
        dag.add(Task(task_id=name, task_type=name, description=name))
        orch.register(BaseAgent(
            name, name, [name], llm=Mock(chat=partial(chat, name)),
            sandbox=sandbox, tools=['list_dir'],
        ))

    result = orch.run(dag.goal)
    assert result.success and result.metrics['done'] == 2
    out = capsys.readouterr().out
    print(out, end='')  # pytest -rP 可直接查看本轮并发 trace。
    lines = out.splitlines()
    prefix = f'[{trace_id}]'
    assert lines[0].startswith(f'{prefix} ▶ goal ') and lines[-1].startswith(f'{prefix} ◀ goal ')
    assert all(line.startswith(prefix) for line in lines)
    first_steps = [i for i, line in enumerate(lines) if '▶ llm_call' in line and 'step=1' in line]
    assert len(first_steps) == 2
    assert max(first_steps) < next(i for i, line in enumerate(lines) if '◀ llm_call' in line)
    for name in ('code', 'test'):
        task = [
            line for line in lines
            if f'task_id={name}' in line
            and line.split()[2] in ('task.run', 'llm_call', 'tool_call')
        ]
        assert task[0] == f'{prefix}   ▶ task.run task_id={name}'
        assert task[-1].startswith(f'{prefix}   ◀ task.run ')
        assert all(line.startswith((f'{prefix}     ▶', f'{prefix}     ◀')) for line in task[1:-1])
        assert [line.split()[2] for line in task[1:-1]] == [
            'llm_call', 'llm_call', 'tool_call', 'tool_call', 'llm_call', 'llm_call',
        ]
        assert f'model={name} ' in task[2]
        assert 'tool_name=list_dir' in task[3] and 'success=True' in task[4]
