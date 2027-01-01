'''W7 7.3：Dashboard 数据读取层（不依赖 Streamlit）。'''

from __future__ import annotations

import json

from contractnet.core.types import Event, EventType
from contractnet.observability import Span
from dashboard.data import (
    list_runs,
    load_trace,
    run_duration_ms,
    span_tree,
    summarize_tasks,
)


def _write(path, *items):
    path.write_text('\n'.join(item.model_dump_json() for item in items), encoding='utf-8')


def _event(task_id, event_type, ts=1.0, **payload):
    return Event(trace_id='tr1', task_id=task_id, event_type=event_type, ts=ts, payload=payload)


def _span(span_id, name, *, parent=None, task_id=None, start=100.0, duration=1.0):
    attrs = {'task_id': task_id} if task_id else {}
    return Span(trace_id='tr1', span_id=span_id, parent_span_id=parent, name=name,
                attributes=attrs, started_at=start, duration_ms=duration)


def _make_run(tmp_path, events, spans, manifest=None):
    run = tmp_path / 'tr1'
    run.mkdir()
    manifest = manifest or {'trace_id': 'tr1', 'success': True,
                            'artifacts': [{'task_id': 't1', 'artifact_id': 'a1'}]}
    (run / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    _write(run / 'events.jsonl', *events)
    _write(run / 'spans.jsonl', *spans)
    return run


def test_list_runs_and_load_trace_reads_export_dir(tmp_path):
    run = _make_run(tmp_path,
                    [_event('t1', EventType.TASK_CREATED, status='pending')],
                    [_span('s1', 'goal')])
    (summary,) = list_runs(tmp_path)
    assert summary.trace_id == 'tr1' and summary.success is True and summary.task_count == 1
    assert summary.problems == []

    view = load_trace(run)
    assert view.trace_id == 'tr1' and view.problems == []
    assert len(view.events) == 1 and len(view.spans) == 1


def test_load_trace_reports_missing_files_and_bad_lines(tmp_path):
    run = tmp_path / 'tr1'
    run.mkdir()
    bad_line = '{bad}\n' + _event('t1', EventType.TASK_CREATED).model_dump_json()
    (run / 'events.jsonl').write_text(bad_line, encoding='utf-8')
    view = load_trace(run)
    assert any('manifest.json 缺失' in p for p in view.problems)
    assert any('events.jsonl 第 1 行' in p for p in view.problems)
    assert any('spans.jsonl 缺失' in p for p in view.problems)
    assert len(view.events) == 1, '坏行跳过，后面的可读行仍要显示'
    assert list_runs(tmp_path / 'not-exist') == []


def test_summarize_tasks_terminal_status_reason_and_duration(tmp_path):
    events = [
        _event('t1', EventType.TASK_CREATED, status='pending', ts=1),
        _event('t1', EventType.GATE_FAILED, layer='semantic', reason='缺少断言',
               status='failed', ts=2),
        _event('t1', EventType.RETRY_SCHEDULED, attempt=2, ts=3),
        _event('t1', EventType.GATE_PASSED, artifact_id='a1', ts=4),
        _event('t2', EventType.TASK_CREATED, status='pending', ts=1),
        _event('t2', EventType.GATE_FAILED, layer='schema', reason='格式错', status='failed', ts=2),
    ]
    spans = [
        _span('s1', 'goal', duration=20.0),
        _span('s2', 'task.run', parent='s1', task_id='t1', start=100.1, duration=12.5),
        _span('s3', 'task.run', parent='s1', task_id='t2', start=100.2, duration=3.0),
        _span('s4', 'llm_call', parent='s2', task_id='t1', start=100.2, duration=2.0),
    ]
    view = load_trace(_make_run(tmp_path, events, spans))
    states = {state.task_id: state for state in summarize_tasks(view)}

    assert states['t1'].status == 'done' and states['t1'].reason == ''
    assert states['t1'].duration_ms == 12.5
    assert states['t2'].status == 'failed'
    assert states['t2'].reason == 'schema: 格式错'
    assert states['t2'].duration_ms == 3.0


def test_span_tree_nesting_and_run_duration(tmp_path):
    spans = [
        _span('s1', 'goal', start=100.0, duration=20.0),
        _span('s2', 'task.run', parent='s1', task_id='t1', start=100.1, duration=12.5),
        _span('s3', 'llm_call', parent='s2', task_id='t1', start=100.2, duration=2.0),
        _span('s4', 'orphan', parent='missing', start=100.3, duration=1.0),
    ]
    view = load_trace(_make_run(tmp_path, [], spans))
    rows = [(depth, span.name) for depth, span in span_tree(view)]
    assert rows == [(0, 'goal'), (1, 'task.run'), (2, 'llm_call'), (0, 'orphan')]
    assert run_duration_ms(view) == 20.0
    assert run_duration_ms(load_trace(tmp_path / 'empty')) is None
