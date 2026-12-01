'''AgentMemory 

- 失败记录拉低 success_rate
- 门控回写 quality 后 avg_quality 变化
- 无历史时统计量为 None，不拿 0 冒充
- success=None 的记录不参与聚合
- 同类失败 2 次后生成失败参考
- 注入文本 ≤ 300 字
'''

from __future__ import annotations

import pytest

from contractnet.core.types import ExecutionRecord
from contractnet.memory.agent_memory import AgentMemory


def make_record(
    *,
    agent_id: str = 'agent_a',
    task_type: str = 'code',
    success: bool | None = True,
    quality: float | None = 0.9,
    steps: int = 3,
    tokens: int = 100,
    feedback: str | None = None,
) -> ExecutionRecord:
    return ExecutionRecord(
        task_id='task_1',
        agent_id=agent_id,
        contract_id='ctr_1',
        task_type=task_type,
        success=success,
        quality=quality,
        steps=steps,
        tokens=tokens,
        feedback=feedback,
    )


def test_record_rejects_other_agent():
    memory = AgentMemory('agent_a')
    with pytest.raises(ValueError):
        memory.record(make_record(agent_id='agent_b'))


def test_performance_without_history_returns_zero_profile():
    perf = AgentMemory('agent_a').performance('code')

    assert perf is not None
    assert perf.total_tasks == 0
    assert perf.success_rate is None
    assert perf.avg_quality is None
    assert perf.avg_steps is None
    assert perf.avg_cost is None


def test_failure_lowers_success_rate():
    memory = AgentMemory('agent_a')
    memory.record(make_record(success=True))
    memory.record(make_record(success=False, quality=None, feedback='测试未通过'))

    perf = memory.performance('code')

    assert perf is not None
    assert perf.total_tasks == 2
    assert perf.success_rate == 0.5
    assert perf.avg_quality == 0.9


def test_quality_writeback_changes_avg_quality():
    memory = AgentMemory('agent_a')
    record = make_record(success=None, quality=None, steps=2, tokens=50)
    memory.record(record)

    before = memory.performance('code')
    assert before is not None
    assert before.total_tasks == 0
    assert before.avg_quality is None

    # 模拟 Orchestrator 在 QualityGate 后回写
    record.success = True
    record.quality = 0.7

    after = memory.performance('code')
    assert after is not None
    assert after.total_tasks == 1
    assert after.success_rate == 1.0
    assert after.avg_quality == 0.7


def test_ungated_records_are_skipped():
    memory = AgentMemory('agent_a')
    memory.record(make_record(success=None, quality=None))
    memory.record(make_record(success=True, quality=0.8))

    perf = memory.performance('code')

    assert perf is not None
    assert perf.total_tasks == 1
    assert perf.success_rate == 1.0
    assert perf.avg_quality == 0.8


def test_averages_cover_steps_and_tokens():
    memory = AgentMemory('agent_a')
    memory.record(make_record(steps=2, tokens=40, quality=0.6))
    memory.record(make_record(steps=4, tokens=80, quality=None))

    perf = memory.performance('code')

    assert perf is not None
    assert perf.avg_steps == 3.0
    assert perf.avg_cost == 60.0
    assert perf.avg_quality == 0.6


def test_reference_needs_two_failures():
    memory = AgentMemory('agent_a')
    memory.record(make_record(success=False, quality=None, feedback='测试未通过'))

    assert memory.reference('code') is None

    memory.record(make_record(success=False, quality=None, feedback='测试未通过'))
    ref = memory.reference('code')

    assert ref is not None
    assert '测试未通过' in ref
    assert '2 次' in ref


def test_reference_puts_failure_before_success():
    memory = AgentMemory('agent_a')
    for _ in range(2):
        memory.record(make_record(success=False, quality=None, feedback='测试未通过'))
    memory.record(make_record(success=True, quality=0.95, steps=2))

    ref = memory.reference('code')

    assert ref is not None
    lines = ref.splitlines()
    assert lines[0].startswith('常见失败：测试未通过')
    assert lines[1] == '成功参考：2 步完成，质量 0.95'


def test_reference_respects_limit():
    memory = AgentMemory('agent_a')
    for _ in range(2):
        memory.record(make_record(success=False, quality=None, feedback='测试未通过'))
    memory.record(make_record(success=True, quality=0.9))

    assert '成功参考' not in (memory.reference('code', limit=1) or '')
    assert memory.reference('code', limit=0) is None


def test_reference_is_capped_at_300_chars():
    memory = AgentMemory('agent_a')
    long_feedback = 'x' * 400
    for _ in range(2):
        memory.record(make_record(success=False, quality=None, feedback=long_feedback))

    ref = memory.reference('code')

    assert ref is not None
    assert len(ref) <= 300

def test_task_type_isolation():
    '''不同 task_type 的记录不能串到 performance / reference。'''
    memory = AgentMemory('agent_a')
    memory.record(make_record(task_type='code', success=True, quality=0.9, steps=2))
    memory.record(make_record(task_type='doc', success=False, quality=None, feedback='文档缺失'))
    memory.record(make_record(task_type='doc', success=False, quality=None, feedback='文档缺失'))

    code_perf = memory.performance('code')
    doc_perf = memory.performance('doc')

    assert code_perf is not None
    assert code_perf.total_tasks == 1
    assert code_perf.success_rate == 1.0

    assert doc_perf is not None
    assert doc_perf.total_tasks == 2
    assert doc_perf.success_rate == 0.0

    # code 的参考里不能出现 doc 的失败原因
    assert '文档缺失' not in (memory.reference('code') or '')
    # doc 的参考里必须包含自己的失败原因
    doc_ref = memory.reference('doc')
    assert doc_ref is not None
    assert '文档缺失' in doc_ref