"""工具沙箱 —— Agent 的操作要受权限和资源限制。

设计要求：
    - 文件读写限制在 workspace 目录内（防路径穿越）
    - 命令执行有超时
    - 输出长度截断（防止一次吐 10MB 把上下文撑爆）
    - 每次调用写审计日志

⚠️ 它是「误操作防护」，不是「安全边界」。别对外宣称能防住恶意代码。
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path, PurePosixPath
from typing import Any

from contractnet.core.types import Artifact, SandboxLimits, ToolResult
from contractnet.tools import builtins as builtin_tools

_TRUNCATED = "...[truncated]"


class _PathOutOfBounds(Exception):
    """请求路径越出 workspace，或路径中存在符号链接。"""


class ToolSandbox:
    def __init__(self, workspace: str = "workspace", limits: SandboxLimits | None = None) -> None:
        self.workspace = workspace
        self.limits = limits or SandboxLimits()
        self._root = Path(workspace).expanduser().resolve()
        self._root.mkdir(parents=True, exist_ok=True)

    def for_task(self, task_id: str) -> ToolSandbox:
        """返回 workspace 指向 <workspace>/<task_id>/ 的任务级沙箱。"""
        if not isinstance(task_id, str) or not task_id:
            raise ValueError("task_id 必须是非空字符串")
        if "/" in task_id or "\\" in task_id:
            raise ValueError("task_id 不能包含路径分隔符")
        candidate = Path(task_id)
        if candidate.is_absolute() or candidate.parts != (task_id,) or task_id in (".", ".."):
            raise ValueError("task_id 必须是单级目录名")
        task_root = self._root / task_id
        if task_root.is_symlink():
            raise ValueError("task_id 不能指向符号链接")
        return ToolSandbox(workspace=str(task_root), limits=self.limits)

    _INPUT_EXTENSIONS = {
        "code": ".py",
        "data": ".json",
        "report": ".md",
        "text": ".txt",
    }

    def materialize_inputs(self, artifacts: list[Artifact]) -> None:
        """把上游成果物复制到 <task>/inputs/ 并写 manifest.json。

        Store 里的正本不受影响；重复 artifact_id、大小写不敏感的文件名冲突、
        超过 max_file_write_bytes 的输入以及 manifest.json 本身都在写入前检查。
        """
        inputs_dir = self._root / "inputs"
        if inputs_dir.is_symlink():
            raise ValueError("inputs 目录不能是符号链接")

        rows: list[dict[str, str]] = []
        prepared: list[tuple[str, bytes]] = []
        seen: set[str] = set()
        seen_files: set[str] = set()
        for artifact in artifacts:
            artifact_id = artifact.artifact_id
            if (
                not isinstance(artifact_id, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]+", artifact_id)
                or artifact_id.casefold() == "manifest"
            ):
                raise ValueError(f"非法的 artifact_id: {artifact_id!r}")
            if artifact_id in seen:
                raise ValueError(f"输入成果物 ID 重复: {artifact_id}")
            seen.add(artifact_id)

            suffix = self._INPUT_EXTENSIONS.get(artifact.artifact_type, ".txt")
            filename = f"{artifact_id}{suffix}"
            file_key = filename.casefold()
            if file_key in seen_files:
                raise ValueError(f"输入成果物文件名冲突（大小写不敏感）: {filename}")
            seen_files.add(file_key)

            data = artifact.content.encode("utf-8")
            if len(data) > self.limits.max_file_write_bytes:
                raise ValueError(f"输入成果物 {artifact_id} 超过 max_file_write_bytes 限制")

            relative = f"inputs/{filename}"
            prepared.append((relative, data))
            rows.append(
                {
                    "artifact_id": artifact_id,
                    "task_id": artifact.task_id,
                    "artifact_type": artifact.artifact_type,
                    "path": relative,
                }
            )

        manifest = {"artifacts": rows}
        manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if len(manifest_bytes) > self.limits.max_file_write_bytes:
            raise ValueError("manifest.json 超过 max_file_write_bytes 限制")

        try:
            inputs_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ValueError(f"创建 inputs 目录失败: {exc}") from exc

        for relative, data in prepared:
            self._resolve_path(relative).write_bytes(data)
        manifest_path = self._resolve_path("inputs/manifest.json")
        manifest_path.write_bytes(manifest_bytes)

    def execute(self, tool_name: str, args: dict) -> ToolResult:
        """执行一个工具调用，返回 ToolResult。

        工具错误不抛异常，统一转成 success=False 的 ToolResult；
        只有沙箱自身的未预期异常才向上抛。
        """
        started = time.perf_counter()
        try:
            handler = self._handlers().get(tool_name)
            if handler is None:
                result = self._error(tool_name, f"未知工具 {tool_name}", "unknown_tool")
            else:
                result = handler(args)
        except _PathOutOfBounds:
            result = self._error(tool_name, "路径越界", "path_out_of_bounds")
        except builtin_tools.ToolError as exc:
            result = self._error(
                tool_name, exc.message, self._error_code(exc), exit_code=exc.exit_code
            )
        except (KeyError, TypeError, ValueError) as exc:
            result = self._error(tool_name, f"参数错误: {exc}", "invalid_args")

        result.duration_ms = int(round((time.perf_counter() - started) * 1000))
        return result

    def _handlers(self) -> dict[str, Any]:
        return {
            "file_read": self._file_read,
            "file_write": self._file_write,
            "list_dir": self._list_dir,
            "code_run": self._code_run,
            "test_run": self._test_run,
        }

    def _file_read(self, args: dict) -> ToolResult:
        path = self._resolve_path(args["path"])
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        truncated_by_bytes = size > self.limits.max_file_read_bytes
        content = builtin_tools.file_read(str(path), max_bytes=self.limits.max_file_read_bytes)
        content, truncated_by_chars = self._truncate(content)
        truncated = truncated_by_bytes or truncated_by_chars
        if truncated:
            content = self._with_marker(content)
        return ToolResult(
            tool_name="file_read",
            success=True,
            content=content,
            truncated=truncated,
        )

    def _file_write(self, args: dict) -> ToolResult:
        path = self._resolve_path(args["path"])
        content = args["content"]
        if not isinstance(content, str):
            raise TypeError("content 必须是字符串")
        if len(content.encode("utf-8")) > self.limits.max_file_write_bytes:
            return self._error("file_write", "文件过大", "file_too_large")
        message = builtin_tools.file_write(str(path), content)
        return ToolResult(tool_name="file_write", success=True, content=message)

    def _list_dir(self, args: dict) -> ToolResult:
        path = self._resolve_path(args["path"])
        depth = self.limits.list_max_depth
        content = builtin_tools.list_dir(str(path), max_depth=depth)
        truncated_by_depth = self._list_dir_depth_truncated(content, depth)
        content, truncated_by_chars = self._truncate(content)
        return ToolResult(
            tool_name="list_dir",
            success=True,
            content=content,
            truncated=truncated_by_depth or truncated_by_chars,
        )

    def _code_run(self, args: dict) -> ToolResult:
        code = args["code"]
        if not isinstance(code, str):
            raise TypeError("code 必须是字符串")
        language = args.get("language", "python")
        if not isinstance(language, str):
            raise TypeError("language 必须是字符串")
        result = builtin_tools.code_run(
            code,
            language=language,
            timeout=self.limits.code_run_timeout_s,
            cwd=str(self._root),
            max_output_chars=self.limits.max_output_chars,
        )
        return self._from_builtin("code_run", result)

    def _test_run(self, args: dict) -> ToolResult:
        target = args["target"]
        if not isinstance(target, str) or not target:
            raise TypeError("target 必须是非空字符串")
        if target.startswith("-"):
            raise ValueError("target 不能以 - 开头")
        path_part, separator, node_part = target.partition("::")
        if not path_part:
            raise ValueError("target 缺少路径部分")
        resolved = self._resolve_path(path_part)
        safe_target = str(resolved)
        if separator:
            safe_target += separator + node_part
        result = builtin_tools.test_run(
            safe_target,
            timeout=self.limits.test_run_timeout_s,
            cwd=str(self._root),
            max_output_chars=self.limits.max_output_chars,
        )
        return self._from_builtin("test_run", result)

    def _from_builtin(self, tool_name: str, result: builtin_tools.BuiltinResult) -> ToolResult:
        if result.exit_code == 0:
            content, truncated_by_chars = self._truncate(result.content)
            truncated = result.truncated or truncated_by_chars
            if truncated:
                content = self._with_marker(content)
            return ToolResult(
                tool_name=tool_name,
                success=True,
                content=content,
                truncated=truncated,
                exit_code=0,
            )

        error = "用例失败" if tool_name == "test_run" else f"非零退出 {result.exit_code}"
        body = f"Error: {error}"
        if result.content:
            body = f"{body}\n{result.content}"
        content, truncated_by_chars = self._truncate(body)
        truncated = result.truncated or truncated_by_chars
        if truncated:
            content = self._with_marker(content)
        return ToolResult(
            tool_name=tool_name,
            success=False,
            content=content,
            error="test_failed" if tool_name == "test_run" else "non_zero_exit",
            truncated=truncated,
            exit_code=result.exit_code,
        )

    def _truncate(self, text: str) -> tuple[str, bool]:
        limit = self.limits.max_output_chars
        if len(text) <= limit:
            return text, False
        if limit <= len(_TRUNCATED):
            return _TRUNCATED[:limit], True
        return text[: limit - len(_TRUNCATED)] + _TRUNCATED, True

    def _with_marker(self, text: str) -> str:
        if text.endswith(_TRUNCATED):
            return text
        limit = self.limits.max_output_chars
        if limit <= len(_TRUNCATED):
            return _TRUNCATED[:limit]
        return text[: limit - len(_TRUNCATED)] + _TRUNCATED

    @staticmethod
    def _error(
        tool_name: str,
        message: str,
        code: str,
        *,
        exit_code: int | None = None,
    ) -> ToolResult:
        return ToolResult(
            tool_name=tool_name,
            success=False,
            content=f"Error: {message}",
            error=code,
            exit_code=exit_code,
        )

    @staticmethod
    def _error_code(exc: builtin_tools.ToolError) -> str:
        message = exc.message
        if "超时" in message:
            return "timeout"
        if "越界" in message:
            return "path_out_of_bounds"
        if "文件不存在" in message or "路径不存在" in message:
            return "not_found"
        if "不是文件" in message or "不是目录" in message:
            return "invalid_path"
        if "不支持的语言" in message:
            return "invalid_args"
        if "文件过大" in message:
            return "file_too_large"
        return "tool_error"

    def _resolve_path(self, raw: Any) -> Path:
        if not isinstance(raw, str) or not raw:
            raise TypeError("path 必须是非空字符串")
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = self._root / candidate
        if self._contains_symlink(candidate):
            raise _PathOutOfBounds
        try:
            resolved = candidate.resolve(strict=False)
        except OSError as exc:
            raise builtin_tools.ToolError(f"路径解析失败: {exc}") from exc
        if resolved != self._root and not resolved.is_relative_to(self._root):
            raise _PathOutOfBounds
        return resolved

    def _contains_symlink(self, path: Path) -> bool:
        try:
            relative = path.relative_to(self._root)
        except ValueError:
            return False
        current = self._root
        for part in relative.parts:
            current = current / part
            if current.is_symlink():
                return True
        return False

    @staticmethod
    def _list_dir_depth_truncated(content: str, depth: int) -> bool:
        if depth < 0:
            return False
        for line in content.splitlines():
            if not line.endswith("/"):
                continue
            parts = PurePosixPath(line.rstrip("/")).parts
            if len(parts) >= depth:
                return True
        return False
