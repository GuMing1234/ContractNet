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


def test_task2_rejects_wrong_tax_rate_even_when_invoice_recomputed(tmp_path):
    copy_expected(tmp_path)
    cfg_path = tmp_path / "artifacts" / "config.json"
    invoice_path = tmp_path / "artifacts" / "invoice.json"
    config = __import__("json").loads(cfg_path.read_text(encoding="utf-8"))
    config["tax_rate"] = 0.095

    subtotal, discount = 50.0, 2.4
    tax = round((subtotal - discount) * config["tax_rate"], 2)
    invoice = __import__("json").loads(invoice_path.read_text(encoding="utf-8"))
    invoice["tax"] = tax
    invoice["grand_total"] = round(subtotal - discount + tax, 2)
    cfg_path.write_text(__import__("json").dumps(config), encoding="utf-8")
    invoice_path.write_text(__import__("json").dumps(invoice), encoding="utf-8")

    r = run_verify(tmp_path)
    assert r.returncode != 0
    assert "tax_rate" in r.stdout and "FAIL" in r.stdout
    assert "Traceback" not in r.stderr


def test_task2_rejects_wrong_discount_rate(tmp_path):
    copy_expected(tmp_path)
    cfg_path = tmp_path / "artifacts" / "config.json"
    config = __import__("json").loads(cfg_path.read_text(encoding="utf-8"))
    config["bulk_discount"] = 0.19
    cfg_path.write_text(__import__("json").dumps(config), encoding="utf-8")

    r = run_verify(tmp_path)
    assert r.returncode != 0
    assert "bulk_discount" in r.stdout


def test_task2_missing_config_field_fails_without_computing_invoice(tmp_path):
    copy_expected(tmp_path)
    cfg_path = tmp_path / "artifacts" / "config.json"
    config = __import__("json").loads(cfg_path.read_text(encoding="utf-8"))
    del config["tax_rate"]
    cfg_path.write_text(__import__("json").dumps(config), encoding="utf-8")

    r = run_verify(tmp_path)
    assert r.returncode != 0
    assert "缺少字段 tax_rate" in r.stdout
    assert "Traceback" not in r.stderr


def test_task2_rejects_non_finite_rates(tmp_path):
    copy_expected(tmp_path)
    cfg_path = tmp_path / "artifacts" / "config.json"
    for bad in ('"NaN"', '"Infinity"', "null", "true"):
        config = __import__("json").loads(
            (BENCHMARK / "expected" / "config.json").read_text(encoding="utf-8")
        )
        cfg_path.write_text(
            __import__("json").dumps(config).replace('"tax_rate": 0.1', f'"tax_rate": {bad}'),
            encoding="utf-8",
        )
        r = run_verify(tmp_path)
        assert r.returncode != 0, f"{bad} 应被拒: {r.stdout}"
        assert ("有限数值" in r.stdout) or ("缺少字段" in r.stdout)
