'''ContractNet Dashboard —— W7 7.3 trace 概览最小页。

用法（在仓库根目录）：
    pip install -e .[dashboard]
    python -X utf8 -m contractnet.cli run --offline --out out "你的目标"
    streamlit run dashboard/app.py
'''

from __future__ import annotations

import sys
from pathlib import Path

import streamlit as st

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dashboard.data import (  # noqa: E402
    list_runs,
    load_trace,
    run_duration_ms,
    span_tree,
    summarize_tasks,
)


def _attrs(span) -> str:
    return ' '.join(f'{key}={value}' for key, value in span.attributes.items())


def _result(success) -> str:
    return '成功' if success else '失败' if success is False else '未知'


def main() -> None:
    st.set_page_config(page_title='ContractNet Trace', layout='wide')
    st.title('ContractNet Trace 概览')
    out = Path(st.sidebar.text_input('运行输出目录（--out）', value=str(ROOT / 'out')))
    runs = list_runs(out)
    if not runs:
        st.info(
            f'没有找到运行记录：{out} 不存在或为空。先运行 '
            '`python -X utf8 -m contractnet.cli run --offline --out out "目标"`。'
        )
        return

    labels = {
        f'{run.trace_id} · {_result(run.success)} · {run.task_count} 个成果物': run
        for run in runs
    }
    run = labels[st.sidebar.radio('运行列表（按 trace ID）', list(labels))]
    view = load_trace(run.path)
    for problem in dict.fromkeys([*run.problems, *view.problems]):
        st.warning(problem)

    success = view.manifest.get('success')
    for col, (label, value) in zip(st.columns(4), [
        ('trace_id', view.trace_id),
        ('结果', _result(success)),
        ('整轮耗时', f'{run_duration_ms(view) or 0:.1f} ms'),
        ('span 数', len(view.spans)),
    ], strict=True):
        col.metric(label, value)

    st.subheader('任务终态 / 失败原因 / 耗时')
    states = summarize_tasks(view)
    if states:
        st.table([{
            'task_id': s.task_id, '终态': s.status, '失败原因': s.reason or '—',
            '耗时 ms': '—' if s.duration_ms is None else f'{s.duration_ms:.1f}',
        } for s in states])
    else:
        st.info('这个 trace 没有任务记录。')

    st.subheader('span 树')
    rows = span_tree(view)
    if rows:
        st.code(
            '\n'.join(
                f'{"  " * depth}{span.name}  {span.duration_ms:.1f}ms  {_attrs(span)}'
                for depth, span in rows
            ),
            language=None,
        )
    else:
        st.info('这个 trace 没有 span 记录。')

    with st.expander('事件（按写入顺序）'):
        if view.events:
            st.table([{
                'ts': f'{event.ts:.3f}', 'task_id': event.task_id or '—',
                'event_type': event.event_type.value, 'payload': str(event.payload)[:200],
            } for event in view.events])
        else:
            st.info('没有事件记录。')


main()
