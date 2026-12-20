'''Auctioneer 的授标与「无人竞标」诊断。

重点覆盖 §3.13 的四种 NoBidReason：它们是 Orchestrator 分支的唯一依据，
搞混一个，调度器就会把「都忙着」当成「没人会」直接判 IMPOSSIBLE。

诊断逻辑的判定顺序也是被测的一部分：先能力、后忙——
否则一个既不匹配又忙的 Agent 会把「没人会」这个更严重的事实盖掉。
'''

from __future__ import annotations

import threading
import time

import pytest

from contractnet.config import ScoringWeights
from contractnet.core.agent import BaseAgent
from contractnet.core.auctioneer import Auctioneer
from contractnet.core.types import Bid, Contract, ContractConstraints, NoBidReason


def make_contract(task_type: str = 'code', required_tools: list[str] | None = None) -> Contract:
    return Contract(
        task_id='task_x',
        task_type=task_type,
        description='随便一句描述，不含任何关键词',
        constraints=ContractConstraints(required_tools=required_tools or []),
    )


def mark_busy(agent: BaseAgent) -> BaseAgent:
    '''标记 Agent 忙碌。

    TODO(R4): BaseAgent 提供 set_busy() 之后改成 agent.set_busy(True)；
              现在直写私有字段只是为了本模块能先测。
    '''
    agent._busy = True
    return agent


class SilentAgent(BaseAgent):
    '''有能力接、也空闲，但主动拒标。'''

    def bid(self, contract: Contract):
        return None


class _SlowHistoryList(list):
    '''把 extend 拉长，稳定暴露两个线程同时进入写入临界区。'''

    def __init__(self) -> None:
        super().__init__()
        self._probe_lock = threading.Lock()
        self.active = 0
        self.overlapped = False

    def extend(self, bids: list[Bid]) -> None:
        with self._probe_lock:
            self.active += 1
            if self.active > 1:
                self.overlapped = True
        try:
            time.sleep(0.1)
            super().extend(bids)
        finally:
            with self._probe_lock:
                self.active -= 1


# ──────────────────────────────────────────────
# 正常授标
# ──────────────────────────────────────────────
def test_winner_carries_bids_and_no_reason():
    agents = [BaseAgent('a1', 'Coder', ['code']), BaseAgent('a2', 'Coder', ['code'])]
    res = Auctioneer().auction(make_contract(), agents)

    assert res.winner is not None
    assert res.reason is None, '有中标者时不应该再给原因'
    assert len(res.bids) == 2, 'bids 要保留全部出价（含落选），供复盘'
    assert res.rejections == []


def test_busy_agent_does_not_bid():
    '''ADR-10：忙的 Agent 在竞标阶段就被过滤，不是提交后才排队。'''
    idle = BaseAgent('a_idle', 'Doc', ['doc'])
    busy = mark_busy(BaseAgent('a_busy', 'Coder', ['code']))

    res = Auctioneer().auction(make_contract('code'), [idle, busy])

    assert res.winner is None
    assert res.bids == []
    busy_rejections = [r for r in res.rejections if r.busy]
    assert [r.agent_id for r in busy_rejections] == ['a_busy']


# ──────────────────────────────────────────────
# 四种 NoBidReason
# ──────────────────────────────────────────────
def test_no_match_when_task_type_not_covered():
    res = Auctioneer().auction(make_contract('code'), [BaseAgent('a1', 'Doc', ['doc'])])

    assert res.reason is NoBidReason.NO_MATCH
    assert res.rejections[0].reason is NoBidReason.NO_MATCH
    assert res.relax_hints == [], '放宽救不了类型不匹配，不该给出建议'


def test_tools_missing_gives_no_relax_hint():
    '''缺工具时不给放宽建议：削 required_tools 是降门槛、需人工确认，
       自动重发只会原样再失败一次，所以这里应当没有 hint，让调用方直接判 IMPOSSIBLE。'''
    agent = BaseAgent('a1', 'Coder', ['code'], tools=[])
    res = Auctioneer().auction(make_contract('code', ['code_run']), [agent])

    assert res.reason is NoBidReason.TOOLS_MISSING
    assert res.relax_hints == []
    assert 'code_run' in res.rejections[0].detail, '缺口要留在 rejections 里，供日志与人工判断'


def test_tools_missing_not_reported_when_tools_covered():
    agent = BaseAgent('a1', 'Coder', ['code'], tools=['code_run'])
    res = Auctioneer().auction(make_contract('code', ['code_run']), [agent])

    assert res.winner is not None, '工具齐备就不该被判成缺工具'


def test_all_busy_suggests_nothing():
    '''忙是等得到的：不该建议放宽，也不该诱导调用方判 IMPOSSIBLE。'''
    agent = mark_busy(BaseAgent('a1', 'Coder', ['code']))
    res = Auctioneer().auction(make_contract('code'), [agent])

    assert res.reason is NoBidReason.ALL_BUSY
    assert res.relax_hints == []
    assert res.rejections[0].busy is True
    assert res.rejections[0].reason is None, '忙不是能力问题，不该记成 NO_MATCH'


def test_declined_suggests_relaxing_resources_only():
    res = Auctioneer().auction(make_contract('code'), [SilentAgent('a1', 'Coder', ['code'])])

    assert res.reason is NoBidReason.DECLINED
    fields = [h.field for h in res.relax_hints]
    assert fields == ['deadline_steps', 'max_tokens']
    assert all(h.action == 'scale' for h in res.relax_hints)


def test_all_busy_only_when_every_capable_agent_is_busy():
    '''有人在忙、但也有人空着拒标 → 结论应是 DECLINED（那个人能立刻救场）。'''
    busy = mark_busy(BaseAgent('a_busy', 'Coder', ['code']))
    silent = SilentAgent('a_silent', 'Coder', ['code'])

    res = Auctioneer().auction(make_contract('code'), [busy, silent])

    assert res.reason is NoBidReason.DECLINED


def test_quality_threshold_never_suggested_for_relaxing():
    '''§4.2 / §5.1：放宽只动资源，不动及格线。'''
    res = Auctioneer().auction(make_contract('code'), [SilentAgent('a1', 'Coder', ['code'])])

    assert 'quality_threshold' not in [h.field for h in res.relax_hints]


def test_no_agents_registered_is_no_match():
    '''空 agents 是配置错误，但不能让 Auctioneer 崩；由 Orchestrator 启动期兜住。'''
    res = Auctioneer().auction(make_contract('code'), [])

    assert res.winner is None
    assert res.reason is NoBidReason.NO_MATCH


# ──────────────────────────────────────────────
# 阶段 2：能力分（§5.2）
# ──────────────────────────────────────────────
class _BidAgent(BaseAgent):
    '''按给定参数出价的 Agent。

    存在的理由：R4 的 bid() 目前还报固定 0.5 / 1000 / 0.5，评分逻辑不能靠它来测——
    否则测的是 R4 的实现，不是仲裁方的评分口径。
    '''

    def __init__(
        self,
        agent_id: str,
        task_types: list[str],
        tools: list[str] | None = None,
        capability: float = 0.5,
        cost: int = 1000,
        confidence: float = 0.5,
    ) -> None:
        super().__init__(agent_id, agent_id, task_types, tools)
        self._reported_capability = capability
        self._cost = cost
        self._confidence = confidence

    def bid(self, contract: Contract) -> Bid:
        return Bid(
            contract_id=contract.contract_id,
            agent_id=self.agent_id,
            capability=self._reported_capability,
            estimated_cost=self._cost,
            confidence=self._confidence,
        )


def test_capability_full_for_exact_match_with_tools_covered():
    agent = BaseAgent('a1', 'Coder', ['code'], tools=['code_run'])

    assert Auctioneer._capability(agent, make_contract('code', ['code_run'])) == pytest.approx(1.0)


def test_capability_discounts_wildcard_overall_not_only_type_term():
    '''0.85 折的是整体：只折类型项的话，工具齐全的通配会反超精确匹配者。'''
    wildcard = BaseAgent('a1', 'General', ['*'], tools=['code_run'])

    assert Auctioneer._capability(wildcard, make_contract('code', ['code_run'])) == pytest.approx(
        0.85
    )


def test_capability_zero_when_tools_missing_because_prefilter_vetoes():
    '''阶段 1 的 required_tools 是硬门槛：缺一个就出不了价，能力分只能是 0。

    这条同时记录了 §5.2 的一处口径重叠：工具覆盖度既在阶段 1 当门槛、又在阶段 2 当
    0.4 权重的打分项，所以只要预筛还在，工具项恒为 1.0、实际不产生区分度。
    '''
    half = BaseAgent('a1', 'Coder', ['code'], tools=['file_write'])

    got = Auctioneer._capability(half, make_contract('code', ['file_write', 'code_run']))
    assert got == 0.0, '缺工具应该被预筛拦下，而不是打 0.8 分放进来'


def test_capability_zero_when_type_not_covered():
    agent = BaseAgent('a1', 'Doc', ['doc'])

    assert Auctioneer._capability(agent, make_contract('code')) == 0.0


# ──────────────────────────────────────────────
# 阶段 2：加权分与授标
# ──────────────────────────────────────────────
def test_wildcard_agent_losing_even_if_it_reports_full_capability():
    '''自报值不参与打分：铁证是通配 Agent 报 1.0 依然输给只报 0.1 的精确匹配者。'''
    coder = _BidAgent('agent_coder', ['code'], capability=0.1)
    general = _BidAgent('agent_general', ['*'], capability=1.0)

    res = Auctioneer().auction(make_contract('code'), [general, coder])

    assert res.winner is not None
    assert res.winner.agent_id == 'agent_coder'
    assert res.winner_score is not None


def test_bid_keeps_self_reported_capability_for_review():
    '''Bid 是 Agent 的原始出价证据，不做改写；仲裁分另存。'''
    agent = _BidAgent('a1', ['code'], capability=0.42)
    # 显式给权重：权重若来自 .env，这条断言会随机器变化（W8 一改 .env 就红）。
    auctioneer = Auctioneer(ScoringWeights())
    contract = make_contract('code')

    res = auctioneer.auction(contract, [agent])

    assert res.bids[0].capability == pytest.approx(0.42), '自报值被改写了，复盘就没法比对'
    assert res.winner_score > 0.42, '仲裁方的分应当高于这条自报值'
    assert auctioneer._scores[contract.contract_id]['a1'] == pytest.approx(res.winner_score)


def test_cheaper_bid_wins_when_capability_ties():
    '''成本项要真的起作用：能力相同、成本差一个数量级时，便宜的那个赢。'''
    cheap = _BidAgent('a_cheap', ['code'], cost=100)
    pricy = _BidAgent('a_pricy', ['code'], cost=4000)

    res = Auctioneer().auction(make_contract('code'), [pricy, cheap])

    assert res.winner is not None
    assert res.winner.agent_id == 'a_cheap'


def test_full_tie_is_broken_deterministically_by_agent_id():
    '''两个完全同分的 Agent：胜负不能取决于 agents 列表顺序。'''
    one = _BidAgent('agent_b', ['code'])
    two = _BidAgent('agent_a', ['code'])

    for ordering in ([one, two], [two, one]):
        res = Auctioneer().auction(make_contract('code'), ordering)
        assert res.winner is not None
        assert res.winner.agent_id == 'agent_a', '同分时应按 agent_id 稳定取最小者'


def test_declined_diagnosis_survives_weighted_path():
    '''加了评分后，无人竞标的分支不能退化成"有中标者"。'''
    res = Auctioneer().auction(make_contract('code'), [SilentAgent('a1', 'Coder', ['code'])])

    assert res.winner is None
    assert res.winner_score is None, '没评分时必须是 None，不能拿 0 冒充（ADR-04）'


def test_history_write_is_serialized_under_concurrent_auctions():
    '''并发 auction() 时，两个线程不能同时进入 _history.extend。'''
    auctioneer = Auctioneer(ScoringWeights())
    contract = make_contract('code')
    probe = _SlowHistoryList()
    auctioneer._history[contract.contract_id] = probe
    start = threading.Barrier(2)
    errors: list[Exception] = []

    def worker(index: int) -> None:
        try:
            start.wait(timeout=5)
            auctioneer.auction(contract, [BaseAgent(f'a{index}', 'Coder', ['code'])])
        except Exception as exc:  # noqa: BLE001 - 线程异常要带回主线程断言
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert errors == []
    assert not any(thread.is_alive() for thread in threads)
    assert probe.overlapped is False, '两个线程同时进入了 _history.extend'
    assert len(auctioneer.history(contract.contract_id)) == 2
    assert sorted(auctioneer._scores[contract.contract_id]) == ['a0', 'a1']
