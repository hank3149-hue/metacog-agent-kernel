import asyncio
import sys
from types import SimpleNamespace

import pytest

pytest.importorskip("jsonschema")

from metacog_agent.async_dag import execute_readonly_dag
from metacog_agent.guardrail import Budget, Guardrail
from metacog_agent.mcp_bridge import MCPBridgeError, MCPReadBridge, MCPReadTool, open_stdio_bridge
from metacog_agent.planner import DAGPlan, TaskNode
from metacog_agent.tools import Sandbox, ToolContext, ToolRegistry, ToolSpec


ARGS = {"type": "object", "properties": {"key": {"type": "string", "maxLength": 6}},
        "required": ["key"], "additionalProperties": False}
OUTPUT = {"type": "object", "properties": {"value": {"type": "string"}},
          "required": ["value"], "additionalProperties": False}


class FakeSession:
    def __init__(self, result=None, delay=0):
        self.calls = []
        self.result = result if result is not None else SimpleNamespace(isError=False, structuredContent={"value": "known"})
        self.delay = delay

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        if self.delay:
            await asyncio.sleep(self.delay)
        return self.result


def bridge_of(session, **kw):
    return MCPReadBridge(session, allowlist={"mcp_lookup": MCPReadTool("record_lookup", ARGS, OUTPUT, **kw)})


def test_end_to_end_fake_mcp_dag(tmp_path):
    session = FakeSession()
    bridge = bridge_of(session)
    registry = ToolRegistry()
    sandbox = Sandbox(tmp_path, allow_network=True)
    bindings = bridge.register(registry)
    node = TaskNode("first", "mcp_lookup", {"key": "hello"})
    plan = DAGPlan("look up", "mcp test", "lookup works", nodes=[node], confidence=.9)
    result = asyncio.run(execute_readonly_dag(
        plan, guardrail=Guardrail(sandbox=sandbox), registry=registry, sandbox=sandbox, budget=Budget(),
        allowed_tools={"mcp_lookup"}, async_bindings=bindings,
    ))
    assert session.calls == [("record_lookup", {"key": "hello"})]
    assert result.outputs == {"first": {"value": "known"}}


@pytest.mark.parametrize("network,dry_run,alias", [
    (False, False, "mcp_lookup"),
    (True, True, "mcp_lookup"),
    (True, False, "not_allowed"),
])
def test_denied_without_remote_call(tmp_path, network, dry_run, alias):
    session = FakeSession()
    bridge = bridge_of(session)
    ctx = ToolContext(Sandbox(tmp_path, allow_network=network), dry_run=dry_run)
    with pytest.raises(MCPBridgeError):
        asyncio.run(bridge.read(alias, {"key": "hello"}, context=ctx))
    assert session.calls == []


@pytest.mark.parametrize("data", [
    {}, {"key": 123}, {"key": "toolong"}, {"key": "hello", "extra": "not shared"},
    {"key": float("nan")}, {"key": b"binary"}, {"key": "\ud800"},
])
def test_rejects_invalid_args(tmp_path, data):
    session = FakeSession()
    ctx = ToolContext(Sandbox(tmp_path, allow_network=True))
    with pytest.raises(MCPBridgeError):
        asyncio.run(bridge_of(session).read("mcp_lookup", data, context=ctx))
    assert not session.calls


@pytest.mark.parametrize("result", [
    SimpleNamespace(isError=True, structuredContent={"value": "error"}),
    SimpleNamespace(isError=False, structuredContent=None),
    SimpleNamespace(isError=False, structuredContent={"value": 3}),
    SimpleNamespace(isError=False, structuredContent={"value": "x" * 100}),
    SimpleNamespace(isError=False, structuredContent={"value": bytes()}),
    {"value": "not an envelope"},
])
def test_rejects_invalid_results(tmp_path, result):
    session = FakeSession(result)
    ctx = ToolContext(Sandbox(tmp_path, allow_network=True))
    with pytest.raises(MCPBridgeError):
        asyncio.run(bridge_of(session, max_result_bytes=64).read("mcp_lookup", {"key": "hello"}, context=ctx))
    assert len(session.calls) == 1


def test_timeout_is_bounded(tmp_path):
    session = FakeSession(delay=5)
    ctx = ToolContext(Sandbox(tmp_path, allow_network=True))
    with pytest.raises(MCPBridgeError, match="timed out"):
        asyncio.run(bridge_of(session, timeout_s=.01).read("mcp_lookup", {"key": "hello"}, context=ctx))


def test_registry_collision_is_atomic():
    session = FakeSession()
    registry = ToolRegistry([ToolSpec("mcp_lookup", lambda: None)])
    with pytest.raises(ValueError, match="collides"):
        bridge_of(session).register(registry)
    assert registry.names() == ["mcp_lookup"]


def test_no_schema_reference_resolution():
    schema = {"type": "object", "additionalProperties": False, "$ref": "https://example.test/no"}
    with pytest.raises(MCPBridgeError, match="schema resolution"):
        MCPReadBridge(FakeSession(), allowlist={"mcp_lookup": MCPReadTool("lookup", schema, OUTPUT)})


def test_no_process_spawn_without_opt_in():
    async def main():
        with pytest.raises(MCPBridgeError, match="opt-in"):
            async with open_stdio_bridge(command=sys.executable, allowlist={}):
                pytest.fail("stdio unexpectedly started")
    asyncio.run(main())


def test_official_mcp_stdio_structured_round_trip(tmp_path):
    pytest.importorskip("mcp")
    server = tmp_path / "benign_server.py"
    server.write_text(
        "from mcp.server.fastmcp import FastMCP\n"
        "service = FastMCP('test-lookup')\n"
        "@service.tool()\n"
        "def record_lookup(key: str) -> dict[str, str]:\n"
        "    return {'value': key.upper()}\n"
        "service.run(transport='stdio')\n",
        encoding="utf-8",
    )

    async def main():
        async with open_stdio_bridge(command=sys.executable, args=(str(server),), cwd=str(tmp_path),
                                     allowlist={"mcp_lookup": MCPReadTool("record_lookup", ARGS, OUTPUT)},
                                     allow_start=True) as bridge:
            ctx = ToolContext(Sandbox(tmp_path, allow_network=True))
            assert await bridge.read("mcp_lookup", {"key": "hank"}, context=ctx) == {"value": "HANK"}

    asyncio.run(main())
