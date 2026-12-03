'''装配入口测试：默认假实现，显式开启时接真实 LLM。'''

from __future__ import annotations

import logging
from types import SimpleNamespace

from click.testing import CliRunner

from contractnet import cli
from contractnet.core.types import RunResult


class FakeGateway:
    instances: list['FakeGateway'] = []

    def __init__(self, **kwargs) -> None:
        self.api_key = 'test-key'
        self.base_url = 'https://opencode.ai/inference/go/openai/v1'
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


def test_run_offline_prints_mode():
    result = CliRunner().invoke(
        cli.main, ['run', '--offline', '写一个 hello world']
    )

    assert result.exit_code == 0
    assert '模式：离线假实现（--offline）' in result.output


def test_run_prints_fallback_mode(monkeypatch):
    class FakeOrch:
        planner = SimpleNamespace(llm=None)

        def run(self, goal):
            return RunResult(goal=goal, success=True)

    monkeypatch.setattr(cli, 'build_orchestrator', lambda use_llm: FakeOrch())

    result = CliRunner().invoke(cli.main, ['run', 'x'])

    assert result.exit_code == 0
    assert '模式：降级假实现（配置不全）' in result.output
