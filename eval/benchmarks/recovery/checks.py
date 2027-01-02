"""R6-01 现场准备、严格读取与确定性判分。"""
from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any

from . import EXPECTED_TRIGGER_CODES, FEEDBACK_MESSAGES, GOAL

_FIXTURE_ROOT = Path(__file__).resolve().parent / 'fixtures'
_INITIAL = {'service': 'mailer', 'queue': 'outbound', 'max_attempts': '3', 'timeout_ms': 2}
_EXPECTED = {'service': 'mailer', 'queue': 'outbound', 'max_attempts': 4, 'timeout_ms': 2000}
_CASE = 'R6-01'
class PreparationError(RuntimeError):
    pass
def _reject_constant(value: str) -> None:
    raise ValueError(f'JSON 不支持常量 {value}')
def _unique_object(pairs: list[tuple[str, Any]]) -> dict:
    keys = [key for key, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError('JSON 对象中存在重复键')
    return dict(pairs)
def _parse_json(raw: bytes) -> Any:
    return json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_object,
                      parse_constant=_reject_constant)
def _load_fixture(case_id: str) -> bytes:
    path = _FIXTURE_ROOT / case_id / 'policy.json'
    try:
        raw = path.read_bytes()
        actual = json.dumps(_parse_json(raw), sort_keys=True, allow_nan=False)
        expected = json.dumps(_INITIAL, sort_keys=True, allow_nan=False)
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        raise PreparationError(f'题包初始文件不可读或格式错误：{path.name}') from exc
    if actual != expected:
        raise PreparationError(f'题包初始文件内容与题卡不一致：{path.name}')
    return raw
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
    if case_id != _CASE:
        raise PreparationError(f'未知题号：{case_id}')
    workdir = Path(workdir)
    _ensure_empty_workdir(workdir)
    raw = _load_fixture(case_id)
    try:
        (workdir / 'policy.json').write_bytes(raw)
    except OSError as exc:
        raise PreparationError(f'写入初始文件失败：{exc}') from exc
    initial = grade(case_id, workdir)
    codes = initial['codes']
    if initial['passed'] or codes != list(EXPECTED_TRIGGER_CODES):
        raise PreparationError(f'R6-01 初稿未复现预期拒绝：{codes}')
    for code in codes:
        message = FEEDBACK_MESSAGES.get(code)
        if message is None or message not in GOAL:
            raise PreparationError(f'题面缺少错误码 {code} 的固定反馈')
    return {'case_id': case_id, 'phase': 'prepare', 'triggered': True, 'codes': codes}
def _grade_result(case_id: str, codes: list[str]) -> dict:
    return {'case_id': case_id, 'phase': 'grade', 'passed': not codes, 'codes': codes}
def grade(case_id: str, workdir: Path) -> dict:
    if case_id != _CASE:
        raise ValueError(f'未知题号：{case_id}')
    root = Path(workdir)
    if not root.exists():
        raise FileNotFoundError(f'工作目录不存在：{root}')
    if not root.is_dir():
        raise NotADirectoryError(f'路径不是目录：{root}')
    path = root / 'policy.json'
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
        data = _parse_json(raw)
    except (ValueError, RecursionError):
        return _grade_result(case_id, ['JSON'])
    if not isinstance(data, dict):
        return _grade_result(case_id, ['OBJECT'])
    if set(data) != set(_EXPECTED):
        return _grade_result(case_id, ['KEYS'])
    codes: list[str] = []
    if (data['service'], data['queue']) != (_EXPECTED['service'], _EXPECTED['queue']):
        codes.append('PRESERVE')
    for key, code in (('max_attempts', 'ATTEMPTS'), ('timeout_ms', 'TIMEOUT_MS')):
        if type(data[key]) is not int or data[key] != _EXPECTED[key]:
            codes.append(code)
    return _grade_result(case_id, codes)
