"""Opt-in read bridge for a trusted, caller-configured MCP server.

MCP hints are not permissions. Operators must audit the server, pin a local
argument/return schema and grant explicit per-tool authorization. A server
runs outside the Python filesystem sandbox; isolate it at the OS boundary.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Mapping, Protocol

from .async_dag import AsyncReadBinding
from .models import Risk
from .tools import SideEffect, ToolContext, ToolError, ToolRegistry, ToolSpec


class MCPBridgeError(ToolError):
    """A bounded MCP bridge refused or could not complete a read."""


class MCPClientSession(Protocol):
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any: ...


@dataclass(frozen=True)
class MCPReadTool:
    remote_name: str
    input_schema: Mapping[str, Any]
    output_schema: Mapping[str, Any]
    timeout_s: float = 5.0
    max_argument_bytes: int = 8192
    max_result_bytes: int = 32768
    description: str = "Operator-allowlisted MCP read"


def _check_json(value: Any, max_bytes: int) -> Any:
    """Snapshot and bound JSON; reject deep, cyclic, large and non-JSON payloads."""
    stack: list[tuple[Any, int]] = [(value, 0)]
    remaining = 4096
    while stack:
        item, depth = stack.pop()
        remaining -= 1
        if remaining < 0 or depth > 24:
            raise MCPBridgeError("JSON complexity exceeds limit")
        if isinstance(item, str):
            if len(item) > max_bytes:
                raise MCPBridgeError("JSON string exceeds limit")
        elif item is None or type(item) in (int, float, bool):
            if (type(item) is float and not math.isfinite(item)) or (
                type(item) is int and item.bit_length() > 1024
            ):
                raise MCPBridgeError("invalid JSON number")
        elif type(item) is dict:
            if len(item) > remaining or any(not isinstance(k, str) for k in item):
                raise MCPBridgeError("invalid or oversized JSON object")
            stack.extend((part, depth + 1) for pair in item.items() for part in pair)
        elif type(item) is list:
            if len(item) > remaining:
                raise MCPBridgeError("oversized JSON array")
            stack.extend((v, depth + 1) for v in item)
        else:
            raise MCPBridgeError("unsupported JSON value")
    try:
        encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        parts: list[str] = []
        size = 0
        for chunk in encoder.iterencode(value):
            size += len(chunk.encode("utf-8"))
            if size > max_bytes:
                raise MCPBridgeError("JSON byte limit exceeded")
            parts.append(chunk)
        return json.loads("".join(parts))
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise MCPBridgeError("invalid JSON payload") from exc


def _validator(schema: Mapping[str, Any]) -> Any:
    try:
        from jsonschema import Draft202012Validator
        from jsonschema.exceptions import SchemaError
    except ImportError as exc:
        raise MCPBridgeError("install the [mcp] extra to use the MCP bridge") from exc
    data = _check_json(dict(schema), 32_768)
    stack = [data]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if {"$ref", "$dynamicRef", "$recursiveRef", "$vocabulary", "$schema"} & node.keys():
                raise MCPBridgeError("external or alternate schema resolution is not permitted")
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    try:
        Draft202012Validator.check_schema(data)
    except SchemaError as exc:
        raise MCPBridgeError("invalid local MCP schema") from exc
    return Draft202012Validator(data)


def _compile_rules(allowlist: Mapping[str, MCPReadTool]) -> dict[str, tuple[MCPReadTool, Any, Any]]:
    if not 1 <= len(allowlist) <= 32:
        raise ValueError("MCP allowlist must contain 1–32 tools")
    rules: dict[str, tuple[MCPReadTool, Any, Any]] = {}
    for alias, rule in allowlist.items():
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", alias):
            raise ValueError("invalid local MCP alias")
        if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", rule.remote_name):
            raise ValueError("invalid remote MCP tool name")
        if (not 0 < rule.timeout_s <= 60 or not 0 < rule.max_argument_bytes <= 65_536
                or not 0 < rule.max_result_bytes <= 1_048_576):
            raise ValueError("invalid MCP tool bounds")
        if rule.input_schema.get("type") != "object" or rule.input_schema.get("additionalProperties") is not False:
            raise ValueError("an MCP input schema must be a closed JSON object")
        rules[alias] = (rule, _validator(rule.input_schema), _validator(rule.output_schema))

    return rules


class MCPReadBridge:
    """Calls exactly the remote tools named by an operator-defined allowlist."""

    def __init__(self, session: MCPClientSession, *, allowlist: Mapping[str, MCPReadTool]) -> None:
        self._session = session
        self._rules = _compile_rules(allowlist)

    async def read(self, alias: str, arguments: dict[str, Any], *, context: ToolContext) -> Any:
        if alias not in self._rules:
            raise MCPBridgeError("MCP tool is not allowlisted")
        # Even local IPC leaves the kernel process and cannot be sandboxed by
        # Sandbox.resolve. Require explicit consent and no calls during dry runs.
        if context.dry_run or not context.sandbox.allow_network:
            raise MCPBridgeError("MCP transport is disabled by local policy")
        rule, args_validator, result_validator = self._rules[alias]
        args = _check_json(arguments, rule.max_argument_bytes)
        if not args_validator.is_valid(args):
            raise MCPBridgeError("MCP arguments fail the local schema")
        try:
            result = await asyncio.wait_for(
                self._session.call_tool(rule.remote_name, args), timeout=rule.timeout_s,
            )
        except asyncio.TimeoutError as exc:
            raise MCPBridgeError("MCP read timed out") from exc
        except Exception as exc:
            raise MCPBridgeError("MCP transport failed") from exc
        # The protocol uses camelCase on the wire; SDK releases may expose
        # camelCase (v1) or snake_case (newer bindings). Never infer success
        # from a missing flag, and fail closed on conflicting aliases.
        errors = [getattr(result, key) for key in ("isError", "is_error") if hasattr(result, key)]
        if not errors or any(flag is not False for flag in errors):
            raise MCPBridgeError("MCP server returned an error or invalid envelope")
        # Ignore unstructured content. A server's text is not tool authority.
        contents = [getattr(result, key) for key in ("structuredContent", "structured_content")
                    if hasattr(result, key) and getattr(result, key) is not None]
        if not contents:
            raise MCPBridgeError("MCP server provided no structured content")
        if len(contents) > 1 and contents[0] != contents[1]:
            raise MCPBridgeError("conflicting MCP structured content aliases")
        content = contents[0]
        value = _check_json(content, rule.max_result_bytes)
        if not result_validator.is_valid(value):
            raise MCPBridgeError("MCP output fails the local schema")
        return value

    def register(self, registry: ToolRegistry) -> dict[str, AsyncReadBinding]:
        """Add aliases to a registry and return matching executor bindings."""
        if any(alias in registry for alias in self._rules):
            raise ValueError("MCP alias collides with an existing tool")

        def requires_async(context: ToolContext, args: dict[str, Any]) -> Any:
            raise MCPBridgeError("MCP tool must run through its trusted async binding")

        def binding(alias: str) -> AsyncReadBinding:
            async def invoke(context: ToolContext, args: dict[str, Any]) -> Any:
                return await self.read(alias, args, context=context)
            return AsyncReadBinding(invoke)

        for alias, (rule, _, _) in self._rules.items():
            registry.add(ToolSpec(
                name=alias, fn=requires_async, description=rule.description,
                side_effect=SideEffect.READ, risk=Risk.MEDIUM, timeout_s=rule.timeout_s,
                tags=("mcp", "operator-allowlisted"),
            ))
        return {alias: binding(alias) for alias in self._rules}


@asynccontextmanager
async def open_stdio_bridge(
    *,
    command: str,
    args: tuple[str, ...] = (),
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
    allowlist: Mapping[str, MCPReadTool],
    allow_start: bool = False,
) -> AsyncIterator[MCPReadBridge]:
    """Connect a trusted local executable via the official Python MCP SDK.

    Do not pass model-controlled paths, arguments or environment variables.
    There is no automatic discovery, server installation, or HTTP connector.
    """
    if allow_start is not True:
        raise MCPBridgeError("stdio server startup opt-in requires literal boolean True")
    if not Path(command).is_absolute() or (cwd is not None and not Path(cwd).is_absolute()):
        raise ValueError("stdio command/cwd must use trusted absolute paths")
    try:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
    except ImportError as exc:
        raise MCPBridgeError("install the [mcp] extra to use stdio") from exc
    # Validate before starting the executable, not after connecting.
    rules = _compile_rules(allowlist)
    params = StdioServerParameters(command=command, args=list(args), env=dict(env or {}), cwd=cwd)
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await asyncio.wait_for(session.initialize(), timeout=10)
            bridge = MCPReadBridge.__new__(MCPReadBridge)
            bridge._session, bridge._rules = session, rules
            yield bridge
