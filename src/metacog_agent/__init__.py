"""metacog-agent-kernel: a metacognitive, self-evolving agent kernel.

Public API
----------
>>> from metacog_agent import MetacogKernel, Sandbox, MemoryStore
>>> kernel = MetacogKernel(sandbox=Sandbox("./workspace"), memory=MemoryStore(":memory:"))
>>> result = kernel.run("Summarize the numbers in metrics.txt")
"""

from .backends import AnthropicBackend, CompatibleBackend, LLMBackend, OpenAIBackend
from .llm_planner import LLMPlanner, LLMPolicy
from .guardrail import ApprovalRequest, Decision, Guardrail, GuardrailPolicy
from .kernel import KernelConfig, KernelResult, MetacogKernel
from .memory import MemoryStore, derive_lessons, tokenize
from .models import ActionRecord, Critique, Episode, Lesson, Outcome, Risk
from .planner import DAGPlan, HeuristicCritic, HeuristicPlanner, TaskNode
from .tools import Sandbox, ToolContext, ToolRegistry, default_registry
from .trace import RunTrace

__version__ = "0.1.0"

__all__ = [
    "AnthropicBackend", "CompatibleBackend", "LLMBackend", "LLMPlanner", "LLMPolicy", "OpenAIBackend",
    "ActionRecord",
    "ApprovalRequest",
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
    "tokenize",
]
