'''Orchestrator —— 调度中枢，串起全流程。

职责：主循环、状态机、并发控制、重试与重规划决策
不负责：各模块内部细节

⚠️ 只有它有权限修改 Task 状态，其他模块只读。
'''

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, CancelledError, Future, ThreadPoolExecutor, wait
from contextvars import copy_context
from dataclasses import dataclass, replace
from graphlib import CycleError, TopologicalSorter

from contractnet.core.artifact_files import materialize_inputs
from contractnet.core.auctioneer import RELAX_FACTOR
from contractnet.core.conflict import compare_semantic_impact
from contractnet.core.quality_gate import QualityGate
from contractnet.core.types import (
    ALLOWED_TRANSITIONS,
    TERMINAL_STATUSES,
    Artifact,
    Conflict,
    ConflictType,
    Contract,
    ContractConstraints,
    Event,
    EventType,
    LayerResult,
    NoBidReason,
    Provenance,
    QualityResult,
    Resolution,
    RunResult,
    SystemStatus,
    Task,
    TaskDAG,
    TaskStatus,
)
from contractnet.llm.gateway import LLMGateway
from contractnet.memory.store import StateStore
from contractnet.observability import get_tracer

logger = logging.getLogger(__name__)

# 并发参数（§2.5）：默认值与设计文档保持一致。
DEFAULT_MAX_CONCURRENT = 4
DEFAULT_TASK_TIMEOUT_SECONDS = 180
DEFAULT_TASK_STEPS = 15          # 与 Contract.deadline_steps 的默认值一致
MAX_REPLAN_DEPTH = 3             # §5.1：达到该深度的任务不再拆分

@dataclass(frozen=True)
class _ImpactCandidate:
    artifact: Artifact
    contract: Contract
    baseline_ids: frozenset[str]
    review: QualityResult
    semantic_checked_ids: frozenset[str] = frozenset()
    semantic_comparisons: tuple[tuple[Conflict, Resolution], ...] = ()


# 主循环持锁提交归档和拓扑变更，超时后的迟到结果不会改图。
_TaskResult = Artifact | _ImpactCandidate | tuple[TaskDAG, list[str]] | None
_SemanticRecheck = tuple[_ImpactCandidate, list[Artifact], LLMGateway]

# 无人应标时的退避（§4.2）：本轮一个都没派发就睡一下。
# 没有它，PENDING 任务会在下一轮被立刻重拍，把主循环变成空转、把轮次额度烧光。
RETRY_BACKOFF_SECONDS = 0.05
# 等空闲按墙钟，不按轮数：轮数会随 sleep 和派发波动，无法解释。
# 上限至少覆盖一个任务超时窗口；W4 换成「任一任务完成」事件后删除轮询。
MAX_BUSY_WAIT_SECONDS = float(DEFAULT_TASK_TIMEOUT_SECONDS)


_ORDERED_RETRY = {
    ConflictType.FILE_WRITE: 'serialize',
    ConflictType.INTERFACE_MISMATCH: 'define_first',
}


class Orchestrator:
    def __init__(
        self,
        planner,
        auctioneer,
        quality_gate,
        conflict_resolver=None,
        store=None,
        max_concurrent: int = DEFAULT_MAX_CONCURRENT,
    ) -> None:
        self.planner = planner
        self.auctioneer = auctioneer
        self.quality_gate = quality_gate
        self.conflict_resolver = conflict_resolver
        self.store = store if store is not None else StateStore()
        self.max_concurrent = max_concurrent
        self._agents: list = []
        self._dispatched = False          # 本轮是否真的派发过任务（决定要不要退避）
        self._busy_since: dict[str, float] = {}   # task_id → 首次等空闲的 monotonic 时间
        self._stalled = False             # 等空闲超限后置 True，主循环退出并返回部分结果
        # 并发后这些状态会被多个 worker 线程同时读写，统一走一把锁。
        # 锁只包状态读写，不包 auction / execute / review，否则并发会退化成串行。
        self._lock = threading.Lock()
        self._inflight: set[str] = set()  # 已 submit 未回收的 task_id，防止同一任务被重复派发
        self._timed_out: set[str] = set() # 已判定超时的 task_id，其后续状态写入一律忽略
        self._serialized_inputs: dict[str, set[str]] = {}
        self._task_timeout = DEFAULT_TASK_TIMEOUT_SECONDS
        self._cancel_event = threading.Event()
        # 竞标与置 busy 是一个临界区：否则两个线程会同时把同一个 Agent 授标（TOCTOU）。
        self._award_lock = threading.Lock()

    def register(self, agent) -> None:
        self._agents.append(agent)

    def cancel(self) -> None:
        '''请求中止本次执行。

        语义：还没开始的任务不再开始（worker 入口检查 + 线程池 cancel_futures），
        已经在跑的任务跑完当前步骤后退出，主循环在下一轮开头退出。
        '''
        self._cancel_event.set()

    def status(self) -> SystemStatus:
        '''当前系统快照（各状态任务计数、在跑任务、已用预算）。

        TODO(W7): 返回 SystemStatus。该类型在 W2 接口冻结时定稿。
        '''
        raise NotImplementedError('W7 实现')

    def _record_event(self, event_type: EventType, task: Task, **payload) -> None:
        self.store.log_event(Event(
            trace_id=get_tracer().trace_id, task_id=task.task_id,
            event_type=event_type, payload=payload,
        ))

    def _record_attempt_exception(
        self, dag: TaskDAG, task: Task, contract: Contract, layer: str, exc: Exception,
    ) -> None:
        with self._lock:
            if task.task_id in self._timed_out:
                return
            dag.update_status(task.task_id, TaskStatus.FAILED)
            # 执行和验收共用现有失败事件，由 layer 标明异常发生阶段。
            self._record_event(
                EventType.GATE_FAILED, task, attempt=contract.retry_attempt, layer=layer,
                status=task.status.value, reason=f'{type(exc).__name__}: {exc}',
            )

    def run(self, goal: str) -> RunResult:
        '''主循环：把就绪任务提交给线程池，任一完成就回收并重新派发。

        ⚠️ Gate 的校验在 worker 线程里跑，一个 Gate 卡住不会停住主循环。
        ⚠️ 共享状态（dag / relaxed / _busy_since / _dispatched / _stalled / _inflight）
           全部走 `self._lock`；锁只包状态读写，不包 auction / execute / review。
        '''
        with get_tracer().span('goal', goal_len=len(goal)):
            return self._run_goal(goal)

    def _run_goal(self, goal: str) -> RunResult:
        dag = self.planner.plan(goal)
        logger.info('目标已分解为 %d 个子任务', len(dag.tasks))
        for task in dag.tasks.values():
            self._record_event(
                EventType.TASK_CREATED, task, depends_on=task.depends_on.copy(),
                status=task.status.value, artifact_id=task.output_artifact_id,
            )

        produced: list[Artifact] = []
        relaxed: set[str] = set()      # 无人竞标只放宽重发一次（§3.3）；不写 Task 字段
        feedback_by_task: dict[str, QualityResult] = {}  # 仅本轮门控失败的最近反馈
        conflict_retries: dict[str, int] = {}
        resolution_failed = False
        with self._lock:
            self._stalled = False
            self._dispatched = False
            self._busy_since.clear()
            self._inflight.clear()
            self._timed_out.clear()
            self._serialized_inputs.clear()
        self._cancel_event.clear()

        pool = ThreadPoolExecutor(max_workers=self.max_concurrent)
        pending: dict[Future, Task] = {}
        submitted_at: dict[Future, float] = {}

        def submit(task: Task, work: Callable[..., _TaskResult], *args, started_at: float) -> None:
            # 任务与归档复核都由 worker 独立继承本轮的根 span。
            future = pool.submit(copy_context().run, work, *args)
            pending[future] = task
            submitted_at[future] = started_at
            with self._lock:
                self._inflight.add(task.task_id)

        try:
            while True:
                if self._cancel_event.is_set():
                    logger.warning('收到 cancel()，主循环退出')
                    break

                with self._lock:
                    try:
                        self._resolve_ordered_conflicts(dag, conflict_retries)
                    except Exception:
                        logger.exception('冲突无法安全消解，终止本轮')
                        resolution_failed = True
                        self._cancel_event.set()
                        break
                    if dag.all_terminal():
                        break
                    self._dispatched = False
                    ready = [t for t in dag.ready_tasks() if t.task_id not in self._inflight]

                if not ready and not pending:
                    with self._lock:
                        self._terminate_deadlock(dag)
                    break

                for task in ready:
                    submit(
                        task, self._run_one, task, dag, relaxed, feedback_by_task,
                        started_at=time.monotonic(),
                    )

                if pending:
                    done, _ = wait(pending, timeout=self._task_timeout, return_when=FIRST_COMPLETED)
                    for future in done:
                        task = pending.pop(future)
                        started_at = submitted_at.pop(future)
                        with self._lock:
                            self._inflight.discard(task.task_id)
                        try:
                            outcome = future.result()
                        except CancelledError:
                            continue
                        except Exception:              # noqa: BLE001 - 单任务异常不得拖垮整轮
                            logger.exception('任务 %s 的线程异常退出', task.task_id)
                            self._fail_quietly(dag, task.task_id)
                            continue
                        recheck = self._collect_result(
                            dag, task, outcome, produced, feedback_by_task, allow_recheck=True,
                        )
                        if recheck is not None:
                            submit(task, self._review_semantics, *recheck, started_at=started_at)
                    self._sweep_timeouts(dag, pending, submitted_at)

                with self._lock:
                    stalled = self._stalled
                    dispatched = self._dispatched
                if stalled:
                    logger.error(
                        '调度停滞：任务等待空闲超过 %.0fs，主循环退出（未伪造终态）',
                        MAX_BUSY_WAIT_SECONDS,
                    )
                    break

                if not dispatched and not pending:
                    # 本轮全在等（全忙 / 全被挡）：必须退避，否则这些 PENDING 任务会在
                    # 下一轮被立刻重拍，把主循环变成空转、把轮次额度烧光。
                    time.sleep(RETRY_BACKOFF_SECONDS)

            # 取消或停滞退出时回收在途任务，按正常路径检查结果是否仍可提交。
            for future in list(pending):
                task = pending.pop(future)
                submitted_at.pop(future, None)
                with self._lock:
                    self._inflight.discard(task.task_id)
                try:
                    outcome = future.result(timeout=self._task_timeout)
                except CancelledError:
                    continue
                except TimeoutError:
                    logger.error('任务 %s 退出前仍未完成，置 FAILED', task.task_id)
                    self._fail_quietly(dag, task.task_id)
                    with self._lock:
                        self._timed_out.add(task.task_id)
                    continue
                except Exception:              # noqa: BLE001 - 单任务异常不得拖垮整轮
                    logger.exception('任务 %s 的线程异常退出', task.task_id)
                    self._fail_quietly(dag, task.task_id)
                    continue
                self._collect_result(dag, task, outcome, produced, feedback_by_task)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        success = not resolution_failed and not self._stalled and all(
            t.status in (TaskStatus.DONE, TaskStatus.REPLANNED) for t in dag.tasks.values()
        )
        if self.conflict_resolver is not None:
            produced = [art for art in produced if self.store.get_artifact(art.artifact_id) is not None]
        return RunResult(
            goal=goal,
            success=success,
            artifacts=produced,
            metrics={
                'total_tasks': len(dag.tasks),
                'done': sum(1 for t in dag.tasks.values() if t.status is TaskStatus.DONE),
                'replanned': sum(t.status is TaskStatus.REPLANNED for t in dag.tasks.values()),
                'failed': sum(1 for t in dag.tasks.values() if t.status is TaskStatus.FAILED),
                'pending': sum(1 for t in dag.tasks.values() if t.status is TaskStatus.PENDING),
                'stalled': self._stalled,
            },
        )

    def _collect_result(
        self, dag: TaskDAG, task: Task, outcome: _TaskResult, produced: list[Artifact],
        feedback_by_task: dict[str, QualityResult] | None = None, *, allow_recheck: bool = False,
    ) -> _SemanticRecheck | None:
        if outcome is None:
            return
        with self._lock:
            if task.status is not TaskStatus.REVIEWING:
                return
            if self._cancel_event.is_set() or task.task_id in self._timed_out:
                dag.update_status(task.task_id, TaskStatus.FAILED)
                return
            superseded: list[tuple[Artifact, Conflict]] = []
            if isinstance(outcome, _ImpactCandidate):
                try:
                    committed = {item.artifact_id: item for item in self.store.all_artifacts()}
                    conflicts = self._check_before_archive(task, outcome, committed)
                    if conflicts:
                        self._reject_impact(dag, task, outcome, conflicts, feedback_by_task)
                        return
                    if self.conflict_resolver is not None:
                        judge = self.quality_gate._independent_judge()
                        peers = [item for key, item in committed.items()
                                 if key not in outcome.semantic_checked_ids]
                        if judge is not None and peers:
                            if not allow_recheck:
                                raise ValueError('调度即将退出，语义复核未完成')
                            return outcome, peers, judge
                    conflicts, superseded = self._evaluate_archive_comparisons(
                        dag, task, outcome, committed,
                    )
                    if conflicts:
                        self._reject_impact(dag, task, outcome, conflicts, feedback_by_task)
                        return
                except Exception as exc:
                    logger.exception('任务 %s 的归档前影响复核失败', task.task_id)
                    dag.update_status(task.task_id, TaskStatus.FAILED)
                    self._record_event(
                        EventType.GATE_FAILED, task, attempt=outcome.contract.retry_attempt,
                        layer='impact', reason=str(exc), status=task.status.value,
                    )
                    return
                outcome = outcome.artifact

            if isinstance(outcome, Artifact):
                try:
                    if not self._archive(dag, task, outcome, [item for item, _ in superseded]):
                        return
                except Exception as exc:  # noqa: BLE001 - 归档失败只阻断本任务及其下游
                    logger.exception('任务 %s 的成果物归档失败', task.task_id)
                    dag.update_status(task.task_id, TaskStatus.FAILED)
                    self._record_event(
                        EventType.GATE_FAILED, task, attempt=task.retry_count + 1,
                        layer='archive', reason=str(exc), status=task.status.value,
                    )
                    return
                task.output_artifact_id = outcome.artifact_id
                dag.update_status(task.task_id, TaskStatus.DONE)
                self._serialized_inputs.pop(task.task_id, None)
                produced.append(outcome)
                for peer, conflict in superseded:
                    self._record_event(
                        EventType.CONFLICT_RESOLVED, task, conflict_id=conflict.conflict_id,
                        preferred_artifact_id=outcome.artifact_id,
                        discard_artifact_ids=[peer.artifact_id],
                    )
                self._record_event(
                    EventType.GATE_PASSED, task, artifact_id=outcome.artifact_id,
                    input_artifacts=task.input_artifacts.copy(),
                )
                logger.info('任务 %s 完成，已归档 %s', task.task_id, outcome.artifact_id)
                return

            replacement, leaves = outcome
            if self._stalled:
                dag.update_status(task.task_id, TaskStatus.FAILED)
                return
            try:
                rewired = self._apply_replan(dag, task, replacement, leaves)
            except (ValueError, TypeError, AttributeError) as exc:
                logger.error('任务 %s 的替代方案无效：%s', task.task_id, exc)
                dag.update_status(task.task_id, TaskStatus.FAILED)
                self._record_event(
                    EventType.REPLAN_TRIGGERED, task, status=task.status.value, reason=str(exc),
                )
            else:
                self._record_event(
                    EventType.REPLAN_TRIGGERED, task, status=task.status.value, leaf_ids=leaves.copy(),
                    replacements={key: dag.tasks[key].depends_on.copy() for key in replacement.tasks},
                    rewired={key: deps.copy() for key, deps in rewired.items()},
                )

    def _resolve_ordered_conflicts(self, dag: TaskDAG, retries: dict[str, int]) -> None:
        """在下一次派发前消解有明确执行顺序的冲突。"""
        if self.conflict_resolver is None:
            return
        while True:
            conflict = next(
                (item for item in self.conflict_resolver.detect(dag, self.store)
                 if item.conflict_type in _ORDERED_RETRY),
                None,
            )
            if conflict is None:
                return
            self._rerun_after_conflict(dag, conflict, retries)

    def _rerun_after_conflict(
        self, dag: TaskDAG, conflict: Conflict, retries: dict[str, int],
    ) -> None:
        resolution = self.conflict_resolver.resolve(conflict, dag)
        strategy = _ORDERED_RETRY[conflict.conflict_type]
        if (resolution.conflict_id != conflict.conflict_id or resolution.strategy != strategy
                or len(resolution.retry_task_ids) != 1 or resolution.terminate_task_ids):
            raise ValueError('按序重跑的消解方案无效')
        (task_id,) = resolution.retry_task_ids
        if len(conflict.task_ids) != 2 or task_id not in conflict.task_ids:
            raise ValueError('重跑任务不属于当前冲突')
        if strategy == 'define_first' and task_id != conflict.task_ids[1]:
            raise ValueError('接口冲突必须重跑调用方')
        task = dag.tasks[task_id]
        if task.status is not TaskStatus.DONE or not task.output_artifact_id:
            raise ValueError('串行重跑的任务没有已验收产物')
        previous_output = self.store.get_artifact(task.output_artifact_id)
        if (previous_output is None
                or previous_output.artifact_id != task.output_artifact_id
                or previous_output.task_id != task_id
                or previous_output.artifact_id not in conflict.artifact_ids
                or set(resolution.discard_artifact_ids) - {previous_output.artifact_id}
                or retries.get(task_id, 0) >= task.max_retries):
            raise ValueError('旧产物不可退役，或已耗尽重跑额度')

        peer = next(item for item in conflict.task_ids if item != task_id)
        if any(edge.task_id != task_id or edge.depends_on != peer for edge in resolution.dependency_edges):
            raise ValueError('消解方案包含无关的依赖边')
        # 即使已有间接顺序，重跑契约也需要直接读取对方的成果物。
        prerequisites = list(dict.fromkeys([*task.depends_on, peer]))
        description = task.description
        if strategy == 'define_first':
            description += f'\n请按输入产物的定义修正调用。冲突证据：{conflict.description}'
        replacement = Task(
            description=description, task_type=task.task_type, depends_on=prerequisites,
            input_artifacts=task.input_artifacts.copy(), max_retries=task.max_retries,
            depth=task.depth,
        )
        if replacement.task_id in dag.tasks:
            raise ValueError('串行重跑的任务 ID 已存在')

        old_artifact_id = previous_output.artifact_id
        rewired: dict[str, tuple[list[str], list[str]]] = {}
        for child in dag.tasks.values():
            if task_id not in child.depends_on and old_artifact_id not in child.input_artifacts:
                continue
            if child.status is not TaskStatus.PENDING or child.task_id in self._inflight:
                raise ValueError(f'下游任务 {child.task_id} 已开始，无法安全改接')
            deps = [replacement.task_id if dep == task_id else dep for dep in child.depends_on]
            inputs = [aid for aid in child.input_artifacts if aid != old_artifact_id]
            rewired[child.task_id] = (list(dict.fromkeys([*deps, replacement.task_id])), inputs)

        edges = {key: item.depends_on for key, item in dag.tasks.items()}
        edges[replacement.task_id] = replacement.depends_on
        edges.update({key: deps for key, (deps, _) in rewired.items()})
        depths = {key: item.depth for key, item in dag.tasks.items()}
        depths[replacement.task_id] = replacement.depth
        depths = self._updated_depths(edges, depths, {replacement.task_id, *rewired})

        if not self.store.retire_artifact(old_artifact_id):
            raise ValueError(f'无法退役成果物 {old_artifact_id}')
        dag.add(replacement)
        for key, (deps, inputs) in rewired.items():
            dag.tasks[key].depends_on = deps
            dag.tasks[key].input_artifacts = inputs
        for key, depth in depths.items():
            dag.tasks[key].depth = depth
        retries[replacement.task_id] = retries.pop(task_id, 0) + 1
        peer_output = dag.tasks[peer].output_artifact_id
        if strategy == 'serialize' and peer_output is not None and peer_output in conflict.artifact_ids:
            self._serialized_inputs[replacement.task_id] = {peer_output}
        logger.info('冲突 %s 应用 %s，任务 %s 重跑为 %s',
                    conflict.conflict_id, strategy, task_id, replacement.task_id)

    def _rollback_dependency(self, dag: TaskDAG, task: Task) -> bool:
        """回收 worker 后拒绝候选产物，仅在已有前置任务仍可完成时回到等待。"""
        if self.conflict_resolver is None or task.retry_count + 1 >= task.max_retries:
            return False
        waiting = set()
        for dep in task.depends_on:
            parent = dag.tasks.get(dep)
            if parent is None or parent.status in TERMINAL_STATUSES - {TaskStatus.DONE}:
                return False
            if parent.status is not TaskStatus.DONE:
                waiting.add(parent.task_id)
        if not waiting:
            return False
        violation = next(
            (item for item in self.conflict_resolver.detect(dag, self.store)
             if item.conflict_type is ConflictType.DEPENDENCY_VIOLATION
             and item.task_ids[:1] == [task.task_id]),
            None,
        )
        if violation is None:
            return False
        resolution = self.conflict_resolver.resolve(violation, dag)
        if (resolution.conflict_id != violation.conflict_id or resolution.strategy != 'rollback_wait'
                or resolution.retry_task_ids != [task.task_id] or resolution.dependency_edges
                or resolution.terminate_task_ids):
            raise ValueError('依赖违规消解方案无效')
        for aid in resolution.discard_artifact_ids:
            artifact = self.store.get_artifact(aid)
            if aid != task.output_artifact_id or artifact is None or artifact.task_id != task.task_id:
                raise ValueError('回滚只能退役违规任务自己的当前产物')
        retired = {item.artifact_id: item.task_id for item in self.store.retired_artifacts()}
        obsolete = {aid for aid, producer in retired.items() if producer in waiting}
        obsolete.update(item.artifact_id for item in self.store.all_artifacts() if item.task_id in waiting)
        for aid in set(resolution.discard_artifact_ids):
            if not self.store.retire_artifact(aid):
                raise ValueError(f'无法退役违规产物 {aid}')
        task.input_artifacts = [aid for aid in task.input_artifacts if aid not in obsolete]
        if resolution.discard_artifact_ids:
            task.output_artifact_id = None
        task.retry_count += 1
        dag.update_status(task.task_id, TaskStatus.PENDING)
        logger.warning('任务 %s 回滚等待前置任务 %s', task.task_id, sorted(waiting))
        return True

    def _terminate_deadlock(self, dag: TaskDAG) -> None:
        """无就绪和在途任务时诊断依赖环，按现有状态表终止本轮。"""
        if self.conflict_resolver is not None:
            try:
                conflict = next(
                    (item for item in self.conflict_resolver.detect(dag, self.store)
                     if item.conflict_type is ConflictType.DEADLOCK),
                    None,
                )
                if conflict is not None:
                    resolution = self.conflict_resolver.resolve(conflict, dag)
                    if (resolution.conflict_id != conflict.conflict_id or resolution.strategy != 'terminate'
                            or len(resolution.terminate_task_ids) != 1 or resolution.retry_task_ids
                            or resolution.dependency_edges or resolution.discard_artifact_ids):
                        raise ValueError('死锁消解方案无效')
                    (victim_id,) = resolution.terminate_task_ids
                    if victim_id not in conflict.task_ids:
                        raise ValueError('终止目标不在死锁环内')
                    victim = dag.tasks[victim_id]
                    if TaskStatus.FAILED in ALLOWED_TRANSITIONS[victim.status]:
                        dag.update_status(victim_id, TaskStatus.FAILED)
                    logger.error('死锁无法继续调度，选定终止任务 %s，当前状态 %s。%s',
                                 victim_id, victim.status.value, conflict.description)
                    return
            except Exception:
                logger.exception('死锁消解方案无法应用')
                return
        logger.warning('没有可执行的任务，但图未完成 —— 检查是否卡死')

    @staticmethod
    def _apply_replan(
        dag: TaskDAG, task: Task, replacement: TaskDAG, leaves: list[str],
    ) -> dict[str, list[str]]:
        '''持锁校验候选图。全部检查通过后才提交，保留在途任务的对象引用。'''
        if not isinstance(replacement, TaskDAG) or not replacement.tasks:
            raise ValueError('替代图为空或类型错误')
        nodes = replacement.model_copy(deep=True).tasks
        if nodes.keys() & dag.tasks.keys():
            raise ValueError('替代任务 ID 与原图重复')

        expected_leaves = set(nodes)
        roots = set()
        for key, node in nodes.items():
            if not key or key != node.task_id or node.status is not TaskStatus.PENDING:
                raise ValueError(f'替代任务 ID 或状态无效：{key}')
            if node.output_artifact_id is not None or node.retry_count:
                raise ValueError(f'替代任务已有执行记录：{key}')
            if any(dep not in nodes for dep in node.depends_on):
                raise ValueError(f'替代图包含外部依赖：{key}')
            expected_leaves.difference_update(node.depends_on)
            if not node.depends_on:
                roots.add(key)
                node.depends_on = task.depends_on.copy()
                inputs = task.input_artifacts + node.input_artifacts
                node.input_artifacts = list(dict.fromkeys(inputs))
        if not isinstance(leaves, list) or not leaves or set(leaves) != expected_leaves:
            raise ValueError('叶子列表与替代图不一致')
        if len(leaves) != len(expected_leaves):
            raise ValueError('叶子 ID 重复')

        # 将每个直接后继中的旧依赖原位展开为全部叶子，保留其他依赖的顺序。
        tasks = dag.tasks | nodes
        edges = {key: node.depends_on for key, node in tasks.items()}
        rewired = {}
        for key, child in dag.tasks.items():
            if task.task_id not in child.depends_on:
                continue
            if child.status is not TaskStatus.PENDING:
                raise ValueError(f'后继任务已开始：{key}')
            deps = []
            for dep in child.depends_on:
                deps.extend(leaves if dep == task.task_id else [dep])
            rewired[key] = list(dict.fromkeys(deps))
        edges.update(rewired)

        # 同时验证环与缺失依赖。只重算替代节点及其下游，保留此前拆分的深度偏移。
        depths = {}
        for key in TopologicalSorter(edges).static_order():
            if key not in tasks:
                raise ValueError(f'依赖不存在：{key}')
            if key in roots:
                depths[key] = task.depth + 1
            elif any(dep in depths for dep in edges[key]):
                depths[key] = 1 + max(depths.get(dep, tasks[dep].depth) for dep in edges[key])

        dag.update_status(task.task_id, TaskStatus.REPLANNED)
        dag.tasks.update(nodes)
        for key, dependencies in rewired.items():
            dag.tasks[key].depends_on = dependencies
        for key, depth in depths.items():
            dag.tasks[key].depth = depth
        logger.info('任务 %s 已替换，叶子=%s，改接后继=%s', task.task_id, leaves, list(rewired))
        return rewired

    @staticmethod
    def _updated_depths(
        edges: dict[str, list[str]], depths: dict[str, int], affected: set[str],
    ) -> dict[str, int]:
        for key in TopologicalSorter(edges).static_order():
            if key not in depths:
                raise ValueError(f'消解方案引用不存在的任务 {key}')
            if key in affected or any(dep in affected for dep in edges[key]):
                parent_depth = max((depths[dep] for dep in edges[key]), default=-1)
                depths[key] = max(depths[key], parent_depth + 1)
                affected.add(key)
        return {key: depths[key] for key in affected}

    def _read_inputs(self, dag: TaskDAG, task: Task) -> list[Artifact]:
        '''保留显式输入顺序，再按前置任务顺序追加。调用方持有调度锁。'''
        sources: dict[str, str | None] = dict.fromkeys(task.input_artifacts)
        for dep in task.depends_on:
            parent = dag.tasks[dep]
            if parent.status is not TaskStatus.DONE or not parent.output_artifact_id:
                raise ValueError(f'前置任务 {dep} 尚无已验收产物')
            if sources.get(parent.output_artifact_id) not in (None, dep):
                raise ValueError(f'不同前置任务共用了成果物 {parent.output_artifact_id}')
            sources[parent.output_artifact_id] = dep

        inputs = []
        for artifact_id, producer in sources.items():
            artifact = self.store.get_artifact(artifact_id)
            if artifact is None or artifact.artifact_id != artifact_id:
                raise ValueError(f'输入成果物 {artifact_id} 缺失或已退役')
            if producer is not None and artifact.task_id != producer:
                raise ValueError(f'输入成果物 {artifact_id} 不属于任务 {producer}')
            source = dag.tasks.get(artifact.task_id)
            if source is not None and (
                source.status is not TaskStatus.DONE or source.output_artifact_id != artifact_id
            ):
                raise ValueError(f'输入成果物 {artifact_id} 的来源任务未通过验收')
            inputs.append(artifact)
        return inputs

    def _archive(
        self, dag: TaskDAG, task: Task, artifact: Artifact, superseded: list[Artifact],
    ) -> bool:
        '''在主循环放行下游前复核来源，写入有效产物，补全反向消费记录。'''
        if not artifact.provenance or artifact.task_id != task.task_id or not artifact.artifact_id:
            raise ValueError('成果物缺少 ID 或来源信息不匹配')
        if self.store.get_artifact(artifact.artifact_id) is not None:
            raise ValueError(f'成果物 ID 已存在：{artifact.artifact_id}')
        try:
            parents = self._read_inputs(dag, task)
        except (KeyError, ValueError):
            if self._rollback_dependency(dag, task):
                return False
            raise
        try:
            saved_id = self.store.save_artifact(artifact)
            if saved_id != artifact.artifact_id or self.store.get_artifact(saved_id) is None:
                raise ValueError(f'成果物 {artifact.artifact_id} 写入后不可用')
            for peer in superseded:
                if not self.store.retire_artifact(peer.artifact_id):
                    raise ValueError(f'无法退役语义冲突成果物 {peer.artifact_id}')
            if self._cancel_event.is_set():
                raise CancelledError('归档期间任务被取消')
        except Exception:
            # 存储端可能已经写入后才报告失败，撤销本次写入的可见性。
            self.store.retire_artifact(artifact.artifact_id)
            for peer in superseded:
                if self.store.get_artifact(peer.artifact_id) is None:
                    self.store.save_artifact(peer)
            raise
        for parent in parents:
            if parent.provenance is not None:
                parent.provenance.consumed_by.append(artifact.provenance.produced_by)
        return True

    # ──────────────────────────────────────────
    def _set_status(self, dag: TaskDAG, task_id: str, status: TaskStatus) -> None:
        '''状态转移统一走锁：并发后多个线程会同时改同一张图。

        已判定超时的任务直接忽略写入 —— 它的线程还在跑，不能再把 FAILED 覆盖回 DONE。
        '''
        with self._lock:
            if task_id in self._timed_out:
                return
            dag.update_status(task_id, status)

    def _fail_quietly(self, dag: TaskDAG, task_id: str) -> None:
        '''把任务置 FAILED；转移非法（例如还停在 BIDDING）时只记日志。

        不抛异常：主循环靠「没有就绪任务且没有在跑任务」退出，不会死锁。
        '''
        try:
            self._set_status(dag, task_id, TaskStatus.FAILED)
        except (KeyError, ValueError):
            logger.error('任务 %s 当前状态不允许置 FAILED，保持原状', task_id)

    def _sweep_timeouts(
        self,
        dag: TaskDAG,
        pending: dict[Future, Task],
        submitted_at: dict[Future, float],
    ) -> None:
        '''超时只标记、不终止线程：worker 仍在跑，后续写状态会被 `_set_status` 忽略。'''
        now = time.monotonic()
        overdue = [f for f in pending if now - submitted_at[f] > self._task_timeout]
        for future in overdue:
            task = pending.pop(future)
            submitted_at.pop(future, None)
            with self._lock:
                self._inflight.discard(task.task_id)
            logger.error(
                '任务 %s 超过 %.0fs 未完成，置 FAILED（线程仍在跑，后续写入会被忽略）',
                task.task_id, self._task_timeout,
            )
            self._fail_quietly(dag, task.task_id)
            with self._lock:
                self._timed_out.add(task.task_id)

    # ──────────────────────────────────────────
    def _run_one(
        self, task: Task, dag: TaskDAG, relaxed: set[str],
        feedback_by_task: dict[str, QualityResult] | None = None,
    ) -> _TaskResult:
        '''记录一次任务尝试，返回待归档的产物或待校验的替代方案。'''
        if feedback_by_task is None:
            feedback_by_task = {}
        with get_tracer().span('task.run', task_id=task.task_id):
            return self._run_one_body(task, dag, relaxed, feedback_by_task)

    def _run_one_body(
        self, task: Task, dag: TaskDAG, relaxed: set[str],
        feedback_by_task: dict[str, QualityResult],
    ) -> _TaskResult:
        '''跑一个任务：造契约 → 竞标 → 执行 → 门控 → 归档/重试。'''
        with self._lock:
            if self._cancel_event.is_set() or task.task_id in self._timed_out:
                return None
            relax = task.task_id in relaxed
            dag.update_status(task.task_id, TaskStatus.BIDDING)
            try:
                inputs = self._read_inputs(dag, task)
            except Exception as exc:  # noqa: BLE001 - Store 读取异常也不能派发残缺的契约
                logger.error('任务 %s 无法准备输入：%s', task.task_id, exc)
                dag.update_status(task.task_id, TaskStatus.IMPOSSIBLE)
                return None
            task.input_artifacts = [art.artifact_id for art in inputs]
            contract = self._make_contract(
                task, relax=relax, retry_feedback=feedback_by_task.get(task.task_id),
            )

        # 竞标与置 busy 必须是一个临界区：ADR-10 要求 busy 的 Agent 在竞标阶段就被过滤掉，
        # 不加锁的话两个线程会同时把同一个 Agent 授标（TOCTOU）。
        with self._award_lock:
            award = self.auctioneer.auction(contract, self._agents)
            agent = None
            if award.winner is not None:
                agent = next(a for a in self._agents if a.agent_id == award.winner.agent_id)
                agent.set_busy(True)       # 在释放授标锁前独占中标 Agent
        if agent is None:
            self._handle_no_bid(task, dag, award, relaxed)
            return None

        with self._lock:
            relaxed.discard(task.task_id)          # 中标后清掉放宽标记，后续重试重新计算
            self._busy_since.pop(task.task_id, None)   # 中标后清掉等空闲计时，避免后续重试提前超限
        self._set_status(dag, task.task_id, TaskStatus.RUNNING)
        with self._lock:
            self._dispatched = True
        # CLI 注入的根沙箱由多个 Agent 共享。只替换本次中标者的引用。
        root_sandbox = getattr(agent, 'sandbox', None)
        try:
            # 等待授标时输入可能被退役，执行前按当前快照重新读取。
            if inputs:
                with self._lock:
                    inputs = self._read_inputs(dag, task)
            if root_sandbox is not None:
                agent.sandbox = root_sandbox.for_task(contract.task_id)
                if inputs:
                    materialize_inputs(agent.sandbox, inputs)
            if self._cancel_event.is_set() or task.status is not TaskStatus.RUNNING:
                self._fail_quietly(dag, task.task_id)
                return None
            artifact = agent.execute(contract)
        except Exception as exc:           # noqa: BLE001 - §4.6：单任务失败不得拖垮整个 run
            logger.exception('任务 %s 执行异常，置 FAILED', task.task_id)
            self._record_attempt_exception(dag, task, contract, 'execute', exc)
            return None
        finally:
            # 先恢复再释放，防止下次授标从上一次的任务目录继续派生。
            # 主循环标记超时时，仍由实际执行的线程负责清理。
            if root_sandbox is not None:
                agent.sandbox = root_sandbox
            agent.set_busy(False)

        self._set_status(dag, task.task_id, TaskStatus.REVIEWING)
        checks_impact = (
            isinstance(self.quality_gate, QualityGate) and self.quality_gate.store is self.store
        )
        try:
            baseline_ids = (
                frozenset(item.artifact_id for item in self.store.all_artifacts())
                if checks_impact else frozenset()
            )
            result = self.quality_gate.review(artifact, contract)
        except Exception as exc:           # noqa: BLE001 - §4.6：门控异常同样只影响本任务
            logger.exception('任务 %s 门控异常，置 FAILED', task.task_id)
            self._record_attempt_exception(dag, task, contract, 'gate', exc)
            return None

        if result.passed or (checks_impact and result.layer == 'impact' and result.conflicts):
            provenance = Provenance(
                produced_by=contract.contract_id,
                agent_id=agent.agent_id,
                parent_artifact_ids=task.input_artifacts,
            )
            candidate = artifact.model_copy(update={'quality': result.score, 'provenance': provenance})
            if checks_impact:
                return _ImpactCandidate(candidate, contract, baseline_ids, result)
            return candidate

        # 不通过 → 重试，额度耗尽则重规划
        with self._lock:
            if task.status is not TaskStatus.REVIEWING or task.task_id in self._timed_out:
                return None
            task.retry_count += 1
            cancelled = self._cancel_event.is_set()
            can_retry = task.retry_count < task.max_retries
            at_depth_limit = not can_retry and task.depth >= MAX_REPLAN_DEPTH
            if cancelled or at_depth_limit:
                dag.update_status(task.task_id, TaskStatus.FAILED)
            self._record_event(
                EventType.GATE_FAILED, task, attempt=contract.retry_attempt,
                layer=result.layer, reason=result.feedback, status=task.status.value,
            )
            if cancelled:
                return None
            if can_retry:
                # 在重新置 PENDING 之前保存快照，避免并发任务混用或修改门控结果。
                feedback_by_task[task.task_id] = result.model_copy(deep=True)
                dag.update_status(task.task_id, TaskStatus.PENDING)
                self._record_event(EventType.RETRY_SCHEDULED, task, attempt=task.retry_count + 1)
                logger.info('任务 %s 重试 %d/%d', task.task_id, task.retry_count, task.max_retries)
                return None
            if at_depth_limit:
                logger.warning('任务 %s 重试耗尽，深度达上限', task.task_id)
                return None
            failed = task.model_copy(deep=True)

        # Planner 可能调用模型，在 worker 中锁外运行。原任务保持 REVIEWING 等待提交。
        try:
            replacement, leaves = self.planner.replan(failed, f'{result.layer}: {result.feedback}')
        except Exception as exc:  # noqa: BLE001 - 规划失败仅终止本任务
            logger.exception('任务 %s 重规划失败', task.task_id)
            with self._lock:
                if task.task_id not in self._timed_out:
                    dag.update_status(task.task_id, TaskStatus.FAILED)
                    self._record_event(
                        EventType.REPLAN_TRIGGERED, task, status=task.status.value, reason=str(exc),
                    )
            return None
        return replacement, leaves

    # ──────────────────────────────────────────
    @staticmethod
    def _review_semantics(
        candidate: _ImpactCandidate, peers: list[Artifact], judge: LLMGateway,
    ) -> _ImpactCandidate:
        with get_tracer().span('impact.archive', task_id=candidate.artifact.task_id):
            compared = compare_semantic_impact(candidate.artifact, peers, judge=judge)
        checked_ids = candidate.semantic_checked_ids.union(peer.artifact_id for peer in peers)
        return replace(
            candidate,
            semantic_checked_ids=checked_ids,
            semantic_comparisons=candidate.semantic_comparisons + tuple(compared),
        )

    def _check_before_archive(
        self, task: Task, candidate: _ImpactCandidate, committed: dict[str, Artifact],
    ) -> list[Conflict]:
        """主循环持锁复核新入库的产物。这里只运行确定性影响检查。"""
        new_artifacts = [item for key, item in committed.items() if key not in candidate.baseline_ids]
        conflicts = list(candidate.review.conflicts)
        if new_artifacts:
            _, found = self.quality_gate._check_impact(
                candidate.artifact, candidate.contract, new_artifacts,
            )
            conflicts.extend(found)

        blockers = {}
        consumed = set(candidate.contract.input_artifacts)
        authorized = self._serialized_inputs.get(task.task_id, set())
        for conflict in conflicts:
            peers = set(conflict.artifact_ids) - {candidate.artifact.artifact_id}
            if peers and not peers <= committed.keys():
                continue
            # 只有消解方案明确放行且本次实际读取的产物，才允许串行写同一路径。
            if conflict.conflict_type is ConflictType.FILE_WRITE and peers and all(
                key in consumed and key in authorized and committed[key].task_id in task.depends_on
                for key in peers
            ):
                continue
            key = (conflict.conflict_type, tuple(sorted(peers)), conflict.description)
            blockers.setdefault(key, conflict)
        return list(blockers.values())

    def _evaluate_archive_comparisons(
        self, dag: TaskDAG, task: Task, candidate: _ImpactCandidate, committed: dict[str, Artifact],
    ) -> tuple[list[Conflict], list[tuple[Artifact, Conflict]]]:
        blockers = []
        superseded = []
        for conflict, resolution in candidate.semantic_comparisons:
            peer_id, _ = conflict.artifact_ids  # 共享检测按「已入库、候选」顺序返回。
            peer = committed.get(peer_id)
            if peer is None:
                continue
            self._record_event(
                EventType.CONFLICT_DETECTED, task, conflict_id=conflict.conflict_id,
                artifact_ids=conflict.artifact_ids.copy(), reason=conflict.description,
            )
            preferred = resolution.preferred_artifact_id
            if preferred == peer_id:
                self._record_event(
                    EventType.CONFLICT_RESOLVED, task, conflict_id=conflict.conflict_id,
                    preferred_artifact_id=peer_id, discard_artifact_ids=[],
                )
            if preferred == candidate.artifact.artifact_id:
                producer = dag.tasks.get(peer.task_id)
                # DONE 保留历史。若还有消费者，必须先处理依赖，不能直接退役旧产物。
                if (producer is not None and producer.status is TaskStatus.DONE
                        and producer.output_artifact_id == peer_id
                        and not (peer.provenance and peer.provenance.consumed_by)
                        and not any(
                            peer_id in item.input_artifacts or peer.task_id in item.depends_on
                            for item in dag.tasks.values()
                        )):
                    superseded.append((peer, conflict))
                    continue
                conflict = conflict.model_copy(update={
                    'description': f'{conflict.description}。无法安全退役 {peer_id}，保留冲突。',
                })
            blockers.append(conflict)
        return blockers, superseded

    def _reject_impact(
        self, dag: TaskDAG, task: Task, candidate: _ImpactCandidate, conflicts: list[Conflict],
        feedback_by_task: dict[str, QualityResult] | None,
    ) -> None:
        task.retry_count += 1
        message = '\n'.join(item.description for item in conflicts)
        logger.warning('任务 %s 归档前影响校验拒绝：%s', task.task_id, message)
        retry = (feedback_by_task is not None and task.retry_count < task.max_retries
                 and not self._cancel_event.is_set())
        next_status = TaskStatus.PENDING if retry else TaskStatus.FAILED
        self._record_event(
            EventType.GATE_FAILED, task, attempt=candidate.contract.retry_attempt,
            layer='impact', reason=message, status=next_status.value,
        )
        if next_status is TaskStatus.FAILED or feedback_by_task is None:
            dag.update_status(task.task_id, TaskStatus.FAILED)
            return

        prerequisites = task.depends_on.copy()
        serialized_inputs: set[str] = set()
        for conflict in conflicts:
            if conflict.conflict_type is not ConflictType.FILE_WRITE:
                continue
            for key in conflict.task_ids:
                producer = dag.tasks.get(key)
                if (producer is not None and producer.status is TaskStatus.DONE
                        and producer.output_artifact_id is not None
                        and producer.output_artifact_id in conflict.artifact_ids
                        and key not in prerequisites):
                    prerequisites.append(key)
                    serialized_inputs.add(producer.output_artifact_id)
        if prerequisites != task.depends_on:
            edges = {key: item.depends_on for key, item in dag.tasks.items()}
            edges[task.task_id] = prerequisites
            try:
                depths = self._updated_depths(edges, {k: t.depth for k, t in dag.tasks.items()}, {task.task_id})
            except (CycleError, ValueError):
                logger.warning('任务 %s 无法建立串行依赖，保留原图并按冲突反馈重试', task.task_id)
            else:
                task.depends_on = prerequisites
                self._serialized_inputs.setdefault(task.task_id, set()).update(serialized_inputs)
                for key, depth in depths.items():
                    dag.tasks[key].depth = depth

        details = [item for item in candidate.review.details if item.layer != 'impact']
        details.append(LayerResult(layer='impact', passed=False, message=message))
        feedback_by_task[task.task_id] = QualityResult(
            passed=False, layer='impact', score=candidate.review.score,
            feedback=message, details=details, conflicts=conflicts,
        )
        dag.update_status(task.task_id, TaskStatus.PENDING)
        self._record_event(EventType.RETRY_SCHEDULED, task, attempt=task.retry_count + 1)

    @staticmethod
    def _make_contract(
        task: Task, relax: bool, retry_feedback: QualityResult | None = None,
    ) -> Contract:
        '''造契约。relax=True 时只放大资源，**不动 quality_threshold**（§4.2 / §5.1）。

        ⚠️ 只自动执行 scale 类建议（deadline_steps / max_tokens）。
           建议里 drop 类（削减 required_tools）等于降低能力门槛，需人工确认，
           所以这里不自动执行 —— 那种任务会按「放宽后仍无人」判 IMPOSSIBLE。
        '''
        constraints = ContractConstraints()
        deadline_steps = DEFAULT_TASK_STEPS
        if relax:
            deadline_steps = int(deadline_steps * RELAX_FACTOR)
            constraints = constraints.model_copy(
                update={'max_tokens': int(constraints.max_tokens * RELAX_FACTOR)}
            )
        return Contract(
            task_id=task.task_id,
            task_type=task.task_type,            # ⚠️ 必须传下去，别在描述里猜
            description=task.description,
            input_artifacts=task.input_artifacts,
            constraints=constraints,
            deadline_steps=deadline_steps,
            retry_attempt=task.retry_count + 1,
            retry_feedback=(
                retry_feedback.model_copy(deep=True) if retry_feedback is not None else None
            ),
        )

    def _handle_no_bid(self, task: Task, dag: TaskDAG, award, relaxed: set[str]) -> None:
        '''无人应标的三路处理（§3.13）。

        ⚠️ ALL_BUSY 是「等得到」的：既不消耗放宽额度，也不判 IMPOSSIBLE，
           否则几个能接的 Agent 同时忙，就会把一个健康任务永久判死。
           按墙钟等，超过 MAX_BUSY_WAIT_SECONDS 时置 `_stalled`，主循环返回部分结果，不伪造终态。
        ⚠️ 只有全 scale 建议才会自动放宽；drop 类（削 required_tools）需人工确认，
           drop-only 或混合建议都直接走第三路 IMPOSSIBLE，避免白跑一轮。
        '''
        if award.reason is NoBidReason.ALL_BUSY:
            now = time.monotonic()
            with self._lock:
                first = self._busy_since.setdefault(task.task_id, now)
                waited = now - first
            self._set_status(dag, task.task_id, TaskStatus.PENDING)
            if waited >= MAX_BUSY_WAIT_SECONDS:
                logger.error(
                    '任务 %s 已等空闲 %.1fs 仍无人可接：调度层可能卡住，检查 is_busy 是否有人释放',
                    task.task_id, waited,
                )
                with self._lock:
                    self._stalled = True
            else:
                logger.warning(
                    '任务 %s 无人应标：能接的都忙着（已等 %.1fs），等下一轮', task.task_id, waited
                )
            return

        with self._lock:
            self._busy_since.pop(task.task_id, None)
            already_relaxed = task.task_id in relaxed
        scale_hints = [h for h in award.relax_hints if h.action == 'scale']
        # drop 是降低能力门槛，需人工确认；只有全是 scale 建议时才自动放宽一次。
        if scale_hints and len(scale_hints) == len(award.relax_hints) and not already_relaxed:
            with self._lock:
                relaxed.add(task.task_id)
            self._set_status(dag, task.task_id, TaskStatus.PENDING)
            logger.warning(
                '任务 %s 无人应标（%s），按建议 %s 放宽后重发',
                task.task_id, award.reason, [h.field for h in scale_hints],
            )
            return
        self._set_status(dag, task.task_id, TaskStatus.IMPOSSIBLE)
        logger.warning(
            '任务 %s 判定 impossible，原因=%s，缺口=%s',
            task.task_id, award.reason,
            [r.detail for r in award.rejections if r.reason is not None],
        )
