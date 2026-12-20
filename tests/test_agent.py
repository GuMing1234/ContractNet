'''Agent 单测：bid、无工具 ReAct、工具回填与异常路径。'''

from __future__ import annotations

import ast
import copy
import json

import pytest

from contractnet.core.agent import BaseAgent
from contractnet.core.types import (
    Artifact,
    Bid,
    Contract,
    ContractConstraints,
    LLMResponse,
    ToolCall,
    ToolResult,
)
from contractnet.llm.gateway import LLMError


class FakeGateway:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.tools_calls = []

    def chat(self, messages, tools=None, **opts):
        self.calls.append(copy.deepcopy(messages))
        self.tools_calls.append(copy.deepcopy(tools))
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


def make_agent(*, responses, sandbox=None, tools=None):
    gateway = FakeGateway(responses)
    agent = BaseAgent(
        agent_id='agent_coder',
        name='Coder',
        task_types=['code'],
        llm=gateway,
        sandbox=sandbox or FakeSandbox(),
        tools=tools,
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


def test_set_busy_updates_is_busy():
    agent, _ = make_agent(responses=[])

    assert agent.is_busy is False
    agent.set_busy(True)
    assert agent.is_busy is True
    agent.set_busy(False)
    assert agent.is_busy is False


@pytest.mark.parametrize('initial_busy', [False, True])
def test_execute_does_not_change_busy(initial_busy):
    agent, _ = make_agent(responses=[make_response('done')])
    agent.set_busy(initial_busy)

    agent.execute(make_contract())

    assert agent.is_busy is initial_busy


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
        tools=['file_read', 'list_dir'],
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
        tools=['file_read'],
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
        tools=['file_read'],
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
        tools=['file_read'],
    )

    artifact = agent.execute(make_contract(deadline_steps=2))

    assert artifact.quality is None
    assert len(gateway.calls) == 2


def test_execute_llm_error_propagates():
    agent, _ = make_agent(responses=[LLMError('网络失败')])

    with pytest.raises(LLMError):
        agent.execute(make_contract())


@pytest.mark.parametrize(
    ('content', 'expected_type', 'expected_content'),
    [
        ('def add(a, b):\n    return a + b', 'code', 'def add(a, b):\n    return a + b'),
        (
            '```python\ndef add(a, b):\n    return a + b\n```',
            'code',
            'def add(a, b):\n    return a + b',
        ),
        (
            '```\nprint(1)\n```',
            'code',
            'print(1)',
        ),
        ('{"name": "todo", "items": []}', 'data', '{"name": "todo", "items": []}'),
        ('```json\n{"name": "todo"}\n```', 'data', '{"name": "todo"}'),
        ('[1, 2, 3]', 'data', '[1, 2, 3]'),
        ('# 报告\n\n## 结论\n数据正常', 'report', '# 报告\n\n## 结论\n数据正常'),
        (
            '# 报告\n\n```python\nprint(1)\n```\n',
            'report',
            '# 报告\n\n```python\nprint(1)\n```\n',
        ),
        ('最终答案', 'text', '最终答案'),
    ],
)
def test_artifact_content_and_type_inferred_from_content(content, expected_type, expected_content):
    agent, _ = make_agent(responses=[make_response(content)])

    artifact = agent.execute(make_contract())

    assert artifact.artifact_type == expected_type
    assert artifact.content == expected_content
    if expected_type == 'code':
        ast.parse(artifact.content)
    elif expected_type == 'data':
        json.loads(artifact.content)


def test_unknown_tool_name_rejected_at_init():
    with pytest.raises(ValueError):
        BaseAgent('a1', 'Coder', ['code'], tools=['not_a_tool'])


def test_execute_passes_filtered_tool_schemas():
    agent, gateway = make_agent(
        responses=[make_response('done')],
        tools=['file_read', 'file_write', 'code_run'],
    )
    contract = make_contract(
        constraints=ContractConstraints(forbidden_tools=['file_write'])
    )

    agent.execute(contract)

    tools = gateway.tools_calls[0]
    assert [tool['function']['name'] for tool in tools] == ['file_read', 'code_run']
    assert all(tool['type'] == 'function' for tool in tools)


def test_execute_passes_no_tools_when_all_filtered():
    agent, gateway = make_agent(
        responses=[make_response('done')],
        tools=['file_read'],
    )
    contract = make_contract(
        constraints=ContractConstraints(forbidden_tools=['file_read'])
    )

    agent.execute(contract)

    assert gateway.tools_calls[0] is None


@pytest.mark.parametrize(
    ('agent_tools', 'forbidden', 'called'),
    [
        (['file_read', 'file_write'], ['file_write'], 'file_write'),
        (['file_read'], [], 'file_write'),
    ],
)
def test_unauthorized_tool_call_is_rejected(agent_tools, forbidden, called):
    sandbox = FakeSandbox()
    call = make_call('call_1', called, {'path': 'a.py'})
    agent, gateway = make_agent(
        responses=[make_response('', [call]), make_response('done')],
        sandbox=sandbox,
        tools=agent_tools,
    )
    contract = make_contract(
        constraints=ContractConstraints(forbidden_tools=forbidden)
    )

    artifact = agent.execute(contract)

    assert artifact.content == 'done'
    assert sandbox.calls == []
    tool_message = next(m for m in gateway.calls[1] if m['role'] == 'tool')
    assert tool_message['tool_call_id'] == 'call_1'
    assert tool_message['content'].startswith('Error:')
    assert called in tool_message['content']


def test_prompt_contains_tool_call_limit():
    agent, gateway = make_agent(responses=[make_response('done')])

    agent.execute(make_contract())

    system = gateway.calls[0][0]
    assert system['role'] == 'system'
    assert '工具调用不超过 3 次' in system['content']
