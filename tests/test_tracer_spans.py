'''W7 7.1：Tracer 的 span 句柄、退出时补写属性，以及 span 落盘/读回。'''

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path

import pytest

import contractnet.observability.tracer as tracer_module
from contractnet.observability import (
    Span,
    get_spans,
    get_tracer,
    load_spans,
    reset_tracer,
    save_spans,
)


def test_span_handle_set_writes_final_attributes_without_changing_console(capsys):
    reset_tracer()
    tracer = get_tracer()

    with tracer.span('auction.round', candidates=2) as span:
        assert isinstance(span, Span)
        span.set('winner', 'coder')

    out = capsys.readouterr().out
    assert '▶ auction.round candidates=2' in out
    assert '◀ auction.round ' in out
    assert 'winner' not in out, 'span.set 的补写属性不应改变控制台打印格式'

    (record,) = tracer.spans()
    assert record.name == 'auction.round'
    assert record.attributes == {'candidates': 2, 'winner': 'coder'}
    assert record.trace_id == tracer.trace_id
    assert record.parent_span_id is None
    assert record.duration_ms >= 0


def test_span_set_accepts_none_and_keeps_nested_values():
    reset_tracer()
    tracer = get_tracer()

    with tracer.span('auction.bid', agent_id='a') as span:
        span.set('score', 0.75)
        span.set('winner', None)                          # winner 为 None 也可以 set
        span.set('note', {'x': 1, 'tags': ['a', 'b']})    # 嵌套 dict / list 保留

    (record,) = tracer.spans()
    assert record.attributes['agent_id'] == 'a'
    assert record.attributes['score'] == 0.75
    assert record.attributes['winner'] is None
    assert record.attributes['note'] == {'x': 1, 'tags': ['a', 'b']}


def test_nested_span_has_parent_id_and_siblings_share_it():
    reset_tracer()
    tracer = get_tracer()

    with tracer.span('goal') as goal:
        with tracer.span('task.run', task_id='a') as first:
            with tracer.span('auction.round') as inner:
                pass
        with tracer.span('task.run', task_id='b') as second:
            pass

    assert inner.parent_span_id == first.span_id
    assert first.parent_span_id == goal.span_id == second.parent_span_id
    assert first.span_id != second.span_id
    assert {span.name for span in tracer.spans()} == {'goal', 'task.run', 'auction.round'}


def test_exception_inside_span_still_records_attributes_and_duration():
    reset_tracer()
    tracer = get_tracer()

    with pytest.raises(RuntimeError):
        with tracer.span('gate.semantic') as span:
            span.set('layer', 'semantic')
            raise RuntimeError('boom')

    (record,) = tracer.spans()
    assert record.attributes['layer'] == 'semantic'
    assert record.duration_ms > 0


def test_concurrent_tasks_inherit_goal_parent_from_context():
    reset_tracer()
    tracer = get_tracer()

    def run(task_id: str) -> Span:
        with tracer.span('task.run', task_id=task_id) as span:
            return span

    with tracer.span('goal') as goal:
        contexts = [copy_context() for _ in range(2)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            spans = [
                pool.submit(context.run, run, f't{i}').result()
                for i, context in enumerate(contexts)
            ]

    assert [span.parent_span_id for span in spans] == [goal.span_id] * 2
    assert all(span.trace_id == tracer.trace_id for span in spans)
    assert len(tracer.spans()) == 3


def test_save_and_load_spans_roundtrip_and_filter(tmp_path):
    reset_tracer()
    tracer = get_tracer()

    with tracer.span('auction.round', candidates=1) as span:
        span.set('winner', '中文赢家')
    with tracer.span('auction.bid', agent_id='a') as bid:
        bid.set('score', 0.5)

    path = tmp_path / 'trace_a' / 'spans.jsonl'
    assert save_spans(path, trace_id=tracer.trace_id) == 2
    assert load_spans(path) == tracer.spans()
    assert load_spans(path, trace_id=tracer.trace_id) == tracer.spans()
    assert load_spans(path, trace_id='no-such') == []


def test_save_spans_overwrites_and_load_reports_bad_line(tmp_path):
    reset_tracer()
    tracer = get_tracer()

    with tracer.span('a'):
        pass
    path = tmp_path / 'spans.jsonl'
    assert tracer.save_spans(path) == 1

    with tracer.span('b'):
        pass
    assert tracer.save_spans(path) == 2
    assert [span.name for span in load_spans(path)] == ['a', 'b']

    bad = tmp_path / 'bad.jsonl'
    bad.write_text('{oops}\n', encoding='utf-8')
    with pytest.raises(ValueError, match='第 1 行'):
        load_spans(bad)


def test_reset_tracer_starts_a_fresh_span_list():
    reset_tracer()
    with get_tracer().span('a'):
        pass
    assert len(get_spans()) == 1

    reset_tracer()
    assert get_spans() == []


# ──────────────────────────────────────────────
# 原子替换（#130 复审要求）
# ──────────────────────────────────────────────
def test_save_spans_replaces_atomically_and_old_file_stays_until_replace(tmp_path, monkeypatch):
    reset_tracer()
    tracer = get_tracer()
    with tracer.span('first'):
        pass
    path = tmp_path / 'spans.jsonl'
    tracer.save_spans(path)
    old_text = path.read_text(encoding='utf-8')
    with tracer.span('second'):
        pass

    seen = {}
    real_replace = tracer_module.os.replace

    def spy_replace(src, dst):
        # 替换发生的那一刻，旧文件必须仍是完整的旧内容
        seen['old'] = Path(dst).read_text(encoding='utf-8')
        seen['src'] = Path(src)
        seen['dst'] = Path(dst)
        return real_replace(src, dst)

    monkeypatch.setattr(tracer_module.os, 'replace', spy_replace)

    assert tracer.save_spans(path) == 2

    assert seen['old'] == old_text, '替换前旧文件必须完整可读'
    assert seen['src'].parent == seen['dst'].parent, '临时文件必须与目标同目录'
    assert [span.name for span in load_spans(path)] == ['first', 'second']
    assert not seen['src'].exists(), '替换成功后临时文件不应残留'


def test_save_spans_write_failure_keeps_old_file_and_cleans_temp(tmp_path, monkeypatch):
    reset_tracer()
    tracer = get_tracer()
    with tracer.span('one'):
        pass
    path = tmp_path / 'spans.jsonl'
    tracer.save_spans(path)
    old_text = path.read_text(encoding='utf-8')
    with tracer.span('two'):
        pass

    real_dump = Span.model_dump_json
    calls = {'n': 0}

    def flaky_dump(self, *args, **kwargs):
        calls['n'] += 1
        if calls['n'] == 2:          # 写到第二条时失败
            raise OSError('disk full')
        return real_dump(self, *args, **kwargs)

    monkeypatch.setattr(Span, 'model_dump_json', flaky_dump)

    with pytest.raises(OSError, match='disk full'):
        tracer.save_spans(path)

    assert path.read_text(encoding='utf-8') == old_text, '写入失败时旧文件必须完好'
    assert [span.name for span in load_spans(path)] == ['one']
    assert [entry.name for entry in tmp_path.iterdir()] == ['spans.jsonl'], (
        '写入失败后临时文件必须已清理'
    )


# ──────────────────────────────────────────────
# 退出快照 / 返回值隔离（#130 复审要求）
# ──────────────────────────────────────────────
def test_exited_span_handle_and_spans_copies_do_not_change_history(tmp_path):
    reset_tracer()
    tracer = get_tracer()
    nested = {'nested': [1, 2], 'inner': {'k': 'v'}}

    with tracer.span('auction.round', candidates=2) as span:
        span.set('winner', 'coder')
        span.set('meta', nested)

    expected = {
        'candidates': 2,
        'winner': 'coder',
        'meta': {'nested': [1, 2], 'inner': {'k': 'v'}},
    }
    assert tracer.spans()[0].attributes == expected

    # 1) 改退出后的句柄（含嵌套属性），历史记录不变
    span.set('winner', 'changed')
    span.attributes['candidates'] = 99
    span.attributes['meta']['nested'].append(3)
    span.attributes['meta']['inner']['k'] = 'changed'
    assert tracer.spans()[0].attributes == expected

    # 2) 改 spans() 返回的记录（含嵌套属性），内部历史不变
    copy = tracer.spans()[0]
    copy.attributes['winner'] = 'changed-again'
    copy.attributes['meta']['nested'].append(4)
    copy.attributes['meta']['inner']['k'] = 'mutated'
    assert tracer.spans()[0].attributes == expected

    # 3) 导出再读回，仍是退出时的值
    path = tmp_path / 'spans.jsonl'
    tracer.save_spans(path)
    loaded = load_spans(path)
    assert loaded[0].attributes == expected
