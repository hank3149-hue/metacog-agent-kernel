"""Bounded asyncio scheduling; plan data never grants execution authority."""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Collection, Mapping

from .guardrail import Budget, Decision, Guardrail, token_estimate
from .models import Risk
from .planner import DAGPlan, PlanError, TaskNode, resolve_placeholders
from .tools import Sandbox, SideEffect, ToolContext, ToolRegistry


class NodeDenied(Exception):
    """A trusted preparation hook refused execution; other batches will not start."""


@dataclass(frozen=True)
class PreparedNode:
    run: Callable[[], Awaitable[Any]]
    timeout_s: float


@dataclass(frozen=True)
class NodeResult:
    node_id: str
    state: str
    output: Any = None
    error: str | None = None


@dataclass(frozen=True)
class AsyncDAGResult:
    nodes: tuple[NodeResult, ...]

    @property
    def outputs(self) -> dict[str, Any]:
        return {r.node_id: r.output for r in self.nodes if r.state == "ok"}

    @property
    def execution_ok(self) -> bool:
        """Tool completion only; does not certify the original goal."""
        return bool(self.nodes) and all(r.state == "ok" for r in self.nodes)


PrepareNode = Callable[[TaskNode, Mapping[str, Any]], PreparedNode]


class AsyncDAGExecutor:
    """Execute a DAG with a trusted, serial policy/budget hook.

    Only names explicitly supplied in parallel_tools may overlap, and only
    within one contiguous group. A non-parallel node is a global barrier.
    The caller is responsible for selecting genuinely independent read tools
    and for keeping the prepare hook side-effect-free apart from reservations.

    `cancel_prepared_on_denial=True` is an opt-in strict batch mode: when
    preparation denies a sibling, earlier prepared calls in that batch will
    not launch. Default False preserves v0.2.0's independent-read behavior.
    """

    def __init__(self, *, max_concurrency: int = 4, max_nodes: int = 128) -> None:
        if not 1 <= max_concurrency <= 64 or not 1 <= max_nodes <= 1000:
            raise ValueError("invalid DAG concurrency or node limit")
        self.max_concurrency, self.max_nodes = max_concurrency, max_nodes

    async def execute(
        self, plan: DAGPlan, *, prepare: PrepareNode, parallel_tools: Collection[str] = (),
        cancel_prepared_on_denial: bool = False,
    ) -> AsyncDAGResult:
        if not plan.nodes or len(plan.nodes) > self.max_nodes:
            raise PlanError("empty DAG or node limit exceeded")
        # Establish deterministic barrier order before any prepare callbacks.
        pending = plan.order()
        nodes = {node.id: node for node in pending}
        allowed = frozenset(parallel_tools)
        results: dict[str, NodeResult] = {}
        outputs: dict[str, Any] = {}
        stopped = False

        def priority(node: TaskNode) -> int:
            return 0 if node.tool in allowed else 1

        async def run_one(node: TaskNode, ready: PreparedNode) -> NodeResult:
            try:
                outcome = await asyncio.wait_for(ready.run(), timeout=ready.timeout_s)
            except asyncio.TimeoutError:
                return NodeResult(node.id, "failed", error="node timed out")
            except Exception as exc:
                return NodeResult(node.id, "failed", error=type(exc).__name__)
            return NodeResult(node.id, "ok", outcome)

        while pending:
            if stopped:
                results.update((n.id, NodeResult(n.id, "skipped", error="execution denied")) for n in pending)
                break

            boundary = next((i for i, n in enumerate(pending) if priority(n)), len(pending))
            eligible = pending[:boundary] if boundary else pending[:1]
            ready_nodes = [n for n in eligible if all(d in results for d in n.depends_on)]
            if not ready_nodes:
                raise PlanError("unable to determine runnable DAG nodes")
            first = ready_nodes[0]
            if priority(first):
                batch = [first]
            else:
                # Stop at the first serial candidate; do not run later reads
                # across a barrier already eligible to run.
                batch = []
                for node in ready_nodes:
                    if priority(node) or len(batch) >= self.max_concurrency:
                        break
                    batch.append(node)

            launched: list[tuple[TaskNode, PreparedNode]] = []
            for node in batch:
                pending.remove(node)
                if stopped:
                    results[node.id] = NodeResult(node.id, "skipped", error="execution denied")
                    continue
                if any(results[dep].state != "ok" for dep in node.depends_on):
                    results[node.id] = NodeResult(node.id, "skipped", error="dependency failed")
                    continue
                # Only declared ancestors can inform argument binding.
                accessible: dict[str, Any] = {}
                queue = list(node.depends_on)
                seen: set[str] = set()
                while queue:
                    dep = queue.pop()
                    if dep in seen:
                        continue
                    seen.add(dep)
                    if dep in outputs:
                        accessible[dep] = outputs[dep]
                    queue.extend(nodes[dep].depends_on)
                try:
                    entry = prepare(node, accessible)
                    if not math.isfinite(entry.timeout_s) or entry.timeout_s <= 0:
                        raise ValueError("invalid timeout")
                    launched.append((node, entry))
                except NodeDenied as exc:
                    results[node.id] = NodeResult(node.id, "denied", error=str(exc))
                    stopped = True
                except Exception as exc:
                    results[node.id] = NodeResult(node.id, "failed", error=type(exc).__name__)

            # Opt-in strict preparation: a denial cancels prepared but not-yet-
            # launched siblings. Existing default executes independent reads.
            # Existing reservations remain charged conservatively.
            if stopped and launched and cancel_prepared_on_denial:
                for node, _ in launched:
                    results[node.id] = NodeResult(node.id, "skipped", error="batch denied before launch")
                launched.clear()

            # Gathering preserves deterministic results without letting a
            # fast sibling release its dependents before the batch completes.
            if launched:
                tasks = [asyncio.create_task(run_one(n, e)) for n, e in launched]
                try:
                    completed = await asyncio.gather(*tasks)
                except BaseException:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    raise
                for result in completed:
                    results[result.node_id] = result
                    if result.state == "ok":
                        outputs[result.node_id] = result.output

        return AsyncDAGResult(tuple(results[n.id] for n in plan.nodes))


@dataclass(frozen=True)
class AsyncReadBinding:
    """Trusted async implementation of one existing read-only registry entry."""
    run: Callable[[ToolContext, dict[str, Any]], Awaitable[Any]]


async def execute_readonly_dag(
    plan: DAGPlan,
    *,
    guardrail: Guardrail,
    registry: ToolRegistry,
    sandbox: Sandbox,
    budget: Budget,
    allowed_tools: Collection[str],
    parallel_tools: Collection[str] = (),
    async_bindings: Mapping[str, AsyncReadBinding] | None = None,
    max_concurrency: int = 4,
) -> AsyncDAGResult:
    """Explicitly allowlisted local reads; ASK is denied in unattended mode.

    Local thread cancellation does not forcibly stop synchronous Python code.
    Only truly read-only trusted tools are permitted, and native async
    transports should honor cancellation. This executes an existing plan:
    use a critic/independent verification before concluding goal success.
    """
    authority = plan.authority_confidence()
    if (isinstance(authority, bool) or not isinstance(authority, (int, float))
            or not math.isfinite(authority) or not 0 <= authority <= 1):
        raise ValueError("invalid plan confidence")
    if guardrail.assessor.sandbox is not sandbox:
        raise ValueError("guardrail and read executor must use the same sandbox")
    allowed = frozenset(allowed_tools)
    bindings = dict(async_bindings or {})
    # Native async bindings bypass ToolSpec.run; attenuate their context too.
    # A read-only DAG may never inherit write or external network capability.
    context = ToolContext(sandbox=sandbox.readonly_view(keep_network=True), dry_run=guardrail.policy.dry_run)

    def prepare(node: TaskNode, deps: Mapping[str, Any]) -> PreparedNode:
        if node.tool not in allowed or node.tool not in registry:
            raise NodeDenied("tool is not allowlisted")
        spec = registry.get(node.tool)
        if spec.side_effect not in (SideEffect.READ, SideEffect.NONE):
            raise NodeDenied("effectful tools are not supported by read-only execution")
        args = resolve_placeholders(node.args, dict(deps))
        decision = guardrail.gate(spec, args, confidence=authority, budget=budget, goal=plan.goal)
        if decision.decision is not Decision.ALLOW or decision.risk not in (Risk.LOW, Risk.MEDIUM):
            raise NodeDenied("guardrail denied action or requires interactive approval")
        charge = token_estimate(node.tool, args)
        if budget.tokens + charge > budget.max_tokens:
            raise NodeDenied("token budget exceeded")
        timeout = min(spec.timeout_s, budget.max_seconds - (time.perf_counter() - budget.started))
        if not math.isfinite(timeout) or timeout <= 0:
            raise NodeDenied("time budget exceeded")
        budget.steps += 1
        budget.tool_calls += 1
        budget.spend_tokens(charge)

        async def run() -> Any:
            # Each action receives a separate mutable extra context.
            ctx = ToolContext(sandbox=context.sandbox, dry_run=context.dry_run)
            if node.tool in bindings:
                return await bindings[node.tool].run(ctx, args)
            return await asyncio.to_thread(spec.run, ctx, args)

        return PreparedNode(run, timeout)

    return await AsyncDAGExecutor(max_concurrency=max_concurrency).execute(
        plan, prepare=prepare, parallel_tools=allowed.intersection(parallel_tools),
    )
