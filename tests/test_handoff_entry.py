"""统一评测入口 run.py 的自测：三步链路与平铺导出映射。依赖题目目录（#134）。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

HANDOFF = Path(__file__).resolve().parents[1] / "eval" / "benchmarks" / "handoff"
SRC = HANDOFF.parents[2] / "src"
TASK1_INPUT = HANDOFF / "task1_raw_to_report" / "input" / "sales.csv"

pytestmark = pytest.mark.skipif(not TASK1_INPUT.is_file(), reason="题 1 目录尚未合入（依赖 #134）")


def run_entry(step: str, task: str, out: Path, *extra: str):
    return subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            str(HANDOFF / "run.py"),
            step,
            "--task",
            task,
            "--out",
            str(out),
            *extra,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={"PYTHONPATH": str(SRC), "PATH": os.environ.get("PATH", "")},
    )


def test_entry_execute_export_grade_passes(tmp_path):
    task = "task1_raw_to_report"
    for step in ("execute", "export", "grade"):
        r = run_entry(step, task, tmp_path)
        assert r.returncode == 0, f"{step}: {r.stdout + r.stderr}"
    assert "PASS" in run_entry("grade", task, tmp_path).stdout


def test_entry_flat_cli_export_mapping_passes(tmp_path):
    task = "task1_raw_to_report"
    assert run_entry("execute", task, tmp_path).returncode == 0
    trace = tmp_path / "trace_flat"
    trace.mkdir()
    shutil.copy(tmp_path / "workspace" / "artifacts" / "paid_rows.csv", trace / "t_paid.txt")
    shutil.copy(tmp_path / "workspace" / "artifacts" / "summary.json", trace / "t_summary.json")

    export = run_entry(
        "export",
        task,
        tmp_path,
        "--from-export",
        str(trace),
        "--map",
        "t_paid.txt:paid_rows.csv",
        "--map",
        "t_summary.json:summary.json",
    )
    assert export.returncode == 0, export.stdout + export.stderr
    assert "PASS" in run_entry("grade", task, tmp_path).stdout


def test_entry_reused_output_round_is_isolated_and_missing_file_fails(tmp_path):
    task = "task1_raw_to_report"
    for step in ("execute", "export"):
        assert run_entry(step, task, tmp_path).returncode == 0
    assert "PASS" in run_entry("grade", task, tmp_path).stdout

    round2 = tmp_path / "round2"
    round2.mkdir()
    (round2 / "paid_rows.csv").write_text(
        (tmp_path / "workspace" / "artifacts" / "paid_rows.csv").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    missing = run_entry("export", task, tmp_path, "--from-export", str(round2))
    assert missing.returncode != 0
    assert "缺少必需交付物" in missing.stdout and "summary.json" in missing.stdout
    assert "PASS" not in run_entry("grade", task, tmp_path).stdout

    shutil.copy(tmp_path / "workspace" / "artifacts" / "summary.json", round2 / "summary.json")
    (round2 / "paid_rows.csv").write_text(" tampered", encoding="utf-8")
    again = run_entry("export", task, tmp_path, "--from-export", str(round2))
    assert again.returncode == 0
    assert sorted(p.name for p in (tmp_path / "artifacts").iterdir()) == [
        "paid_rows.csv",
        "summary.json",
    ]
    assert "PASS" not in run_entry("grade", task, tmp_path).stdout
