'''Agent 单测：bid、无工具 ReAct、工具回填与异常路径。'''

from __future__ import annotations

import ast
import copy
import json
import os
from tempfile import TemporaryDirectory

import pytest

from contractnet.core.agent import BaseAgent
from contractnet.core.types import (
    Artifact,
    Bid,
    Contract,
    ContractConstraints,
    LayerResult,
    LLMResponse,
    QualityResult,
    ToolCall,
    ToolResult,
)
from contractnet.llm.gateway import LLMError
from contractnet.tools.sandbox import ToolSandbox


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
    assert artifact.file_path is None
    assert [m['role'] for m in gateway.calls[0]] == ['system', 'user']
    assert contract.description in gateway.calls[0][1]['content']


def test_retry_prompt_contains_only_rejected_details_and_keeps_contract_unchanged():
    reason = '缺少边界测试\n请覆盖 "空列表"'
    feedback = QualityResult(
        passed=False, layer='semantic', feedback=reason,
        details=[
            LayerResult(layer='schema', passed=True, message='格式已通过'),
            LayerResult(layer='semantic', passed=False, message='缺少断言', score=0.0),
        ],
    )
    contract = make_contract(task_id='job_A', retry_attempt=2, retry_feedback=feedback)
    before = contract.model_dump()
    agent, gateway = make_agent(responses=[make_response('修正结果')])

    agent.execute(contract)

    system, user = gateway.calls[0]
    assert '缺少边界测试' not in system['content']
    prompt = user['content']
    assert 'task_id=job_A' in prompt and 'retry_attempt=2' in prompt
    assert '格式已通过' not in prompt
    payload = json.loads(prompt.split('retry_feedback=', 1)[1].splitlines()[0])
    assert payload['layer'] == 'semantic' and payload['feedback'] == reason
    assert payload['details'] == [feedback.details[1].model_dump()]
    assert contract.model_dump() == before


def test_retry_deduplicates_reasons_but_keeps_layer_scores_and_unique_details():
    feedback = QualityResult(
        passed=False, layer='semantic', feedback='缺少测试',
        details=[
            LayerResult(layer='semantic', passed=False, message=' 缺少测试\n', score=0.0),
            LayerResult(layer='schema', passed=False, message='缺少断言'),
            LayerResult(layer='schema', passed=False, message='缺少断言'),
            LayerResult(layer='impact', passed=False, message='缺少断言', score=0.3),
        ],
    )
    agent, gateway = make_agent(responses=[make_response('done')])
    agent.execute(make_contract(retry_attempt=2, retry_feedback=feedback))
    prompt = gateway.calls[0][1]['content']
    assert prompt.count('缺少测试') == prompt.count('缺少断言') == 1
    payload = json.loads(prompt.split('retry_feedback=', 1)[1].splitlines()[0])
    assert payload['feedback'] == '缺少测试'
    assert payload['details'] == [
        {'layer': 'semantic', 'passed': False, 'score': 0.0},
        {'layer': 'schema', 'passed': False, 'message': '缺少断言'},
        {'layer': 'impact', 'passed': False, 'score': 0.3},
    ]


def test_long_rejection_is_clipped_before_json_encoding_without_losing_other_details():
    reason = '缺少 "边界" 用例\n' + '甲' * 10000
    feedback = QualityResult(
        passed=False, layer='semantic', feedback=reason,
        details=[
            LayerResult(layer='semantic', passed=False, message=reason),
            LayerResult(layer='impact', passed=False, message='乙' * 10000),
            LayerResult(layer='schema', passed=False, message='检查返回值'),
        ],
    )
    agent, gateway = make_agent(responses=[make_response('done')])
    contract = make_contract(retry_attempt=2, retry_feedback=feedback)
    agent.execute(contract)
    prompt = gateway.calls[0][1]['content']
    payload = json.loads(prompt.split('retry_feedback=', 1)[1].splitlines()[0])
    assert payload['feedback'] == reason[:1000] + '…[已截断]'
    assert 'message' not in payload['details'][0]
    assert payload['details'][1]['message'] == '乙' * 1000 + '…[已截断]'
    assert payload['details'][2]['message'] == '检查返回值'
    assert contract.retry_feedback.feedback == reason


@pytest.mark.parametrize('attempt, feedback', [
    (1, None),
    (1, QualityResult(passed=False, feedback='残留反馈')),
    (2, None),
    (2, QualityResult(passed=True, feedback='验收通过')),
])
def test_no_spurious_rejection_in_prompt(attempt, feedback):
    agent, gateway = make_agent(responses=[make_response('done')])
    agent.execute(make_contract(retry_attempt=attempt, retry_feedback=feedback))
    user = gateway.calls[0][1]['content']
    if attempt == 1:
        assert 'task_id=' not in user and 'retry_attempt=' not in user
    else:
        assert 'task_id=task_1' in user and f'retry_attempt={attempt}' in user
    assert 'retry_feedback=' not in user
    assert '残留反馈' not in user and '验收通过' not in user


def test_retry_context_is_local_to_one_execution_and_survives_tool_rounds():
    feedback = QualityResult(passed=False, layer='schema', feedback='修正函数签名')
    agent, gateway = make_agent(
        tools=['list_dir'],
        responses=[
            make_response(tool_calls=[make_call('ls', 'list_dir', {'path': '.'})]),
            make_response('已修正'), make_response('新任务'),
        ],
    )
    agent.execute(make_contract(retry_attempt=2, retry_feedback=feedback))
    agent.execute(make_contract(task_id='task_2'))

    initial, next_round, fresh = gateway.calls
    assert next_round[:2] == initial
    assert next_round[-1]['tool_call_id'] == 'ls'
    assert initial[1]['content'].count('修正函数签名') == 1
    assert 'task_id=' not in fresh[1]['content'] and 'retry_attempt=' not in fresh[1]['content']
    assert '修正函数签名' not in fresh[1]['content']


def test_offline_retry_keeps_placeholder_without_echoing_feedback():
    agent = BaseAgent('coder', 'Coder', ['code'])
    feedback = QualityResult(passed=False, layer='semantic', feedback='上一次拒绝原因')
    contract = make_contract(retry_attempt=2, retry_feedback=feedback)
    result = agent.execute(contract)
    assert contract.description in result.content
    assert feedback.feedback not in result.content and result.quality is None


def input_row(artifact_id, kind='text'):
    suffix = 'py' if kind == 'code' else 'txt'
    return {
        'artifact_id': artifact_id,
        'task_id': 'parent',
        'artifact_type': kind,
        'path': f'inputs/{artifact_id}.{suffix}',
    }


def read_result(content, *, success=True, truncated=False):
    return ToolResult(tool_name='file_read', success=success, content=content, truncated=truncated)


def test_retry_preserves_accepted_inputs_and_tool_restrictions():
    manifest = read_result(json.dumps([input_row('art_up')]))
    sandbox = FakeSandbox([manifest, read_result('已验收正文')])
    agent, gateway = make_agent(
        responses=[make_response('done')], sandbox=sandbox, tools=['file_read', 'file_write'],
    )
    feedback = QualityResult(passed=False, layer='impact', feedback='不要覆盖上游文件')
    contract = make_contract(
        input_artifacts=['art_up'], retry_attempt=2, retry_feedback=feedback,
        constraints=ContractConstraints(forbidden_tools=['file_write']),
    )
    agent.execute(contract)
    user = gateway.calls[0][1]['content']
    assert '已验收正文' in user and '不要覆盖上游文件' in user
    assert [tool['function']['name'] for tool in gateway.tools_calls[0]] == ['file_read']
    paths = [args['path'] for _, args in sandbox.calls]
    assert paths == ['inputs/manifest.json', 'inputs/art_up.txt']


def test_input_prompt_reads_only_requested_files_and_isolates_consecutive_tasks():
    rows = [input_row(key) for key in ('art_two', 'art_other', 'art_one')]
    manifest = read_result(json.dumps({'artifacts': rows}))
    sandbox = FakeSandbox([
        manifest, read_result('第一份正文'), read_result('第二份正文'),
        manifest, read_result('下一任务的正文'),
    ])
    agent, gateway = make_agent(
        responses=[make_response('done'), make_response('done')],
        tools=['file_read'], sandbox=sandbox,
    )
    agent.execute(make_contract(input_artifacts=['art_one', 'art_two', 'art_one']))
    agent.execute(make_contract(task_id='task_2', input_artifacts=['art_other']))

    first, second = (messages[1]['content'] for messages in gateway.calls)
    assert 'inputs/manifest.json' in first
    assert '无需重复读取' in first
    assert all(field in first for field in ('artifact_id', 'task_id', 'artifact_type', 'path'))
    assert 'art_one' in first and 'art_two' in first and 'art_other' not in first
    assert '第一份正文' in first and '第二份正文' in first
    assert 'code_run' not in first
    assert '下一任务的正文' in second and '第一份正文' not in second and 'art_two' not in second
    assert [args['path'] for _, args in sandbox.calls] == [
        'inputs/manifest.json', 'inputs/art_one.txt', 'inputs/art_two.txt',
        'inputs/manifest.json', 'inputs/art_other.txt',
    ]
    assert len(gateway.calls) == 2
    assert all(name == 'file_read' for name, _ in sandbox.calls)


def test_tester_prompt_explains_python_import_only_when_execution_is_allowed():
    gateway = FakeGateway([make_response('done'), make_response('done')])
    manifest = read_result(json.dumps([input_row('art_source', 'code')]))
    source = read_result('def unique_function(): return 42')
    tester = BaseAgent(
        'tester', 'Tester', ['test'],
        llm=gateway,
        sandbox=FakeSandbox([manifest, source, manifest, source]),
        tools=['file_read', 'code_run'],
    )
    for forbidden in ([], ['code_run']):
        contract = make_contract(
            task_type='test',
            description='验证上游函数',
            input_artifacts=['art_source'],
            constraints=ContractConstraints(forbidden_tools=forbidden),
        )
        tester.execute(contract)

    enabled, restricted = (messages[1]['content'] for messages in gateway.calls)
    assert 'code_run' in enabled and 'inputs.art_source' in enabled
    assert 'art_abc' not in enabled
    assert 'inputs/manifest.json' in restricted
    assert 'inputs.art_source' not in restricted
    assert 'code_run(' not in restricted


@pytest.mark.parametrize(
    ('results', 'reason'),
    [
        ([read_result('Error: 文件不存在', success=False)], 'manifest.json'),
        ([read_result('invalid JSON')], 'manifest.json'),
        ([read_result('{}')], '成果物列表'),
        ([read_result('[]', truncated=True)], '截断'),
        ([read_result(json.dumps([input_row('other')]))], 'art_one'),
        ([read_result(json.dumps([input_row('art_one')] * 2))], '重复'),
        ([read_result('[{"artifact_id": "art_one"}]')], '信息不完整'),
        ([read_result(json.dumps([dict(input_row('art_one'), path='inputs/../other')]))], '路径'),
    ],
)
def test_invalid_input_manifest_never_reaches_model(results, reason):
    sandbox = FakeSandbox(results)
    agent, gateway = make_agent(responses=[], tools=['file_read'], sandbox=sandbox)

    with pytest.raises(ValueError, match=reason):
        agent.execute(make_contract(input_artifacts=['art_one']))

    assert not gateway.calls
    assert sandbox.calls == [('file_read', {'path': 'inputs/manifest.json'})]


@pytest.mark.parametrize('source', [
    read_result('Error: 文件不存在', success=False),
    read_result('部分正文', truncated=True),
    read_result('  '),
])
def test_incomplete_required_file_stops_before_chat(source):
    manifest = read_result(json.dumps([input_row('art_one')]))
    sandbox = FakeSandbox([manifest, source])
    agent, gateway = make_agent(responses=[], tools=['file_read'], sandbox=sandbox)

    with pytest.raises(ValueError, match='inputs/art_one.txt'):
        agent.execute(make_contract(input_artifacts=['art_one']))

    assert not gateway.calls


@pytest.mark.parametrize('name', ['bad-name', 'class'])
def test_invalid_python_module_name_is_not_suggested(name):
    manifest = read_result(json.dumps([input_row(name, 'code')]))
    agent, gateway = make_agent(
        responses=[], sandbox=FakeSandbox([manifest]), tools=['file_read', 'code_run'],
    )
    with pytest.raises(ValueError, match='Python 模块'):
        agent.execute(make_contract(input_artifacts=[name]))

    assert not gateway.calls


def test_tester_imports_input_in_real_task_sandbox():
    with TemporaryDirectory() as workspace:
        sandbox = ToolSandbox(workspace=workspace).for_task('task_1')
        row = input_row('art_math', 'code')
        for path, content in [
            ('inputs/manifest.json', json.dumps([row])),
            (row['path'], 'def upstream_value(x): return x * 7 + 3'),
        ]:
            assert sandbox.execute('file_write', {'path': path, 'content': content}).success

        code = (
            'from inputs.art_math import upstream_value\n'
            'assert upstream_value(5) == 38\n'
            'print("OK")'
        )
        call = make_call('run', 'code_run', {'language': 'python', 'code': code})
        gateway = FakeGateway([make_response(tool_calls=[call]), make_response('完成')])
        tester = BaseAgent(
            'tester', 'Tester', ['test'], llm=gateway, sandbox=sandbox,
            tools=['file_read', 'code_run'],
        )
        tester.execute(make_contract(task_type='test', input_artifacts=['art_math']))

        prompt = gateway.calls[0][1]['content']
        assert 'inputs.art_math' in prompt and 'def upstream_value' in prompt
        result = gateway.calls[1][-1]
        assert result['tool_call_id'] == 'run' and result['content'].strip() == 'OK'


@pytest.mark.parametrize(
    ('sandbox', 'tools', 'forbidden', 'reason'),
    [
        (None, ['file_read'], [], '沙箱'),
        (FakeSandbox(), ['code_run'], [], 'file_read'),
        (FakeSandbox(), ['file_read', 'code_run'], ['file_read'], 'file_read'),
    ],
)
def test_required_inputs_without_read_access_fail_before_chat(sandbox, tools, forbidden, reason):
    gateway = FakeGateway([])
    agent = BaseAgent('coder', 'Coder', ['code'], llm=gateway, sandbox=sandbox, tools=tools)
    constraints = ContractConstraints(forbidden_tools=forbidden)

    with pytest.raises(ValueError, match=f'输入成果物.*{reason}'):
        agent.execute(make_contract(input_artifacts=['art_one'], constraints=constraints))

    assert gateway.calls == []


def test_no_input_needs_no_sandbox_or_manifest():
    gateway = FakeGateway([make_response('done')])
    agent = BaseAgent('coder', 'Coder', ['code'], llm=gateway)

    agent.execute(make_contract())

    user = gateway.calls[0][1]['content']
    assert '输入成果物' not in user and 'inputs/' not in user


def test_offline_agent_keeps_placeholder_with_input_ids():
    agent = BaseAgent('coder', 'Coder', ['code'])
    contract = make_contract(input_artifacts=['art_one'])

    artifact = agent.execute(contract)

    assert contract.description in artifact.content
    assert artifact.quality is None


def write_call(path, content, call_id='write'):
    return make_call(call_id, 'file_write', {'path': path, 'content': content})


def test_file_path_matches_prepared_output_and_preserves_tool_feedback():
    source = 'def answer(): return 42'
    sandbox = FakeSandbox([ToolResult(tool_name='file_write', success=True, content='已写入')])
    agent, gateway = make_agent(
        tools=['file_write'], sandbox=sandbox,
        responses=[
            make_response(tool_calls=[write_call(r'.\src\./answer.py', source)]),
            make_response(f'```python\n{source}\n```'),
        ],
    )

    artifact = agent.execute(make_contract())

    assert artifact.file_path == 'src/answer.py'
    assert artifact.content == source and artifact.artifact_type == 'code'
    assert gateway.calls[1][-1] == {'role': 'tool', 'tool_call_id': 'write', 'content': '已写入'}
    assert len(sandbox.calls) == 1


@pytest.mark.parametrize('path', [
    '', '  ', '.', '..', '../bad.py', 'a/../../bad.py', '/tmp/app.py', 'app.py.', 'dir /a.py',
    r'C:\tmp\app.py', 'C:app.py', r'\\server\share\file', None,
])
def test_untrusted_path_is_not_evidence_even_if_tool_reports_success(path):
    agent, _ = make_agent(tools=['file_write'], responses=[
        make_response(tool_calls=[write_call(path, 'done')]), make_response('done'),
    ])
    assert agent.execute(make_contract()).file_path is None


@pytest.mark.parametrize('first, second, expected', [
    (('a.txt', 'done'), ('b.txt', 'other'), 'a.txt'),
    (('a.txt', 'done'), ('b.txt', 'done'), None),
    (('a.txt', 'done'), ('./a.txt', 'overwritten'), None),
    (('a.txt', 'old'), ('./a.txt', 'done'), 'a.txt'),
    (('a.txt', 'done '), ('b.txt', 'other'), None),
    ((None, 'other'), ('a.txt', 'done'), 'a.txt'),
    (('a.txt', 'done'), ('../bad.txt', 'other'), 'a.txt'),
    (('src/a.txt', 'done'), ('src/a.txt.', 'other'), None),
    (('src/a.txt', 'done'), ('src. /a.txt', 'other'), None),
    (('src/a.txt', 'done'), ('log.txt.', 'other'), 'src/a.txt'),
    (('src/a.txt.', 'old'), ('src/a.txt', 'done'), 'src/a.txt'),
    (('a.txt', 'done\n'), ('b.txt', 'other'), None),
])
def test_file_path_needs_one_matching_latest_write(first, second, expected):
    agent, _ = make_agent(tools=['file_write'], responses=[
        make_response(tool_calls=[write_call(*first, 'first'), write_call(*second, 'second')]),
        make_response('done'),
    ])
    assert agent.execute(make_contract()).file_path == expected


@pytest.mark.parametrize('written, matches', [
    ('x = 1\ny = 2\n', True),
    ('x = 1\r\ny = 2', True),
    ('x = 1\r\ny = 2\r\n', True),
    ('x = 1\ny = 2\n\n', False),
    ('x = 1\ny = 2 ', False),
    ('x = 1\n    y = 2', False),
])
def test_fenced_code_compares_line_endings_without_changing_artifact(written, matches):
    agent, _ = make_agent(tools=['file_write'], responses=[
        make_response(tool_calls=[write_call('src/app.py', written)]),
        make_response('```python\r\nx = 1\r\ny = 2\r\n```'),
    ])
    artifact = agent.execute(make_contract())
    assert artifact.content == 'x = 1\ny = 2'
    assert artifact.file_path == ('src/app.py' if matches else None)


def test_equivalent_code_in_two_files_stays_ambiguous():
    agent, _ = make_agent(tools=['file_write'], responses=[
        make_response(tool_calls=[
            write_call('a.py', 'x = 1', 'a'), write_call('b.py', 'x = 1\r\n', 'b'),
        ]),
        make_response('x = 1'),
    ])
    assert agent.execute(make_contract()).file_path is None


@pytest.mark.parametrize('absolute, first, expected', [
    ('trace.log', True, 'src/app.py'),
    ('other/app.py', False, 'src/app.py'),
    ('src/app.py', True, 'src/app.py'),
    ('src/app.py', False, None),
])
def test_absolute_write_only_invalidates_its_target(tmp_path, absolute, first, expected):
    relative = write_call('src/app.py', 'x = 1', 'source')
    other = write_call(str(tmp_path / absolute), 'x = 2', 'other')
    calls = [other, relative] if first else [relative, other]
    agent, _ = make_agent(
        tools=['file_write'], sandbox=ToolSandbox(str(tmp_path)),
        responses=[make_response(tool_calls=calls), make_response('x = 1')],
    )
    assert agent.execute(make_contract()).file_path == expected
    assert (tmp_path / 'src/app.py').read_text(encoding='utf-8') == (
        'x = 1' if expected else 'x = 2'
    )
    assert (tmp_path / absolute).is_file()


@pytest.mark.skipif(os.name != 'nt', reason='验证 Windows 实际文件别名覆盖')
@pytest.mark.parametrize('alias', ['src/app.py.', 'src./app.py', 'src/app.py ', 'SRC/APP.PY'])
def test_windows_alias_cannot_leave_stale_evidence(tmp_path, alias):
    calls = [write_call('src/app.py', 'x = 1'), write_call(alias, 'x = 2', 'overwrite')]
    agent, _ = make_agent(
        tools=['file_write'], sandbox=ToolSandbox(str(tmp_path)),
        responses=[make_response(tool_calls=calls), make_response('x = 1')],
    )
    artifact = agent.execute(make_contract())
    assert (tmp_path / 'src/app.py').read_text(encoding='utf-8') == 'x = 2'
    assert artifact.file_path is None


def test_fenced_json_matches_crlf_without_rewriting_the_output():
    agent, _ = make_agent(tools=['file_write'], responses=[
        make_response(tool_calls=[write_call('out.json', '[\r\n  1\r\n]\r\n')]),
        make_response('```json\n[\n  1\n]\n```'),
    ])
    artifact = agent.execute(make_contract())
    assert artifact.content == '[\n  1\n]' and artifact.file_path == 'out.json'


def test_failed_overwrite_does_not_replace_successful_write():
    sandbox = FakeSandbox([
        ToolResult(tool_name='file_write', success=True, content='OK'),
        ToolResult(tool_name='file_write', success=False, content='写入失败'),
    ])
    agent, _ = make_agent(tools=['file_write'], sandbox=sandbox, responses=[
        make_response(tool_calls=[write_call('out.txt', 'first')]),
        make_response(tool_calls=[write_call('out.txt', 'second', 'again')]),
        make_response('first'),
    ])
    assert agent.execute(make_contract()).file_path == 'out.txt'


def test_last_tool_round_is_not_a_final_answer():
    agent, _ = make_agent(tools=['file_write'], responses=[
        make_response('draft', [write_call('out.txt', 'draft')]),
    ])
    artifact = agent.execute(make_contract(deadline_steps=1))
    assert artifact.content == 'draft' and artifact.file_path is None


def test_matching_read_does_not_count_as_a_write():
    agent, _ = make_agent(
        tools=['file_read'], sandbox=FakeSandbox([read_result('done')]),
        responses=[
            make_response(tool_calls=[make_call('read', 'file_read', {'path': 'out.txt'})]),
            make_response('done'),
        ],
    )
    assert agent.execute(make_contract()).file_path is None


@pytest.mark.parametrize('failure', ['denied', 'bad_args', 'failed', 'exception'])
def test_unsuccessful_write_cannot_supply_a_path(failure, monkeypatch):
    sandbox = FakeSandbox([ToolResult(tool_name='file_write', success=False, content='OK')])
    if failure == 'exception':
        def broken_write(tool_name, args):
            raise RuntimeError('写入异常')

        monkeypatch.setattr(sandbox, 'execute', broken_write)
    call = write_call('out.txt', 'done')
    if failure == 'bad_args':
        call.args_error = '参数无效'
    agent, gateway = make_agent(tools=['file_write'], sandbox=sandbox, responses=[
        make_response(tool_calls=[call]), make_response('done'),
    ])
    forbidden = ['file_write'] if failure == 'denied' else []
    contract = make_contract(constraints=ContractConstraints(forbidden_tools=forbidden))

    assert agent.execute(contract).file_path is None
    if failure in ('denied', 'bad_args'):
        assert sandbox.calls == []
    if failure != 'failed':
        assert gateway.calls[1][-1]['content'].startswith('Error:')


def test_file_path_does_not_leak_between_retries_or_tasks():
    agent, _ = make_agent(tools=['file_write'], responses=[
        make_response(tool_calls=[write_call('out.txt', 'done')]),
        make_response('done'), make_response('done'), make_response('done'),
    ])
    assert agent.execute(make_contract()).file_path == 'out.txt'
    assert agent.execute(make_contract(retry_attempt=2)).file_path is None
    assert agent.execute(make_contract(task_id='other')).file_path is None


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
