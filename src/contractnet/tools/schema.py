"""工具 Schema —— 给 LLM function calling 用的工具声明。

这里只声明模型可填写的参数；资源上限（cwd / timeout / max_*）全部由
SandboxLimits 控制，不进入 schema，模型不可覆盖。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "file_read": {
        "type": "function",
        "function": {
            "name": "file_read",
            "description": "读取当前任务工作目录内的文本文件。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "相对于任务工作目录的文件路径",
                    },
                },
                "required": ["path"],
            },
        },
    },
    "file_write": {
        "type": "function",
        "function": {
            "name": "file_write",
            "description": "写入当前任务工作目录内的文本文件，自动创建父目录。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "相对于任务工作目录的文件路径",
                    },
                    "content": {
                        "type": "string",
                        "description": "要写入的完整文本内容",
                    },
                },
                "required": ["path", "content"],
            },
        },
    },
    "list_dir": {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": "列出当前任务工作目录内的条目。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "相对于任务工作目录的目录路径",
                    },
                },
                "required": ["path"],
            },
        },
    },
    "code_run": {
        "type": "function",
        "function": {
            "name": "code_run",
            "description": "在当前任务工作目录内运行一段 Python 或 Bash 代码。",
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": "要执行的代码",
                    },
                    "language": {
                        "type": "string",
                        "enum": ["python", "bash"],
                        "description": "语言，默认 python",
                    },
                },
                "required": ["code"],
            },
        },
    },
    "test_run": {
        "type": "function",
        "function": {
            "name": "test_run",
            "description": "在当前任务工作目录内运行 pytest 目标。",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "description": "pytest 目标，如 test_solution.py 或 test_solution.py::test_add",
                    },
                },
                "required": ["target"],
            },
        },
    },
}


def tool_schemas(names: Iterable[str]) -> list[dict[str, Any]]:
    """按 names 顺序返回工具 schema；出现未知工具名时抛 ValueError。"""
    result: list[dict[str, Any]] = []
    for name in names:
        try:
            result.append(TOOL_SCHEMAS[name])
        except KeyError as exc:
            raise ValueError(f"未知工具: {name}") from exc
    return result
