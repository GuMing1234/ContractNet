"""成果物交接基准题的验收脚本自测：预期交付物应通过，残缺/错误应失败。"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

BENCHMARKS = Path(__file__).resolve().parents[1] / "eval" / "benchmarks" / "handoff"


def run_verify(task: str, root: Path):
    script = BENCHMARKS / task / "verify.py"
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(script), "--dir", str(root)],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def test_task1_expected_deliverables_pass(tmp_path):
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    expected = BENCHMARKS / "task1_raw_to_report" / "expected"
    for name in ("paid_rows.csv", "summary.json"):
        shutil.copy(expected / name, artifacts / name)

    result = run_verify("task1_raw_to_report", tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PASS" in result.stdout


def test_task1_missing_or_wrong_deliverable_fails(tmp_path):
    missing = run_verify("task1_raw_to_report", tmp_path)
    assert missing.returncode != 0
    assert "缺少" in missing.stdout

    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    expected = BENCHMARKS / "task1_raw_to_report" / "expected"
    for name in ("paid_rows.csv", "summary.json"):
        shutil.copy(expected / name, artifacts / name)
    (artifacts / "summary.json").write_text(
        '{"total_amount": 0, "total_orders": 0, "by_region": {}}', encoding="utf-8"
    )

    wrong = run_verify("task1_raw_to_report", tmp_path)
    assert wrong.returncode != 0
    assert "FAIL" in wrong.stdout
