'''Agent 单测：bid、无工具 ReAct、工具回填与异常路径。'''

from __future__ import annotations

import copy

import pytest

from contractnet.core.agent import BaseAgent
from contractnet.core.types import (
    Artifact,
    Bid,
    Contract,
    LLMResponse,
    ToolCall,
    ToolResult,
)
from contractnet.llm.gateway import LLMError


class FakeGateway:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def chat(self, messages, tools=None, **opts):
        self.calls.append(copy.deepcopy(messages))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeSandbox:
    def __init__(self, results=None):
        self.results = list(results or [])
        self.calls = []

    def execute(self, tool_name, args):
        self.calls.append((tool_name, args))
        if not self.results:
            return ToolResult(tool_name=tool_name, success=True, content='ok')
        return self.results.pop(0)


def make_agent(*, responses, sandbox=None):
    gateway = FakeGateway(responses)
    agent = BaseAgent(
        agent_id='agent_coder',
        name='Coder',
        task_types=['code'],
        llm=gateway,
        sandbox=sandbox or FakeSandbox(),
    )
    return agent, gateway


def make_contract(**overrides):
    data = {
        'task_id': 'task_1',
        'task_type': 'code',
        'description': '写一个 hello world 函数',
        'deadline_steps': 3,
    }
    data.update(overrides)
    return Contract(**data)


def make_call(call_id, name='file_read', args=None, args_error=None):
    return ToolCall(id=call_id, name=name, args=args or {}, args_error=args_error)


def make_response(content='', tool_calls=None):
    calls = list(tool_calls or [])
    raw = {'role': 'assistant', 'content': content}
    if calls:
        raw['tool_calls'] = [
            {
                'id': call.id,
                'type': 'function',
                'function': {'name': call.name, 'arguments': '{}'},
            }
            for call in calls
        ]
    return LLMResponse(
        content=content,
        tool_calls=calls,
        raw_message=raw,
        total_tokens=10,
    )


def test_bid_rejects_wrong_task_type():
    agent, _ = make_agent(responses=[])

    assert agent.bid(make_contract(task_type='doc')) is None


def test_bid_returns_matching_bid():
    agent, _ = make_agent(responses=[])
    contract = make_contract()

    bid = agent.bid(contract)

    assert isinstance(bid, Bid)
    assert bid.contract_id == contract.contract_id
    assert bid.agent_id == 'agent_coder'


def test_execute_without_tools_returns_artifact():
    agent, gateway = make_agent(responses=[make_response('最终答案')])
    contract = make_contract()

    artifact = agent.execute(contract)

    assert isinstance(artifact, Artifact)
    assert artifact.task_id == contract.task_id
    assert artifact.content == '最终答案'
    assert artifact.quality is None
    assert [m['role'] for m in gateway.calls[0]] == ['system', 'user']
    assert contract.description in gateway.calls[0][1]['content']


def test_execute_replays_two_tool_calls():
    c1 = make_call('call_1', 'file_read', {'path': 'a.py'})
    c2 = make_call('call_2', 'list_dir', {'path': '.'})
    sandbox = FakeSandbox(
        [
            ToolResult(tool_name='file_read', success=True, content='A'),
            ToolResult(tool_name='list_dir', success=True, content='B'),
        ]
    )
    agent, gateway = make_agent(
        responses=[make_response('', [c1, c2]), make_response('done')],
        sandbox=sandbox,
    )

    artifact = agent.execute(make_contract(deadline_steps=3))

    assert artifact.content == 'done'
    messages = gateway.calls[1]
    assert [m['role'] for m in messages] == [
        'system',
        'user',
        'assistant',
        'tool',
        'tool',
    ]
    assert [tc['id'] for tc in messages[2]['tool_calls']] == ['call_1', 'call_2']
    assert messages[3]['tool_call_id'] == 'call_1'
    assert messages[4]['tool_call_id'] == 'call_2'
    assert sandbox.calls == [
        ('file_read', {'path': 'a.py'}),
        ('list_dir', {'path': '.'}),
    ]


def test_execute_tool_error_is_fed_back():
    call = make_call('call_1', 'file_read', {'path': '../secret'})
    sandbox = FakeSandbox(
        [
            ToolResult(
                tool_name='file_read',
                success=False,
                content='Error: 路径越界',
                error='path_out_of_bounds',
            )
        ]
    )
    agent, gateway = make_agent(
        responses=[make_response('', [call]), make_response('adjusted')],
        sandbox=sandbox,
    )

    artifact = agent.execute(make_contract())

    assert artifact.content == 'adjusted'
    tool = next(m for m in gateway.calls[1] if m['role'] == 'tool')
    assert tool['tool_call_id'] == 'call_1'
    assert tool['content'] == 'Error: 路径越界'


def test_execute_args_error_skips_sandbox():
    call = make_call('call_1', args_error='参数 JSON 解析失败')
    sandbox = FakeSandbox()
    agent, gateway = make_agent(
        responses=[make_response('', [call]), make_response('done')],
        sandbox=sandbox,
    )

    artifact = agent.execute(make_contract())

    assert artifact.content == 'done'
    assert sandbox.calls == []
    tool = next(m for m in gateway.calls[1] if m['role'] == 'tool')
    assert tool['tool_call_id'] == 'call_1'
    assert '参数 JSON 解析失败' in tool['content']


def test_execute_stops_at_deadline():
    call = make_call('call_1')
    sandbox = FakeSandbox(
        [ToolResult(tool_name='file_read', success=True, content='x') for _ in range(5)]
    )
    agent, gateway = make_agent(
        responses=[make_response('', [call]) for _ in range(5)],
        sandbox=sandbox,
    )

    artifact = agent.execute(make_contract(deadline_steps=2))

    assert artifact.quality is None
    assert len(gateway.calls) == 2


def test_execute_llm_error_propagates():
    agent, _ = make_agent(responses=[LLMError('网络失败')])

    with pytest.raises(LLMError):
        agent.execute(make_contract())
