'''AgentMemory —— Agent 局部记忆。

职责：记录单个 Agent 的执行历史、按 task_type 聚合能力画像、提炼失败原因与成功参考
不负责：全局状态（StateStore 负责）、成果物本体、跨 Agent 共享记忆

 `record` 由 Orchestrator 在 QualityGate 给出结论后调用：
   门控前生成的记录 `success` / `quality` 为 None，聚合时必须跳过，
   否则会污染 `success_rate`，历史学习会静默失效。
'''

from __future__ import annotations

from collections import Counter

from contractnet.core.types import AgentPerformance, ExecutionRecord

# 单次参考注入上限（§5.11）：超过会挤占上下文。
REFERENCE_MAX_CHARS = 300
# 同类失败累计达到该次数才提炼为 FailurePattern（§5.11）。
FAILURE_PATTERN_MIN_COUNT = 2


class AgentMemory:
    '''一个 Agent 的局部记忆。每个 Agent 实例独立持有一份。'''

    def __init__(self, agent_id: str) -> None:
        self.agent_id = agent_id
        self._records: list[ExecutionRecord] = []

    def record(self, record: ExecutionRecord) -> None:
        '''追加一条执行记录。

        `success` / `quality` 允许为 None（门控尚未回写）。
        Agent 身份不匹配属于编程错误，直接报错而不是静默污染画像。
        '''
        if record.agent_id != self.agent_id:
            raise ValueError(
                f'AgentMemory({self.agent_id}) 不能记录其他 Agent 的执行：'
                f'{record.agent_id}'
            )
        self._records.append(record)

    def performance(self, task_type: str) -> AgentPerformance | None:
        '''按 task_type 聚合能力画像。

         只统计已回写门控结论（`success is not None`）的记录。
         没有评分时 `avg_quality` 必须是 None，不能拿 0 或阈值顶（ADR-04）。
        '''
        gated = [
            record
            for record in self._records
            if record.task_type == task_type and record.success is not None
        ]
        if not gated:
            return AgentPerformance(
                agent_id=self.agent_id,
                task_type=task_type,
                total_tasks=0,
            )

        total = len(gated)
        qualities = [record.quality for record in gated if record.quality is not None]
        return AgentPerformance(
            agent_id=self.agent_id,
            task_type=task_type,
            total_tasks=total,
            success_rate=sum(bool(record.success) for record in gated) / total,
            avg_quality=sum(qualities) / len(qualities) if qualities else None,
            avg_steps=sum(record.steps for record in gated) / total,
            avg_cost=sum(record.tokens for record in gated) / total,
        )

    def reference(self, task_type: str, limit: int = 2) -> str | None:
        '''生成注入 prompt 的历史参考，最多 `limit` 条、总长 ≤ 300 字。

        优先级：同类失败原因（累计 ≥ 2 次）→ 成功案例（按 quality 取最优）。
        本期不做向量检索，按 task_type 精确匹配。
        '''
        if limit <= 0:
            return None

        lines: list[str] = []
        if limit >= 1:
            failure = self._top_failure(task_type)
            if failure is not None:
                count, feedback = failure
                lines.append(f'常见失败：{feedback}（{count} 次）')

        if len(lines) < limit:
            success = self._best_success(task_type)
            if success is not None:
                quality = '' if success.quality is None else f'，质量 {success.quality:.2f}'
                lines.append(f'成功参考：{success.steps} 步完成{quality}')

        if not lines:
            return None
        return '\n'.join(lines)[:REFERENCE_MAX_CHARS]

    # ──────────────────────────────────────────
    def _top_failure(self, task_type: str) -> tuple[int, str] | None:
        '''返回出现次数最多且达到阈值的失败原因；平局按文本排序，保证确定性。'''
        counter = Counter(
            record.feedback
            for record in self._records
            if record.task_type == task_type
            and record.success is False
            and record.feedback
        )
        candidates = [
            (count, feedback)
            for feedback, count in counter.items()
            if count >= FAILURE_PATTERN_MIN_COUNT
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda item: (item[0], item[1]))

    def _best_success(self, task_type: str) -> ExecutionRecord | None:
        '''返回该 task_type 下质量最高的成功记录；无评分则退化为步数最少。'''
        successes = [
            record
            for record in self._records
            if record.task_type == task_type and record.success is True
        ]
        if not successes:
            return None
        return max(
            successes,
            key=lambda record: (
                record.quality if record.quality is not None else -1.0,
                -record.steps,
                record.record_id,
            ),
        )