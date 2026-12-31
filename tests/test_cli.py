'''装配入口测试：默认假实现，显式开启时接真实 LLM。'''

from __future__ import annotations

import json
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import click
import pytest
from click.testing import CliRunner

from contractnet import cli
from contractnet.core.types import Artifact, RunResult
from contractnet.memory.store import StateStore
from contractnet.observability import Tracer


class FakeGateway:
    instances: list['FakeGateway'] = []

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        self.api_key = kwargs.get('api_key') or 'test-key'
        self.base_url = kwargs.get('base_url') or 'https://opencode.ai/inference/go/openai/v1'
        self.model = kwargs.get('model') or 'fake-model'
        self.module = kwargs.get('module', 'default')
        self.session_id = 'fake-session'
        FakeGateway.instances.append(self)


def _clear_llm_env(monkeypatch) -> None:
    for key in (
        'CONTRACTNET_API_KEY',
        'CONTRACTNET_BASE_URL',
        'CONTRACTNET_MODEL',
        'CONTRACTNET_JUDGE_MODEL',
        'CONTRACTNET_JUDGE_API_KEY',
        'CONTRACTNET_JUDGE_BASE_URL',
        'CONTRACTNET_SESSION_ID',
    ):
        monkeypatch.delenv(key, raising=False)


def test_default_build_keeps_fake_implementation(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _clear_llm_env(monkeypatch)

    orch = cli.build_orchestrator()

    assert orch.planner.llm is None
    assert orch.quality_gate.judge is None
    assert all(agent.llm is None for agent in orch._agents)
    assert all(agent.memory is None for agent in orch._agents)
    assert not (tmp_path / 'workspace').exists()


def test_real_build_wires_llm_sandbox_and_memory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    FakeGateway.instances.clear()
    monkeypatch.setattr(cli, 'LLMGateway', FakeGateway)

    orch = cli.build_orchestrator(use_llm=True)

    assert len(FakeGateway.instances) == 3
    planner_llm, agent_llm, judge_llm = FakeGateway.instances
    assert orch.planner.llm is planner_llm
    assert orch.quality_gate.judge is judge_llm
    assert all(agent.llm is agent_llm for agent in orch._agents)
    assert all(agent.sandbox is not None for agent in orch._agents)
    assert len({id(agent.memory) for agent in orch._agents}) == len(orch._agents)
    assert (tmp_path / 'workspace').exists()


def test_real_build_falls_back_when_config_is_incomplete(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _clear_llm_env(monkeypatch)

    orch = cli.build_orchestrator(use_llm=True)

    assert orch.planner.llm is None
    assert orch.quality_gate.judge is None
    assert all(agent.llm is None for agent in orch._agents)


def test_real_build_warns_missing_judge_and_logs_cost(tmp_path, monkeypatch, caplog):
    monkeypatch.chdir(tmp_path)
    _clear_llm_env(monkeypatch)
    FakeGateway.instances.clear()
    monkeypatch.setattr(cli, 'LLMGateway', FakeGateway)

    with caplog.at_level(logging.INFO):
        cli.build_orchestrator(use_llm=True)

    assert 'CONTRACTNET_JUDGE_MODEL' in caplog.text
    assert '本次将调用真实 LLM' in caplog.text


def test_real_build_judge_can_use_its_own_key_and_endpoint(tmp_path, monkeypatch):
    '''裁判可以连到与执行不同的服务商：CONTRACTNET_JUDGE_API_KEY / _BASE_URL 独立于执行侧。'''
    monkeypatch.chdir(tmp_path)
    _clear_llm_env(monkeypatch)
    FakeGateway.instances.clear()
    monkeypatch.setattr(cli, 'LLMGateway', FakeGateway)
    monkeypatch.setenv('CONTRACTNET_JUDGE_MODEL', 'deepseek-chat')
    monkeypatch.setenv('CONTRACTNET_JUDGE_API_KEY', 'judge-key-for-test')
    monkeypatch.setenv('CONTRACTNET_JUDGE_BASE_URL', 'https://api.deepseek.com/v1')

    cli.build_orchestrator(use_llm=True)

    planner, agent, judge = FakeGateway.instances
    assert judge.kwargs['model'] == 'deepseek-chat'
    assert judge.kwargs['api_key'] == 'judge-key-for-test'
    assert judge.kwargs['base_url'] == 'https://api.deepseek.com/v1'
    assert planner.kwargs.get('api_key') is None, '执行侧不受裁判 key 影响'
    assert agent.kwargs.get('base_url') is None, '执行侧不受裁判 base_url 影响'


def test_real_build_judge_key_optional_falls_back_to_executor(tmp_path, monkeypatch):
    '''只给了 CONTRACTNET_JUDGE_MODEL 时，api_key / base_url 传 None，由网关回落到执行侧。'''
    monkeypatch.chdir(tmp_path)
    _clear_llm_env(monkeypatch)
    FakeGateway.instances.clear()
    monkeypatch.setattr(cli, 'LLMGateway', FakeGateway)
    monkeypatch.setenv('CONTRACTNET_JUDGE_MODEL', 'some-other-model')

    cli.build_orchestrator(use_llm=True)

    judge = FakeGateway.instances[2]
    assert judge.kwargs.get('api_key') is None
    assert judge.kwargs.get('base_url') is None


def test_run_offline_prints_mode(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        cli.main, ['run', '--offline', '写一个 hello world']
    )

    assert result.exit_code == 0
    assert '模式：离线假实现（--offline）' in result.output
    assert not list(tmp_path.iterdir())


@pytest.fixture
def export_root():
    # Windows 沙箱里的 pytest 临时路径本身可达 230 字符，给任务文件名留出空间。
    with TemporaryDirectory() as tmp:
        yield Path(tmp)


def test_out_creates_a_directory_per_trace(export_root):
    runner = CliRunner()
    out = export_root / '输出 目录' / 'results'
    previous = set()
    for goal in ('写一个 hello world', '实现二分查找'):
        run = runner.invoke(cli.main, ['run', '--offline', '--out', str(out), goal])
        assert run.exit_code == 0, run.output
        current = set(out.iterdir())
        assert previous < current
        directory, = current - previous
        previous = current
        manifest = json.loads((directory / 'manifest.json').read_text(encoding='utf-8'))
        assert manifest['trace_id'] == directory.name
        assert f'[{directory.name}]' in run.output
        assert str(directory) in run.output
        assert manifest['success'] is True
        assert len(manifest['artifacts']) == 4
        events = StateStore().load_events(directory / 'events.jsonl')
        spans = Tracer.load_spans(directory / 'spans.jsonl')
        assert {event.trace_id for event in events} == {directory.name}
        assert {span.trace_id for span in spans} == {directory.name}
        for entry in manifest['artifacts']:
            assert entry['filename'].startswith(entry['task_id'] + '.')
            assert (directory / entry['filename']).read_bytes()


def test_out_uses_returned_artifacts_and_keeps_original_types(export_root, monkeypatch):
    extensions = {'code': '.py', 'data': '.json', 'report': '.md', 'text': '.txt', '其他': '.txt'}
    artifacts = [
        Artifact(
            task_id=f'task_{i}', content=f'原始内容 {i}\n第二行\r\n', artifact_type=kind,
            file_path='../不应创建.py',
        )
        for i, kind in enumerate(extensions)
    ]
    # 部分失败时，导出仍使用 RunResult 中的成果物。
    result = RunResult(goal='测试', success=False, artifacts=artifacts)
    orch = SimpleNamespace(run=lambda goal: result, store=StateStore())
    monkeypatch.setattr(cli, 'build_orchestrator', lambda use_llm: orch)
    run = CliRunner().invoke(cli.main, ['run', '--offline', '--out', str(export_root), result.goal])

    assert run.exit_code == 0, run.output
    directory, = export_root.iterdir()
    manifest = json.loads((directory / 'manifest.json').read_text(encoding='utf-8'))
    assert manifest['success'] is False
    assert (directory / 'events.jsonl').read_bytes() == b''
    assert (directory / 'spans.jsonl').read_bytes() == b''
    for art, entry in zip(artifacts, manifest['artifacts'], strict=True):
        filename = art.task_id + extensions[art.artifact_type]
        assert entry['filename'] == filename
        assert entry['artifact_type'] == art.artifact_type
        assert entry['artifact_id'] == art.artifact_id
        assert entry['quality'] is None
        assert (directory / filename).read_bytes() == art.content.encode('utf-8')


@pytest.mark.parametrize('bad_id', ['../outside', r'..\outside', 'task_1', 'manifest'])
def test_out_rejects_invalid_or_colliding_names_without_partial_export(export_root, bad_id):
    result = RunResult(goal='测试', artifacts=[
        Artifact(task_id='task_1', artifact_type='data'),
        Artifact(task_id=bad_id, artifact_type='data'),
    ])
    with pytest.raises(click.ClickException):
        cli._export_artifacts(export_root, result, store=StateStore(), tracer=Tracer())
    assert not list(export_root.iterdir())


def test_out_never_overwrites_existing_runs(export_root):
    store, tracer = StateStore(), Tracer()
    directory = cli._export_artifacts(export_root, RunResult(goal='空任务'), store=store, tracer=tracer)
    original = {path.name: path.read_bytes() for path in directory.iterdir()}
    assert json.loads(original['manifest.json'])['artifacts'] == []
    with pytest.raises(click.ClickException, match='拒绝覆盖'):
        result = RunResult(goal='新任务', success=True)
        cli._export_artifacts(export_root, result, store=store, tracer=tracer)
    assert {path.name: path.read_bytes() for path in directory.iterdir()} == original


@pytest.mark.parametrize(('exporter', 'method'), [(StateStore, 'save_events'), (Tracer, 'save_spans')])
def test_out_keeps_a_failed_trace_export_unpublished(export_root, monkeypatch, exporter, method):
    def fail(*args, **kwargs):
        raise OSError(f'{method} failed')

    monkeypatch.setattr(exporter, method, fail)
    run = CliRunner().invoke(cli.main, ['run', '--offline', '--out', str(export_root), '目标'])

    assert run.exit_code == 1
    assert f'{method} failed' in run.output
    assert list(export_root.iterdir()) == []


def test_out_rejects_file_before_running(export_root):
    path = export_root / 'existing.txt'
    path.write_bytes(b'original')
    run = CliRunner().invoke(cli.main, ['run', '--offline', '--out', str(path), '目标'])
    assert run.exit_code == 2
    assert '--out' in run.output
    assert 'task.run' not in run.output
    assert path.read_bytes() == b'original'


def test_run_prints_fallback_mode(monkeypatch):
    class FakeOrch:
        planner = SimpleNamespace(llm=None)

        def run(self, goal):
            return RunResult(goal=goal, success=True)

    monkeypatch.setattr(cli, 'build_orchestrator', lambda use_llm: FakeOrch())

    result = CliRunner().invoke(cli.main, ['run', 'x'])

    assert result.exit_code == 0
    assert '模式：降级假实现（配置不全）' in result.output


# ──────────────────────────────────────────────
# 评分权重配错时：零成本路径不受影响，真实路径给人话
# ──────────────────────────────────────────────
def _set_invalid_weights(monkeypatch) -> None:
    '''0.2 + 0.6 + 0.3 = 1.1 —— 「调参忘了和为 1」的典型手误。'''
    monkeypatch.setenv('CONTRACTNET_W_CAPABILITY', '0.2')
    monkeypatch.setenv('CONTRACTNET_W_COST', '0.6')
    monkeypatch.setenv('CONTRACTNET_W_CONFIDENCE', '0.3')


def test_offline_build_uses_default_weights_when_env_is_broken(tmp_path, monkeypatch):
    '''--offline 不该读 .env 权重，否则配置一错连演示都跑不起来。'''
    monkeypatch.chdir(tmp_path)
    _set_invalid_weights(monkeypatch)

    orch = cli.build_orchestrator(use_llm=False)

    assert (orch.auctioneer.weights.capability, orch.auctioneer.weights.cost) == (0.5, 0.2)


def test_info_command_survives_invalid_weights(tmp_path, monkeypatch):
    '''info 跟评分权重毫无关系，不该被配错挡住。'''
    monkeypatch.chdir(tmp_path)
    _set_invalid_weights(monkeypatch)

    result = CliRunner().invoke(cli.main, ['info'])

    assert result.exit_code == 0
    assert 'agent_coder' in result.output


def test_run_offline_survives_invalid_weights(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _set_invalid_weights(monkeypatch)

    result = CliRunner().invoke(cli.main, ['run', '--offline', '写一个 hello world'])

    assert result.exit_code == 0
    assert '模式：离线假实现' in result.output


def test_real_mode_reports_human_error_instead_of_traceback(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _clear_llm_env(monkeypatch)
    _set_invalid_weights(monkeypatch)

    result = CliRunner().invoke(cli.main, ['run', '写点什么'])

    combined = result.output + result.stderr
    assert result.exit_code == 1
    assert '配置错误' in combined
    assert 'CONTRACTNET_W_' in combined
    assert 'Traceback' not in combined, '不该把 pydantic 堆栈甩给用户'


def test_non_numeric_weight_reports_variable_name(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv('CONTRACTNET_W_COST', 'abc')

    result = CliRunner().invoke(cli.main, ['run', '写点什么'])

    combined = result.output + result.stderr
    assert result.exit_code == 1
    assert 'CONTRACTNET_W_COST' in combined
