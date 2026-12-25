"""内置工具实现 —— 经 ToolSandbox.execute 调用。

本模块只负责工具本身的功能：文件读写、目录列举、命令 / 测试执行。
权限校验、路径越界、输出截断、资源上限由 ToolSandbox 统一处理（见 04-design.md §5.7）。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

_PYTHON_LANGS = {"python", "python3", "py"}
_SHELL_LANGS = {"bash", "sh", "shell"}


class ToolError(Exception):
    """工具执行失败；由 ToolSandbox 包装成 ToolResult.success=False。"""

    def __init__(self, message: str, exit_code: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.exit_code = exit_code


@dataclass
class BuiltinResult:
    """内置工具的原始输出，由 ToolSandbox 组装成 ToolResult。"""

    content: str
    exit_code: int | None = None
    truncated: bool = False


def file_read(path: str, max_bytes: int | None = None) -> str:
    """读取文本文件内容；max_bytes 非空时只读取前 N 字节；失败抛 ToolError。"""
    p = Path(path)
    if not p.exists():
        raise ToolError("文件不存在")
    if not p.is_file():
        raise ToolError("不是文件")
    try:
        if max_bytes is None:
            return p.read_text(encoding="utf-8", errors="replace")
        with p.open("rb") as fh:
            data = fh.read(max_bytes)
        return data.decode("utf-8", errors="replace")
    except OSError as exc:
        raise ToolError(f"读取失败: {exc}") from exc


def file_write(path: str, content: str) -> str:
    """写入文本文件，返回 "OK: 已写入 N 字节"（N 为 UTF-8 字节数）。"""
    p = Path(path)
    data = content.encode("utf-8")
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    except OSError as exc:
        raise ToolError(f"写入失败: {exc}") from exc
    return f"OK: 已写入 {len(data)} 字节"


def list_dir(path: str, max_depth: int = 3) -> str:
    """列出目录条目，每行一个；目录以 "/" 结尾，符号链接以 "@" 结尾且不跟随。"""
    p = Path(path)
    if not p.exists():
        raise ToolError("路径不存在")
    if not p.is_dir():
        raise ToolError("不是目录")

    lines: list[str] = []

    def walk(directory: Path, depth: int) -> None:
        try:
            entries = sorted(directory.iterdir(), key=lambda x: (x.is_file(), x.name))
        except OSError as exc:
            raise ToolError(f"读取目录失败: {exc}") from exc
        for entry in entries:
            rel = entry.relative_to(p).as_posix()
            next_depth = depth + 1
            if entry.is_symlink():
                lines.append(f"{rel}@")
            elif entry.is_dir():
                lines.append(f"{rel}/")
                if next_depth < max_depth:
                    walk(entry, next_depth)
            else:
                lines.append(rel)

    walk(p, 0)
    return "\n".join(lines)


def _bash_executable() -> str:
    """返回可用的 bash 绝对路径；Windows 上优先 Git Bash，避免误用 WSL bash.exe。"""
    if os.name != "nt":
        found = shutil.which("bash")
        if found is None:
            raise ToolError("未找到 bash 可执行文件")
        return found

    candidates: list[Path] = []
    override = os.environ.get("GIT_BASH")
    if override:
        candidates.append(Path(override))

    git = shutil.which("git")
    if git:
        git_path = Path(git).resolve()
        for root in (git_path.parent.parent, git_path.parent):
            candidates.extend(
                [
                    root / "bin" / "bash.exe",
                    root / "usr" / "bin" / "bash.exe",
                ]
            )

    for key in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(key)
        if base:
            candidates.extend(
                [
                    Path(base) / "Git" / "bin" / "bash.exe",
                    Path(base) / "Git" / "usr" / "bin" / "bash.exe",
                ]
            )
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.extend(
            [
                Path(local) / "Programs" / "Git" / "bin" / "bash.exe",
                Path(local) / "Programs" / "Git" / "usr" / "bin" / "bash.exe",
            ]
        )

    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    raise ToolError("Windows 上未找到 Git Bash（bash.exe）")


def _shell_env() -> dict[str, str]:
    """确保 shell 里的 python 指向当前解释器（Windows Git Bash 常见找不到 python）。"""
    env = os.environ.copy()
    python_dir = str(Path(sys.executable).resolve().parent)
    env["PATH"] = python_dir + os.pathsep + env.get("PATH", "")
    return env


def code_run(
    code: str,
    language: str = "python",
    timeout: float = 30.0,
    cwd: str | None = None,
    max_output_chars: int | None = None,
) -> BuiltinResult:
    """执行一段代码，返回 (stdout+stderr, 退出码)；超时抛 ToolError。"""
    lang = (language or "python").lower()
    env = None
    if lang in _PYTHON_LANGS:
        cmd = [sys.executable, "-c", code]
    elif lang in _SHELL_LANGS:
        cmd = [_bash_executable(), "-c", code]
        env = _shell_env()
    else:
        raise ToolError(f"不支持的语言: {language}")
    return _run(
        cmd,
        timeout=timeout,
        cwd=cwd,
        max_output_chars=max_output_chars,
        env=env,
    )


def test_run(
    target: str,
    timeout: float = 120.0,
    cwd: str | None = None,
    max_output_chars: int | None = None,
) -> BuiltinResult:
    """运行 pytest 目标，返回 (输出, 退出码)；超时抛 ToolError。"""
    cmd = [sys.executable, "-m", "pytest", target, "-q", "-p", "no:cacheprovider"]
    return _run(cmd, timeout=timeout, cwd=cwd, max_output_chars=max_output_chars)


def _run(
    cmd: list[str],
    timeout: float,
    cwd: str | None,
    max_output_chars: int | None = None,
    env: dict[str, str] | None = None,
) -> BuiltinResult:
    with tempfile.TemporaryFile() as output:
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=output,
                stderr=subprocess.STDOUT,
                cwd=cwd,
                env=env,
            )
        except OSError as exc:
            raise ToolError(f"执行失败: {exc}") from exc

        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise ToolError("超时") from None

        output.seek(0, 2)
        size = output.tell()
        output.seek(0)
        if max_output_chars is None:
            data = output.read()
        else:
            # UTF-8 最多 4 字节/字符；限制读取量，避免把超大输出全部读进内存
            data = output.read(max_output_chars * 4)
        text = data.decode("utf-8", errors="replace")
        truncated = max_output_chars is not None and size > len(data)
        return BuiltinResult(
            content=text,
            exit_code=proc.returncode,
            truncated=truncated,
        )
