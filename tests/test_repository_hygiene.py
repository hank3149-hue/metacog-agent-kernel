"""The repository must never carry agent-skill or assistant-configuration material."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("hygiene", ROOT / "scripts" / "check_repository_hygiene.py")
hygiene = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hygiene)


def test_this_repository_is_clean():
    assert hygiene.scan(ROOT, history=(ROOT / ".git").exists()) == []


@pytest.mark.parametrize("path", ["SKILL.md", "docs/x/skill.MD", "bundle.skill", ".claude/settings.json",
                                  "a/.claude-plugin/plugin.json", ".codex/config.toml", ".agents/x.md"])
def test_blocked_paths_are_detected(path):
    assert hygiene.path_violation(path)


@pytest.mark.parametrize("path", ["README.md", "docs/skills-overview.md", "src/metacog_agent/tools.py",
                                  "tests/test_x.py", "claude_notes.txt"])
def test_ordinary_paths_pass(path):
    assert hygiene.path_violation(path) is None


def test_skill_front_matter_detected_but_ordinary_front_matter_allowed():
    assert hygiene.content_violation("---\nname: x\ndescription: does y\n---\nbody")
    assert hygiene.content_violation("﻿---\r\nName: x\r\nDescription: y\r\n---\r\n")
    assert hygiene.content_violation("---\ntitle: Report\ndate: 2026-12-06\n---\n") is None
    # Stronger invariant: a definition concealed after a Markdown heading is blocked.
    assert hygiene.content_violation("# Heading\n---\nname: x\ndescription: y\n---\n")


def test_tree_walk_fallback_finds_planted_material(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "SKILL.md").write_text("x")
    (tmp_path / ".claude").mkdir()
    (tmp_path / "notes.md").write_text("---\nname: n\ndescription: d\n---\n")
    (tmp_path / "ok.md").write_text("# fine\n")
    problems = hygiene.scan(tmp_path)
    assert len(problems) == 3 and not any("ok.md" in p for p in problems)
