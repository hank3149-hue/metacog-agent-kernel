"""Explicit Anthropic Messages adapter."""
from .base import (BackendError, BackendRefusal, INSTRUCTIONS, PLAN_SCHEMA,
                   PlanRequest, PlanResponse, fail_transport, usage)

class AnthropicBackend:
    def __init__(self, model: str, *, client=None, api_key: str | None = None):
        self.model, self.client, self._key = model, client, api_key

    def generate(self, request: PlanRequest) -> PlanResponse:
        try:
            if self.client is None:
                from anthropic import Anthropic
                self.client = Anthropic(api_key=self._key, base_url="https://api.anthropic.com", max_retries=0)
            result = self.client.with_options(timeout=request.timeout_s, max_retries=0).messages.create(
                model=self.model, system=INSTRUCTIONS, max_tokens=request.max_output_tokens,
                messages=[{"role": "user", "content": request.payload()}],
                output_config={"format": {"type": "json_schema", "schema": PLAN_SCHEMA}})
        except ImportError:
            raise BackendError("sdk_missing") from None
        except Exception as exc:
            raise fail_transport(exc) from None
        reason = getattr(result, "stop_reason", None)
        if reason == "refusal":
            raise BackendRefusal("provider_refusal")
        if reason != "end_turn" or any(getattr(b, "type", None) != "text" for b in result.content):
            raise BackendError("incomplete_response")
        u = getattr(result, "usage", None)
        return PlanResponse("".join(b.text for b in result.content), usage(getattr(u, "input_tokens", None)),
                            usage(getattr(u, "output_tokens", None)))
