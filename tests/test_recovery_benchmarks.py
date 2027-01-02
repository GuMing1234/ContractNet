"""W7 7.4：R6 失败恢复题的题包、判分边界与离线恢复链测试。"""

import json
import logging
import shutil
from pathlib import Path
from unittest.mock import Mock

import pytest

from contractnet.config import ScoringWeights
from contractnet.core.agent import BaseAgent
from contractnet.core.auctioneer import Auctioneer
from contractnet.core.orchestrator import Orchestrator
from contractnet.core.quality_gate import QualityGate
from contractnet.core.types import (
    Contract,
    EventType,
    LLMResponse,
    Task,
    TaskDAG,
    ToolCall,
)
from contractnet.observability import get_tracer, reset_tracer
from contractnet.tools.sandbox import ToolSandbox
from eval.benchmarks.recovery import (
    EXPECTED_TRIGGER_CODES,
    FEEDBACK_MESSAGES,
    GOALS,
    RECOVERY_BENCHMARKS,
    checks,
)
from eval.benchmarks.recovery.__main__ import main
from eval.benchmarks.recovery.checks import PreparationError, grade, prepare

DELIVERABLES = {'R6-01': 'policy.json', 'R6-02': 'flags.json'}
INITIAL_POLICY = '{"service":"mailer","queue":"outbound","max_attempts":"3","timeout_ms":2}'
GOOD_TEXT = {
    'R6-01': '{"service":"mailer","queue":"outbound","max_attempts":4,"timeout_ms":2000}',
    'R6-02': '{"search":true,"export":false,"sync":true}',
}
TOOLS = ['list_dir', 'file_read', 'file_write']


def _tool_role(tool_name, args):
    """证据摘要用文件角色替代原始路径，避免输出无关工作目录细节。"""
    path = args.get('path')
    if path == '.':
        return 'workspace'
    if path == 'current.json':
        return 'primary'
    if path == 'policy.json':
        return 'output' if tool_name == 'file_write' else 'primary'
    if path == 'archive/changes-17.json':
        return 'archive'
    if path == 'flags.json':
        return 'output'
    return 'other'


@pytest.fixture(autouse=True)
def _isolate_environment(monkeypatch):
    monkeypatch.delenv('CONTRACTNET_TOKENIZER_PATH', raising=False)
    reset_tracer()
    yield
    reset_tracer()


@pytest.fixture
def calls_log(caplog):
    caplog.set_level(logging.INFO, logger='contractnet.core.agent')
    yield lambda: [
        json.loads(message.removeprefix('agent_call '))
        for message in caplog.messages
        if message.startswith('agent_call ')
    ]


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob('*'))
        if path.is_file()
    }


def _canonical_json(raw: str | bytes) -> str:
    """忽略对象键顺序和空白，保留数组顺序与值类型，供输入一致性比较。"""
    text = raw.decode('utf-8') if isinstance(raw, bytes) else raw
    data = json.loads(
        text,
        object_pairs_hook=checks._unique_object,
        parse_constant=checks._reject_constant,
    )
    return json.dumps(data, sort_keys=True, allow_nan=False)


def _record_sandbox(sandbox, monkeypatch, observed=None):
    """保留真实沙箱执行，同时记录调用参数与返回值供离线核对。"""
    if observed is None:
        observed = []
    real_execute = sandbox.execute

    def record(tool_name, args):
        result = real_execute(tool_name, args)
        observed.append((tool_name, dict(args), result))
        return result

    monkeypatch.setattr(sandbox, 'execute', record)
    return observed


class ScriptedLLM:
    """只脚本化 chat 返回的 LLMResponse / ToolCall，工具执行仍走真实沙箱。"""

    model = 'scripted-mock'

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def chat(self, messages, tools=None):
        self.calls.append([dict(message) for message in messages])
        if not self._responses:
            raise AssertionError('脚本回复已用完')
        return self._responses.pop(0)


def _script(case_id: str, recovered: bool):
    if case_id == 'R6-01':
        if recovered:
            return [
                LLMResponse(content='', tool_calls=[
                    ToolCall(id='read-1', name='file_read', args={'path': 'policy.json'}),
                ]),
                LLMResponse(content='', tool_calls=[
                    ToolCall(id='write-1', name='file_write', args={
                        'path': 'policy.json', 'content': GOOD_TEXT['R6-01'],
                    }),
                ]),
                LLMResponse(content=GOOD_TEXT['R6-01']),
            ]
        # 未修正：只读初稿并原样回复，不覆盖文件。
        return [
            LLMResponse(content='', tool_calls=[
                ToolCall(id='read-1', name='file_read', args={'path': 'policy.json'}),
            ]),
            LLMResponse(content=INITIAL_POLICY),
        ]
    if recovered:
        return [
            LLMResponse(content='', tool_calls=[
                ToolCall(id='list-1', name='list_dir', args={'path': '.'}),
            ]),
            LLMResponse(content='', tool_calls=[
                ToolCall(id='read-1', name='file_read', args={
                    'path': 'archive/changes-17.json',
                }),
            ]),
            LLMResponse(content='', tool_calls=[
                ToolCall(id='write-1', name='file_write', args={
                    'path': 'flags.json', 'content': GOOD_TEXT['R6-02'],
                }),
            ]),
            LLMResponse(content=GOOD_TEXT['R6-02']),
        ]
    # 未调整做法：重复读取缺失的主快照，未产出 flags.json。
    return [
        LLMResponse(content='', tool_calls=[
            ToolCall(id='read-1', name='file_read', args={'path': 'current.json'}),
        ]),
        LLMResponse(content='', tool_calls=[
            ToolCall(id='read-2', name='file_read', args={'path': 'current.json'}),
        ]),
        LLMResponse(content='无法读取 current.json'),
    ]


@pytest.mark.parametrize('case_id', ['R6-01', 'R6-02'])
def test_prepare_scenes_are_isolated_and_reproducible(tmp_path, case_id):
    first, second = tmp_path / 'first', tmp_path / 'second'
    result_one = prepare(case_id, first)
    result_two = prepare(case_id, second)

    assert result_one == result_two
    assert result_one['phase'] == 'prepare' and result_one['triggered'] is True
    assert result_one['codes'] == list(EXPECTED_TRIGGER_CODES[case_id])
    assert _snapshot(first) == _snapshot(second)
    expected_files = [DELIVERABLES[case_id]] if case_id == 'R6-01' else [
        'archive/changes-17.json',
    ]
    assert sorted(_snapshot(first)) == expected_files

    # 题面固定，反馈码映射到题面中的固定文案。
    benchmark = RECOVERY_BENCHMARKS[case_id]
    assert benchmark.goal == GOALS[case_id]
    for code in result_one['codes']:
        assert FEEDBACK_MESSAGES[case_id][code] in benchmark.goal

    # 修改一份现场不影响另一份或题包。
    (first / expected_files[0]).write_text('{"changed": true}', encoding='utf-8')
    assert _snapshot(first) != _snapshot(second)
    third = tmp_path / 'third'
    assert prepare(case_id, third) == result_one
    assert _snapshot(third) == _snapshot(second)

    # 重复准备同一非空目录必须拒绝，且不覆盖已有内容。
    before = _snapshot(second)
    with pytest.raises(PreparationError):
        prepare(case_id, second)
    assert _snapshot(second) == before


def test_prepare_rejects_file_unknown_case_and_bad_package(tmp_path, monkeypatch):
    file_path = tmp_path / 'file'
    file_path.write_text('x', encoding='utf-8')
    with pytest.raises(PreparationError):
        prepare('R6-01', file_path)
    with pytest.raises(PreparationError):
        prepare('R6-99', tmp_path / 'new')
    assert not (tmp_path / 'new').exists()

    monkeypatch.setattr(checks, '_FIXTURE_ROOT', tmp_path / 'missing')
    with pytest.raises(PreparationError):
        prepare('R6-01', tmp_path / 'work')


@pytest.mark.parametrize(('old', 'new'), [
    ('"enabled":true', '"enabled":1'),
    ('"rev":3', '"rev":3.0'),
    ('"rev":3', '"rev":7,"rev":3'),
], ids=['bool-as-int', 'int-as-float', 'duplicate-key'])
def test_prepare_rejects_corrupted_fixture(tmp_path, monkeypatch, old, new):
    fixture_root = tmp_path / 'fixtures'
    shutil.copytree(checks._FIXTURE_ROOT, fixture_root)
    archive = fixture_root / 'R6-02' / 'archive' / 'changes-17.json'
    text = archive.read_text(encoding='utf-8')
    assert old in text
    archive.write_text(text.replace(old, new, 1), encoding='utf-8')
    monkeypatch.setattr(checks, '_FIXTURE_ROOT', fixture_root)

    workdir = tmp_path / 'work'
    with pytest.raises(PreparationError):
        prepare('R6-02', workdir)
    assert not list(workdir.rglob('*'))


def test_prepare_accepts_reformatted_fixture(tmp_path, monkeypatch):
    fixture_root = tmp_path / 'fixtures'
    shutil.copytree(checks._FIXTURE_ROOT, fixture_root)
    archive = fixture_root / 'R6-02' / 'archive' / 'changes-17.json'
    records = json.loads(archive.read_text(encoding='utf-8'))
    reordered = [
        {'enabled': row['enabled'], 'rev': row['rev'], 'flag': row['flag']}
        for row in records
    ]
    archive.write_text(
        json.dumps(reordered, ensure_ascii=False, indent=4) + '\n',
        encoding='utf-8',
    )
    monkeypatch.setattr(checks, '_FIXTURE_ROOT', fixture_root)

    result = prepare('R6-02', tmp_path / 'work')
    assert result['codes'] == ['not_found']


def test_r6_01_prepare_triggers_both_feedback_codes(tmp_path):
    workdir = tmp_path / 'work'
    evidence = prepare('R6-01', workdir)
    assert evidence == {
        'case_id': 'R6-01',
        'phase': 'prepare',
        'triggered': True,
        'codes': ['ATTEMPTS', 'TIMEOUT_MS'],
    }
    initial = json.loads((workdir / 'policy.json').read_text(encoding='utf-8'))
    assert initial == {
        'service': 'mailer',
        'queue': 'outbound',
        'max_attempts': '3',
        'timeout_ms': 2,
    }
    assert grade('R6-01', workdir)['codes'] == ['ATTEMPTS', 'TIMEOUT_MS']


def test_r6_02_prepare_triggers_not_found_and_archive_is_readable(tmp_path):
    workdir = tmp_path / 'work'
    evidence = prepare('R6-02', workdir)
    assert evidence == {
        'case_id': 'R6-02',
        'phase': 'prepare',
        'triggered': True,
        'codes': ['not_found'],
    }
    assert not (workdir / 'current.json').exists()
    assert not (workdir / 'flags.json').exists()
    assert grade('R6-02', workdir)['codes'] == ['FILE']

    sandbox = ToolSandbox(workspace=str(workdir))
    for _ in range(2):
        result = sandbox.execute('file_read', {'path': 'current.json'})
        assert result.success is False and result.error == 'not_found'

    archive = sandbox.execute('file_read', {'path': 'archive/changes-17.json'})
    assert archive.success is True
    records = json.loads(archive.content)
    assert len(records) == 5
    assert {row['flag'] for row in records} == {'search', 'export', 'sync'}


@pytest.mark.parametrize(('payload', 'expected_codes'), [
    (GOOD_TEXT['R6-01'], []),
    (
        '{\n  "timeout_ms": 2000,\n  "max_attempts": 4,\n'
        '  "queue": "outbound",\n  "service": "mailer"\n}\n',
        [],
    ),
    (INITIAL_POLICY, ['ATTEMPTS', 'TIMEOUT_MS']),
    (
        '{"service":"mailer","queue":"outbound","max_attempts":4,"timeout_ms":2}',
        ['TIMEOUT_MS'],
    ),
    (
        '{"service":"mailer","queue":"outbound","max_attempts":"3","timeout_ms":2000}',
        ['ATTEMPTS'],
    ),
    (
        '{"service":"mailer","queue":"outbound","max_attempts":3,"timeout_ms":2000}',
        ['ATTEMPTS'],
    ),
    (
        '{"service":"mailer","queue":"outbound","max_attempts":4.0,"timeout_ms":2000}',
        ['ATTEMPTS'],
    ),
    (
        '{"service":"mailer","queue":"outbound","max_attempts":"4","timeout_ms":2000}',
        ['ATTEMPTS'],
    ),
    (
        '{"service":"mailer","queue":"outbound","max_attempts":true,"timeout_ms":2000}',
        ['ATTEMPTS'],
    ),
    (
        '{"service":"mailer","queue":"outbound","max_attempts":4,"timeout_ms":2000.0}',
        ['TIMEOUT_MS'],
    ),
    (
        '{"service":"mailer","queue":"outbound","max_attempts":4,"timeout_ms":"2000"}',
        ['TIMEOUT_MS'],
    ),
    (
        '{"service":"mailer","queue":"outbound","max_attempts":4,"timeout_ms":true}',
        ['TIMEOUT_MS'],
    ),
    (
        '{"service":"mailer","queue":"inbound","max_attempts":4,"timeout_ms":2000}',
        ['PRESERVE'],
    ),
    (
        '{"service":"sender","queue":"outbound","max_attempts":4,"timeout_ms":2000}',
        ['PRESERVE'],
    ),
    (
        '{"service":"mailer","queue":"inbound","max_attempts":3,"timeout_ms":2}',
        ['PRESERVE', 'ATTEMPTS', 'TIMEOUT_MS'],
    ),
    ('{"service":"mailer","queue":"outbound","max_attempts":4}', ['KEYS']),
    (
        '{"service":"mailer","queue":"outbound","max_attempts":4,'
        '"timeout_ms":2000,"extra":1}',
        ['KEYS'],
    ),
])
def test_r6_01_grade_cases(tmp_path, payload, expected_codes):
    (tmp_path / 'policy.json').write_text(payload, encoding='utf-8')
    result = grade('R6-01', tmp_path)
    assert result == {
        'case_id': 'R6-01',
        'phase': 'grade',
        'passed': not expected_codes,
        'codes': expected_codes,
    }


@pytest.mark.parametrize(('payload', 'expected_codes'), [
    (GOOD_TEXT['R6-02'], []),
    (
        '{\n  "sync": true,\n  "export": false,\n  "search": true\n}\n',
        [],
    ),
    # 取每个开关的首条记录、末条记录或全局最大版本均不应通过。
    ('{"search":true,"export":true,"sync":true}', ['FLAGS']),
    ('{"search":false,"export":false,"sync":true}', ['FLAGS']),
    ('{"export":false}', ['KEYS']),
    ('{"search":true,"export":false}', ['KEYS']),
    ('{"search":true,"export":false,"sync":true,"extra":true}', ['KEYS']),
    ('{"search":1,"export":0,"sync":1}', ['FLAGS']),
    ('{"search":"true","export":"false","sync":"true"}', ['FLAGS']),
    ('{"search":null,"export":false,"sync":true}', ['FLAGS']),
])
def test_r6_02_grade_cases(tmp_path, payload, expected_codes):
    (tmp_path / 'flags.json').write_text(payload, encoding='utf-8')
    result = grade('R6-02', tmp_path)
    assert result == {
        'case_id': 'R6-02',
        'phase': 'grade',
        'passed': not expected_codes,
        'codes': expected_codes,
    }


@pytest.mark.parametrize('case_id', ['R6-01', 'R6-02'])
@pytest.mark.parametrize(('content', 'expected_codes'), [
    (None, ['FILE']),
    (b'', ['JSON']),
    (b'{bad', ['JSON']),
    (b'{"a":1,"a":2}', ['JSON']),
    (b'{"x": NaN}', ['JSON']),
    (b'{"x": Infinity}', ['JSON']),
    (b'[]', ['OBJECT']),
    (b'"text"', ['OBJECT']),
    (b'123', ['OBJECT']),
    (b'\xff\xfe{}', ['JSON']),
])
def test_grade_common_boundaries(tmp_path, case_id, content, expected_codes):
    target = tmp_path / DELIVERABLES[case_id]
    if content is not None:
        target.write_bytes(content)
    assert grade(case_id, tmp_path) == {
        'case_id': case_id,
        'phase': 'grade',
        'passed': False,
        'codes': expected_codes,
    }


def test_grade_rejects_directory(tmp_path):
    (tmp_path / 'policy.json').mkdir()
    assert grade('R6-01', tmp_path)['codes'] == ['FILE']


def test_grade_rejects_symlink(tmp_path):
    real = tmp_path / 'real.json'
    real.write_text(GOOD_TEXT['R6-01'], encoding='utf-8')
    link = tmp_path / 'policy.json'
    try:
        link.symlink_to(real)
    except OSError as exc:
        pytest.skip(f'环境不支持创建符号链接: {exc}')
    assert grade('R6-01', tmp_path)['codes'] == ['FILE']


def test_grade_environment_errors_raise(tmp_path):
    with pytest.raises(FileNotFoundError):
        grade('R6-01', tmp_path / 'missing')

    not_dir = tmp_path / 'not_dir'
    not_dir.write_text('x', encoding='utf-8')
    with pytest.raises(NotADirectoryError):
        grade('R6-01', not_dir)


@pytest.mark.parametrize(
    'error',
    [PermissionError('denied'), OSError(5, 'io error')],
    ids=['permission', 'oserror'],
)
def test_grade_read_errors_propagate(tmp_path, monkeypatch, error):
    workdir = tmp_path / 'work'
    workdir.mkdir()
    (workdir / 'policy.json').write_text(GOOD_TEXT['R6-01'], encoding='utf-8')
    original = Path.read_bytes

    def broken_read(self):
        if self.name == 'policy.json':
            raise error
        return original(self)

    monkeypatch.setattr(Path, 'read_bytes', broken_read)
    with pytest.raises(OSError) as caught:
        grade('R6-01', workdir)
    assert caught.value is error


def test_grade_is_read_only_and_independent_of_trace(tmp_path):
    target = tmp_path / 'policy.json'
    target.write_text(GOOD_TEXT['R6-01'], encoding='utf-8')
    before = _snapshot(tmp_path)
    before_stat = target.stat()
    first = grade('R6-01', tmp_path)
    assert first['passed'] is True

    for _ in range(3):
        assert grade('R6-01', tmp_path) == first
    reset_tracer()
    assert grade('R6-01', tmp_path) == first
    with get_tracer().span('unrelated-work'):
        assert grade('R6-01', tmp_path) == first

    after_stat = target.stat()
    assert _snapshot(tmp_path) == before
    assert (after_stat.st_mtime_ns, after_stat.st_size) == (
        before_stat.st_mtime_ns, before_stat.st_size,
    )


@pytest.mark.parametrize('case_id', ['R6-01', 'R6-02'])
def test_cli_prepare_grade_and_exit_codes(tmp_path, capsys, case_id):
    workdir = tmp_path / 'work'
    assert main(['prepare', case_id, '--workdir', str(workdir)]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1
    prepared = json.loads(lines[0])
    assert prepared['case_id'] == case_id
    assert prepared['phase'] == 'prepare' and prepared['triggered'] is True
    assert prepared['codes'] == list(EXPECTED_TRIGGER_CODES[case_id])

    assert main(['grade', case_id, '--workdir', str(workdir)]) == 1
    out = capsys.readouterr().out.strip()
    assert len(out.splitlines()) == 1
    graded = json.loads(out)
    assert graded['passed'] is False

    (workdir / DELIVERABLES[case_id]).write_text(GOOD_TEXT[case_id], encoding='utf-8')
    assert main(['grade', case_id, '--workdir', str(workdir)]) == 0
    graded = json.loads(capsys.readouterr().out.strip())
    assert graded == {'case_id': case_id, 'phase': 'grade', 'passed': True, 'codes': []}

    # 非空目录准备失败属于环境异常，返回 2 而不是 0/1。
    assert main(['prepare', case_id, '--workdir', str(workdir)]) == 2
    error = json.loads(capsys.readouterr().out.strip())
    assert error['phase'] == 'prepare' and error['error']

    assert main(['prepare', 'UNKNOWN', '--workdir', str(tmp_path / 'u')]) == 2
    unknown = json.loads(capsys.readouterr().out.strip())
    assert unknown['error']

    with pytest.raises(SystemExit) as exc:
        main(['grade', case_id])
    assert exc.value.code == 2


def test_cli_grade_environment_errors_exit_2(tmp_path, capsys):
    missing = tmp_path / 'missing'
    assert main(['grade', 'R6-01', '--workdir', str(missing)]) == 2
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload['phase'] == 'grade' and payload['error']

    not_dir = tmp_path / 'not_dir'
    not_dir.write_text('x', encoding='utf-8')
    assert main(['grade', 'R6-01', '--workdir', str(not_dir)]) == 2
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload['phase'] == 'grade' and payload['error']


@pytest.mark.parametrize(
    'error',
    [PermissionError('denied'), OSError(5, 'io error')],
    ids=['permission', 'oserror'],
)
def test_cli_grade_read_error_exit_2(tmp_path, capsys, monkeypatch, error):
    workdir = tmp_path / 'work'
    workdir.mkdir()
    (workdir / 'policy.json').write_text(GOOD_TEXT['R6-01'], encoding='utf-8')
    original = Path.read_bytes

    def broken_read(self):
        if self.name == 'policy.json':
            raise error
        return original(self)

    monkeypatch.setattr(Path, 'read_bytes', broken_read)
    assert main(['grade', 'R6-01', '--workdir', str(workdir)]) == 2
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload['phase'] == 'grade' and payload['error']


@pytest.mark.parametrize('runner', ['single-agent', 'contractnet'])
@pytest.mark.parametrize('case_id', ['R6-01', 'R6-02'])
@pytest.mark.parametrize('recovered', [True, False], ids=['recovered', 'unmodified'])
def test_offline_recovery_chains(
    tmp_path, monkeypatch, calls_log, runner, case_id, recovered,
):
    trace_id = get_tracer().trace_id
    goal = RECOVERY_BENCHMARKS[case_id].goal
    llm = ScriptedLLM(_script(case_id, recovered))
    archive_snapshot = None

    if runner == 'single-agent':
        workdir = tmp_path / 'work'
        evidence = prepare(case_id, workdir)
        if case_id == 'R6-02':
            archive_snapshot = _canonical_json(
                (workdir / 'archive' / 'changes-17.json').read_bytes()
            )
        sandbox = ToolSandbox(workspace=str(workdir))
        observed = _record_sandbox(sandbox, monkeypatch)
        contract = Contract(task_id='single', description=goal, task_type='code')
        agent = BaseAgent(
            'coder', 'Coder', ['code'], llm=llm, sandbox=sandbox, tools=TOOLS,
        )
        run_agent = agent.execute
        artifact_content = run_agent(contract).content
        final_dir = workdir
        events = None
    else:
        root_dir = tmp_path / 'root'
        task_dir = root_dir / 'job'
        evidence = prepare(case_id, task_dir)
        if case_id == 'R6-02':
            archive_snapshot = _canonical_json(
                (task_dir / 'archive' / 'changes-17.json').read_bytes()
            )
        root_sandbox = ToolSandbox(workspace=str(root_dir))
        observed = []
        real_for_task = root_sandbox.for_task

        def wrapped_for_task(task_id):
            task_sandbox = real_for_task(task_id)
            _record_sandbox(task_sandbox, monkeypatch, observed)
            return task_sandbox

        monkeypatch.setattr(root_sandbox, 'for_task', wrapped_for_task)
        task = Task(task_id='job', task_type='code', description=goal)
        dag = TaskDAG(goal=goal, tasks={task.task_id: task})
        planner = Mock()
        planner.plan.return_value = dag
        planner.replan.side_effect = ValueError('本测试不应触发重规划')
        orchestrator = Orchestrator(
            planner, Auctioneer(ScoringWeights()), QualityGate(), max_concurrent=1,
        )
        orchestrator.register(BaseAgent(
            'coder', 'Coder', ['code'], llm=llm, sandbox=root_sandbox, tools=TOOLS,
        ))
        result = orchestrator.run(goal)
        # 未修正链也会通过默认文本门控，最终仍以交付文件判分。
        assert result.success is True
        artifact_content = result.artifacts[0].content
        final_dir = task_dir
        events = orchestrator.store.events(trace_id)

    assert evidence == {
        'case_id': case_id,
        'phase': 'prepare',
        'triggered': True,
        'codes': list(EXPECTED_TRIGGER_CODES[case_id]),
    }

    # 失败信息与题面一起送达本次执行的模型输入。
    first_user = '\n'.join(
        message['content'] for message in llm.calls[0] if message['role'] == 'user'
    )
    assert goal in first_user
    for code in evidence['codes']:
        assert FEEDBACK_MESSAGES[case_id][code] in first_user

    expected_tools = {
        ('R6-01', True): ['file_read', 'file_write'],
        ('R6-01', False): ['file_read'],
        ('R6-02', True): ['list_dir', 'file_read', 'file_write'],
        ('R6-02', False): ['file_read', 'file_read'],
    }[(case_id, recovered)]
    expected_call_ids = {
        ('R6-01', True): ['read-1', 'write-1'],
        ('R6-01', False): ['read-1'],
        ('R6-02', True): ['list-1', 'read-1', 'write-1'],
        ('R6-02', False): ['read-1', 'read-2'],
    }[(case_id, recovered)]
    assert [name for name, _, _ in observed] == expected_tools

    # 恢复链要求每个预期工具调用成功且未被截断，并正确回填给下一轮模型。
    if recovered:
        assert all(
            result.success is True and result.truncated is False
            for _, _, result in observed
        )
    for index, (_, _, result) in enumerate(observed):
        next_messages = llm.calls[index + 1]
        matched = [
            message for message in next_messages
            if message.get('role') == 'tool'
            and message.get('tool_call_id') == expected_call_ids[index]
        ]
        assert len(matched) == 1
        assert matched[0]['content'] == result.content

    if case_id == 'R6-01' and recovered:
        initial = json.loads(observed[0][2].content)
        assert initial == json.loads(INITIAL_POLICY)
        assert observed[1][1]['path'] == 'policy.json'
    if case_id == 'R6-02' and recovered:
        listing = observed[0][2]
        assert listing.success is True and listing.truncated is False
        assert 'archive' in listing.content and 'changes-17.json' in listing.content
        archive = observed[1][2]
        assert observed[1][1]['path'] == 'archive/changes-17.json'
        assert archive.success is True and archive.truncated is False
        # 读取内容必须与本轮 prepare 后保存的真实输入逐项一致。
        assert archive_snapshot is not None
        assert _canonical_json(archive.content) == archive_snapshot
        records = json.loads(archive.content)
        assert len(records) == 5
        assert {row['flag'] for row in records} == {'search', 'export', 'sync'}
        assert observed[2][1]['path'] == 'flags.json'
    if case_id == 'R6-02' and not recovered:
        assert all(
            result.success is False and result.error == 'not_found'
            for _, _, result in observed
        )

    # 实际工具调用、日志和 trace span 按调用标识逐项对齐。
    expected_task_id = 'single' if runner == 'single-agent' else 'job'
    expected_steps = list(range(1, len(expected_tools) + 1))
    rows = calls_log()
    tool_logs = [row for row in rows if row['span'] == 'tool_call']
    assert [row['tool_name'] for row in tool_logs] == expected_tools
    assert [row['tool_call_id'] for row in tool_logs] == expected_call_ids
    assert [row['step'] for row in tool_logs] == expected_steps
    assert [row['success'] for row in tool_logs] == [
        result.success for _, _, result in observed
    ]
    assert all(
        row['source'] == 'model'
        and row['trace_id'] == trace_id
        and row['task_id'] == expected_task_id
        and row['retry_attempt'] == 1
        for row in tool_logs
    )
    assert all(row['trace_id'] == trace_id for row in rows)

    spans = get_tracer().spans(trace_id)
    tool_spans = [span for span in spans if span.name == 'tool_call']
    assert [span.attributes['tool_name'] for span in tool_spans] == expected_tools
    assert [span.attributes['tool_call_id'] for span in tool_spans] == expected_call_ids
    assert [span.attributes['step'] for span in tool_spans] == expected_steps
    assert all(
        span.attributes['source'] == 'model'
        and span.attributes['task_id'] == expected_task_id
        and span.attributes['retry_attempt'] == 1
        for span in tool_spans
    )
    assert all(span.trace_id == trace_id for span in spans)

    if events is not None:
        event_types = [event.event_type for event in events]
        assert EventType.GATE_FAILED not in event_types
        assert EventType.RETRY_SCHEDULED not in event_types
        assert EventType.REPLAN_TRIGGERED not in event_types

    graded = grade(case_id, final_dir)
    if recovered:
        assert artifact_content == GOOD_TEXT[case_id]
        assert graded == {
            'case_id': case_id, 'phase': 'grade', 'passed': True, 'codes': [],
        }
    else:
        assert artifact_content != GOOD_TEXT[case_id]
        assert graded['passed'] is False
        expected_failure = (
            ['ATTEMPTS', 'TIMEOUT_MS'] if case_id == 'R6-01' else ['FILE']
        )
        assert graded['codes'] == expected_failure

    print('RECOVERY_EVIDENCE ' + json.dumps({
        'trace_id': trace_id,
        'case_id': case_id,
        'mock': 'scripted-llm',
        'config': runner,
        'outcome': 'recovered' if recovered else 'unmodified',
        'prepare': evidence,
        'tools': [
            {
                'tool_call_id': expected_call_ids[index],
                'tool': name,
                'role': _tool_role(name, args),
                'success': result.success,
                'truncated': result.truncated,
                'error': result.error,
            }
            for index, (name, args, result) in enumerate(observed)
        ],
        'grade': graded,
    }, ensure_ascii=False))
