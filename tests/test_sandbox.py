"""ToolSandbox 的权限、路径、截断与工具分发测试（R5）。

工具本身的功能在 test_builtins.py；这里只测沙箱这一层的防护与组装。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from contractnet.core.types import Artifact, SandboxLimits
from contractnet.tools import builtins as builtin_tools
from contractnet.tools.sandbox import ToolSandbox


def make(tmp_path: Path, **limits) -> ToolSandbox:
    return ToolSandbox(workspace=str(tmp_path), limits=SandboxLimits(**limits))


def test_file_read_truncates_by_bytes(tmp_path):
    (tmp_path / "big.txt").write_text("abcdef", encoding="utf-8")
    sb = make(tmp_path, max_file_read_bytes=3, max_output_chars=100)

    result = sb.execute("file_read", {"path": "big.txt"})

    assert result.success is True
    assert result.truncated is True
    assert result.content.startswith("abc")
    assert result.content.endswith("...[truncated]")
    assert len(result.content) <= 100


def test_output_chars_truncation(tmp_path):
    sb = make(tmp_path, max_output_chars=40)

    result = sb.execute("code_run", {"code": "print('x' * 100000)", "language": "python"})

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


def test_symlink_outside_rejected(tmp_path):
    outside = tmp_path.parent / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    link = tmp_path / "link.txt"
    try:
        link.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"环境不支持创建符号链接: {exc}")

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


def test_code_run_nonzero_exit(tmp_path):
    sb = make(tmp_path)
    result = sb.execute("code_run", {"code": "import sys; sys.exit(2)", "language": "python"})

    assert result.success is False
    assert result.error == "non_zero_exit"
    assert result.exit_code == 2
    assert result.content.startswith("Error: 非零退出 2")


def test_list_dir_depth_truncation(tmp_path):
    (tmp_path / "a" / "b" / "c").mkdir(parents=True)
    (tmp_path / "a" / "b" / "c" / "f.txt").write_text("x", encoding="utf-8")

    depth1 = make(tmp_path, list_max_depth=1).execute("list_dir", {"path": "."})
    assert "a/" in depth1.content
    assert "a/b/" not in depth1.content
    assert depth1.truncated is True

    depth2 = make(tmp_path, list_max_depth=2).execute("list_dir", {"path": "."})
    assert "a/" in depth2.content
    assert "a/b/" in depth2.content
    assert "a/b/c/" not in depth2.content
    assert depth2.truncated is True

    depth3 = make(tmp_path, list_max_depth=3).execute("list_dir", {"path": "."})
    assert "a/b/c/" in depth3.content
    assert "a/b/c/f.txt" not in depth3.content
    assert depth3.truncated is True

    depth4 = make(tmp_path, list_max_depth=4).execute("list_dir", {"path": "."})
    assert "a/b/c/f.txt" in depth4.content
    assert depth4.truncated is False


def test_test_run_rejects_outside_target(tmp_path):
    outside = tmp_path.parent / "test_outside.py"
    outside.write_text("def test_x():\n    assert True\n", encoding="utf-8")

    result = make(tmp_path).execute("test_run", {"target": str(outside)})

    assert result.success is False
    assert result.error == "path_out_of_bounds"


def test_test_run_rejects_option_target(tmp_path):
    result = make(tmp_path).execute("test_run", {"target": "-p no:cacheprovider"})

    assert result.success is False
    assert result.error == "invalid_args"


def test_for_task_isolates_workspaces(tmp_path):
    base = make(tmp_path)
    task_a = base.for_task("task_a")
    task_b = base.for_task("task_b")

    written = task_a.execute("file_write", {"path": "marker.txt", "content": "A"})
    assert written.success is True
    assert (tmp_path / "task_a" / "marker.txt").read_text(encoding="utf-8") == "A"
    assert not (tmp_path / "task_b" / "marker.txt").exists()

    assert task_a.execute("file_read", {"path": "marker.txt"}).content == "A"
    assert task_b.execute("file_read", {"path": "marker.txt"}).error == "not_found"
    assert (
        task_b.execute("file_read", {"path": "../task_a/marker.txt"}).error == "path_out_of_bounds"
    )
    assert (
        task_b.execute("file_read", {"path": str(tmp_path / "task_a" / "marker.txt")}).error
        == "path_out_of_bounds"
    )


def test_code_run_uses_task_workspace(tmp_path):
    task = make(tmp_path).for_task("task_a")
    written = task.execute(
        "file_write",
        {"path": "solution.py", "content": "def add(a, b):\n    return a + b\n"},
    )
    assert written.success is True

    result = task.execute(
        "code_run",
        {
            "code": (
                "import os, solution\n"
                "assert solution.add(2, 3) == 5\n"
                "print(os.getcwd())\n"
                "print('W5_OK')\n"
            ),
            "language": "python",
        },
    )

    assert result.success is True
    lines = result.content.splitlines()
    assert Path(lines[0].strip()).resolve() == (tmp_path / "task_a").resolve()
    assert "W5_OK" in result.content


def test_test_run_uses_task_workspace(tmp_path):
    task = make(tmp_path).for_task("task_a")
    task.execute(
        "file_write",
        {
            "path": "test_solution.py",
            "content": "def test_ok():\n    assert True\n",
        },
    )

    result = task.execute("test_run", {"target": "test_solution.py"})

    assert result.success is True
    assert "1 passed" in result.content.lower()


def test_for_task_rejects_unsafe_task_id(tmp_path):
    base = make(tmp_path)
    for bad in ("", "../escape", "a/b", "a\\b", "..", ".", "/abs"):
        with pytest.raises(ValueError):
            base.for_task(bad)


def test_materialize_inputs_writes_files_and_manifest(tmp_path):
    task = make(tmp_path).for_task("task_downstream")
    artifacts = [
        Artifact(
            artifact_id="art_code",
            task_id="task_up",
            content="def add(a, b):\n    return a + b\n",
            artifact_type="code",
        ),
        Artifact(
            artifact_id="art_data",
            task_id="task_up",
            content='{"x": 1}',
            artifact_type="data",
        ),
        Artifact(
            artifact_id="art_report",
            task_id="task_up",
            content="# report",
            artifact_type="report",
        ),
        Artifact(
            artifact_id="art_other",
            task_id="task_up",
            content="raw",
            artifact_type="custom",
        ),
    ]

    task.materialize_inputs(artifacts)

    inputs = tmp_path / "task_downstream" / "inputs"
    assert (inputs / "art_code.py").read_bytes() == artifacts[0].content.encode("utf-8")
    assert (inputs / "art_data.json").read_text(encoding="utf-8") == '{"x": 1}'
    assert (inputs / "art_report.md").read_text(encoding="utf-8") == "# report"
    assert (inputs / "art_other.txt").read_text(encoding="utf-8") == "raw"

    manifest = json.loads((inputs / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["artifacts"] == [
        {
            "artifact_id": "art_code",
            "task_id": "task_up",
            "artifact_type": "code",
            "path": "inputs/art_code.py",
        },
        {
            "artifact_id": "art_data",
            "task_id": "task_up",
            "artifact_type": "data",
            "path": "inputs/art_data.json",
        },
        {
            "artifact_id": "art_report",
            "task_id": "task_up",
            "artifact_type": "report",
            "path": "inputs/art_report.md",
        },
        {
            "artifact_id": "art_other",
            "task_id": "task_up",
            "artifact_type": "custom",
            "path": "inputs/art_other.txt",
        },
    ]


def test_materialized_code_input_can_be_imported_by_downstream(tmp_path):
    task = make(tmp_path).for_task("task_down")
    task.materialize_inputs(
        [
            Artifact(
                artifact_id="art_up",
                task_id="task_up",
                content="def unique_add(a, b):\n    return a + b\n",
                artifact_type="code",
            )
        ]
    )

    result = task.execute(
        "code_run",
        {
            "code": (
                "from inputs.art_up import unique_add\n"
                "assert unique_add(2, 3) == 5\n"
                "print('W6_OK')\n"
            ),
            "language": "python",
        },
    )

    assert result.success is True
    assert "W6_OK" in result.content


def test_materialize_inputs_rejects_duplicate_and_unsafe_ids(tmp_path):
    task = make(tmp_path).for_task("task_downstream")

    with pytest.raises(ValueError, match="重复"):
        task.materialize_inputs(
            [
                Artifact(artifact_id="art_dup", task_id="task_up", content="1"),
                Artifact(artifact_id="art_dup", task_id="task_up", content="2"),
            ]
        )
    assert not (tmp_path / "task_downstream" / "inputs" / "art_dup.txt").exists()

    for bad_id in ("../evil", "a/b", "a\\b", "manifest", ""):
        with pytest.raises(ValueError, match="非法"):
            task.materialize_inputs([Artifact(artifact_id=bad_id, task_id="task_up", content="1")])


def test_materialize_inputs_rejects_case_insensitive_filename_collision(tmp_path):
    task = make(tmp_path).for_task("task_down")
    artifacts = [
        Artifact(
            artifact_id="art_case",
            task_id="task_up",
            content="1",
            artifact_type="text",
        ),
        Artifact(
            artifact_id="ART_CASE",
            task_id="task_up",
            content="2",
            artifact_type="text",
        ),
    ]

    with pytest.raises(ValueError, match="文件名冲突"):
        task.materialize_inputs(artifacts)
    assert not (tmp_path / "task_down" / "inputs").exists()


def test_materialize_inputs_enforces_max_file_write_bytes(tmp_path):
    task = make(tmp_path, max_file_write_bytes=4).for_task("task_down")

    with pytest.raises(ValueError, match="max_file_write_bytes"):
        task.materialize_inputs(
            [
                Artifact(
                    artifact_id="art_big",
                    task_id="task_up",
                    content="12345",
                    artifact_type="text",
                )
            ]
        )
    assert not (tmp_path / "task_down" / "inputs").exists()


def test_materialize_inputs_allows_exact_max_file_write_bytes(tmp_path):
    limit = 1000
    content = "x" * limit
    task = make(tmp_path, max_file_write_bytes=limit).for_task("task_down")

    task.materialize_inputs(
        [
            Artifact(
                artifact_id="art_ok",
                task_id="task_up",
                content=content,
                artifact_type="text",
            )
        ]
    )

    assert (tmp_path / "task_down" / "inputs" / "art_ok.txt").read_bytes() == b"x" * limit


def test_materialize_inputs_enforces_manifest_byte_limit(tmp_path):
    task = make(tmp_path, max_file_write_bytes=100).for_task("task_down")

    with pytest.raises(ValueError, match="manifest"):
        task.materialize_inputs(
            [
                Artifact(
                    artifact_id="art_manifest_cap",
                    task_id="task_up",
                    content="x",
                    artifact_type="text",
                )
            ]
        )
    assert not (tmp_path / "task_down" / "inputs").exists()


def test_tool_result_exposes_trace_fields(tmp_path):
    result = make(tmp_path).execute("list_dir", {"path": "."})

    assert result.tool_name == "list_dir"
    assert result.duration_ms >= 0
    assert result.truncated is False
