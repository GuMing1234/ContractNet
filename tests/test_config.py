'''配置模块：评分权重的读取与校验（W4 3.4 收口）。

测的是三件事：
1. 默认值就是 §5.2 的 0.5 / 0.2 / 0.3；
2. 环境变量能真的改变评分结果，而不只是改变一个属性；
3. 配错了（非数字 / 越界 / 和不为一）必须报错——静默回退默认值等于配置在说谎。
'''

from __future__ import annotations

from pathlib import Path

import pytest

from contractnet.config import (
    ENV_W_CAPABILITY,
    ENV_W_CONFIDENCE,
    ENV_W_COST,
    ScoringWeights,
    load_scoring_weights,
)
from contractnet.core.agent import BaseAgent
from contractnet.core.auctioneer import Auctioneer
from contractnet.core.types import Bid, Contract, ContractConstraints

# 指向一个不存在的 .env，保证测试不受开发机上的 .env 影响。
NO_ENV_FILE = Path('__no_such_env__')


@pytest.fixture(autouse=True)
def _isolate_weight_env(monkeypatch: pytest.MonkeyPatch) -> None:
    '''清掉机器上可能已有的三个权重环境变量。

    没有这一步，「默认值」类用例会读到别人（或 CI）导出的 CONTRACTNET_W_*，
    结果取决于跑测试的机器，而不是代码。
    '''
    for name in (ENV_W_CAPABILITY, ENV_W_COST, ENV_W_CONFIDENCE):
        monkeypatch.delenv(name, raising=False)


class _CostAgent(BaseAgent):
    '''能力相同、成本不同的 Agent，用来观察权重是否真的影响授标。'''

    def __init__(self, agent_id: str, cost: int) -> None:
        super().__init__(agent_id, agent_id, ['code'])
        self._cost = cost

    def bid(self, contract: Contract) -> Bid:
        return Bid(
            contract_id=contract.contract_id,
            agent_id=self.agent_id,
            capability=0.1,          # 自报值不参与打分，故意给低
            estimated_cost=self._cost,
            confidence=0.5,
        )


def make_contract() -> Contract:
    return Contract(
        task_id='task_x',
        task_type='code',
        description='随便一句描述',
        constraints=ContractConstraints(),
    )


# ──────────────────────────────────────────────
# 默认值与读取优先级
# ──────────────────────────────────────────────
def test_defaults_match_design():
    weights = load_scoring_weights(env_file=NO_ENV_FILE)

    assert (weights.capability, weights.cost, weights.confidence) == (0.5, 0.2, 0.3)


def test_env_overrides_defaults(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv('CONTRACTNET_W_CAPABILITY', '0.2')
    monkeypatch.setenv('CONTRACTNET_W_COST', '0.6')
    monkeypatch.setenv('CONTRACTNET_W_CONFIDENCE', '0.2')

    weights = load_scoring_weights(env_file=NO_ENV_FILE)

    assert (weights.capability, weights.cost, weights.confidence) == (0.2, 0.6, 0.2)


def test_blank_env_falls_back_to_default(monkeypatch: pytest.MonkeyPatch):
    """空的 `CONTRACTNET_W_COST=` 应当等同「没配」，而不是解析成 0。"""
    monkeypatch.setenv('CONTRACTNET_W_COST', '   ')

    weights = load_scoring_weights(env_file=NO_ENV_FILE)

    assert weights.cost == 0.2


# ──────────────────────────────────────────────
# 配错必须报错（不静默回退）
# ──────────────────────────────────────────────
def test_non_numeric_env_raises(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv('CONTRACTNET_W_COST', 'abc')

    with pytest.raises(ValueError, match='CONTRACTNET_W_COST'):
        load_scoring_weights(env_file=NO_ENV_FILE)


def test_out_of_range_env_raises(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv('CONTRACTNET_W_COST', '-0.2')

    with pytest.raises(ValueError):
        load_scoring_weights(env_file=NO_ENV_FILE)


def test_weights_must_sum_to_one(monkeypatch: pytest.MonkeyPatch):
    """和不为 1 时报错：静默归一化会让实验记录失真。"""
    monkeypatch.setenv('CONTRACTNET_W_COST', '0.5')      # 0.5+0.5+0.3 = 1.3

    with pytest.raises(ValueError, match='之和必须为 1'):
        load_scoring_weights(env_file=NO_ENV_FILE)


# ──────────────────────────────────────────────
# 配置要真的影响授标，不能只是改了个属性
# ──────────────────────────────────────────────
def test_cost_weight_flips_the_winner():
    """成本权重为 0 时同分交给 tie-break；权重拉起来后便宜的赢。"""
    agents = [_CostAgent('agent_a', cost=4000), _CostAgent('agent_b', cost=100)]

    no_cost = Auctioneer(ScoringWeights(capability=0.7, cost=0.0, confidence=0.3))
    with_cost = Auctioneer(ScoringWeights(capability=0.4, cost=0.6, confidence=0.0))

    assert no_cost.auction(make_contract(), agents).winner.agent_id == 'agent_a', (
        '成本权重为 0 时两人同分，应按 agent_id 取最小者'
    )
    assert with_cost.auction(make_contract(), agents).winner.agent_id == 'agent_b', (
        '成本权重抬起后，便宜的 agent_b 必须反超'
    )


def test_auctioneer_reads_env_weights(monkeypatch: pytest.MonkeyPatch):
    """不显式传权重时，Auctioneer 必须走 config 读环境变量。"""
    monkeypatch.setenv('CONTRACTNET_W_CAPABILITY', '0.3')
    monkeypatch.setenv('CONTRACTNET_W_COST', '0.7')
    monkeypatch.setenv('CONTRACTNET_W_CONFIDENCE', '0.0')

    auctioneer = Auctioneer()

    assert (auctioneer.weights.capability, auctioneer.weights.cost) == (0.3, 0.7)


def test_invalid_weights_rejected_at_construction():
    with pytest.raises(ValueError):
        ScoringWeights(capability=0.9, cost=0.9, confidence=0.9)
