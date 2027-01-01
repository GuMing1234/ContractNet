'''Planner 的 plan / replan 是否真的打了 span（W7 7.1 打点）。'''
from __future__ import annotations

import pytest

from contractnet.core.planner import Planner, ReplanError
from contractnet.core.types import Task
from contractnet.observability import get_spans, reset_tracer


def test_plan_span_has_goal_len_on_template_path():
    reset_tracer()
    planner = Planner()
    goal = '写一个排序函数'

    planner.plan(goal)

    assert planner.last_strategy == 'template'
    spans = [span for span in get_spans() if span.name == 'planner.plan']
    assert len(spans) == 1
    assert spans[0].attributes == {'goal_len': len(goal)}


def test_replan_span_has_task_id_and_reason_len():
    reset_tracer()
    planner = Planner()
    task = Task(task_id='A', description='原任务')
    reason = '门控拒绝：缺少校验'

    planner.replan(task, reason)

    spans = [span for span in get_spans() if span.name == 'planner.replan']
    assert len(spans) == 1
    assert spans[0].attributes == {'task_id': 'A', 'reason_len': len(reason)}


def test_replan_span_recorded_even_when_raising(monkeypatch):
    reset_tracer()
    planner = Planner()
    monkeypatch.setattr(Planner, '_replan_specs', lambda self, task, reason: [])
    task = Task(task_id='A', description='原任务')

    with pytest.raises(ReplanError):
        planner.replan(task, '门控拒绝')

    spans = [span for span in get_spans() if span.name == 'planner.replan']
    assert len(spans) == 1, '抛异常时 span 也必须在 finally 里落一条记录'
