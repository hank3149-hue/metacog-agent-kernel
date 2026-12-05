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
import shutil
import statistics
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from enum import Enum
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
    "SideEffect",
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
    """The tool exceeded its wall-clock budget."""


class Sandbox:
    """Constrains every filesystem access to one root directory.

    Symlinks are resolved before the containment check, so a link pointing out
    of the root is rejected rather than followed.
    """

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        allow_write: bool = True,
        allow_network: bool = False,
        max_read_bytes: int = 1_000_000,
    ) -> None:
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

    def files(self, pattern: str = "*", limit: int = 200) -> list[str]:
        matches: list[str] = []
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            for name in sorted(filenames):
                if fnmatch.fnmatch(name, pattern):
                    matches.append(self.rel(Path(dirpath) / name))
                    if len(matches) >= limit:
                        return matches
        return matches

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


@dataclass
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

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> Any:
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
        if limit <= 0:
            return spec.run(ctx, args)
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"tool-{name}")
        future = pool.submit(spec.run, ctx, args)
        try:
            return future.result(timeout=limit)
        except FutureTimeout as exc:
            future.cancel()
            raise ToolTimeout(f"Tool '{name}' exceeded {limit:g}s") from exc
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
    for child in sorted(target.iterdir(), key=lambda p: (p.is_file(), p.name)):
        if child.name.startswith("."):
            continue
        entries.append(
            {
                "name": child.name,
                "type": "dir" if child.is_dir() else "file",
                "size": child.stat().st_size if child.is_file() else None,
            }
        )
    return {"path": ctx.rel(target), "entries": entries, "count": len(entries)}


def _read_text(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    path = str(args.get("path", ""))
    if not path:
        raise ToolError("read_text requires a 'path' argument")
    max_chars = int(args.get("max_chars", 4000))
    target = ctx.resolve(path, must_exist=True)
    if not target.is_file():
        raise ToolError(f"Not a file: {ctx.rel(target)}")
    size = target.stat().st_size
    if size > ctx.sandbox.max_read_bytes:
        raise SandboxError(
            f"Refusing to read {ctx.rel(target)} ({size} bytes > {ctx.sandbox.max_read_bytes})"
        )
    text = target.read_text(encoding="utf-8", errors="replace")
    truncated = len(text) > max_chars
    return {
        "path": ctx.rel(target),
        "text": text[:max_chars],
        "chars": len(text),
        "truncated": truncated,
    }


def _write_text_rollback(ctx: ToolContext, args: dict[str, Any], result: Any) -> None:
    """Restore the previous file content (or remove a file we created)."""
    path = ctx.resolve(str(args.get("path", "")), must_exist=False)
    snapshots: dict[str, Any] = ctx.extra.get("_snapshots", {})
    key = ctx.rel(path)
    if key not in snapshots or snapshots[key] is None:
        if path.exists():
            path.unlink()
    else:
        path.write_text(str(snapshots[key]), encoding="utf-8")


def _write_text(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    ctx.sandbox.guard_write()
    path = str(args.get("path", ""))
    text = str(args.get("text", ""))
    if not path:
        raise ToolError("write_text requires a 'path' argument")
    if len(text) > 500_000:
        raise ToolError("Payload too large for write_text (>500 KB)")
    target = ctx.resolve(path)
    if target.exists() and target.is_dir():
        raise ToolError(f"Target is a directory: {ctx.rel(target)}")
    existed = target.exists()
    snapshot = target.read_text(encoding="utf-8", errors="replace") if existed else None
    ctx.extra.setdefault("_snapshots", {})[ctx.rel(target)] = snapshot
    if ctx.dry_run:
        return {
            "path": ctx.rel(target),
            "bytes": len(text.encode("utf-8")),
            "created": not existed,
            "dry_run": True,
            "preview": text[:200],
        }
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return {
        "path": ctx.rel(target),
        "bytes": len(text.encode("utf-8")),
        "created": not existed,
        "dry_run": False,
    }


def _list_files(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    pattern = str(args.get("pattern", "*"))
    limit = int(args.get("limit", 50))
    matches = ctx.sandbox.files(pattern=pattern, limit=limit)
    return {"pattern": pattern, "matches": matches, "count": len(matches)}


def _grep(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    pattern = str(args.get("pattern", ""))
    if not pattern:
        raise ToolError("grep requires a 'pattern' argument")
    try:
        regex = re.compile(pattern, re.IGNORECASE if args.get("ignore_case", True) else 0)
    except re.error as exc:
        raise ToolError(f"Invalid regular expression: {exc}") from exc
    path = str(args.get("path", "."))
    limit = int(args.get("max_matches", 50))
    target = ctx.resolve(path, must_exist=True)
    roots = [target] if target.is_dir() else [target.parent]
    matches: list[dict[str, Any]] = []
    for root in roots:
        for candidate in sorted(root.rglob("*")):
            if not candidate.is_file() or candidate.name.startswith("."):
                continue
            try:
                text = candidate.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for number, line in enumerate(text.splitlines(), start=1):
                if regex.search(line):
                    matches.append(
                        {"file": ctx.rel(candidate), "line": number, "text": line.strip()[:200]}
                    )
                    if len(matches) >= limit:
                        return {"pattern": pattern, "matches": matches, "count": len(matches)}
    return {"pattern": pattern, "matches": matches, "count": len(matches)}


_NUMBER_RE = re.compile(r"[-+]?(?:\d+\.\d+|\d+)(?:[eE][-+]?\d+)?")


def _stats_of(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    text = args.get("text")
    if text is None:
        text = str(args.get("path", ""))
        if text:
            text = _read_text(ctx, {"path": text})["text"]
    values = [float(token) for token in _NUMBER_RE.findall(str(text))]
    if not values:
        raise ToolError("No numeric values found in the supplied text")
    summary = {
        "count": len(values),
        "sum": round(sum(values), 6),
        "mean": round(statistics.fmean(values), 6),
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


def _safe_calc(node: ast.AST) -> Any:
    """Evaluate a numeric expression while rejecting anything that can escape."""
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
        return -value if isinstance(node.op, ast.USub) else +value
    if isinstance(node, ast.BinOp):
        left, right = _safe_calc(node.left), _safe_calc(node.right)
        if isinstance(node.op, ast.Pow):
            if abs(right) > 64:
                raise ToolError("Exponent too large for the sandbox evaluator")
            return left ** right
        operations = {
            ast.Add: lambda a, b: a + b,
            ast.Sub: lambda a, b: a - b,
            ast.Mult: lambda a, b: a * b,
            ast.Div: lambda a, b: a / b,
            ast.FloorDiv: lambda a, b: a // b,
            ast.Mod: lambda a, b: a % b,
        }
        for op_type, operation in operations.items():
            if isinstance(node.op, op_type):
                return operation(left, right)
        raise ToolError("Operator not allowed")
    if isinstance(node, (ast.Tuple, ast.List)):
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
        return _SAFE_FUNCS[node.func.id](*[_safe_calc(arg) for arg in node.args])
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
    return {"expression": expression, "value": _safe_calc(tree)}


def _remove_path(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    ctx.sandbox.guard_write()
    path = str(args.get("path", ""))
    if not path:
        raise ToolError("remove_path requires a 'path' argument")
    target = ctx.resolve(path, must_exist=True)
    if target == ctx.sandbox.root:
        raise SandboxError("Refusing to remove the sandbox root")
    if ctx.dry_run:
        return {"path": ctx.rel(target), "removed": False, "dry_run": True}
    if target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()
    return {"path": ctx.rel(target), "removed": True, "dry_run": False}


def _fetch_text(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    if not ctx.sandbox.allow_network:
        raise SandboxError("Network access is disabled for this sandbox")
    url = str(args.get("url", ""))
    if not url.startswith(("http://", "https://")):
        raise ToolError("Only http(s) URLs are allowed")
    import urllib.request

    request = urllib.request.Request(url, headers={"User-Agent": "metacog-agent-kernel"})
    with urllib.request.urlopen(request, timeout=float(args.get("timeout_s", 8))) as response:  # noqa: S310
        raw = response.read(int(args.get("max_bytes", 200_000)))
    text = raw.decode("utf-8", errors="replace")
    return {"url": url, "text": text[: int(args.get("max_chars", 4000))], "bytes": len(raw)}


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
            description="Delete a file or directory. Irreversible; blocked by default.",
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
