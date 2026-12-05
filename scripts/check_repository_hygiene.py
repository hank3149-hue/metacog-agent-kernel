"""Fail if agent-skill or assistant-configuration material enters the repository.

The check is *structural*: it does not embed a list of private skill names
(that list would itself disclose them). It rejects

* skill definition files (``SKILL.md``) and packaged skills (``*.skill``),
* assistant/plugin configuration directories (``.claude/``, ``.claude-plugin/``,
  ``.codex/``, ``.agents/``),
* text files that open with skill-style YAML front matter
  (a leading ``---`` block declaring both ``name:`` and ``description:``).

Usage::

    python scripts/check_repository_hygiene.py            # tracked files (git) or tree walk
    python scripts/check_repository_hygiene.py --history  # also every path in git history
    python scripts/check_repository_hygiene.py --root DIR

Exit status 0 means clean; 1 lists every violation. Standard library only.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

BLOCKED_DIRS = frozenset({".claude", ".claude-plugin", ".codex", ".agents"})
TEXT_SUFFIXES = frozenset({".md", ".markdown", ".txt", ".yaml", ".yml", ".rst"})
SKIPPED_DIRS = frozenset({".git", ".venv", "venv", "build", "dist", "__pycache__", ".pytest_cache"})
_FRONT_MATTER = re.compile(r"\A﻿?---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.S)


def path_violation(path: str) -> str | None:
    parts = PurePosixPath(path.replace("\\", "/")).parts
    if any(part in BLOCKED_DIRS for part in parts[:-1]) or (parts and parts[-1] in BLOCKED_DIRS):
        return "assistant/plugin configuration directory"
    name = parts[-1] if parts else ""
    if name.lower() == "skill.md":
        return "skill definition file"
    if name.lower().endswith(".skill"):
        return "packaged skill archive"
    return None


def content_violation(text: str) -> str | None:
    match = _FRONT_MATTER.match(text[:8192])
    if not match:
        return None
    keys = {line.split(":", 1)[0].strip().lower() for line in match.group(1).splitlines() if ":" in line}
    if {"name", "description"} <= keys:
        return "skill-style YAML front matter"
    return None


def _tracked(root: Path) -> list[str] | None:
    try:
        out = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return None
    return [item for item in out.stdout.decode("utf-8", "surrogateescape").split("\0") if item]


def _walk(root: Path) -> list[str]:
    found: list[str] = []
    stack = [root]
    while stack:
        current = stack.pop()
        for child in sorted(current.iterdir()):
            if child.is_symlink():
                found.append(child.relative_to(root).as_posix())
            elif child.is_dir():
                if child.name in BLOCKED_DIRS:
                    found.append(child.relative_to(root).as_posix() + "/")
                elif child.name not in SKIPPED_DIRS and not child.name.endswith(".egg-info"):
                    stack.append(child)
            else:
                found.append(child.relative_to(root).as_posix())
    return found


def _history_paths(root: Path) -> list[str]:
    try:
        out = subprocess.run(["git", "-C", str(root), "log", "--all", "--name-only", "--format=", "-z"],
                             capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return []
    return sorted({p.strip() for p in out.stdout.decode("utf-8", "surrogateescape").replace("\n", "\0").split("\0")
                   if p.strip()})


def scan(root: Path, *, history: bool = False) -> list[str]:
    root = root.resolve()
    files = _tracked(root)
    if files is None:
        files = _walk(root)
    problems: list[str] = []
    for rel in files:
        reason = path_violation(rel)
        if reason:
            problems.append(f"{rel}: {reason}")
            continue
        target = root / rel
        if target.suffix.lower() in TEXT_SUFFIXES and target.is_file() and not target.is_symlink():
            try:
                text = target.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            reason = content_violation(text)
            if reason:
                problems.append(f"{rel}: {reason}")
    if history:
        for rel in _history_paths(root):
            reason = path_violation(rel)
            if reason:
                problems.append(f"history:{rel}: {reason}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--history", action="store_true", help="also check every path in git history")
    args = parser.parse_args(argv)
    problems = scan(Path(args.root), history=args.history)
    for problem in problems:
        print(problem)
    print("repository hygiene: " + ("FAILED" if problems else "clean"))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
