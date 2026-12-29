"""W7 7.1：Agent 调用追踪，离线验证实际调用、结果归属和并发层级。"""

import json
import logging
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


@pytest.fixture
def calls_log(caplog):
    reset_tracer()
    caplog.set_level(logging.INFO, logger='contractnet.core.agent')
    yield lambda: [
        json.loads(msg.removeprefix('agent_call '))
        for msg in caplog.messages if msg.startswith('agent_call ')
    ]
    reset_tracer()


def test_trace_covers_each_turn_and_each_actual_tool_call(capsys, calls_log, caplog):
    contract = Contract(task_id='t', description='private-prompt', retry_attempt=2)
    calls = [
        ToolCall(id=key, name='file_read', args={'path': 'private-path'}) for key in ('x\n1', 'y')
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
    assert 'private-' not in out + caplog.text
    assert len(out.splitlines()) == 8
    assert out.count('▶ tool_call') == out.count('◀ tool_call') == 2
    assert out.count('▶ llm_call') == out.count('◀ llm_call') == 2
    rows = calls_log()
    first, x, y, last = rows
    assert all(r['task_id'] == 't' and r['retry_attempt'] == 2 for r in rows)
    assert [r['step'] for r in rows] == [1, 1, 1, 2]
    assert (first['model'], first['total_tokens'], first['latency_ms']) == ('first', 7, 42)
    assert [r['tool_call_id'] for r in (x, y)] == ['x\n1', 'y']
    assert all(r['tool_name'] == 'file_read' and r['source'] == 'model' for r in (x, y))
    assert (x['status'], x['success'], x['duration_ms'], x['truncated']) == ('ok', True, 12, True)
    assert (y['status'], y['success'], y['duration_ms']) == ('error', False, 3)
    assert last['model'] == 'last' and last['total_tokens'] == 0


def test_no_span_for_offline_or_rejected_tools(capsys, calls_log):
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
    assert [r['total_tokens'] for r in calls_log()] == [None, None]


def test_tool_and_model_exceptions(capsys, caplog, calls_log):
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
    with get_tracer().span('after'):
        assert get_tracer().trace_id
    out = capsys.readouterr().out
    assert 'sensitive' not in out + caplog.text
    assert out.count('◀ tool_call') == 1 and out.count('◀ llm_call') == 2
    assert [r['error_type'] for r in calls_log() if r['status'] == 'error'] == [
        'RuntimeError', 'LLMError',
    ]
    assert f'[{get_tracer().trace_id}] ▶ after' in out


@pytest.mark.parametrize('truncated', [False, True])
def test_input_reads_are_traced_before_first_turn(tmp_path, calls_log, caplog, truncated):
    sandbox = ToolSandbox(tmp_path)
    data = 'private-data' * (1000 if truncated else 1)
    sandbox.materialize_inputs([
        Artifact(artifact_id='art_input', task_id='parent', content=data),
    ])
    contract = Contract(task_id='child', description='read', input_artifacts=['art_input'])
    llm = Mock()
    llm.chat.return_value = LLMResponse(content='ok')
    agent = BaseAgent('a', 'A', ['code'], llm=llm, sandbox=sandbox, tools=['file_read'])
    if truncated:
        with pytest.raises(ValueError, match='截断'):
            agent.execute(contract)
        llm.chat.assert_not_called()
    else:
        agent.execute(contract)
        assert calls_log()[-1]['step'] == 1
    manifest, body = calls_log()[:2]
    assert 'private-data' not in caplog.text
    assert [r['read_index'] for r in (manifest, body)] == [0, 1]
    assert all(r['source'] == 'input' and r['tool_name'] == 'file_read' for r in (manifest, body))
    assert body['task_id'] == 'child' and body['truncated'] is truncated


@pytest.mark.parametrize(('total', 'expected'), [(None, 7), (0, 0), (9, 9)])
def test_cache_and_replay_usage(tmp_path, calls_log, total, expected):
    path = tmp_path / 'chat.jsonl'
    client, offline = Mock(), Mock()
    client.chat.completions.create.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content='ok'))],
        usage=SimpleNamespace(prompt_tokens=3, completion_tokens=4, total_tokens=total),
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
    rows = calls_log()
    assert [r['cached'] for r in rows] == [False, True, True]
    assert all(r['model'] == 'served' and r['total_tokens'] == expected for r in rows)
    assert all(r['latency_ms'] == 0 for r in rows[1:])
    assert gateway.usage_by_module['default']['total_tokens'] == expected


@pytest.mark.parametrize('fault', ['get', 'enter', 'exit', 'log'])
def test_trace_failure_never_repeats_work_or_masks_errors(tmp_path, monkeypatch, calls_log, fault):
    if fault == 'log':
        monkeypatch.setattr('contractnet.core.agent.logger.log', Mock(side_effect=OSError()))
    elif fault == 'get':
        monkeypatch.setattr('contractnet.core.agent.get_tracer', Mock(side_effect=OSError()))
    else:
        def emit(line):
            if ('▶' if fault == 'enter' else '◀') in line:
                raise OSError('output failed')

        monkeypatch.setattr('contractnet.observability.tracer.print', emit, raising=False)

    sandbox = ToolSandbox(tmp_path)
    monkeypatch.setattr(sandbox, 'execute', Mock(wraps=sandbox.execute))
    contract = Contract(task_id='t', description='write')
    args = {'path': 'out.py', 'content': 'x = 7'}
    call = ToolCall(id='write', name='file_write', args=args)
    error = LLMError('original')
    llm = Mock()
    llm.chat.side_effect = [
        LLMResponse(content='', tool_calls=[call]), LLMResponse(content='x = 7'), error,
    ]
    agent = BaseAgent('a', 'A', ['code'], llm=llm, sandbox=sandbox, tools=['file_write'])
    assert agent.execute(contract).file_path == 'out.py'
    assert (tmp_path / 'out.py').read_text(encoding='utf-8') == 'x = 7'
    sandbox.execute.assert_called_once_with('file_write', args)
    assert llm.chat.call_args.args[0][-1]['content'].startswith('OK')
    with pytest.raises(LLMError) as caught:
        agent.execute(contract)
    assert caught.value is error and llm.chat.call_count == 3
    if fault != 'log':
        assert [r['status'] for r in calls_log()] == ['ok', 'ok', 'ok', 'error']
        assert all(r['trace_error'] == 'OSError' for r in calls_log())


def test_gate_retry_restarts_step_count_and_keeps_task_trace(tmp_path, calls_log):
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
    assert 'private-reason' not in str(calls_log())
    assert [(r['span'], r['retry_attempt'], r['step']) for r in calls_log()] == [
        ('llm_call', 1, 1), ('llm_call', 2, 1), ('tool_call', 2, 1), ('llm_call', 2, 2),
    ]


def test_parallel_agent_spans_belong_to_their_own_task(tmp_path, capsys, calls_log):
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
            name, name, [name], llm=Mock(chat=partial(chat, name), model=name),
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
    rows = calls_log()
    assert len(rows) == 6 and all(r['trace_id'] == trace_id and r['elapsed_ms'] >= 0 for r in rows)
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
        first, tool, last = [r for r in rows if r['task_id'] == name]
        assert first['model'] == last['model'] == name
        assert tool['tool_name'] == 'list_dir' and tool['success']
