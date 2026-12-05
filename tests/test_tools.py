"""Tool layer: sandbox containment, dry-run, rollback and safe evaluation."""

from __future__ import annotations

import pytest

from metacog_agent.tools import (
    Sandbox,
    SandboxError,
    SideEffect,
    ToolContext,
    ToolError,
    ToolRegistry,
    ToolSpec,
    default_registry,
)


def test_registry_rejects_duplicate_names():
    registry = ToolRegistry()
    registry.add(ToolSpec(name="ping", fn=lambda ctx, args: "pong"))
    with pytest.raises(ValueError):
        registry.add(ToolSpec(name="ping", fn=lambda ctx, args: "again"))


def test_registry_rejects_invalid_names():
    with pytest.raises(ValueError):
        ToolSpec(name="Bad Name", fn=lambda ctx, args: None)
        ToolRegistry([ToolSpec(name="Bad Name", fn=lambda ctx, args: None)])


def test_sandbox_blocks_parent_escape(tmp_path):
    sandbox = Sandbox(tmp_path / "root")
    with pytest.raises(SandboxError):
        sandbox.resolve("../outside.txt")
    with pytest.raises(SandboxError):
        sandbox.resolve("/etc/passwd")


def test_read_write_roundtrip(tmp_path):
    registry = default_registry()
    ctx = ToolContext(Sandbox(tmp_path))
    registry.invoke("write_text", {"path": "notes/a.txt", "text": "hello"}, ctx)
    result = registry.invoke("read_text", {"path": "notes/a.txt"}, ctx)
    assert result["text"] == "hello"
    assert result["path"] == "notes/a.txt"


def test_dry_run_reports_without_writing(tmp_path):
    registry = default_registry()
    ctx = ToolContext(Sandbox(tmp_path), dry_run=True)
    result = registry.invoke("write_text", {"path": "later.txt", "text": "draft"}, ctx)
    assert result["dry_run"] is True
    assert result["preview"] == "draft"
    assert not (tmp_path / "later.txt").exists()


def test_rollback_restores_previous_content(tmp_path):
    registry = default_registry()
    ctx = ToolContext(Sandbox(tmp_path))
    target = tmp_path / "report.md"
    target.write_text("original", encoding="utf-8")

    output = registry.invoke("write_text", {"path": "report.md", "text": "overwritten"}, ctx)
    assert target.read_text(encoding="utf-8") == "overwritten"
    registry.get("write_text").rollback(ctx, {"path": "report.md"}, output)
    assert target.read_text(encoding="utf-8") == "original"


def test_rollback_removes_created_file(tmp_path):
    registry = default_registry()
    ctx = ToolContext(Sandbox(tmp_path))
    output = registry.invoke("write_text", {"path": "new.md", "text": "temp"}, ctx)
    registry.get("write_text").rollback(ctx, {"path": "new.md"}, output)
    assert not (tmp_path / "new.md").exists()


def test_calc_evaluates_arithmetic():
    ctx = ToolContext(Sandbox("."))
    result = default_registry().invoke("calc", {"expression": "(2 + 3) * 4 - 1"}, ctx)
    assert result["value"] == 19


@pytest.mark.parametrize(
    "expression",
    [
        "__import__('os').system('echo hi')",
        "open('secret.txt').read()",
        "(1).__class__",
        "sum([1, 2]) + unknown_name",
    ],
)
def test_calc_rejects_dangerous_expressions(expression):
    ctx = ToolContext(Sandbox("."))
    with pytest.raises(ToolError):
        default_registry().invoke("calc", {"expression": expression}, ctx)


def test_stats_of_extracts_numbers():
    ctx = ToolContext(Sandbox("."))
    result = default_registry().invoke(
        "stats_of", {"text": "latency 12, 18, 9, 21"}, ctx
    )
    assert result["count"] == 4
    assert result["sum"] == 60.0
    assert result["mean"] == 15.0
    assert result["summary"].startswith("4 values")


def test_list_files_matches_glob(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "sales_2024.txt").write_text("x", encoding="utf-8")
    (tmp_path / "data" / "other.md").write_text("y", encoding="utf-8")
    ctx = ToolContext(Sandbox(tmp_path))
    result = default_registry().invoke("list_files", {"pattern": "sales*"}, ctx)
    assert result["matches"] == ["data/sales_2024.txt"]


def test_unknown_tool_error_lists_available():
    ctx = ToolContext(Sandbox("."))
    with pytest.raises(ToolError) as excinfo:
        default_registry().invoke("teleport", {}, ctx)
    assert "Unknown tool" in str(excinfo.value)


def test_read_only_sandbox_blocks_writes(tmp_path):
    ctx = ToolContext(Sandbox(tmp_path, allow_write=False))
    with pytest.raises(SandboxError):
        default_registry().invoke("write_text", {"path": "x.txt", "text": "y"}, ctx)


def test_remove_path_deletes_file(tmp_path):
    (tmp_path / "old.txt").write_text("x", encoding="utf-8")
    ctx = ToolContext(Sandbox(tmp_path))
    result = default_registry().invoke("remove_path", {"path": "old.txt"}, ctx)
    assert result["removed"] is True
    assert not (tmp_path / "old.txt").exists()


def test_spec_serialises_risk_and_rollback_support():
    spec = default_registry().get("write_text")
    payload = spec.to_dict()
    assert payload["side_effect"] == SideEffect.WRITE.value
    assert payload["rollback"] is True
