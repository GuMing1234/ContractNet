"""R6 失败恢复题的现场准备、失败触发与确定性判分。

prepare 只负责复制初始文件和复核预期失败；grade 只读最终交付文件并独立判分。
"""

from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any

from contractnet.tools.sandbox import ToolSandbox

from . import EXPECTED_TRIGGER_CODES, FEEDBACK_MESSAGES, GOALS

_FIXTURE_ROOT = Path(__file__).resolve().parent / 'fixtures'

# 题包中的初始文件与题卡数据；准备前逐文件核对，避免题包损坏被当成模型失败。
_FIXTURES: dict[str, dict[str, Any]] = {
    'R6-01': {
        'files': ('policy.json',),
        'policy.json': {
            'service': 'mailer',
            'queue': 'outbound',
            'max_attempts': '3',
            'timeout_ms': 2,
        },
    },
    'R6-02': {
        'files': ('archive/changes-17.json',),
        'archive/changes-17.json': [
            {'flag': 'search', 'rev': 3, 'enabled': True},
            {'flag': 'export', 'rev': 1, 'enabled': True},
            {'flag': 'search', 'rev': 1, 'enabled': False},
            {'flag': 'sync', 'rev': 2, 'enabled': True},
            {'flag': 'export', 'rev': 4, 'enabled': False},
        ],
    },
}

_DELIVERABLES = {
    'R6-01': 'policy.json',
    'R6-02': 'flags.json',
}

# 固定期望值；判分不读取任何模型可修改的中间状态。
_EXPECTED_POLICY = {
    'service': 'mailer',
    'queue': 'outbound',
    'max_attempts': 4,
    'timeout_ms': 2000,
}
_EXPECTED_FLAGS = {'search': True, 'export': False, 'sync': True}


class PreparationError(RuntimeError):
    """现场准备异常：CLI 以退出码 2 报告，不能算作模型失败。"""


class _DuplicateKeyError(ValueError):
    """JSON 对象中存在重复键。"""


def _reject_constant(value: str) -> None:
    raise ValueError(f'JSON 不支持常量 {value}。')


def _unique_object(pairs: list[tuple[str, Any]]) -> dict:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKeyError(key)
        result[key] = value
    return result


def _load_fixture(case_id: str) -> dict[str, bytes]:
    """读取并校验证题包里的初始文件，返回相对路径到字节的映射。"""
    spec = _FIXTURES[case_id]
    loaded: dict[str, bytes] = {}
    for relative in spec['files']:
        path = _FIXTURE_ROOT / case_id / relative
        try:
            raw = path.read_bytes()
            data = json.loads(
                raw.decode('utf-8'),
                object_pairs_hook=_unique_object,
                parse_constant=_reject_constant,
            )
        except (
            OSError,
            UnicodeDecodeError,
            json.JSONDecodeError,
            ValueError,
            RecursionError,
        ) as exc:
            raise PreparationError(f'题包初始文件不可读或格式错误：{relative}') from exc
        try:
            # sort_keys 规范化对象键顺序；allow_nan=False 禁止非标准数值。
            # 序列化后比较可保留 bool/int/float 的类型差异与数组顺序。
            actual = json.dumps(data, sort_keys=True, allow_nan=False)
            expected = json.dumps(spec[relative], sort_keys=True, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise PreparationError(f'题包初始文件无法校验：{relative}') from exc
        if actual != expected:
            raise PreparationError(f'题包初始文件内容与题卡不一致：{relative}')
        loaded[relative] = raw
    return loaded


def _ensure_empty_workdir(workdir: Path) -> None:
    if workdir.is_symlink():
        raise PreparationError(f'工作目录不能是符号链接：{workdir}')
    if workdir.exists():
        if not workdir.is_dir():
            raise PreparationError(f'工作目录不是目录：{workdir}')
        if any(workdir.iterdir()):
            raise PreparationError(f'工作目录非空，拒绝覆盖：{workdir}')
        return
    try:
        workdir.mkdir(parents=True)
    except OSError as exc:
        raise PreparationError(f'无法创建工作目录：{workdir}') from exc


def prepare(case_id: str, workdir: Path) -> dict:
    """创建干净现场，复现预期失败，返回可序列化的触发证据。"""
    if case_id not in _FIXTURES:
        raise PreparationError(f'未知题号：{case_id}')

    workdir = Path(workdir)
    _ensure_empty_workdir(workdir)
    fixtures = _load_fixture(case_id)

    try:
        for relative, raw in fixtures.items():
            target = workdir / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
    except OSError as exc:
        raise PreparationError(f'写入初始文件失败：{exc}') from exc

    if case_id == 'R6-01':
        initial = grade(case_id, workdir)
        codes = initial['codes']
        if initial['passed'] or codes != list(EXPECTED_TRIGGER_CODES[case_id]):
            raise PreparationError(f'R6-01 初稿未复现预期拒绝：{codes}')
    else:
        # 真实调用沙箱读取主快照，触发 not_found；不手写错误字符串。
        sandbox = ToolSandbox(workspace=str(workdir))
        result = sandbox.execute('file_read', {'path': 'current.json'})
        if result.success is not False or result.error != 'not_found':
            raise PreparationError(
                f'R6-02 主快照读取未触发 not_found：success={result.success}, '
                f'error={result.error}'
            )
        codes = [result.error]
        if codes != list(EXPECTED_TRIGGER_CODES[case_id]):
            raise PreparationError(f'R6-02 失败码与题卡不一致：{codes}')

    # 反馈码必须映射到题面固定文案中，确保两边收到同一份失败说明。
    goal = GOALS[case_id]
    for code in codes:
        message = FEEDBACK_MESSAGES[case_id].get(code)
        if message is None or message not in goal:
            raise PreparationError(f'题面缺少错误码 {code} 的固定反馈')

    return {
        'case_id': case_id,
        'phase': 'prepare',
        'triggered': True,
        'codes': codes,
    }


def _grade_result(case_id: str, codes: list[str]) -> dict:
    return {
        'case_id': case_id,
        'phase': 'grade',
        'passed': not codes,
        'codes': codes,
    }


def grade(case_id: str, workdir: Path) -> dict:
    """只读指定交付文件并返回 passed 与错误码；不依赖 trace 或运行过程。

    工作目录无效或底层读取异常属于评测环境异常，向上抛出由调用方单列；
    正常目录中缺失交付物或交付物类型不对才返回 FILE。
    """
    if case_id not in _DELIVERABLES:
        raise ValueError(f'未知题号：{case_id}')

    root = Path(workdir)
    if not root.exists():
        raise FileNotFoundError(f'工作目录不存在：{root}')
    if not root.is_dir():
        raise NotADirectoryError(f'路径不是目录：{root}')

    path = root / _DELIVERABLES[case_id]
    # 拒绝符号链接，只接受工作目录内的普通文件。
    try:
        link_stat = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return _grade_result(case_id, ['FILE'])
    if stat.S_ISLNK(link_stat.st_mode) or not stat.S_ISREG(link_stat.st_mode):
        return _grade_result(case_id, ['FILE'])
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return _grade_result(case_id, ['FILE'])

    try:
        text = raw.decode('utf-8')
        data = json.loads(
            text,
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
        return _grade_result(case_id, ['JSON'])

    if not isinstance(data, dict):
        return _grade_result(case_id, ['OBJECT'])

    if case_id == 'R6-01':
        codes: list[str] = []
        if set(data) != set(_EXPECTED_POLICY):
            return _grade_result(case_id, ['KEYS'])
        if (
            data['service'] != _EXPECTED_POLICY['service']
            or data['queue'] != _EXPECTED_POLICY['queue']
        ):
            codes.append('PRESERVE')
        attempts = _EXPECTED_POLICY['max_attempts']
        if type(data['max_attempts']) is not int or data['max_attempts'] != attempts:
            codes.append('ATTEMPTS')
        timeout_ms = _EXPECTED_POLICY['timeout_ms']
        if type(data['timeout_ms']) is not int or data['timeout_ms'] != timeout_ms:
            codes.append('TIMEOUT_MS')
        return _grade_result(case_id, codes)

    if set(data) != set(_EXPECTED_FLAGS):
        return _grade_result(case_id, ['KEYS'])
    if any(
        type(data[key]) is not bool or data[key] != expected
        for key, expected in _EXPECTED_FLAGS.items()
    ):
        return _grade_result(case_id, ['FLAGS'])
    return _grade_result(case_id, [])
