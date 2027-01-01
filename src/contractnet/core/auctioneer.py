'''Auctioneer —— 竞标仲裁器。

职责：广播契约、收集 Bid、评分、授标，以及无人竞标时的诊断与放宽建议
不负责：任务分解、执行、失败处理；改 Task / Contract 状态（ADR-02）

⚠️ Agent 的忙碌状态只读不写：is_busy 的唯一写方是 Orchestrator，且在 submit 之前写（ADR-10）。
'''

from __future__ import annotations

import math
import threading
from typing import TYPE_CHECKING

from contractnet.config import ScoringWeights, load_scoring_weights
from contractnet.core.types import (
    AuctionResult,
    Bid,
    BidRejection,
    Contract,
    NoBidReason,
    RelaxHint,
)

from contractnet.observability import get_tracer

if TYPE_CHECKING:
    from contractnet.core.agent import BaseAgent

# 放宽建议只放大资源，不动 quality_threshold（§4.2 / §5.1）。
# 用 deadline_steps 而不是 constraints.max_steps：ReAct 循环读的是前者（§5.3），
# 放宽后者是个静默无效的动作。
RELAX_FACTOR = 1.5

# 能力分（§5.2 阶段 2）：类型匹配 0.6 + 工具覆盖 0.4。
W_TYPE_MATCH = 0.6
W_TOOL_COVERAGE = 0.4
# 通配 Agent 的 capability 整体乘 0.85，否则它总赢（§5.2 失效模式 / §3.12）。
# ⚠️ 折的是整体，不是只折类型项：只折类型项的话，工具齐全的通配 Agent 会反超精确匹配者。
WILDCARD_DISCOUNT = 0.85




def _is_exact_match(agent, contract: Contract) -> bool:
    '''该 Agent 是否「精确匹配」这个契约，而不是靠通配 `'*'` 兜底。'''
    if agent is None:
        return False
    return '*' not in agent.task_types and contract.task_type in agent.task_types


class Auctioneer:
    def __init__(self, weights: ScoringWeights | None = None) -> None:
        # 权重从 config 读（§11）：CONTRACTNET_W_CAPABILITY / _COST / _CONFIDENCE。
        # 显式传入优先，便于测试与消融实验固定口径；不传则「环境变量 > .env > 默认值」。
        self.weights = weights or load_scoring_weights()
        # 保护 _history / _scores 的读写：锁内只做内存操作，不包 agent.bid()。
        self._lock = threading.Lock()
        self._history: dict[str, list[Bid]] = {}
        # 复盘用：契约 → {agent_id: 仲裁方实打的分}。不与 Bid 混存，
        # Bid 里的 capability 保留 Agent 的自报值，两者的差额正是「自评是否虚高」的证据。
        self._scores: dict[str, dict[str, float]] = {}

    def auction(self, contract: Contract, agents: list[BaseAgent]) -> AuctionResult:
        '''跑一轮竞标，返回完整结果（中标者 + 未中标原因 + 放宽建议）。

        ⚠️ 顺序是「先判能力、再判忙」：反过来的话，一个既不匹配又忙的 Agent
           会被记成 busy，把「没人会」这个更严重的事实盖掉。
           「会不会干」（reason，能力维度）与「现在有没有空」（busy，时间维度）
           有四种组合（会干且空闲 / 会干但忙 / 不会干且空闲 / 不会干又忙），
           每一种都要能分别记录下来，否则调度器分不清该怎么处理。
        ⚠️ 只读 agent.is_busy，不改任何 Agent / Task / Contract 状态。

        ⚠️ capability 由仲裁方自己算（见 _capability），不采信 Bid 里的自报值：
           投标方自报等于让运动员当裁判，而通配折扣、工具覆盖度这类修正
           只有能看到全部 Agent 的仲裁方加得上。Bid 仍保留自报值供复盘对照。
        '''
        with get_tracer().span('auction.round', candidates=len(agents)) as span:
            result = self._auction(contract, agents)
            span.set('winner', result.winner.agent_id if result.winner is not None else None)
            return result

    def _auction(self, contract: Contract, agents: list[BaseAgent]) -> AuctionResult:
        capable: list[BaseAgent] = []
        rejections: list[BidRejection] = []
        for agent in agents:
            reason, detail = self._capability_gap(agent, contract)
            if reason is None:
                capable.append(agent)
            else:
                rejections.append(
                    BidRejection(
                        agent_id=agent.agent_id, reason=reason, busy=agent.is_busy, detail=detail
                    )
                )

        idle = [agent for agent in capable if not agent.is_busy]
        for agent in capable:
            if agent.is_busy:
                rejections.append(
                    BidRejection(agent_id=agent.agent_id, busy=True, detail='is_busy=True')
                )

        bids = [bid for agent in idle if (bid := agent.bid(contract)) is not None]
        with self._lock:
            self._history.setdefault(contract.contract_id, []).extend(bids)

        bidder_ids = {bid.agent_id for bid in bids}
        for agent in idle:
            if agent.agent_id not in bidder_ids:
                rejections.append(
                    BidRejection(
                        agent_id=agent.agent_id,
                        reason=NoBidReason.DECLINED,
                        detail='bid() 返回 None',
                    )
                )

        if not bids:
            reason = self._no_bid_reason(capable, idle, rejections)
            return AuctionResult(
                contract_id=contract.contract_id,
                rejections=rejections,
                reason=reason,
                relax_hints=self._relax_hints(reason),
            )

        by_id = {agent.agent_id: agent for agent in agents}
        scores = self._rank(bids, by_id, contract)
        with self._lock:
            self._scores.setdefault(contract.contract_id, {}).update(scores)

        # 排序键：分数 → 精确匹配 → agent_id。第三项不是装饰：两个完全相同的
        # 精确匹配 Agent 同分时，只靠前两项胜负会取决于 agents 列表顺序。
        winner = min(
            bids,
            key=lambda b: (
                -scores[b.agent_id],
                not _is_exact_match(by_id.get(b.agent_id), contract),
                b.agent_id,
            ),
        )
        return AuctionResult(
            contract_id=contract.contract_id,
            winner=winner,
            winner_score=scores[winner.agent_id],
            bids=bids,
            rejections=rejections,
        )

    # ──────────────────────────────────────────
    # 阶段 1：能力预筛与诊断（零 LLM，ADR-11）
    # ──────────────────────────────────────────
    @staticmethod
    def _capability_gap(agent: BaseAgent, contract: Contract) -> tuple[NoBidReason | None, str]:
        '''只看能力、不看忙：返回 (原因, 说明)；能接返回 (None, '')。'''
        types = agent.task_types or []
        if '*' not in types and contract.task_type not in types:
            return NoBidReason.NO_MATCH, f'task_type={contract.task_type!r} 不在 {types}'
        missing = [t for t in contract.constraints.required_tools if t not in (agent.tools or [])]
        if missing:
            return NoBidReason.TOOLS_MISSING, f'缺 required_tools: {missing}'
        return None, ''

    # ──────────────────────────────────────────
    # 阶段 2：加权评分（仍然零 LLM，ADR-11）
    # ──────────────────────────────────────────
    @classmethod
    def _capability(cls, agent: BaseAgent, contract: Contract) -> float:
        '''能力匹配度 [0,1]：类型匹配 0.6 + 工具覆盖 0.4，通配再整体 ×0.85。

        复用 _capability_gap 判「能不能接」，不另写一套匹配规则：两份规则
        一旦漂移，就会出现「预筛放行、打分给 0」这种自相矛盾。
        '''
        reason, _ = cls._capability_gap(agent, contract)
        if reason is not None:
            return 0.0

        required = contract.constraints.required_tools or []
        covered = sum(1 for tool in required if tool in (agent.tools or []))
        tool_score = covered / len(required) if required else 1.0

        # ⚠️ 走到这里说明 required_tools 已全覆盖（阶段 1 的 b 项是硬门槛），
        #    所以 tool_score 目前恒为 1.0，工具项实际不产生区分度。
        #    保留这 0.4 是因为 §5.2 规定了它，且一旦预筛放宽（W5 放宽资源 / 部分覆盖）
        #    它就要立刻生效；删掉会让届时的能力分与文档不一致。
        capability = W_TYPE_MATCH * 1.0 + W_TOOL_COVERAGE * tool_score

        types = agent.task_types or []
        if '*' in types and contract.task_type not in types:
            capability *= WILDCARD_DISCOUNT
        return capability

    @staticmethod
    def _cost_eff(bid: Bid, contract: Contract) -> float:
        '''成本效率 [0,1]，越便宜越接近 1。

        用 log1p 归一化而不是 1/(1+cost/1000)：后者在 1k~5k token 的常见区间里
        差异不到 0.1，成本权重等于没有（§5.2 失效模式）。
        '''
        budget = max(1, contract.constraints.max_tokens)      # 防 log1p(0) 除零
        cost = max(0, bid.estimated_cost)
        return 1.0 - min(1.0, math.log1p(cost) / math.log1p(budget))

    def _weighted_score(self, bid: Bid, contract: Contract, capability: float) -> float:
        '''三维加权求分，结果钳在 [0,1]。

        历史成功率只允许出现在 confidence 一处（capability 是纯静态匹配），
        否则老 Agent 会被两处历史重复抬高（§5.2 失效模式）。
        '''
        total = (
            self.weights.capability * capability
            + self.weights.cost * self._cost_eff(bid, contract)
            + self.weights.confidence * bid.confidence
        )
        return max(0.0, min(1.0, total))

    def _rank(
        self, bids: list[Bid], by_id: dict[str, BaseAgent], contract: Contract
    ) -> dict[str, float]:
        '''每个 Bid 的仲裁方加权分：capability 现算，不读 Bid 里的自报值。'''
        scores: dict[str, float] = {}
        for bid in bids:
            with get_tracer().span('auction.bid', agent_id=bid.agent_id) as span:
                score = self._weighted_score(
                    bid, contract, self._capability(by_id[bid.agent_id], contract)
                )
                scores[bid.agent_id] = score
                span.set('score', score)
        return scores

    @staticmethod
    def _no_bid_reason(
        capable: list[BaseAgent], idle: list[BaseAgent], rejections: list[BidRejection]
    ) -> NoBidReason:
        '''汇总成一条给 Orchestrator 用的结论。优先级见 §3.13。

        ⚠️ ALL_BUSY 判的是「有能力的全都忙」。有人在忙但也有人拒了，
           结论应是 DECLINED —— 那个空着的人才是能立刻救场的。
        '''
        if capable and not idle:
            return NoBidReason.ALL_BUSY      # 等得到，别放宽
        if capable:
            return NoBidReason.DECLINED      # 有人空着但拒了
        if any(r.reason is NoBidReason.TOOLS_MISSING for r in rejections):
            return NoBidReason.TOOLS_MISSING  # 差一步，比完全没人会更接近成功
        return NoBidReason.NO_MATCH

    def _relax_hints(self, reason: NoBidReason) -> list[RelaxHint]:
        '''把「能怎么放宽」变成结构化建议；只描述，不改 Contract（ADR-02）。

        ⚠️ 只给 scale 类（放大资源）建议，因为只有它会被自动执行。
           TOOLS_MISSING 不给 drop 建议：削 required_tools 等于降低能力门槛、需人工确认，
           而自动重发只会原样再失败一次，白烧一轮「放宽额度」。
           那种任务直接判 IMPOSSIBLE，缺口清单已在 rejections[].detail 里。
        '''
        if reason is NoBidReason.DECLINED:
            return [
                RelaxHint(field='deadline_steps', value=RELAX_FACTOR, detail='给更长的执行步数'),
                RelaxHint(field='max_tokens', value=RELAX_FACTOR, detail='给更大的 token 预算'),
            ]
        return []        # ALL_BUSY：等就行；NO_MATCH / TOOLS_MISSING：放宽救不了

    def score(self, bid: Bid, contract: Contract) -> float:
        '''阶段 2 的加权分：Wc·capability + Wo·cost_eff + Wf·confidence（§5.2）。

        三项权重默认 0.5 / 0.2 / 0.3，可用 `CONTRACTNET_W_*` 覆盖（见 `config.py`）。

        ⚠️ 这里的 capability 取自 Bid 的自报值，只用于对外查询与单点验证；
           auction() 内部走 _rank → _weighted_score(_capability(...))，口径以仲裁方算的为准。
           两者刻意不合并：合并就得给 score() 加第三个参数，而 §6 的签名是冻结的。
        '''
        return self._weighted_score(bid, contract, bid.capability)

    def history(self, contract_id: str) -> list[Bid]:
        '''某次契约收到的全部出价，跨重试轮次累计（用于复盘与调试）。

        读取与写入共用同一把锁；返回副本，调用方修改它不影响内部历史。
        '''
        with self._lock:
            return list(self._history.get(contract_id, []))
