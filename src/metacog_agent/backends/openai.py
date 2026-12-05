"""Explicit OpenAI Responses adapter; imports its SDK only when used."""
from .base import (BackendError, BackendRefusal, INSTRUCTIONS, PLAN_SCHEMA,
                   PlanRequest, PlanResponse, fail_transport, usage)

class OpenAIBackend:
    def __init__(self, model: str, *, client=None, api_key: str | None = None):
        self.model, self.client, self._key = model, client, api_key

    def generate(self, request: PlanRequest) -> PlanResponse:
        try:
            if self.client is None:
                from openai import OpenAI
                self.client = OpenAI(api_key=self._key, base_url="https://api.openai.com/v1", max_retries=0)
            result = self.client.with_options(timeout=request.timeout_s, max_retries=0).responses.create(
                model=self.model, instructions=INSTRUCTIONS, input=request.payload(), store=False,
                max_output_tokens=request.max_output_tokens,
                text={"format": {"type": "json_schema", "name": "plans", "schema": PLAN_SCHEMA, "strict": True}})
        except ImportError:
            raise BackendError("sdk_missing") from None
        except Exception as exc:
            raise fail_transport(exc) from None
        for item in (getattr(result, "output", None) or []):
            if any(getattr(c, "type", None) == "refusal" for c in (getattr(item, "content", None) or [])):
                raise BackendRefusal("provider_refusal")
            if getattr(item, "type", None) not in {"message", "reasoning"}:
                raise BackendError("unexpected_response_item")
        if getattr(result, "status", None) != "completed":
            if getattr(getattr(result, "incomplete_details", None), "reason", None) == "content_filter":
                raise BackendRefusal("provider_refusal")
            raise BackendError("incomplete_response")
        u = getattr(result, "usage", None)
        return PlanResponse(getattr(result, "output_text", ""), usage(getattr(u, "input_tokens", None)),
                            usage(getattr(u, "output_tokens", None)))
