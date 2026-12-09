"""metacog-agent-kernel: a metacognitive, self-evolving agent kernel.

Public API
----------
>>> from metacog_agent import MetacogKernel, Sandbox, MemoryStore
>>> kernel = MetacogKernel(sandbox=Sandbox("./workspace"), memory=MemoryStore(":memory:"))
>>> result = kernel.run("Summarize the numbers in metrics.txt")
"""

from .async_dag import AsyncDAGExecutor, execute_readonly_dag
from .causal import CausalEdge, TemporalCausalGraph, TemporalEvent
from .evolution import (
    EvolutionCandidate,
    EvolutionError,
    EvolutionScope,
    OverlayConflictError,
    OverlayPolicy,
    PromotionDeniedError,
    PromotionGate,
    compose_overlays,
    derive_candidate_from_run,
)
from .scenario import Intervention, ScenarioHypothesis, ScenarioMapper
from .backends import AnthropicBackend, CompatibleBackend, LLMBackend, OpenAIBackend
from .llm_planner import LLMPlanner, LLMPolicy
from .guardrail import ApprovalRequest, Decision, Guardrail, GuardrailPolicy
from .approvals import ApprovalLedger, BoundApproval
from .kernel import KernelConfig, KernelResult, MetacogKernel
from .ledger import (
    AcceptanceClass,
    EvidenceLedger,
    LedgerConflictError,
    LedgerError,
    LedgerIntegrityError,
    LedgerPendingError,
    VerificationState,
)
from .memory import MemoryStore, derive_lessons, tokenize
from .models import ActionRecord, Critique, Episode, Lesson, Outcome, Risk
from .planner import DAGPlan, HeuristicCritic, HeuristicPlanner, TaskNode
from .tools import Sandbox, ToolContext, ToolRegistry, default_registry
from .trace import RunTrace
from .hardware import npu_readiness

__version__ = "0.3.0.dev0"

__all__ = [
    "AcceptanceClass",
    "AnthropicBackend", "CompatibleBackend", "LLMBackend", "LLMPlanner", "LLMPolicy", "OpenAIBackend",
    "AsyncDAGExecutor", "execute_readonly_dag", "CausalEdge", "TemporalCausalGraph", "TemporalEvent",
    "EvolutionCandidate", "EvolutionError", "EvolutionScope",
    "EvidenceLedger", "LedgerConflictError", "LedgerError", "LedgerIntegrityError", "LedgerPendingError",
    "OverlayConflictError", "OverlayPolicy", "PromotionDeniedError", "PromotionGate",
    "VerificationState",
    "compose_overlays", "derive_candidate_from_run",
    "Intervention", "ScenarioHypothesis", "ScenarioMapper",
    "ActionRecord",
    "ApprovalRequest",
    "ApprovalLedger", "BoundApproval",
    "Critique",
    "DAGPlan",
    "Decision",
    "Episode",
    "Guardrail",
    "GuardrailPolicy",
    "HeuristicCritic",
    "HeuristicPlanner",
    "KernelConfig",
    "KernelResult",
    "Lesson",
    "MemoryStore",
    "MetacogKernel",
    "Outcome",
    "Risk",
    "RunTrace",
    "Sandbox",
    "TaskNode",
    "ToolContext",
    "ToolRegistry",
    "__version__",
    "default_registry",
    "derive_lessons",
    "npu_readiness",
    "tokenize",
]
