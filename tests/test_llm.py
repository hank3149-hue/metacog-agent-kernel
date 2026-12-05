from copy import deepcopy
import json
from types import SimpleNamespace as N

import pytest

from metacog_agent import Guardrail, GuardrailPolicy, LLMPlanner, LLMPolicy, MetacogKernel, Sandbox
from metacog_agent.backends import (AnthropicBackend, BackendError, BackendRefusal,
                                    CompatibleBackend, OpenAIBackend, PlanRequest, PlanResponse)
from metacog_agent.cli import main
from metacog_agent.planner import Observation

ANCHOR = {"id": "list", "tool": "list_dir", "path": ".", "depends_on": []}

class Fake:
    def __init__(self, answer=None):
        self.answer = answer if answer is not None else proposal(ANCHOR)
        self.requests = []

    def generate(self, req):
        self.requests.append(req)
        if isinstance(self.answer, Exception):
            raise self.answer
        return PlanResponse(self.answer, 22, 9)

def proposal(*nodes):
    return json.dumps({"candidates": [{"nodes": nodes}]})

def observation(**kwargs):
    return Observation("inspect PRIVATE_GOAL", "inspect", tools=["list_dir", "read_text"], **kwargs)

def planner(fake, **kwargs):
    return LLMPlanner(fake, policy=LLMPolicy(allow_inference=True, **kwargs))

def test_offline_default():
    backend = Fake()
    assert LLMPlanner(backend, policy=LLMPolicy()).propose(observation())[0].name == "survey"
    assert not backend.requests

def test_model_candidate_preserves_verification_and_is_executed(tmp_path):
    (tmp_path / "approved.txt").write_text("hello")
    backend = Fake(proposal(ANCHOR, {"id": "r", "tool": "read_text", "path": "approved.txt", "depends_on": ["list"]}))
    kernel = MetacogKernel(sandbox=Sandbox(tmp_path), planner=planner(backend, allowed_paths=("approved.txt",)))
    result = kernel.run("inspect private", {"secret": "NEVER_SEND"})
    assert result.ok and result.plan.name == "llm-1"
    assert [a.step.tool for a in result.actions] == ["list_dir", "read_text"]
    assert result.plan.success_criteria == [{"kind": "node_ok", "node": "list"}]
    assert result.budget.tokens > 1024
    payload = backend.requests[0].payload()
    assert "NEVER_SEND" not in payload and "inspect private" not in payload
    assert json.loads(payload)["approved_paths"] == ["approved.txt"]

@pytest.mark.parametrize("answer", [
    "no", "[]", '{"candidates":[]}', '{"candidates":[],"candidates":[]}',
    proposal(), proposal({"id": "fake", "tool": "list_dir", "path": ".", "depends_on": []}),
    proposal({**ANCHOR, "path": "other"}), proposal({**ANCHOR, "tool": "remove_path"}),
    proposal(ANCHOR, ANCHOR),
    proposal(ANCHOR, {"id": "x", "tool": "read_text", "path": "ok", "depends_on": ["x"]}),
    proposal(ANCHOR, {"id": "x", "tool": "read_text", "path": "ok", "depends_on": ["missing"]}),
    proposal(ANCHOR, {"id": "x", "tool": "read_text", "path": "secret.txt", "depends_on": []}),
    proposal(ANCHOR, {"id": "x", "tool": "read_text", "path": "../secret", "depends_on": []}),
    proposal(ANCHOR, {"id": "x", "tool": "read_text", "path": "{{list.path}}", "depends_on": []}),
    json.dumps({"candidates": [{"nodes": [ANCHOR], "confidence": 1}]}),
    json.dumps({"candidates": [{"nodes": [ANCHOR], "success_criteria": []}]}),
    "x" * 24001,
])
def test_bad_candidate_falls_back(answer):
    backend = Fake(answer)
    assert planner(backend, allowed_paths=("ok",)).propose(observation())[0].name == "survey"

@pytest.mark.parametrize("error", ["rate_limited", "sdk_missing", "timeout", "credentials_rejected"])
def test_transport_falls_back(error):
    assert planner(Fake(BackendError(error))).propose(observation())[0].name == "survey"

def test_safety_refusal_not_retried():
    backend = Fake(BackendRefusal("private provider string"))
    with pytest.raises(BackendRefusal, match="provider_refusal"):
        planner(backend).propose(observation())
    assert len(backend.requests) == 1

def test_goal_sharing_is_explicit():
    backend = Fake()
    planner(backend, share_goal=True).propose(observation())
    assert "PRIVATE_GOAL" in backend.requests[0].payload()

def test_private_anchor_not_sent():
    backend = Fake()
    assert planner(backend).propose(observation(context={"path": "private"}))[0].name == "survey"
    assert not backend.requests

def test_shared_budget_bounds_request(tmp_path):
    backend = Fake()
    sandbox = Sandbox(tmp_path)
    k = MetacogKernel(sandbox=sandbox, guardrail=Guardrail(GuardrailPolicy(max_tokens=500), sandbox=sandbox),
                      planner=planner(backend))
    assert k.run("inspect").plan.name == "survey"
    assert not backend.requests

def test_cli_requires_consent(tmp_path):
    with pytest.raises(SystemExit, match="--allow-inference"):
        main(["run", "inspect", "--workspace", str(tmp_path), "--memory", ":memory:", "--backend", "openai", "--model", "test"])

@pytest.mark.parametrize("base", ["http://example.com/v1", "http://u:p@localhost/v1",
    "http://localhost/v1?x=1", "ftp://localhost/v1", "http://localhost/private"])
def test_compatible_rejects_remote_or_ambiguous_url(base):
    with pytest.raises(ValueError):
        CompatibleBackend("test", base_url=base)

class MockSDK:
    def __init__(self, result):
        self.result, self.calls = result, []
        self.responses = self.messages = self
        self.chat = N(completions=self)

    def with_options(self, **kwargs):
        assert kwargs == {"timeout": 2, "max_retries": 0}
        return self

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return self.result

REQ = PlanRequest("initial", "public objective", ("list_dir",), ("list:list_dir:.",), 1024, 2)

@pytest.mark.parametrize("provider", ["openai", "anthropic", "compatible"])
@pytest.mark.parametrize("outcome", ["ok", "refusal", "truncated"])
def test_provider_response_contract(provider, outcome):
    value = {"ok": proposal(ANCHOR), "refusal": "DON'T KEEP", "truncated": "partial"}[outcome]
    if provider == "openai":
        data = N(status="incomplete" if outcome == "truncated" else "completed", output_text=value,
            output=[N(type="message", content=[N(type="refusal" if outcome == "refusal" else "output_text")])])
    elif provider == "anthropic":
        data = N(stop_reason={"ok": "end_turn", "refusal": "refusal", "truncated": "max_tokens"}[outcome],
                 content=[N(type="text", text=value)])
    else:
        data = N(choices=[N(finish_reason="length" if outcome == "truncated" else "stop",
                 message=N(content=value, refusal=outcome == "refusal", tool_calls=[]))])
    sdk = MockSDK(data)
    backend = {"openai": lambda: OpenAIBackend("test", client=sdk),
               "anthropic": lambda: AnthropicBackend("test", client=sdk),
               "compatible": lambda: CompatibleBackend("test", client=sdk, base_url="http://127.0.0.1:11434/v1")}[provider]()
    if outcome == "ok":
        assert backend.generate(REQ).text == value
        assert "tools" not in sdk.calls[0]
        if provider == "openai":
            assert sdk.calls[0]["store"] is False
    else:
        expected = BackendRefusal if outcome == "refusal" else BackendError
        with pytest.raises(expected):
            backend.generate(REQ)
