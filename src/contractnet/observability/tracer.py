'''Tracer —— 日志与链路追踪。

为什么从第一天就要有：
    多 Agent 并发时，出了问题没有 trace_id 就完全没法调试。
    等出问题再补是补不回来的 —— 因为日志结构一开始就没设计。

W7：span 同时被记录为结构化对象（`Span`），可导出 JSONL、可读回；
控制台打印格式与 W3 保持一致。
'''

from __future__ import annotations

import contextlib
import logging
import os
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from contextvars import ContextVar
from pathlib import Path

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


def _attr(value: object) -> object:
    '''span 属性只保留可落盘的类型。

    基本类型原样保留；dict / list / tuple / set 递归清理（支持嵌套属性）；
    其他对象转成 str，避免落盘时序列化失败。
    '''
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): _attr(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_attr(item) for item in value]
    return str(value)


class Span(BaseModel):
    '''一个 span 的句柄与落盘记录（§5.10）。

    进入 `with` 时的属性写在 `attributes`；`span.set(key, value)` 可以在
    退出前补写或覆盖属性（如 auction.round 的 winner 要算完才知道）。
    记录在 span 退出时定稿：`attributes` 取最终值，`duration_ms` 为实际耗时。
    '''

    trace_id: str
    span_id: str
    parent_span_id: str | None = None
    name: str
    attributes: dict = Field(default_factory=dict)
    started_at: float
    duration_ms: float = 0.0

    def set(self, key: str, value: object) -> None:
        '''补写一条属性（退出前调用；最终值在 span 结束时写进记录）。'''
        self.attributes[key] = _attr(value)


class Tracer:
    def __init__(self) -> None:
        self.trace_id = uuid.uuid4().hex[:8]
        self._depth: ContextVar[int] = ContextVar('trace_depth', default=0)
        self._stack: ContextVar[tuple[str, ...]] = ContextVar('trace_stack', default=())
        self._spans: list[Span] = []
        self._lock = threading.Lock()

    @contextlib.contextmanager
    def span(self, name: str, **attrs) -> Iterator[Span]:
        '''用法：

        with tracer.span('planner.plan', goal=goal) as span:
            dag = planner.plan(goal)
            span.set('task_count', len(dag.tasks))

        打印形如（格式与 W3 一致，`span.set` 的补写属性不打印）：
        [a1b2c3d4] ▶ planner.plan goal=...
        [a1b2c3d4] ◀ planner.plan 0.02s
        '''
        depth = self._depth.get()
        indent = '  ' * depth
        extra = ' '.join(f'{k}={v}' for k, v in attrs.items())
        print(f'[{self.trace_id}] {indent}▶ {name} {extra}'.rstrip())

        stack = self._stack.get()
        span = Span(
            trace_id=self.trace_id,
            span_id=uuid.uuid4().hex[:8],
            parent_span_id=stack[-1] if stack else None,
            name=name,
            attributes={key: _attr(value) for key, value in attrs.items()},
            started_at=time.time(),
        )
        stack_token = self._stack.set(stack + (span.span_id,))
        depth_token = self._depth.set(depth + 1)
        start = time.perf_counter()
        try:
            yield span
        finally:
            self._depth.reset(depth_token)
            self._stack.reset(stack_token)
            cost = time.perf_counter() - start
            span.duration_ms = cost * 1000
            # 退出时存独立快照：之后调用方再改句柄（含嵌套属性）不会改到历史记录。
            snapshot = span.model_copy(deep=True)
            with self._lock:
                self._spans.append(snapshot)
            task_id = attrs.get('task_id')
            task_label = f' task_id={task_id}' if task_id is not None else ''
            print(f'[{self.trace_id}] {indent}◀ {name} {cost:.3f}s{task_label}')

    def spans(self, trace_id: str | None = None) -> list[Span]:
        '''按退出顺序返回已结束的 span 记录（独立副本，可按 trace_id 过滤）。'''
        with self._lock:
            selected = list(self._spans)
        if trace_id is not None:
            selected = [span for span in selected if span.trace_id == trace_id]
        # 返回独立快照：调用方修改返回值（含嵌套属性）不会污染内部历史。
        return [span.model_copy(deep=True) for span in selected]

    def save_spans(self, path: str | Path, trace_id: str | None = None) -> int:
        '''把 span 记录按 JSONL 写入（可按 trace_id 过滤），返回条数。

        原子写：先写到同目录临时文件，写完关闭后用 os.replace 替换目标文件；
        中途失败时旧文件保持不变，临时文件清理掉（清理失败会记日志，但原异常照抛）。
        '''
        selected = self.spans(trace_id)
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=target.parent, prefix=f'.{target.name}.', suffix='.tmp',
        )
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            with tmp_path.open('w', encoding='utf-8', newline='\n') as fh:
                for span in selected:
                    fh.write(span.model_dump_json() + '\n')
            os.replace(tmp_path, target)
        except BaseException:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError as cleanup_exc:
                logger.warning(
                    'span 临时文件清理失败 %s：%s', tmp_path.name, cleanup_exc,
                )
            raise
        return len(selected)

    @staticmethod
    def load_spans(path: str | Path, trace_id: str | None = None) -> list[Span]:
        '''从 JSONL 按文件顺序读回 span；跳过空白行，坏行抛 ValueError（1 起始行号）。'''
        spans: list[Span] = []
        with Path(path).open('r', encoding='utf-8') as fh:
            for lineno, line in enumerate(fh, 1):
                if not line.strip():
                    continue
                try:
                    spans.append(Span.model_validate_json(line))
                except ValueError as exc:
                    raise ValueError(f'span 日志第 {lineno} 行无法解析：{exc}') from exc
        if trace_id is not None:
            return [span for span in spans if span.trace_id == trace_id]
        return spans

    def record_metric(self, name: str, value: float, tags: dict | None = None) -> None:
        '''记录一条数值指标，供评估阶段汇总。

        TODO(W8): 接入 eval/metrics.py 的指标采集与导出。
        '''
        raise NotImplementedError('W8 实现')


# ──────────────────────────────────────────────
# 进程内共享实例
#
# W3 定的注入方式：全局单例，不走构造参数注入。
# 理由：验收要求「别人加一行 span、不改签名」；构造注入要给
# Orchestrator / Planner / Agent / Auctioneer / QualityGate
# 各加一个 tracer 参数，那是 5 处 §6 冻结签名，每次都要走 RFC。
# 代价是全局状态，所以配一个 reset_tracer() 给测试隔离。
_TRACER: Tracer | None = None


def get_tracer() -> Tracer:
    '''取进程内共享的 tracer，第一次调用时创建。

    用法（别人照抄这两行就够了）：

        from contractnet.observability import get_tracer
        with get_tracer().span('task.run', task_id=task.task_id) as span:
            ...
    '''
    global _TRACER
    if _TRACER is None:
        _TRACER = Tracer()
    return _TRACER


def get_spans(trace_id: str | None = None) -> list[Span]:
    '''取当前共享 tracer 的 span 记录（可按 trace_id 过滤）。'''
    return get_tracer().spans(trace_id)


def save_spans(path: str | Path, trace_id: str | None = None) -> int:
    '''把当前共享 tracer 的 span 记录导出为 JSONL，返回条数。'''
    return get_tracer().save_spans(path, trace_id)


def load_spans(path: str | Path, trace_id: str | None = None) -> list[Span]:
    '''从 JSONL 读回 span 记录（不写回内存）。'''
    return Tracer.load_spans(path, trace_id)


def reset_tracer() -> None:
    '''丢弃共享实例，下次 get_tracer() 会新建一个（测试用）。

    不 reset 的话，多个测试共用一个 trace_id，输出会串在一起，排查时分不清。
    '''
    global _TRACER
    _TRACER = None
