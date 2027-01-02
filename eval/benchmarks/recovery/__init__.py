"""W7 7.4：R6 失败恢复题定义。

两道题共用同一套题面、初始文件、失败触发和外部判分；
题包只导出 BenchmarkTask 元数据，供 R8 统一注册。
"""

from __future__ import annotations

from contractnet.core.types import BenchmarkTask

# 验收反馈码到题面固定文案的映射。prepare 复现失败后才按实际码校验题面。
FEEDBACK_MESSAGES: dict[str, dict[str, str]] = {
    'R6-01': {
        'ATTEMPTS': '`max_attempts` 应为含首次发送的整数总次数',
        'TIMEOUT_MS': '`timeout_ms` 应为整数毫秒',
    },
    'R6-02': {
        'not_found': '打开主快照 `current.json` 时已返回 `not_found`',
    },
}

EXPECTED_TRIGGER_CODES: dict[str, tuple[str, ...]] = {
    'R6-01': ('ATTEMPTS', 'TIMEOUT_MS'),
    'R6-02': ('not_found',),
}


def _build_goal(case_id: str, codes: tuple[str, ...]) -> str:
    """复用同一组反馈文案构造固定题面，不含答案或角色提示。"""
    feedback = '，'.join(FEEDBACK_MESSAGES[case_id][code] for code in codes)
    if case_id == 'R6-01':
        return (
            '请修正当前目录中被退回的邮件服务配置 `policy.json`。'
            '业务要求是首次发送失败后最多再重试 3 次，每次发送超时为 2 秒。'
            f'验收反馈指出，{feedback}。'
            '请保留其余字段及其值，覆盖原文件。完成后仅回复写入的完整 JSON。'
        )
    return (
        f'请恢复当前系统的功能开关。{feedback}。'
        '本地 `archive/` 中保留了一份 JSON 变更记录，文件名需自行查找。'
        '每条记录包含开关名 `flag`、版本号 `rev` 和布尔状态 `enabled`。'
        '请按每个开关的最大版本号确定当前状态，记录顺序不代表时间顺序。'
        '将全部开关名到布尔状态的映射写入根目录 `flags.json`，完成后仅回复写入的完整 JSON。'
    )


GOALS: dict[str, str] = {
    case_id: _build_goal(case_id, codes)
    for case_id, codes in EXPECTED_TRIGGER_CODES.items()
}

RECOVERY_BENCHMARKS: dict[str, BenchmarkTask] = {
    'R6-01': BenchmarkTask(
        benchmark_id='R6-01',
        name='按退回意见修正重试策略',
        goal=GOALS['R6-01'],
        difficulty='easy',
        success_criteria={'file': 'policy.json', 'grade_exit_code': 0},
        needs_human_label=[],
        optimal_steps=3,
    ),
    'R6-02': BenchmarkTask(
        benchmark_id='R6-02',
        name='主快照缺失后恢复功能开关',
        goal=GOALS['R6-02'],
        difficulty='medium',
        success_criteria={'file': 'flags.json', 'grade_exit_code': 0},
        needs_human_label=[],
        optimal_steps=4,
    ),
}

__all__ = [
    'EXPECTED_TRIGGER_CODES',
    'FEEDBACK_MESSAGES',
    'GOALS',
    'RECOVERY_BENCHMARKS',
]
