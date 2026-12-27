"""BuiltinTools 的功能测试（R5）。

只验证工具本身：读写、列目录、跑命令 / 测试、以及失败时抛 ToolError。
权限 / 路径越界 / 截断属于 ToolSandbox，不在这里测。
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest

from contractnet.tools.builtins import (
    BuiltinResult,
    ToolError,
    _shell_env,
    code_run,
    file_read,
    file_write,
    list_dir,
)
from contractnet.tools.builtins import test_run as run_test_target


def test_file_write_then_read_roundtrip(tmp_path):
    target = tmp_path / "a.txt"
    payload = "hello\n世界"          # 含换行：用来验证写入/读取不把 \n 翻译成 \r\n
    msg = file_write(str(target), payload)
    assert msg == f"OK: 已写入 {len(payload.encode('utf-8'))} 字节"
    assert file_read(str(target)) == payload


def test_file_write_creates_parent_dirs(tmp_path):
    target = tmp_path / "nested" / "deep" / "b.txt"
    file_write(str(target), "x")
    assert target.read_text(encoding="utf-8") == "x"


def test_file_write_preserves_newlines_as_bytes(tmp_path):
    target = tmp_path / "a.txt"
    file_write(str(target), "a\nb")
    assert target.read_bytes() == b"a\nb"


def test_file_read_missing_raises(tmp_path):
    with pytest.raises(ToolError) as exc:
        file_read(str(tmp_path / "nope.txt"))
    assert exc.value.message == "文件不存在"


def test_file_read_directory_raises(tmp_path):
    with pytest.raises(ToolError) as exc:
        file_read(str(tmp_path))
    assert exc.value.message == "不是文件"


def test_file_read_max_bytes_truncates(tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("abcdef", encoding="utf-8")
    assert file_read(str(target), max_bytes=3) == "abc"


def test_list_dir_respects_max_depth(tmp_path):
    (tmp_path / "a" / "b" / "c").mkdir(parents=True)
    (tmp_path / "a" / "b" / "c" / "f.txt").write_text("x", encoding="utf-8")

    shallow = list_dir(str(tmp_path), max_depth=1).splitlines()
    assert "a/" in shallow
    assert "a/b/" not in shallow

    deep = list_dir(str(tmp_path), max_depth=3).splitlines()
    assert "a/" in deep
    assert "a/b/" in deep
    assert "a/b/c/" in deep
    assert "a/b/c/f.txt" not in deep

    deeper = list_dir(str(tmp_path), max_depth=4).splitlines()
    assert "a/b/c/f.txt" in deeper
    assert all("\\" not in line for line in deeper)


def test_list_dir_not_a_directory_raises(tmp_path):
    f = tmp_path / "x.txt"
    f.write_text("x", encoding="utf-8")
    with pytest.raises(ToolError) as exc:
        list_dir(str(f))
    assert exc.value.message == "不是目录"


def test_code_run_python_success():
    result = code_run("print('hi')")
    assert isinstance(result, BuiltinResult)
    assert result.exit_code == 0
    assert "hi" in result.content


def test_code_run_nonzero_exit():
    result = code_run("import sys; sys.exit(2)")
    assert result.exit_code == 2


def test_code_run_limits_output_during_read():
    result = code_run("print('x' * 100000)", max_output_chars=50)
    assert result.truncated is True
    assert len(result.content) <= 200  # 最多读取 4x 字符上限的字节


def test_code_run_timeout():
    with pytest.raises(ToolError) as exc:
        code_run("import time; time.sleep(2)", timeout=0.3)
    assert exc.value.message == "超时"


def test_code_run_unsupported_language():
    with pytest.raises(ToolError) as exc:
        code_run("echo hi", language="ruby")
    assert "不支持的语言" in exc.value.message


def test_test_run_passes(tmp_path):
    case = tmp_path / "test_ok.py"
    case.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    result = run_test_target(str(case), timeout=60)
    assert result.exit_code == 0
    assert "passed" in result.content.lower()


def test_shell_env_prepends_current_python():
    env = _shell_env()
    python_dir = str(Path(sys.executable).resolve().parent)
    assert env["PATH"].split(os.pathsep)[0] == python_dir


def test_shell_code_run_uses_current_python():
    if os.name != "nt" and shutil.which("bash") is None:
        pytest.skip("bash 不可用")
    result = code_run(
        'python -c "import sys; print(sys.executable)"',
        language="bash",
    )
    assert result.exit_code == 0, result.content
    output = result.content.strip().splitlines()[-1].strip()
    assert Path(output).resolve() == Path(sys.executable).resolve()
