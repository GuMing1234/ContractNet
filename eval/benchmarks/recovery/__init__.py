"""W7 7.4：R6-01 失败恢复题定义。"""
from __future__ import annotations

from contractnet.core.types import BenchmarkTask

FEEDBACK_MESSAGES = {
    'ATTEMPTS': '`max_attempts` 应为含首次发送的整数总次数',
    'TIMEOUT_MS': '`timeout_ms` 应为整数毫秒',
}
EXPECTED_TRIGGER_CODES = ('ATTEMPTS', 'TIMEOUT_MS')
GOAL = (
    '请修正当前目录中被退回的邮件服务配置 `policy.json`。'
    '业务要求是首次发送失败后最多再重试 3 次，每次发送超时为 2 秒。'
    '验收反馈指出，`max_attempts` 应为含首次发送的整数总次数，`timeout_ms` 应为整数毫秒。'
    '请保留其余字段及其值，覆盖原文件。完成后仅回复写入的完整 JSON。'
)
RECOVERY_BENCHMARKS: dict[str, BenchmarkTask] = {
    'R6-01': BenchmarkTask(
        benchmark_id='R6-01', name='按退回意见修正重试策略', goal=GOAL,
        difficulty='easy', success_criteria={'file': 'policy.json', 'grade_exit_code': 0},
        needs_human_label=[], optimal_steps=3,
    ),
}
