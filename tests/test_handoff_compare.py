"""同题对照脚本自测：ContractNet 与单 Agent 同模型/工具/预算跑题 1，共用 verify.py。依赖 #134。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
COMPARE = ROOT / "eval" / "benchmarks" / "handoff" / "compare.py"
TASK1_INPUT = (
    ROOT / "eval" / "benchmarks" / "handoff" / "task1_raw_to_report" / "input" / "sales.csv"
)

pytestmark = pytest.mark.skipif(not TASK1_INPUT.is_file(), reason="题 1 目录尚未合入（依赖 #134）")


def test_compare_both_configs_pass(tmp_path):
    r = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            str(COMPARE),
            "--task",
            "task1_raw_to_report",
            "--out",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={"PYTHONPATH": str(ROOT / "src"), "PATH": os.environ.get("PATH", "")},
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "ContractNet=PASS 单 Agent=PASS" in r.stdout
    for config in ("contractnet", "single_agent"):
        artifacts = tmp_path / config / "artifacts"
        assert (artifacts / "paid_rows.csv").is_file()
        assert (artifacts / "summary.json").is_file()
