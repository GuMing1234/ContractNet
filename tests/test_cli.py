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
