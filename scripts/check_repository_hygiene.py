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
import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

BLOCKED_DIRS = frozenset({".claude", ".claude-plugin", ".codex", ".agents"})
TEXT_SUFFIXES = frozenset({".md", ".markdown", ".txt", ".yaml", ".yml", ".rst", ".py", ".toml", ".json", ".cfg", ".ini", ".sh"})
SKIPPED_DIRS = frozenset({".git", ".venv", "venv", "build", "dist", "__pycache__", ".pytest_cache"})
_FRONT_MATTER = re.compile(r"(?m)^---[ \t]*\r?\n(?:(?!^---[ \t]*$).{0,4096}\n)*?---[ \t]*(?:\r?\n|\Z)")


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
    """Detect YAML-style instruction definitions anywhere, including BOM/CRLF.

    Line-oriented matching avoids attacker-controlled regex backtracking.
    """
    lines = text.lstrip("\ufeff").splitlines()
    for start, line in enumerate(lines):
        if line.strip() != "---":
            continue
        keys: set[str] = set()
        for inner in lines[start + 1:start + 65]:
            if inner.strip() == "---":
                if {"name", "description"} <= keys:
                    return "embedded skill-style YAML definition"
                break
            if ":" in inner:
                keys.add(inner.split(":", 1)[0].strip().lower())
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




def _token_fingerprints(text: str, *, length: int = 20) -> set[bytes]:
    """Content-only signatures; never persist or disclose private reference text."""
    tokens = re.findall(r"[^\W_]+", text.casefold(), flags=re.UNICODE)
    if len(tokens) < length:
        return set()
    return {hashlib.blake2b(" ".join(tokens[i:i + length]).encode("utf-8"), digest_size=16).digest()
            for i in range(len(tokens) - length + 1)}


def _reference_fingerprints(directory: Path) -> set[bytes]:
    """Optional, strictly local reference data; never copy it into the repo."""
    if not directory.is_dir():
        raise ValueError("reference directory does not exist")
    signatures: set[bytes] = set()
    for path in directory.rglob("*"):
        if path.is_symlink() or not path.is_file() or path.suffix.lower() not in TEXT_SUFFIXES:
            continue
        if path.stat().st_size > 2_000_000:
            raise ValueError("private reference file is too large for local inspection")
        signatures.update(_token_fingerprints(path.read_text(encoding="utf-8", errors="replace")))
    return signatures


def _reference_violation(text: str, signatures: set[bytes]) -> bool:
    return bool(signatures and not signatures.isdisjoint(_token_fingerprints(text)))

def _history_blob_violations(root: Path, signatures: set[bytes] | None = None) -> list[str]:
    """Inspect all reachable historical blob *contents*, never printing them.

    This augments path-only history checks. It cannot prove the absence of
    unrecognisable fragments, unreachable Git objects or remote forks.
    """
    git = ["git", "-c", "core.fsmonitor=false", "-c", "safe.bareRepository=explicit", "-C", str(root)]
    try:
        listed = subprocess.run(git + ["rev-list", "--objects", "--all"],
                                capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        return [f"history: unable to enumerate blobs: {type(exc).__name__}"]
    hashes = sorted({row.split(b" ", 1)[0] for row in listed.splitlines() if row.strip()})
    if not hashes:
        return []
    problems: list[str] = []
    if len(hashes) > 50_000:
        return ["history: excessive object count; full audit not completed"]
    try:
        proc = subprocess.Popen(git + ["cat-file", "--batch"], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        assert proc.stdin is not None and proc.stdout is not None
        for expected in hashes:
            proc.stdin.write(expected + b"\n")
            proc.stdin.flush()
            header = proc.stdout.readline().strip().split(b" ")
            if len(header) != 3 or header[0] != expected:
                problems.append("history: inconsistent Git object response")
                break
            size = int(header[2])
            if size < 0 or size > 100_000_000:
                problems.append("history: oversized Git object; audit incomplete")
                break
            if header[1] != b"blob" or size > 2_000_000:
                # Consume without loading untrusted giant objects into RAM.
                if size > 2_000_000 and header[1] == b"blob":
                    problems.append(f"history:{expected.decode('ascii')[:12]}: oversized blob not inspected")
                remaining = size + 1
                while remaining:
                    chunk = proc.stdout.read(min(remaining, 64_000))
                    if not chunk:
                        problems.append("history: truncated object data")
                        break
                    remaining -= len(chunk)
                continue
            payload = proc.stdout.read(size)
            separator = proc.stdout.read(1)
            if len(payload) != size or separator != b"\n":
                problems.append("history: incomplete Git object payload")
                break
            if b"\x00" in payload:
                problems.append(f"history:{expected.decode('ascii')[:12]}: non-text blob requires manual audit")
                continue
            source = payload.decode("utf-8", "replace")
            violation = content_violation(source)
            if violation:
                problems.append(f"history:{expected.decode('ascii')[:12]}: content: {violation}")
            if _reference_violation(source, signatures or set()):
                problems.append(f"history:{expected.decode('ascii')[:12]}: content: private reference overlap")
        proc.stdin.close()
        proc.wait(timeout=30)
        if proc.returncode != 0:
            problems.append("history: Git object inspection failed")
    except (OSError, ValueError, subprocess.TimeoutExpired, BrokenPipeError) as exc:
        problems.append(f"history: object inspection incomplete: {type(exc).__name__}")
    finally:
        if 'proc' in locals() and proc.poll() is None:
            proc.kill()
            proc.wait()
    return problems


def _history_message_violations(root: Path, signatures: set[bytes]) -> list[str]:
    """Commit messages are historical text too, not just historical files."""
    cmd = ["git", "-c", "core.fsmonitor=false", "-c", "safe.bareRepository=explicit",
           "-C", str(root), "log", "--all", "--format=%H%x00%B%x00"]
    try:
        result = subprocess.run(cmd, capture_output=True, check=True, timeout=30)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        return [f"history: commit-message audit incomplete: {type(exc).__name__}"]
    if len(result.stdout) > 8_000_000:
        return ["history: excessive commit metadata; audit incomplete"]
    data = [x for x in result.stdout.decode("utf-8", "replace").split("\0") if x.strip()]
    problems: list[str] = []
    for index in range(0, len(data) - 1, 2):
        sha, message = data[index].strip(), data[index + 1]
        if content_violation(message) or _reference_violation(message, signatures):
            problems.append(f"history:{sha[:12]}: commit message contains protected content")
    return problems


def scan(root: Path, *, history: bool = False, private_reference_dir: Path | None = None) -> list[str]:
    root = root.resolve()
    signatures = _reference_fingerprints(private_reference_dir) if private_reference_dir is not None else set()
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
            if _reference_violation(text, signatures):
                problems.append(f"{rel}: private reference overlap")
    if history:
        for rel in _history_paths(root):
            reason = path_violation(rel)
            if reason:
                problems.append(f"history:{rel}: {reason}")
        problems.extend(_history_blob_violations(root, signatures))
        problems.extend(_history_message_violations(root, signatures))
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--history", action="store_true", help="also inspect all reachable historical blobs")
    parser.add_argument("--private-reference-dir", type=Path,
                        help="optional local-only comparison corpus (never uploaded or written)")
    args = parser.parse_args(argv)
    problems = scan(Path(args.root), history=args.history,
                    private_reference_dir=args.private_reference_dir)
    for problem in problems:
        print(problem)
    print("repository hygiene: " + ("FAILED" if problems else "clean"))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
