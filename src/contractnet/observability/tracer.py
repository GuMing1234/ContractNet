'''Tracer —— 日志与链路追踪。

为什么从第一天就要有：
    多 Agent 并发时，出了问题没有 trace_id 就完全没法调试。
    等出问题再补是补不回来的 —— 因为日志结构一开始就没设计。

现在先用最简版（打印 + 计时），W7 再考虑接 OpenTelemetry。
'''

from __future__ import annotations

import contextlib
import time
import uuid
from contextlib import AbstractContextManager as ContextManager
from contextvars import ContextVar


class Tracer:
    def __init__(self) -> None:
        self.trace_id = uuid.uuid4().hex[:8]
        self._depth: ContextVar[int] = ContextVar('trace_depth', default=0)

    @contextlib.contextmanager
    def span(self, name: str, **attrs) -> ContextManager:
        '''用法：

        with tracer.span('planner.plan', goal=goal):
            dag = planner.plan(goal)

        对于调用后才知道的字段，可用 with ... as record，在退出前调用
        record(total_tokens=...)。结果只属于当前 span，随结束行输出。

        打印形如：
        [a1b2c3d4] ▶ planner.plan goal=...
        [a1b2c3d4] ◀ planner.plan 0.02s
        '''
        depth = self._depth.get()
        indent = '  ' * depth
        extra = ' '.join(f'{k}={v}' for k, v in attrs.items())
        print(f'[{self.trace_id}] {indent}▶ {name} {extra}'.rstrip())
        token = self._depth.set(depth + 1)
        results = {}
        start = time.perf_counter()
        try:
            yield results.update
        except Exception as exc:
            results.update(status='error', error_type=type(exc).__name__)
            raise
        finally:
            self._depth.reset(token)
            cost = time.perf_counter() - start
            task_id = attrs.get('task_id')
            task_label = f' task_id={task_id}' if task_id is not None else ''
            fields = ''.join(f' {k}={v}' for k, v in results.items())
            print(f'[{self.trace_id}] {indent}◀ {name} {cost:.3f}s{fields}{task_label}')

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
        with get_tracer().span('task.run', task_id=task.task_id):
            ...
    '''
    global _TRACER
    if _TRACER is None:
        _TRACER = Tracer()
    return _TRACER


def reset_tracer() -> None:
    '''丢弃共享实例，下次 get_tracer() 会新建一个（测试用）。

    不 reset 的话，多个测试共用一个 trace_id，输出会串在一起，排查时分不清。
    '''
    global _TRACER
    _TRACER = None
