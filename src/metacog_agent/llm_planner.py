"""Bounded model hypotheses; authority remains in trusted planning and verification."""
from copy import deepcopy
from dataclasses import dataclass
import json
import math
from pathlib import PurePosixPath
import re
import time
from typing import Sequence

from .backends import BackendError, BackendRefusal, LLMBackend, PlanRequest
from .backends.base import INSTRUCTIONS
from .guardrail import token_estimate
from .models import ActionRecord, Critique
from .planner import DAGPlan, HeuristicPlanner, Observation, PlanError, TaskNode

_READ = frozenset({"list_dir", "read_text"})
_ID = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,39}\Z")
_CODES = {"sdk_missing", "credentials_rejected", "rate_limited", "timeout", "transport_error",
          "incomplete_response", "unexpected_response_item", "empty_response"}

@dataclass(frozen=True)
class LLMPolicy:
    allow_inference: bool = False
    share_goal: bool = False
    allowed_paths: tuple[str, ...] = ()
    timeout_s: float = 8.0
    max_calls: int = 2
    max_output_tokens: int = 1024
    max_candidates: int = 3
    max_nodes: int = 8
    max_depth: int = 4

    def __post_init__(self):
        if type(self.allow_inference) is not bool or type(self.share_goal) is not bool:
            raise ValueError("LLM capability and goal-sharing flags must be booleans")
        if isinstance(self.allowed_paths, (str, bytes)) or not isinstance(self.allowed_paths, (list, tuple)):
            raise ValueError("allowed_paths must be a sequence of paths")
        object.__setattr__(self, "allowed_paths", tuple(self.allowed_paths))
        for key, lower, upper in (("max_calls", 1, 8), ("max_output_tokens", 32, 8192),
                ("max_candidates", 1, 8), ("max_nodes", 1, 32), ("max_depth", 1, 16)):
            value = getattr(self, key)
            if type(value) is not int or not lower <= value <= upper:
                raise ValueError(f"invalid limit: {key}")
        if (isinstance(self.timeout_s, bool) or not isinstance(self.timeout_s, (int, float))
                or not math.isfinite(self.timeout_s) or not 0 < self.timeout_s <= 60):
            raise ValueError("invalid timeout")
        if len(self.allowed_paths) > 32 or not all(_safe_path(p) for p in self.allowed_paths):
            raise ValueError("approved paths must be relative sandbox paths")

def _safe_path(p: object) -> bool:
    return (isinstance(p, str) and 0 < len(p) <= 500 and "\\" not in p and ":" not in p
            and "{" not in p and "}" not in p and not any(ord(c) < 32 for c in p)
            and not PurePosixPath(p).is_absolute() and ".." not in PurePosixPath(p).parts)

class LLMPlanner:
    """A plugin for MetacogKernel; use a separate instance per concurrent run."""
    def __init__(self, backend: LLMBackend, *, policy: LLMPolicy,
                 fallback: HeuristicPlanner | None = None):
        self.backend, self.policy = backend, policy
        self.fallback = fallback or HeuristicPlanner()
        self.start_run()

    def start_run(self, *, budget=None, trace=None, registry=None):
        self._budget, self._trace, self._registry, self._calls = budget, trace, registry, 0

    def _emit(self, event, **fields):
        if self._trace is not None:
            self._trace("plan", event, **fields)

    def propose(self, observation: Observation) -> list[DAGPlan]:
        baseline = self.fallback.propose(observation)
        return self._augment("initial", observation, baseline, [])

    def replan(self, observation: Observation, plan: DAGPlan, critique: Critique,
               actions: Sequence[ActionRecord]) -> list[DAGPlan]:
        if any(a.denied for a in actions):
            return []
        baseline = self.fallback.replan(observation, plan, critique, actions)
        if not baseline and plan.name.startswith("llm-"):
            baseline = self.fallback.propose(observation)
        return self._augment("replan", observation, baseline, actions)

    def _augment(self, phase, observation, baseline, actions):
        p = self.policy
        def fallback(code):
            self._emit("llm_fallback", phase=phase, reason=code)
            return baseline
        if not p.allow_inference:
            return fallback("inference_disabled")
        if observation.intent not in {"inspect", "generic"} or not baseline:
            return fallback("no_trusted_read_contract")
        if not isinstance(observation.goal, str) or not (0 < len(observation.goal) <= 2000):
            return fallback("invalid_goal")
        anchor = baseline[0]
        if (not anchor.nodes or not anchor.success_criteria or any(
                n.tool not in _READ or set(n.args) != {"path"} or not _safe_path(n.args["path"])
                for n in anchor.nodes)):
            return fallback("no_trusted_read_contract")
        if self._calls >= p.max_calls:
            return fallback("model_call_limit")
        tools = _READ.intersection(observation.tools)
        if self._registry is not None:
            allowed_effects = {"none", "read"}
            tools = {t for t in tools if self._registry.get(t).side_effect.value in allowed_effects
                     and self._registry.get(t).risk.value == "low"}
        if any(n.tool not in tools for n in anchor.nodes):
            return fallback("missing_trusted_tool")
        # Only infer over user-configured paths and the explicitly permitted goal.
        # An inferred workspace path is never included in the external payload.
        paths = set(p.allowed_paths)
        anchor_labels = tuple(f"{n.id}:{n.tool}:{n.args['path'] if n.args['path'] in paths or n.args['path'] == '.' else '<private>'}"
                              for n in anchor.nodes)
        if any(s.endswith(":<private>") for s in anchor_labels):
            return fallback("private_anchor")
        timeout = p.timeout_s
        if self._budget:
            timeout = min(timeout, self._budget.max_seconds - self._budget.elapsed)
            if self._budget.stop_reason() or timeout <= 0:
                return fallback("shared_budget")
        objective = observation.goal if p.share_goal else "Inspect the approved workspace scope; never modify it."
        request = PlanRequest(phase, objective, tuple(sorted(tools)), anchor_labels, p.max_output_tokens,
                              timeout, ("prior_node_failed",) if any(not a.ok for a in actions) else (),
                              tuple(sorted(paths)))
        estimate = token_estimate(INSTRUCTIONS, request.payload())
        if self._budget:
            if estimate + p.max_output_tokens > self._budget.max_tokens - self._budget.tokens:
                return fallback("shared_token_budget")
            # Reserve estimated input plus output ceiling before I/O; do not treat this as a bill.
            self._budget.spend_tokens(estimate + p.max_output_tokens)
        self._calls += 1
        request_started = time.perf_counter()
        try:
            response = self.backend.generate(request)
        except BackendRefusal:
            self._emit("llm_refusal", phase=phase, reason="provider_refusal",
                       latency_ms=round(1000 * (time.perf_counter() - request_started), 2))
            raise BackendRefusal("provider_refusal") from None
        except BackendError as exc:
            code = str(exc) if str(exc) in _CODES else "provider_error"
            self._emit("llm_backend_error", phase=phase, reason=code,
                       latency_ms=round(1000 * (time.perf_counter() - request_started), 2))
            return fallback(code)
        latency_ms = round(1000 * (time.perf_counter() - request_started), 2)
        try:
            plans = self._decode(response.text, anchor, tools, paths)
        except (ValueError, PlanError, TypeError, AttributeError, RecursionError):
            self._emit("llm_invalid_contract", phase=phase, latency_ms=latency_ms)
            return fallback("invalid_plan_response")
        self._emit("llm_candidates", phase=phase, count=len(plans), latency_ms=latency_ms,
                   input_tokens=response.input_tokens, output_tokens=response.output_tokens)
        return plans

    def _decode(self, raw, anchor, tools, paths):
        if not isinstance(raw, str) or len(raw) > 24000:
            raise ValueError("response too large")
        def no_duplicate(pairs):
            obj = dict(pairs)
            if len(obj) != len(pairs):
                raise ValueError("duplicate JSON key")
            return obj
        data = json.loads(raw, object_pairs_hook=no_duplicate)
        if not isinstance(data, dict) or set(data) != {"candidates"}:
            raise ValueError("invalid envelope")
        candidates = data["candidates"]
        if not isinstance(candidates, list) or not 1 <= len(candidates) <= self.policy.max_candidates:
            raise ValueError("invalid candidate count")
        out = []
        anchors = {n.id: n for n in anchor.nodes}
        for i, candidate in enumerate(candidates, 1):
            if not isinstance(candidate, dict) or set(candidate) != {"nodes"}:
                raise ValueError("invalid candidate shape")
            raw_nodes = candidate["nodes"]
            if not isinstance(raw_nodes, list) or not 1 <= len(raw_nodes) <= self.policy.max_nodes:
                raise ValueError("invalid node count")
            nodes = []
            for n in raw_nodes:
                if not isinstance(n, dict) or set(n) != {"id", "tool", "path", "depends_on"}:
                    raise ValueError("invalid node shape")
                nid, tool, path, deps = n["id"], n["tool"], n["path"], n["depends_on"]
                if (not isinstance(nid, str) or not _ID.fullmatch(nid) or not isinstance(tool, str)
                    or tool not in tools or not _safe_path(path) or not isinstance(deps, list)
                    or not all(isinstance(d, str) and _ID.fullmatch(d) for d in deps)
                    or len(deps) != len(set(deps))):
                    raise ValueError("node outside contract")
                if nid in anchors:
                    a = anchors[nid]
                    if a.tool != tool or a.args["path"] != path or a.depends_on != deps:
                        raise ValueError("protected anchor modified")
                elif path not in paths:
                    raise ValueError("path not explicitly permitted")
                nodes.append(TaskNode(nid, tool, {"path": path}, deps, origin="llm"))
            if not anchors.keys() <= {n.id for n in nodes}:
                raise ValueError("protected anchor missing")
            plan = DAGPlan(anchor.goal, f"llm-{i}", "Validated model read plan",
                subtasks=deepcopy(anchor.subtasks), nodes=nodes,
                success_criteria=deepcopy(anchor.success_criteria),
                confidence=anchor.confidence, risk=anchor.risk)
            plan.order()
            if plan.depth() > self.policy.max_depth:
                raise ValueError("plan depth exceeded")
            out.append(plan)
        return out
