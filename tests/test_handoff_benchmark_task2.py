"""成果物交接题 2 的验收脚本自测：预期交付物应通过，残缺/错误应失败。"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

BENCHMARK = (
    Path(__file__).resolve().parents[1]
    / "eval"
    / "benchmarks"
    / "handoff"
    / "task2_config_to_result"
)


def run_verify(root: Path):
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(BENCHMARK / "verify.py"), "--dir", str(root)],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def copy_expected(root: Path):
    artifacts = root / "artifacts"
    artifacts.mkdir(exist_ok=True)
    for name in ("config.json", "invoice.json"):
        shutil.copy(BENCHMARK / "expected" / name, artifacts / name)


def test_task2_expected_deliverables_pass(tmp_path):
    copy_expected(tmp_path)
    result = run_verify(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PASS" in result.stdout


def test_task2_missing_or_wrong_deliverable_fails(tmp_path):
    missing = run_verify(tmp_path)
    assert missing.returncode != 0
    assert "缺少" in missing.stdout

    copy_expected(tmp_path)
    (tmp_path / "artifacts" / "invoice.json").write_text(
        '{"lines": [], "subtotal": 0, "discount_total": 0, "tax": 0, "grand_total": 0}',
        encoding="utf-8",
    )
    wrong = run_verify(tmp_path)
    assert wrong.returncode != 0
    assert "FAIL" in wrong.stdout
