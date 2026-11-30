"""ToolSandbox 的权限、路径、截断与工具分发测试（R5）。

工具本身的功能在 test_builtins.py；这里只测沙箱这一层的防护与组装。
"""

from __future__ import annotations

from pathlib import Path

from contractnet.core.types import SandboxLimits
from contractnet.tools import builtins as builtin_tools
from contractnet.tools.sandbox import ToolSandbox


def make(tmp_path: Path, **limits) -> ToolSandbox:
    return ToolSandbox(workspace=str(tmp_path), limits=SandboxLimits(**limits))


def test_limits_defaults():
    limits = SandboxLimits()
    assert limits.max_file_read_bytes == 102_400
    assert limits.max_file_write_bytes == 1_048_576
    assert limits.max_output_chars == 10_000
    assert limits.code_run_timeout_s == 30.0
    assert limits.test_run_timeout_s == 120.0
    assert limits.list_max_depth == 3


def test_file_write_then_read_roundtrip(tmp_path):
    sb = make(tmp_path)

    written = sb.execute("file_write", {"path": "a.txt", "content": "hello\n世界"})
    assert written.success is True
    assert written.content.startswith("OK: 已写入")

    read = sb.execute("file_read", {"path": "a.txt"})
    assert read.success is True
    assert read.content == "hello\n世界"
    assert read.truncated is False


def test_file_read_missing(tmp_path):
    sb = make(tmp_path)
    result = sb.execute("file_read", {"path": "nope.txt"})
    assert result.success is False
    assert result.error == "not_found"
    assert result.content == "Error: 文件不存在"


def test_file_read_truncates_by_bytes(tmp_path):
    (tmp_path / "big.txt").write_text("abcdef", encoding="utf-8")
    sb = make(tmp_path, max_file_read_bytes=3, max_output_chars=100)

    result = sb.execute("file_read", {"path": "big.txt"})

    assert result.success is True
    assert result.truncated is True
    assert result.content == "abc"


def test_output_chars_truncation(tmp_path):
    sb = make(tmp_path, max_output_chars=40)

    result = sb.execute("code_run", {"code": "print('x' * 100)", "language": "python"})

    assert result.success is True
    assert result.truncated is True
    assert result.content.endswith("...[truncated]")
    assert len(result.content) <= 40


def test_file_write_over_limit_does_not_write(tmp_path):
    sb = make(tmp_path, max_file_write_bytes=5)

    result = sb.execute("file_write", {"path": "a.txt", "content": "123456"})

    assert result.success is False
    assert result.error == "file_too_large"
    assert not (tmp_path / "a.txt").exists()


def test_path_traversal_rejected(tmp_path):
    sb = make(tmp_path)
    result = sb.execute("file_read", {"path": "../etc/passwd"})
    assert result.success is False
    assert result.error == "path_out_of_bounds"
    assert result.content == "Error: 路径越界"


def test_absolute_path_outside_rejected(tmp_path):
    sb = make(tmp_path)
    outside = tmp_path.parent / "outside.txt"
    result = sb.execute("file_read", {"path": str(outside)})
    assert result.success is False
    assert result.error == "path_out_of_bounds"


def test_symlink_outside_rejected(tmp_path):
    outside = tmp_path.parent / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    (tmp_path / "link.txt").symlink_to(outside)

    sb = make(tmp_path)
    result = sb.execute("file_read", {"path": "link.txt"})

    assert result.success is False
    assert result.error == "path_out_of_bounds"


def test_unknown_tool(tmp_path):
    sb = make(tmp_path)
    result = sb.execute("nope", {})
    assert result.success is False
    assert result.error == "unknown_tool"
    assert "未知工具" in result.content


def test_missing_args(tmp_path):
    sb = make(tmp_path)
    result = sb.execute("file_read", {})
    assert result.success is False
    assert result.error == "invalid_args"


def test_code_run_nonzero_exit(tmp_path):
    sb = make(tmp_path)
    result = sb.execute("code_run", {"code": "import sys; sys.exit(2)", "language": "python"})

    assert result.success is False
    assert result.error == "non_zero_exit"
    assert result.exit_code == 2
    assert result.content.startswith("Error: 非零退出 2")


def test_code_run_timeout(tmp_path):
    sb = make(tmp_path, code_run_timeout_s=0.2)
    result = sb.execute(
        "code_run",
        {"code": "import time; time.sleep(2)", "language": "python"},
    )

    assert result.success is False
    assert result.error == "timeout"
    assert result.content == "Error: 超时"


def test_list_dir_depth_truncation(tmp_path):
    (tmp_path / "a" / "b").mkdir(parents=True)
    sb = make(tmp_path, list_max_depth=1)

    result = sb.execute("list_dir", {"path": "."})

    assert result.success is True
    assert "a/" in result.content
    assert result.truncated is True


def test_test_run_dispatch(tmp_path, monkeypatch):
    def fake_test_run(target: str, timeout: float, cwd: str | None):
        return builtin_tools.BuiltinResult(content="1 passed", exit_code=0)

    monkeypatch.setattr(builtin_tools, "test_run", fake_test_run)

    sb = make(tmp_path)
    result = sb.execute("test_run", {"target": "tests"})

    assert result.success is True
    assert result.exit_code == 0
    assert "1 passed" in result.content
