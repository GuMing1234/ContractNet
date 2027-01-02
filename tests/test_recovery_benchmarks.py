"""R6-01 恢复题的准备、判分边界与离线恢复链测试。"""
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from contractnet.config import ScoringWeights
from contractnet.core.agent import BaseAgent
from contractnet.core.auctioneer import Auctioneer
from contractnet.core.orchestrator import Orchestrator
from contractnet.core.quality_gate import QualityGate
from contractnet.core.types import Contract, EventType, LLMResponse, Task, TaskDAG, ToolCall
from contractnet.observability import get_tracer, reset_tracer
from contractnet.tools.sandbox import ToolSandbox
from eval.benchmarks import recovery
from eval.benchmarks.recovery import EXPECTED_TRIGGER_CODES, FEEDBACK_MESSAGES, checks
from eval.benchmarks.recovery.__main__ import main
from eval.benchmarks.recovery.checks import PreparationError, grade, prepare

INITIAL = '{"service":"mailer","queue":"outbound","max_attempts":"3","timeout_ms":2}'
GOOD = '{"service":"mailer","queue":"outbound","max_attempts":4,"timeout_ms":2000}'
TOOLS = ['list_dir', 'file_read', 'file_write']
TRIGGER = list(EXPECTED_TRIGGER_CODES)
@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    monkeypatch.delenv('CONTRACTNET_TOKENIZER_PATH', raising=False)
    reset_tracer()
    yield
    reset_tracer()
class ScriptedLLM:
    model = 'scripted-mock'
    def __init__(self, responses):
        self._responses, self.calls = list(responses), []
    def chat(self, messages, tools=None):
        self.calls.append([dict(m) for m in messages])
        return self._responses.pop(0)
def _call(key, name, **args):
    return LLMResponse(content='', tool_calls=[ToolCall(id=key, name=name, args=args)])
def _script(recovered):
    read = _call('read-1', 'file_read', path='policy.json')
    if not recovered:
        return [read, LLMResponse(content=INITIAL)]
    return [read, _call('write-1', 'file_write', path='policy.json', content=GOOD),
            LLMResponse(content=GOOD)]
def _record(sandbox, monkeypatch, observed=None):
    observed = [] if observed is None else observed
    real = sandbox.execute
    def record(tool_name, args):
        result = real(tool_name, args)
        observed.append((tool_name, dict(args), result))
        return result
    monkeypatch.setattr(sandbox, 'execute', record)
    return observed
def _policy(**overrides):
    return json.dumps({'service': 'mailer', 'queue': 'outbound', 'max_attempts': 4,
                       'timeout_ms': 2000, **overrides})
@pytest.mark.parametrize('runner', ['single-agent', 'contractnet'])
@pytest.mark.parametrize('recovered', [True, False], ids=['recovered', 'unmodified'])
def test_offline_recovery_chains(tmp_path, monkeypatch, caplog, runner, recovered):
    goal = recovery.RECOVERY_BENCHMARKS['R6-01'].goal
    caplog.set_level('INFO', logger='contractnet.core.agent')
    trace_id, llm = get_tracer().trace_id, ScriptedLLM(_script(recovered))
    final_dir = tmp_path / ('work' if runner == 'single-agent' else 'root/job')
    evidence = prepare('R6-01', final_dir)
    initial_text = (final_dir / 'policy.json').read_bytes().decode('utf-8')
    if runner == 'single-agent':
        sandbox = ToolSandbox(workspace=str(final_dir))
        observed = _record(sandbox, monkeypatch)
        agent = BaseAgent('coder', 'Coder', ['code'], llm=llm, sandbox=sandbox, tools=TOOLS)
        run_agent = agent.execute
        artifact = run_agent(Contract(task_id='single', description=goal)).content
        task_id, events = 'single', []
    else:
        root_sandbox = ToolSandbox(workspace=str(final_dir.parent))
        observed, real_for_task = [], root_sandbox.for_task
        def wrapped(tid):
            task_sandbox = real_for_task(tid)
            _record(task_sandbox, monkeypatch, observed)
            return task_sandbox
        monkeypatch.setattr(root_sandbox, 'for_task', wrapped)
        task = Task(task_id='job', task_type='code', description=goal)
        planner = Mock()
        planner.plan.return_value = TaskDAG(goal=goal, tasks={'job': task})
        planner.replan.side_effect = ValueError('不应触发重规划')
        orch = Orchestrator(planner, Auctioneer(ScoringWeights()), QualityGate(),
                            max_concurrent=1)
        orch.register(BaseAgent('coder', 'Coder', ['code'], llm=llm,
                                sandbox=root_sandbox, tools=TOOLS))
        result = orch.run(goal)
        artifact, task_id = result.artifacts[0].content, 'job'
        events = orch.store.events(trace_id)
        assert result.success is True
    assert evidence == {'case_id': 'R6-01', 'phase': 'prepare', 'triggered': True,
                        'codes': TRIGGER}
    first_user = '\n'.join(m['content'] for m in llm.calls[0] if m['role'] == 'user')
    assert goal in first_user and all(m in first_user for m in FEEDBACK_MESSAGES.values())
    pairs = [('file_read', 'read-1'), ('file_write', 'write-1')][:2 if recovered else 1]
    tools, ids = zip(*pairs, strict=False)
    assert [name for name, _, _ in observed] == list(tools)
    first = observed[0][2]
    assert first.success is True and first.truncated is False and first.content == initial_text
    if recovered:
        assert all(r.success is True and r.truncated is False for _, _, r in observed)
    for i, (_, _, tool_result) in enumerate(observed):
        matched = [m for m in llm.calls[i + 1] if m.get('role') == 'tool'
                   and m.get('tool_call_id') == ids[i]]
        assert [m['content'] for m in matched] == [tool_result.content]
    rows = [json.loads(m.removeprefix('agent_call ')) for m in caplog.messages
            if m.startswith('agent_call ')]
    tool_logs = [r for r in rows if r['span'] == 'tool_call']
    spans = get_tracer().spans(trace_id)
    tool_spans = [s.attributes for s in spans if s.name == 'tool_call']
    for group in (tool_logs, tool_spans):
        got = [(a['tool_name'], a['tool_call_id'], a['step']) for a in group]
        assert got == list(zip(tools, ids, range(1, len(tools) + 1), strict=False))
        assert all(a['source'] == 'model' and a['task_id'] == task_id
                   and a['retry_attempt'] == 1 for a in group)
    assert [r['success'] for r in tool_logs] == [r.success for _, _, r in observed]
    assert all(r['trace_id'] == trace_id for r in rows)
    assert all(s.trace_id == trace_id for s in spans)
    assert not {e.event_type for e in events} & {
        EventType.GATE_FAILED, EventType.RETRY_SCHEDULED, EventType.REPLAN_TRIGGERED}
    graded = grade('R6-01', final_dir)
    assert graded == {'case_id': 'R6-01', 'phase': 'grade', 'passed': recovered,
                      'codes': [] if recovered else TRIGGER}
    assert (artifact == GOOD) is recovered
    print('RECOVERY_EVIDENCE ' + json.dumps({
        'case_id': 'R6-01', 'config': runner, 'mock': 'scripted-llm', 'trace_id': trace_id,
        'trigger_codes': evidence['codes'], 'grade_codes': graded['codes'],
        'tools': [{'tool_call_id': ids[i], 'tool': name, 'success': r.success,
                   'truncated': r.truncated} for i, (name, _, r) in enumerate(observed)]},
        ensure_ascii=False))
@pytest.mark.parametrize(('payload', 'codes'), [
    (GOOD, []), (INITIAL, TRIGGER), (_policy(timeout_ms=2), ['TIMEOUT_MS']),
    (_policy(max_attempts=3), ['ATTEMPTS']), (_policy(max_attempts=4.0), ['ATTEMPTS']),
    (_policy(max_attempts='4'), ['ATTEMPTS']), (_policy(max_attempts=False), ['ATTEMPTS']),
    (_policy(timeout_ms=2000.0), ['TIMEOUT_MS']), (_policy(queue='inbound'), ['PRESERVE']),
    ('{"service":"mailer"}', ['KEYS']), (b'', ['JSON']), (b'{bad', ['JSON']),
    (b'{"a":1,"a":2}', ['JSON']), (b'{"x": NaN}', ['JSON']),
    (b'{"x": Infinity}', ['JSON']), (b'[]', ['OBJECT']),
    ('__dir__', ['FILE']), ('__symlink__', ['FILE']), (None, ['FILE']),
])
def test_grade_cases(tmp_path, payload, codes):
    target = tmp_path / 'policy.json'
    if payload == '__dir__':
        target.mkdir()
    elif payload == '__symlink__':
        (tmp_path / 'real').write_text(GOOD, encoding='utf-8')
        target.symlink_to(tmp_path / 'real')
    elif payload is not None:
        (target.write_bytes if isinstance(payload, bytes) else target.write_text)(payload)
    assert grade('R6-01', tmp_path) == {
        'case_id': 'R6-01', 'phase': 'grade', 'passed': not codes, 'codes': codes}
def test_prepare_fixture_and_workdir_guards(tmp_path, monkeypatch):
    root, bad = tmp_path / 'fixtures', tmp_path / 'bad'
    fixture = root / 'R6-01' / 'policy.json'
    fixture.parent.mkdir(parents=True)
    fixture.write_text(json.dumps(json.loads(INITIAL), indent=2, sort_keys=True))
    monkeypatch.setattr(checks, '_FIXTURE_ROOT', root)
    assert prepare('R6-01', tmp_path / 'ok')['codes'] == TRIGGER
    corruptions = [_policy(max_attempts=3, timeout_ms=2),
                   GOOD.replace('"max_attempts":4', '"max_attempts":4,"max_attempts":4')]
    for corrupt in corruptions:
        fixture.write_text(corrupt)
        with pytest.raises(PreparationError):
            prepare('R6-01', bad)
    assert not list(bad.iterdir())
    fixture.unlink()
    with pytest.raises(PreparationError):
        prepare('R6-01', bad)
    file_workdir = tmp_path / 'file'
    file_workdir.write_text('x')
    with pytest.raises(PreparationError):
        prepare('R6-01', file_workdir)
def test_cli_and_environment_errors(tmp_path, monkeypatch, capsys):
    work = tmp_path / 'work'
    assert main(['prepare', 'R6-01', '--workdir', str(work)]) == 0
    assert json.loads(capsys.readouterr().out.strip()) == {
        'case_id': 'R6-01', 'phase': 'prepare', 'triggered': True, 'codes': TRIGGER}
    assert main(['grade', 'R6-01', '--workdir', str(work)]) == 1
    assert json.loads(capsys.readouterr().out.strip())['codes'] == TRIGGER
    (work / 'policy.json').write_text(GOOD, encoding='utf-8')
    assert main(['grade', 'R6-01', '--workdir', str(work)]) == 0
    assert json.loads(capsys.readouterr().out.strip())['passed'] is True
    for argv in (['prepare', 'R6-01', '--workdir', str(work)],
                 ['prepare', 'R6-99', '--workdir', str(tmp_path / 'u')],
                 ['grade', 'R6-01', '--workdir', str(tmp_path / 'missing')]):
        assert main(argv) == 2
        out = capsys.readouterr().out.strip()
        assert len(out.splitlines()) == 1 and json.loads(out)['error']
    before = (work / 'policy.json').read_bytes()
    with get_tracer().span('other'):
        assert grade('R6-01', work)['passed'] is True
    capsys.readouterr()
    assert (work / 'policy.json').read_bytes() == before
    not_dir = tmp_path / 'file'
    not_dir.write_text('x', encoding='utf-8')
    for path, error in ((tmp_path / 'missing', FileNotFoundError),
                        (not_dir, NotADirectoryError)):
        with pytest.raises(error):
            grade('R6-01', path)
    monkeypatch.setattr(Path, 'read_bytes', Mock(side_effect=PermissionError('denied')))
    assert main(['grade', 'R6-01', '--workdir', str(work)]) == 2
    assert json.loads(capsys.readouterr().out.strip())['phase'] == 'grade'
