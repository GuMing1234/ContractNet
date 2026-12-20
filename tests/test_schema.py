"""工具 Schema 测试（R5 W5）。"""

from __future__ import annotations

from tempfile import TemporaryDirectory

import pytest

from contractnet.tools.sandbox import ToolSandbox
from contractnet.tools.schema import TOOL_SCHEMAS, tool_schemas

EXPECTED = {
    "file_read": {"path"},
    "file_write": {"path", "content"},
    "list_dir": {"path"},
    "code_run": {"code", "language"},
    "test_run": {"target"},
}
EXPECTED_REQUIRED = {
    "file_read": {"path"},
    "file_write": {"path", "content"},
    "list_dir": {"path"},
    "code_run": {"code"},
    "test_run": {"target"},
}
FORBIDDEN = {
    "cwd",
    "timeout",
    "max_output_chars",
    "max_bytes",
    "max_depth",
    "max_file_write_bytes",
}


def test_tool_schemas_match_sandbox_handlers():
    with TemporaryDirectory() as directory:
        names = set(ToolSandbox(workspace=directory)._handlers())
    assert set(TOOL_SCHEMAS) == names


def test_tool_schemas_shape_and_parameters():
    specs = tool_schemas(sorted(EXPECTED))
    assert len(specs) == len(EXPECTED)
    assert all(spec["type"] == "function" for spec in specs)

    functions = [spec["function"] for spec in specs]
    assert {f["name"]: set(f["parameters"]["properties"]) for f in functions} == EXPECTED
    assert {f["name"]: set(f["parameters"]["required"]) for f in functions} == EXPECTED_REQUIRED
    for f in functions:
        assert f["parameters"]["type"] == "object"
        assert not (set(f["parameters"]["properties"]) & FORBIDDEN)


def test_tool_schemas_unknown_raises():
    with pytest.raises(ValueError):
        tool_schemas(["unknown_tool"])


def test_tool_schemas_filters_and_preserves_order():
    specs = tool_schemas(["code_run", "file_read"])
    assert [spec["function"]["name"] for spec in specs] == ["code_run", "file_read"]
