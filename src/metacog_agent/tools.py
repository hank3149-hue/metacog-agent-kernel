"""A small, sandboxed tool layer: registry, path sandbox, dry-run and rollback.

The kernel never touches the outside world directly. It asks the registry for a
``ToolSpec``, the guardrail decides whether the call may happen, and the sandbox
bounds what the call is able to reach. That separation is what makes the safety
claims in the README checkable rather than rhetorical.
"""

from __future__ import annotations

import ast
import fnmatch
import math
import os
import re
import ipaddress
from urllib.parse import urlsplit
import shutil
import stat
import secrets
import hashlib
import statistics
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from enum import Enum
from contextlib import contextmanager
from typing import Iterator
from pathlib import Path
from typing import Any, Callable

from .models import Risk

__all__ = [
    "Sandbox",
    "SandboxError",
    "SideEffect",
    "ToolContext",
    "ToolError",
    "ToolRegistry",
    "ToolSpec",
    "ToolTimeout",
    "default_registry",
]


class SideEffect(str, Enum):
    NONE = "none"
    READ = "read"
    WRITE = "write"
    EXTERNAL = "external"
    DESTRUCTIVE = "destructive"


class ToolError(Exception):
    """A tool refused or failed in a way the agent should see as a result."""


class SandboxError(ToolError):
    """A path or capability request left the sandbox."""


class ToolTimeout(ToolError):
    """The tool exceeded its wall-clock budget.

    A timeout is *not* a cancellation: Python cannot stop a running thread.
    ``still_running`` records whether the call had finished when the deadline
    passed, so callers can treat the side effects of an effectful tool as
    unknown instead of assuming they were prevented.
    """

    def __init__(self, message: str, *, still_running: bool = False) -> None:
        super().__init__(message)
        self.still_running = still_running


class Sandbox:
    """Constrains every filesystem access to one root directory.

    Symlinks are resolved before the containment check, so a link pointing out
    of the root is rejected rather than followed.
    """

    def __setattr__(self, name: str, value: Any) -> None:
        # Sandbox permissions and root are capabilities, not runtime preferences.
        # A second assignment such as allow_write="False" must never grant I/O.
        if (name in {"root", "allow_write", "allow_network", "max_read_bytes", "allowed_http_hosts"}
                and name in self.__dict__):
            raise AttributeError(f"sandbox capability is immutable: {name}")
        object.__setattr__(self, name, value)

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        allow_write: bool = True,
        allow_network: bool = False,
        max_read_bytes: int = 1_000_000,
        allowed_http_hosts: tuple[str, ...] = (),
    ) -> None:
        if type(allow_write) is not bool or type(allow_network) is not bool:
            raise ValueError("sandbox capability flags must be booleans")
        if type(max_read_bytes) is not int or not 0 < max_read_bytes <= 100_000_000:
            raise ValueError("max_read_bytes must be a positive bounded integer")
        if not isinstance(allowed_http_hosts, (tuple, list)) or len(allowed_http_hosts) > 16:
            raise ValueError("allowed_http_hosts must be a bounded hostname sequence")
        hosts: list[str] = []
        for host in allowed_http_hosts:
            if (not isinstance(host, str) or len(host) > 253 or host != host.lower()
                    or not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", host)
                    or host.endswith((".local", ".localhost", ".internal"))
                    or any(not label or label.startswith("-") or label.endswith("-") or len(label) > 63
                           for label in host.split("."))):
                raise ValueError("only explicit lowercase public DNS hostnames are permitted")
            try:
                ipaddress.ip_address(host)
            except ValueError:
                pass
            else:
                raise ValueError("IP address literals are not allowed in HTTP allowlist")
            hosts.append(host)
        self.allowed_http_hosts = tuple(hosts)
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.allow_write = allow_write
        self.allow_network = allow_network
        self.max_read_bytes = max_read_bytes

    def resolve(self, path: str | os.PathLike[str], *, must_exist: bool = False) -> Path:
        candidate = Path(path)
        target = candidate if candidate.is_absolute() else self.root / candidate
        resolved = target.resolve()
        if resolved != self.root and self.root not in resolved.parents:
            raise SandboxError(f"Path escapes the sandbox: {path}")
        if must_exist and not resolved.exists():
            raise ToolError(f"No such file: {self.rel(resolved)}")
        return resolved

    def rel(self, path: Path) -> str:
        try:
            return path.resolve().relative_to(self.root).as_posix()
        except ValueError:
            return str(path)

    @contextmanager
    def _read_fd(self, path: str | os.PathLike[str]) -> Iterator[int]:
        """Contain the *opened inode*, not merely a previously resolved pathname.

        On POSIX, walk the real, root-relative path using openat and O_NOFOLLOW;
        this prevents concurrent parent/leaf symlink swaps. Unsupported hosts
        fail closed here; callers must use an appropriately isolated host.
        """
        target = self.resolve(path, must_exist=True)
        parts = target.relative_to(self.root).parts
        if not parts:
            raise SandboxError("a directory is not a readable regular file")
        if not (hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY")
                and os.open in os.supports_dir_fd):
            # Windows compatibility: the stdlib lacks portable dirfd/openat.
            # This fallback is not race-proof; isolate hostile workspaces at OS level.
            with open(target, "rb") as handle:
                if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                    raise SandboxError("only regular files may be read")
                yield handle.fileno()
            return
        fd = None
        try:
            fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            for part in parts[:-1]:
                subdir = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = subdir
            leaf = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0),
                           dir_fd=fd)
            os.close(fd)
            fd = leaf
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise SandboxError("only regular files may be read")
            yield fd
        except (OSError, ValueError) as exc:
            raise SandboxError("secure file open failed") from exc
        finally:
            if fd is not None:
                os.close(fd)

    def is_regular_file(self, path: str | os.PathLike[str]) -> bool:
        try:
            with self._read_fd(path):
                return True
        except (ToolError, OSError, ValueError):
            return False

    def read_bytes_secure(self, path: str | os.PathLike[str]) -> bytes:
        with self._read_fd(path) as fd:
            size = os.fstat(fd).st_size
            if size > self.max_read_bytes:
                raise SandboxError("refusing oversized file")
            chunks: list[bytes] = []
            total = 0
            while total <= self.max_read_bytes:
                chunk = os.read(fd, min(65_536, self.max_read_bytes + 1 - total))
                if not chunk:
                    break
                total += len(chunk)
                chunks.append(chunk)
            if total > self.max_read_bytes:
                raise SandboxError("file grew beyond read limit")
        return b"".join(chunks)

    def read_text_secure(self, path: str | os.PathLike[str], *, max_chars: int = 4000) -> dict[str, Any]:
        if type(max_chars) is not int or not 1 <= max_chars <= 1_000_000:
            raise ToolError("max_chars must be an integer in [1, 1000000]")
        text = self.read_bytes_secure(path).decode("utf-8", errors="replace")
        return {"path": self.rel(self.resolve(path)), "text": text[:max_chars],
                "chars": len(text), "truncated": len(text) > max_chars}

    @contextmanager
    def _write_parent_fd(self, path: str | os.PathLike[str]) -> Iterator[tuple[int | None, str, Path]]:
        """Pin a parent directory inode, refusing symlink-swapped ancestors on POSIX."""
        target = self.resolve(path)
        parts = target.relative_to(self.root).parts
        if not parts:
            raise SandboxError("refusing to replace the sandbox root")
        if not (hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY")
                and os.open in os.supports_dir_fd):
            yield None, parts[-1], target  # Windows compatibility; document race boundary.
            return
        fd = None
        try:
            fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            for part in parts[:-1]:
                try:
                    subdir = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                except FileNotFoundError:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                    subdir = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = subdir
            yield fd, parts[-1], target
        except (OSError, ValueError) as exc:
            raise SandboxError("secure write directory traversal failed") from exc
        finally:
            if fd is not None:
                os.close(fd)

    def write_text_secure(self, path: str | os.PathLike[str], text: str) -> None:
        self.write_bytes_secure(path, text.encode("utf-8"))

    def write_bytes_secure(self, path: str | os.PathLike[str], payload: bytes) -> None:
        """Atomically replace regular files; never follow a raced final symlink on POSIX.

        The caller is responsible for permission gating and rollback policy.
        Windows uses a path-based compatibility fallback: do not use an untrusted
        concurrently mutable workspace there without OS-level isolation.
        """
        self.guard_write()
        if len(payload) > 1_000_000:
            raise ToolError("Payload too large for sandbox write (>1 MB)")
        with self._write_parent_fd(path) as (parent_fd, leaf, target):
            if parent_fd is None:
                target.parent.mkdir(parents=True, exist_ok=True)
                # Atomic replacement without POSIX descriptor containment.
                tmp = target.with_name(".metacog-tmp-" + secrets.token_hex(12))
                try:
                    with tmp.open("xb") as handle:
                        handle.write(payload)
                    os.replace(tmp, target)
                finally:
                    tmp.unlink(missing_ok=True)
                return
            fd = None
            tmp = ".metacog-tmp-" + secrets.token_hex(12)
            created = False
            try:
                # Don't overwrite special files; symlinks may be replaced, never followed.
                try:
                    existing = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    existing = None
                if existing is not None and not stat.S_ISREG(existing.st_mode):
                    raise SandboxError("refusing to overwrite a nonregular file")
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=parent_fd)
                created = True
                offset = 0
                while offset < len(payload):
                    count = os.write(fd, payload[offset:])
                    if count <= 0:
                        raise ToolError("incomplete sandbox write")
                    offset += count
                os.fsync(fd)
                os.close(fd)
                fd = None
                os.replace(tmp, leaf, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                created = False
            except OSError as exc:
                raise SandboxError("atomic sandbox write failed") from exc
            finally:
                if fd is not None:
                    os.close(fd)
                if created:
                    os.unlink(tmp, dir_fd=parent_fd)

    def unlink_file_secure(self, path: str | os.PathLike[str]) -> None:
        self.guard_write()
        with self._write_parent_fd(path) as (parent_fd, leaf, target):
            if parent_fd is None:
                if target.exists():
                    target.unlink()
                return
            try:
                info = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode):
                    raise SandboxError("rollback cannot remove a nonregular file")
                os.unlink(leaf, dir_fd=parent_fd)
            except FileNotFoundError:
                return
            except OSError as exc:
                raise SandboxError("secure rollback unlink failed") from exc

    def files(self, pattern: str = "*", limit: int = 200) -> list[str]:
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ToolError("file listing limit must be in [1, 1000]")
        if not isinstance(pattern, str) or len(pattern) > 256:
            raise ToolError("invalid listing pattern")
        matches: list[str] = []
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith(".")
                                 and not (Path(dirpath) / d).is_symlink())
            for name in sorted(filenames):
                if fnmatch.fnmatch(name, pattern):
                    candidate = Path(dirpath) / name
                    # File-list results are lexical paths inside the root. Do
                    # not report dangling/outside symlinks as trusted files.
                    try:
                        self.resolve(candidate, must_exist=True)
                    except (ToolError, OSError, RuntimeError):
                        continue
                    matches.append(candidate.relative_to(self.root).as_posix())
                    if len(matches) >= limit:
                        return matches
        return matches

    def readonly_view(self, *, keep_network: bool = False) -> "Sandbox":
        """Reduce framework API capabilities for read/compute tools.

        This is an API-level attenuation, NOT a hostile Python-code sandbox:
        arbitrary functions executing in-process can still call OS APIs.
        Untrusted tool implementations require process/container isolation.
        """
        return Sandbox(self.root, allow_write=False, allow_network=self.allow_network and keep_network,
                       max_read_bytes=self.max_read_bytes,
                       allowed_http_hosts=self.allowed_http_hosts if keep_network else ())

    def guard_write(self) -> None:
        if not self.allow_write:
            raise SandboxError("The sandbox is read-only (allow_write=False)")


@dataclass
class ToolContext:
    """Per-run execution context handed to every tool."""

    sandbox: Sandbox
    dry_run: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    def resolve(self, path: str, *, must_exist: bool = False) -> Path:
        return self.sandbox.resolve(path, must_exist=must_exist)

    def rel(self, path: Path) -> str:
        return self.sandbox.rel(path)


@dataclass(frozen=True)
class ToolSpec:
    """A tool, its declared risk, and optional rollback hook."""

    name: str
    fn: Callable[[ToolContext, dict[str, Any]], Any]
    description: str = ""
    side_effect: SideEffect = SideEffect.READ
    risk: Risk = Risk.LOW
    timeout_s: float = 10.0
    tags: tuple[str, ...] = ()
    rollback: Callable[[ToolContext, dict[str, Any], Any], None] | None = None

    def __post_init__(self) -> None:
        # Tool metadata is part of the policy authority. Do not allow a
        # registered high-risk tool to be relabelled as low-risk afterward.
        if not isinstance(self.risk, Risk) or not isinstance(self.side_effect, SideEffect):
            raise ValueError("tool risk and side effect require typed enum values")
        if not callable(self.fn):
            raise ValueError("tool handler must be callable")
        if isinstance(self.tags, (str, bytes)) or not isinstance(self.tags, (tuple, list)):
            raise ValueError("tags must be a sequence")
        if not all(isinstance(tag, str) for tag in self.tags):
            raise ValueError("tags must be strings")
        object.__setattr__(self, "tags", tuple(self.tags))

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> Any:
        # A READ/NONE declaration must not receive write/network capabilities
        # merely because other tools in the same workspace can write.
        # This limits tools using the provided framework API; arbitrary Python
        # plugins need separate OS isolation and cannot be sandboxed here.
        if self.side_effect in (SideEffect.READ, SideEffect.NONE):
            ctx = ToolContext(sandbox=ctx.sandbox.readonly_view(),
                              dry_run=ctx.dry_run, extra=dict(ctx.extra))
        return self.fn(ctx, dict(args))

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "side_effect": self.side_effect.value,
            "risk": self.risk.value,
            "timeout_s": self.timeout_s,
            "rollback": self.rollback is not None,
            "tags": list(self.tags),
        }


class ToolRegistry:
    """Name -> ToolSpec mapping with duplicate protection and timed invocation."""

    def __init__(self, specs: list[ToolSpec] | None = None) -> None:
        self._specs: dict[str, ToolSpec] = {}
        for spec in specs or []:
            self.add(spec)

    def add(self, spec: ToolSpec) -> ToolSpec:
        if not spec.name or not re.fullmatch(r"[a-z][a-z0-9_]*", spec.name):
            raise ValueError(f"Invalid tool name: {spec.name!r}")
        if (isinstance(spec.timeout_s, bool) or not isinstance(spec.timeout_s, (int, float))
                or not math.isfinite(spec.timeout_s) or spec.timeout_s <= 0):
            raise ValueError("tool timeout must be finite and positive")
        if spec.name in self._specs:
            raise ValueError(f"Tool already registered: {spec.name}")
        self._specs[spec.name] = spec
        return spec

    def register(
        self,
        name: str,
        *,
        description: str = "",
        side_effect: SideEffect = SideEffect.READ,
        risk: Risk = Risk.LOW,
        timeout_s: float = 10.0,
        tags: tuple[str, ...] = (),
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def decorator(fn: Callable[[ToolContext, dict[str, Any]], Any]) -> Callable[..., Any]:
            self.add(
                ToolSpec(
                    name=name,
                    fn=fn,
                    description=description,
                    side_effect=side_effect,
                    risk=risk,
                    timeout_s=timeout_s,
                    tags=tags,
                )
            )
            return fn

        return decorator

    def get(self, name: str) -> ToolSpec:
        if name not in self._specs:
            raise ToolError(f"Unknown tool: {name}. Available: {', '.join(self.names())}")
        return self._specs[name]

    def __contains__(self, name: object) -> bool:
        return name in self._specs

    def names(self) -> list[str]:
        return sorted(self._specs)

    def specs(self) -> list[ToolSpec]:
        return [self._specs[name] for name in self.names()]

    def describe(self) -> str:
        rows = ["| Tool | Side effect | Risk | Description |", "| --- | --- | --- | --- |"]
        for spec in self.specs():
            rows.append(
                f"| `{spec.name}` | {spec.side_effect.value} | {spec.risk.value.upper()} | {spec.description} |"
            )
        return "\n".join(rows)

    def invoke(
        self,
        name: str,
        args: dict[str, Any],
        ctx: ToolContext,
        *,
        timeout_s: float | None = None,
    ) -> Any:
        spec = self.get(name)
        limit = timeout_s if timeout_s is not None else spec.timeout_s
        if (isinstance(limit, bool) or not isinstance(limit, (int, float))
                or not math.isfinite(limit) or limit <= 0):
            raise ToolTimeout("nonpositive or nonfinite tool timeout")
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"tool-{name}")
        future = pool.submit(spec.run, ctx, args)
        try:
            return future.result(timeout=limit)
        except FutureTimeout as exc:
            cancelled = future.cancel()  # only succeeds if the call never started
            running = not cancelled and not future.done()
            note = "; the call may still be running and its effects are unknown" if running else ""
            raise ToolTimeout(f"Tool '{name}' exceeded {limit:g}s{note}", still_running=running) from exc
        finally:
            pool.shutdown(wait=False)


# --------------------------------------------------------------------------- #
# built-in tools
# --------------------------------------------------------------------------- #
def _list_dir(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    path = str(args.get("path", "."))
    target = ctx.resolve(path, must_exist=True)
    if not target.is_dir():
        raise ToolError(f"Not a directory: {ctx.rel(target)}")
    entries = []
    for child in sorted(target.iterdir(), key=lambda p: p.name):
        if child.name.startswith("."):
            continue
        try:
            metadata = child.lstat()  # never follows external symlinks
        except OSError:
            continue
        kind = "link" if stat.S_ISLNK(metadata.st_mode) else (
            "dir" if stat.S_ISDIR(metadata.st_mode) else "file")
        entries.append({"name": child.name, "type": kind,
                        "size": metadata.st_size if stat.S_ISREG(metadata.st_mode) else None})
    return {"path": ctx.rel(target), "entries": entries, "count": len(entries)}


def _read_text(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    path = str(args.get("path", ""))
    if not path:
        raise ToolError("read_text requires a 'path' argument")
    return ctx.sandbox.read_text_secure(path, max_chars=args.get("max_chars", 4000))


def _write_text_rollback(ctx: ToolContext, args: dict[str, Any], result: Any) -> None:
    """Restore only unchanged files; never clobber a concurrent writer."""
    if not isinstance(result, dict) or result.get("dry_run"):
        return
    path = str(args.get("path", ""))
    target = ctx.resolve(path)
    key = target.relative_to(ctx.sandbox.root).as_posix()
    snapshots: dict[str, Any] = ctx.extra.get("_snapshots", {})
    if key not in snapshots or "content_sha256" not in result:
        raise ToolError("rollback snapshot or write identity is missing")
    current = ctx.sandbox.read_bytes_secure(target)
    if hashlib.sha256(current).hexdigest() != result["content_sha256"]:
        raise ToolError("rollback refused: file content changed after this write")
    if snapshots[key] is None:
        ctx.sandbox.unlink_file_secure(target)
    else:
        ctx.sandbox.write_bytes_secure(target, snapshots[key])


def _write_text(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    ctx.sandbox.guard_write()
    path = str(args.get("path", ""))
    text = str(args.get("text", ""))
    payload = text.encode("utf-8")
    if not path:
        raise ToolError("write_text requires a 'path' argument")
    if len(payload) > 500_000:
        raise ToolError("Payload too large for write_text (>500 KB)")
    target = ctx.resolve(path)
    key = target.relative_to(ctx.sandbox.root).as_posix()
    existed = target.exists()
    ctx.extra.setdefault("_snapshots", {})[key] = (
        ctx.sandbox.read_bytes_secure(target) if existed else None
    )
    if not ctx.dry_run:
        ctx.sandbox.write_bytes_secure(target, payload)
    return {"path": key, "bytes": len(payload),
            "created": not existed, "dry_run": ctx.dry_run,
            **({"preview": text[:200]} if ctx.dry_run else
               {"content_sha256": hashlib.sha256(payload).hexdigest()})}


def _list_files(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    pattern = str(args.get("pattern", "*"))
    limit = int(args.get("limit", 50))
    matches = ctx.sandbox.files(pattern=pattern, limit=limit)
    return {"pattern": pattern, "matches": matches, "count": len(matches)}


try:  # CPython's regex parser; private, so absence must fail safe (isolate).
    import re._parser as _sre_parse  # type: ignore[import-not-found]  # 3.11+
except ImportError:  # pragma: no cover - exercised on 3.10
    try:
        import warnings as _warnings
        with _warnings.catch_warnings():
            _warnings.simplefilter("ignore", DeprecationWarning)
            import sre_parse as _sre_parse  # type: ignore[no-redef]
    except ImportError:  # pragma: no cover
        _sre_parse = None  # type: ignore[assignment]

# Opcodes that never create a backtracking choice point. A pattern built only
# from these is matched in O(len(line) * len(pattern)); anything else
# (repeats, alternation, backreferences, lookaround, conditionals) can be
# super-linear and is evaluated in a killable interpreter instead.
_LINEAR_OPCODES = frozenset({"LITERAL", "NOT_LITERAL", "IN", "ANY", "AT", "SUBPATTERN"})
_GREP_REGEX_DEADLINE_S = 4.0
_GREP_MAX_SCAN_BYTES = 16_000_000
_GREP_WORKER = r"""
import json, re, sys
job = json.loads(sys.stdin.buffer.read().decode("ascii"))
regex = re.compile(job["pattern"], job["flags"])
out = []
for path, text in job["docs"]:
    for number, line in enumerate(text.splitlines(), start=1):
        if regex.search(line):
            out.append([path, number, line.strip()[:200]])
            if len(out) >= job["limit"]:
                sys.stdout.buffer.write(json.dumps(out).encode("ascii")); sys.exit(0)
sys.stdout.buffer.write(json.dumps(out).encode("ascii"))
"""


def _regex_is_linear(pattern: str, flags: int) -> bool:
    """True only when the parsed pattern provably has no backtracking choice point."""
    if _sre_parse is None:
        return False
    try:
        parsed = _sre_parse.parse(pattern, flags)
    except Exception:  # noqa: BLE001 - unknown parser state means "not proven linear"
        return False
    stack = [parsed]
    while stack:
        for op, value in stack.pop():
            if str(op) not in _LINEAR_OPCODES:
                return False
            if str(op) == "SUBPATTERN":
                # (group, add_flags, del_flags, subpattern) on 3.6+.
                stack.append(value[-1])
    return True


def _grep_isolated(pattern: str, flags: int, docs: list[tuple[str, str]], limit: int) -> list[list[Any]]:
    """Run a potentially super-linear regex in a separate, killable interpreter.

    A thread-based timeout cannot stop a CPU-bound ``re.search``: the thread
    keeps the GIL busy and blocks interpreter exit. ``-I -S`` ignores user site
    packages, PYTHON* variables and the caller's ``__main__``; the worker only
    imports ``json``, ``re`` and ``sys`` and receives data on stdin.
    """
    import json
    import subprocess
    import sys

    if not sys.executable:
        raise ToolError("isolated regex evaluation is unavailable on this interpreter")
    # ensure_ascii=True keeps the wire format independent of platform locales.
    payload = json.dumps({"pattern": pattern, "flags": flags, "docs": docs, "limit": limit}).encode("ascii")
    env = {key: os.environ[key] for key in ("SYSTEMROOT",) if key in os.environ}
    try:
        completed = subprocess.run(
            [sys.executable, "-I", "-S", "-c", _GREP_WORKER], input=payload, capture_output=True,
            timeout=_GREP_REGEX_DEADLINE_S, env=env,
        )
    except subprocess.TimeoutExpired as exc:
        # subprocess.run kills and reaps the child before re-raising.
        raise ToolError(
            f"regex search exceeded its {_GREP_REGEX_DEADLINE_S:g}s CPU deadline; worker terminated") from exc
    except OSError as exc:
        raise ToolError("isolated regex worker could not start") from exc
    if completed.returncode != 0:
        raise ToolError("isolated regex worker failed")
    try:
        rows = json.loads(completed.stdout.decode("ascii"))
    except ValueError as exc:
        raise ToolError("isolated regex worker returned an invalid result") from exc
    if (not isinstance(rows, list) or len(rows) > limit or not all(
            isinstance(row, list) and len(row) == 3 and isinstance(row[0], str)
            and type(row[1]) is int and isinstance(row[2], str) for row in rows)):
        raise ToolError("isolated regex worker returned an invalid result")
    return rows


def _grep(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    pattern = str(args.get("pattern", ""))
    if not pattern:
        raise ToolError("grep requires a 'pattern' argument")
    if len(pattern) > 256:
        raise ToolError("grep pattern exceeds 256 characters")
    flags = re.IGNORECASE if args.get("ignore_case", True) else 0
    try:
        regex = re.compile(pattern, flags)
    except re.error as exc:
        raise ToolError(f"Invalid regular expression: {exc}") from exc
    path = str(args.get("path", "."))
    limit = args.get("max_matches", 50)
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ToolError("grep match limit must be in [1, 500]")
    target = ctx.resolve(path, must_exist=True)
    linear = _regex_is_linear(pattern, flags)
    matches: list[dict[str, Any]] = []
    docs: list[tuple[str, str]] = []
    examined = 0
    scanned = 0
    candidates = target.rglob("*") if target.is_dir() else (target,)
    for candidate in candidates:
        # Skip dotfiles/directories, non-files, outside-root symlinks and
        # anything that races the secure open. Never use raw read_text here.
        if any(part.startswith(".") for part in candidate.relative_to(ctx.sandbox.root).parts):
            continue
        try:
            result = ctx.sandbox.read_text_secure(candidate, max_chars=1_000_000)
        except (ToolError, OSError, RuntimeError):
            continue
        if result["truncated"]:
            raise ToolError("grep requires a complete bounded file read")
        examined += 1
        scanned += len(result["text"])
        if examined > 512 or scanned > _GREP_MAX_SCAN_BYTES:
            raise ToolError("grep scan budget exhausted")
        if not linear:
            docs.append((result["path"], result["text"]))
            continue
        for number, line in enumerate(result["text"].splitlines(), start=1):
            if regex.search(line):
                matches.append({"file": result["path"], "line": number,
                                "text": line.strip()[:200]})
                if len(matches) >= limit:
                    return {"pattern": pattern, "matches": matches, "count": len(matches)}
    if not linear and docs:
        for file, line, text in _grep_isolated(pattern, flags, docs, limit):
            matches.append({"file": file, "line": line, "text": text})
    return {"pattern": pattern, "matches": matches, "count": len(matches)}


_NUMBER_RE = re.compile(r"[-+]?(?:\d+\.\d+|\d+)(?:[eE][-+]?\d+)?")


def _stats_of(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    text = args.get("text")
    if text is None:
        text = str(args.get("path", ""))
        if text:
            source = ctx.sandbox.read_text_secure(text, max_chars=1_000_000)
            if source["truncated"]:
                raise ToolError("statistics require the complete sample")
            text = source["text"]
    values = [float(token) for token in _NUMBER_RE.findall(str(text))]
    if not values:
        raise ToolError("No numeric values found in the supplied text")
    if len(values) > 10_000 or any(not math.isfinite(v) for v in values):
        raise ToolError("statistics sample exceeds finite-value budget")
    try:
        total = sum(values)
        mean = statistics.fmean(values)
    except (OverflowError, ValueError) as exc:
        raise ToolError("statistics aggregate overflow") from exc
    if not math.isfinite(total) or not math.isfinite(mean):
        raise ToolError("statistics aggregate is not finite")
    summary = {
        "count": len(values),
        "sum": round(total, 6),
        "mean": round(mean, 6),
        "min": min(values),
        "max": max(values),
    }
    summary["summary"] = (
        f"{summary['count']} values | sum={summary['sum']} | mean={summary['mean']} | "
        f"min={summary['min']} | max={summary['max']}"
    )
    return summary


_SAFE_FUNCS: dict[str, Callable[..., Any]] = {
    "abs": abs,
    "round": round,
    "min": min,
    "max": max,
    "sum": sum,
    "sqrt": math.sqrt,
    "log": math.log,
    "exp": math.exp,
    "floor": math.floor,
    "ceil": math.ceil,
}

_ALLOWED_NODES = (
    ast.Expression,
    ast.BinOp,
    ast.UnaryOp,
    ast.Constant,
    ast.Call,
    ast.Load,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.FloorDiv,
    ast.Mod,
    ast.Pow,
    ast.USub,
    ast.UAdd,
    ast.Tuple,
    ast.List,
    ast.Name,
)


_CALC_MAX_INT_BITS = 2048
_CALC_MAX_ARRAY = 128
_CALC_MAX_ROUND_DIGITS = 64


def _is_number(value: Any) -> bool:
    # bool is an int subclass; True/False stay usable as 1/0, but never complex,
    # lists or None. Arrays are only valid as function arguments or the result.
    return type(value) in (int, float, bool)


def _require_numbers(*values: Any) -> None:
    if not all(_is_number(value) for value in values):
        raise ToolError("arithmetic operands must be real numbers")


def _safe_calc(node: ast.AST) -> Any:
    """Enforce a result-size invariant at every intermediate evaluation step.

    Post-hoc checks alone are insufficient: ``[0]*10**9`` or ``round(7, -10**9)``
    allocate before the result can be inspected. Costs are therefore rejected
    *before* evaluation in :func:`_safe_calc_inner`; this is the second line.
    """
    result = _safe_calc_inner(node)
    if type(result) is int and result.bit_length() > _CALC_MAX_INT_BITS:
        raise ToolError("calculation integer exceeds 2048-bit budget")
    if type(result) is float and not math.isfinite(result):
        raise ToolError("calculation produced a nonfinite number")
    if type(result) is list and len(result) > _CALC_MAX_ARRAY:
        raise ToolError("calculation array exceeds budget")
    if not (_is_number(result) or type(result) is list):
        raise ToolError("calculation produced a non-real value")
    return result


def _checked_binop(op: ast.operator, left: Any, right: Any) -> Any:
    _require_numbers(left, right)
    limit = _CALC_MAX_INT_BITS + 1
    if isinstance(op, ast.Pow):
        if abs(right) > 64:
            raise ToolError("Exponent too large for the sandbox evaluator")
        if type(right) is float and not right.is_integer() and left < 0:
            raise ToolError("negative base with fractional exponent is not real")
        if (type(left) in (int, bool) and type(right) in (int, bool) and right > 0
                and int(left).bit_length() * int(right) > limit):
            raise ToolError("calculation integer exceeds 2048-bit budget")
        return left ** right
    if isinstance(op, ast.Mult):
        if (type(left) in (int, bool) and type(right) in (int, bool)
                and int(left).bit_length() + int(right).bit_length() > limit):
            raise ToolError("calculation integer exceeds 2048-bit budget")
        return left * right
    operations = {
        ast.Add: lambda a, b: a + b,
        ast.Sub: lambda a, b: a - b,
        ast.Div: lambda a, b: a / b,
        ast.FloorDiv: lambda a, b: a // b,
        ast.Mod: lambda a, b: a % b,
    }
    for op_type, operation in operations.items():
        if isinstance(op, op_type):
            return operation(left, right)
    raise ToolError("Operator not allowed")


def _checked_call(name: str, args: list[Any]) -> Any:
    if name in ("sum", "min", "max"):
        values = args[0] if len(args) == 1 and type(args[0]) is list else args
        if not values or len(values) > _CALC_MAX_ARRAY:
            raise ToolError(f"{name} needs 1..{_CALC_MAX_ARRAY} numeric values")
        _require_numbers(*values)
        return _SAFE_FUNCS[name](values)
    if name == "round":
        if not 1 <= len(args) <= 2:
            raise ToolError("round takes a number and optional digits")
        _require_numbers(*args)
        if len(args) == 2:
            digits = args[1]
            # int.__round__ with negative digits computes 10**-digits first:
            # an unbounded integer allocation before any result check.
            if type(digits) not in (int, bool) or abs(digits) > _CALC_MAX_ROUND_DIGITS:
                raise ToolError(f"round digits must be an integer in [-64, 64]")
            return round(args[0], int(digits))
        return round(args[0])
    if not args:
        raise ToolError(f"{name} needs numeric arguments")
    _require_numbers(*args)
    return _SAFE_FUNCS[name](*args)


def _safe_calc_inner(node: ast.AST) -> Any:
    """Evaluate a numeric expression using an explicit AST whitelist."""
    if not isinstance(node, _ALLOWED_NODES):
        raise ToolError(f"Expression element not allowed: {type(node).__name__}")
    if isinstance(node, ast.Expression):
        return _safe_calc(node.body)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return node.value
        raise ToolError("Only numeric literals are allowed")
    if isinstance(node, ast.UnaryOp):
        value = _safe_calc(node.operand)
        _require_numbers(value)
        return -value if isinstance(node.op, ast.USub) else +value
    if isinstance(node, ast.BinOp):
        return _checked_binop(node.op, _safe_calc(node.left), _safe_calc(node.right))
    if isinstance(node, (ast.Tuple, ast.List)):
        if len(node.elts) > _CALC_MAX_ARRAY:
            raise ToolError("calculation array exceeds budget")
        return [_safe_calc(element) for element in node.elts]
    if isinstance(node, ast.Name):
        if node.id in {"True", "False", "None"}:
            return {"True": True, "False": False, "None": None}[node.id]
        raise ToolError(f"Name references are not allowed: {node.id}")
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.func.id not in _SAFE_FUNCS:
            raise ToolError("Only whitelisted math functions can be called")
        if node.keywords:
            raise ToolError("Keyword arguments are not allowed")
        return _checked_call(node.func.id, [_safe_calc(arg) for arg in node.args])
    raise ToolError("Expression could not be evaluated")


def _calc(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    expression = str(args.get("expression", "")).strip()
    if not expression:
        raise ToolError("calc requires an 'expression' argument")
    if len(expression) > 1000:
        raise ToolError("Expression too long")
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError as exc:
        raise ToolError(f"Invalid expression: {exc.msg}") from exc
    if sum(1 for _ in ast.walk(tree)) > 128:
        raise ToolError("expression tree exceeds complexity budget")
    try:
        value = _safe_calc(tree)
    except (ArithmeticError, ValueError, TypeError, RecursionError) as exc:
        # TypeError (e.g. min()) previously escaped as a raw exception and
        # aborted the kernel run outside its failure accounting.
        raise ToolError("numeric expression failed within sandbox limits") from exc
    return {"expression": expression, "value": value}


def _remove_path(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    """Delete precisely one regular file, never a directory or symbolic-link alias.

    Recursive deletion would need separate, independently reviewed dirfd-based
    traversal. This built-in deliberately does not grant that capability.
    """
    ctx.sandbox.guard_write()
    path = str(args.get("path", ""))
    if not path:
        raise ToolError("remove_path requires a 'path' argument")
    target = ctx.resolve(path, must_exist=True)
    # Prevent deleting a different inode via an inside-root alias. A later
    # path swap cannot redirect the contained secure unlink outside the root.
    requested = Path(os.path.abspath(path if Path(path).is_absolute() else ctx.sandbox.root / path))
    if requested != target or not ctx.sandbox.is_regular_file(target):
        raise SandboxError("remove_path requires a direct regular-file path; no directory or symlink")
    if ctx.dry_run:
        return {"path": ctx.rel(target), "removed": False, "dry_run": True}
    ctx.sandbox.unlink_file_secure(target)
    return {"path": ctx.rel(target), "removed": True, "dry_run": False}


def _fetch_text(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    """Opt-in HTTPS read against a literal operator-owned host allowlist.

    No automatic redirects or environment proxies. This is a bounded client,
    not a general-purpose SSRF-proof egress firewall: DNS overrides and route
    changes require network isolation outside this Python process.
    """
    if not ctx.sandbox.allow_network or not ctx.sandbox.allowed_http_hosts:
        raise SandboxError("Outbound HTTP requires network and explicit HTTPS hostname allowlist")
    url = args.get("url", "")
    if not isinstance(url, str) or len(url) > 2048:
        raise ToolError("invalid URL")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise ToolError("malformed URL") from exc
    if (parsed.scheme != "https" or parsed.hostname not in ctx.sandbox.allowed_http_hosts
            or parsed.username is not None or parsed.password is not None
            or parsed.fragment or port not in (None, 443)):
        raise SandboxError("URL is not an explicitly permitted HTTPS origin")
    timeout = args.get("timeout_s", 8)
    max_bytes = args.get("max_bytes", 200_000)
    max_chars = args.get("max_chars", 4000)
    if (type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 30
            or type(max_bytes) is not int or not 1 <= max_bytes <= 1_000_000
            or type(max_chars) is not int or not 1 <= max_chars <= 100_000):
        raise ToolError("invalid HTTPS request resource limits")
    import http.client
    import socket
    import ssl
    import time

    host = parsed.hostname
    deadline = time.monotonic() + timeout
    # Resolve once, vet every answer, then dial only the vetted address. The
    # hostname allowlist alone does not bound the destination: DNS (or a
    # rebinding attacker) decides which IP a trusted name reaches.
    try:
        answers = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError) as exc:
        raise ToolError("HTTPS name resolution failed") from exc
    vetted: list[tuple[int, tuple[Any, ...]]] = []
    for family, _type, _proto, _name, sockaddr in answers:
        try:
            address = ipaddress.ip_address(str(sockaddr[0]).split("%", 1)[0])
        except ValueError as exc:
            raise SandboxError("allowlisted host resolved to an unparseable address") from exc
        if address.version == 6 and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        if not address.is_global or address.is_multicast:
            # Fail closed on *any* non-public answer: a mixed answer set is a
            # classic rebinding shape and must not be raced.
            raise SandboxError("allowlisted host resolved to a non-public address")
        vetted.append((family, sockaddr))
    if not vetted:
        raise ToolError("HTTPS name resolution returned no address")

    class _PinnedHTTPSConnection(http.client.HTTPSConnection):
        def connect(self) -> None:  # pragma: no cover - requires live sockets
            last: OSError | None = None
            for family, sockaddr in vetted:
                sock = socket.socket(family, socket.SOCK_STREAM, socket.IPPROTO_TCP)
                try:
                    sock.settimeout(max(0.001, deadline - time.monotonic()))
                    sock.connect(sockaddr)
                except OSError as exc:
                    sock.close()
                    last = exc
                    continue
                # Certificate and SNI still bind to the allowlisted hostname.
                self.sock = self._context.wrap_socket(sock, server_hostname=host)
                return
            raise last or OSError("no vetted address reachable")

    target = parsed.path or "/"
    if parsed.query:
        target += "?" + parsed.query
    connection = _PinnedHTTPSConnection(host, 443, timeout=timeout, context=ssl.create_default_context())
    chunks: list[bytes] = []
    received = 0
    try:
        connection.request("GET", target, headers={"User-Agent": "metacog-agent-kernel",
                                                   "Accept-Encoding": "identity"})
        response = connection.getresponse()
        if 300 <= response.status < 400:
            raise SandboxError("HTTPS redirect is not authorized")
        if response.status >= 400:
            raise ToolError("HTTPS response failed")
        while received <= max_bytes:
            if time.monotonic() > deadline:
                raise ToolError("HTTPS response exceeded its total time budget")
            chunk = response.read(min(65_536, max_bytes + 1 - received))
            if not chunk:
                break
            chunks.append(chunk)
            received += len(chunk)
    except (OSError, http.client.HTTPException) as exc:
        raise ToolError("HTTPS transport failed") from exc
    finally:
        connection.close()
    raw = b"".join(chunks)
    if len(raw) > max_bytes:
        raise ToolError("HTTPS response exceeded byte budget")
    text = raw.decode("utf-8", errors="replace")
    return {"url": url, "text": text[:max_chars], "bytes": len(raw),
            "truncated": len(text) > max_chars}


def default_registry() -> ToolRegistry:
    """The tools shipped with the kernel: all local, all auditable."""
    registry = ToolRegistry()
    registry.add(
        ToolSpec(
            name="list_dir",
            fn=_list_dir,
            description="List one directory inside the sandbox.",
            side_effect=SideEffect.READ,
            risk=Risk.LOW,
            tags=("filesystem", "discovery"),
        )
    )
    registry.add(
        ToolSpec(
            name="list_files",
            fn=_list_files,
            description="Recursively match file names inside the sandbox (glob).",
            side_effect=SideEffect.READ,
            risk=Risk.LOW,
            tags=("filesystem", "discovery"),
        )
    )
    registry.add(
        ToolSpec(
            name="read_text",
            fn=_read_text,
            description="Read a UTF-8 text file, truncated to max_chars.",
            side_effect=SideEffect.READ,
            risk=Risk.LOW,
            tags=("filesystem",),
        )
    )
    registry.add(
        ToolSpec(
            name="write_text",
            fn=_write_text,
            description="Create or overwrite a text file (restorable through rollback).",
            side_effect=SideEffect.WRITE,
            risk=Risk.MEDIUM,
            tags=("filesystem", "mutation"),
            rollback=_write_text_rollback,
        )
    )
    registry.add(
        ToolSpec(
            name="grep",
            fn=_grep,
            description="Regex search across files, returning file/line/text matches.",
            side_effect=SideEffect.READ,
            risk=Risk.LOW,
            tags=("filesystem", "search"),
        )
    )
    registry.add(
        ToolSpec(
            name="stats_of",
            fn=_stats_of,
            description="Extract numbers from text and return count/sum/mean/min/max.",
            side_effect=SideEffect.NONE,
            risk=Risk.LOW,
            tags=("analysis",),
        )
    )
    registry.add(
        ToolSpec(
            name="calc",
            fn=_calc,
            description="Evaluate an arithmetic expression with an AST whitelist.",
            side_effect=SideEffect.NONE,
            risk=Risk.LOW,
            tags=("analysis",),
        )
    )
    registry.add(
        ToolSpec(
            name="remove_path",
            fn=_remove_path,
            description="Delete exactly one regular file (no directories or symlinks). Irreversible; blocked by default.",
            side_effect=SideEffect.DESTRUCTIVE,
            risk=Risk.CRITICAL,
            tags=("filesystem", "destructive"),
        )
    )
    registry.add(
        ToolSpec(
            name="fetch_text",
            fn=_fetch_text,
            description="Fetch a URL. Disabled unless the sandbox allows networking.",
            side_effect=SideEffect.EXTERNAL,
            risk=Risk.HIGH,
            tags=("network",),
        )
    )
    return registry
