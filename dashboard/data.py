'''Dashboard 数据读取层（W7 7.3）：不依赖 Streamlit，便于单测。

读取 CLI `run --out <dir>` 产出的 <out>/<trace_id>/ 目录。
'''

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from contractnet.core.types import Event, EventType
from contractnet.observability import Span


@dataclass
class RunSummary:
    trace_id: str
    path: Path
    success: bool | None = None
    task_count: int = 0
    problems: list[str] = field(default_factory=list)


@dataclass
class TraceView:
    trace_id: str
    path: Path
    manifest: dict
    events: list[Event]
    spans: list[Span]
    problems: list[str] = field(default_factory=list)


@dataclass
class TaskState:
    task_id: str
    status: str
    reason: str
    duration_ms: float | None


def _read_json(path: Path, label: str, problems: list[str]) -> Any | None:
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        problems.append(f'{label} 缺失')
    except (OSError, ValueError) as exc:
        problems.append(f'{label} 无法解析：{exc}')
    return None


def _read_jsonl(path: Path, model: Any, label: str, problems: list[str]) -> list:
    if not path.exists():
        problems.append(f'{label} 缺失')
        return []
    try:
        lines = path.read_text(encoding='utf-8').splitlines()
    except OSError as exc:
        problems.append(f'{label} 无法读取：{exc}')
        return []
    items = []
    for lineno, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            items.append(model.model_validate_json(line))
        except ValueError as exc:
            problems.append(f'{label} 第 {lineno} 行无法解析：{exc}')
    return items


def list_runs(out_dir: str | Path) -> list[RunSummary]:
    '''列出 <out>/<trace_id>/ 运行目录；目录不存在返回空列表。'''
    root = Path(out_dir)
    if not root.is_dir():
        return []
    runs = []
    for path in sorted(entry for entry in root.iterdir() if entry.is_dir()):
        problems: list[str] = []
        manifest = _read_json(path / 'manifest.json', 'manifest.json', problems)
        manifest = manifest if isinstance(manifest, dict) else {}
        runs.append(RunSummary(
            trace_id=str(manifest.get('trace_id') or path.name), path=path,
            success=manifest.get('success'),
            task_count=len(manifest.get('artifacts') or []), problems=problems,
        ))
    return runs


def load_trace(run_dir: str | Path) -> TraceView:
    '''读一个运行目录；坏行进入 problems，其余可读内容照常返回。'''
    path = Path(run_dir)
    problems: list[str] = []
    manifest = _read_json(path / 'manifest.json', 'manifest.json', problems)
    manifest = manifest if isinstance(manifest, dict) else {}
    events = _read_jsonl(path / 'events.jsonl', Event, 'events.jsonl', problems)
    spans = _read_jsonl(path / 'spans.jsonl', Span, 'spans.jsonl', problems)
    return TraceView(
        trace_id=str(manifest.get('trace_id') or path.name), path=path, manifest=manifest,
        events=events, spans=spans, problems=problems,
    )


def task_durations(view: TraceView) -> dict[str, float]:
    '''每个任务的耗时：优先 task.run span，没有则用该 task_id 的 span 之和。'''
    sums: dict[str, float] = {}
    task_run: dict[str, float] = {}
    for span in view.spans:
        task_id = span.attributes.get('task_id')
        if not task_id:
            continue
        key = str(task_id)
        sums[key] = sums.get(key, 0.0) + span.duration_ms
        if span.name == 'task.run':
            task_run[key] = span.duration_ms
    return {key: task_run.get(key, sums[key]) for key in sums}


def summarize_tasks(view: TraceView) -> list[TaskState]:
    '''从事件推导每个任务的终态、失败原因与耗时（按事件写入顺序，最后一个为准）。'''
    events_by_task: dict[str, list[Event]] = {}
    for event in view.events:
        if event.task_id:
            events_by_task.setdefault(event.task_id, []).append(event)
    artifact_ids = {
        str(entry['task_id'])
        for entry in view.manifest.get('artifacts') or []
        if isinstance(entry, dict) and entry.get('task_id')
    }
    for task_id in artifact_ids:
        events_by_task.setdefault(task_id, [])
    durations = task_durations(view)
    states = []
    for task_id, events in events_by_task.items():
        status = 'done' if task_id in artifact_ids and not events else 'pending'
        last_reason = ''
        for event in events:
            payload = event.payload or {}
            if event.event_type is EventType.GATE_PASSED:
                status = 'done'
            elif payload.get('status'):
                status = str(payload['status'])
            if event.event_type is EventType.GATE_FAILED:
                layer = payload.get('layer', '')
                reason = payload.get('reason', '')
                last_reason = f'{layer}: {reason}' if layer else str(reason)
            elif event.event_type is EventType.REPLAN_TRIGGERED and payload.get('reason'):
                last_reason = str(payload['reason'])
            elif event.event_type is EventType.CONFLICT_DETECTED and payload.get('reason'):
                last_reason = str(payload['reason'])
        states.append(TaskState(
            task_id=task_id,
            status=status,
            reason='' if status == 'done' else last_reason,
            duration_ms=durations.get(task_id),
        ))
    return states


def span_tree(view: TraceView) -> list[tuple[int, Span]]:
    '''按 parent_span_id 组织成 (depth, span) 的行，按 started_at 排同层。'''
    ids = {span.span_id for span in view.spans}
    children: dict[str | None, list[Span]] = {}
    for span in view.spans:
        parent = span.parent_span_id if span.parent_span_id in ids else None
        children.setdefault(parent, []).append(span)

    rows: list[tuple[int, Span]] = []

    def walk(parent: str | None, depth: int) -> None:
        for child in sorted(children.get(parent, []), key=lambda s: s.started_at):
            rows.append((depth, child))
            walk(child.span_id, depth + 1)

    walk(None, 0)
    return rows


def run_duration_ms(view: TraceView) -> float | None:
    '''整轮耗时：goal span；没有则用所有 span 的最早开始到最晚结束。'''
    goals = [span.duration_ms for span in view.spans if span.name == 'goal']
    if goals:
        return max(goals)
    if not view.spans:
        return None
    start = min(span.started_at for span in view.spans) * 1000
    end = max(span.started_at * 1000 + span.duration_ms for span in view.spans)
    return end - start
