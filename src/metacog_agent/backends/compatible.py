"""OpenAI-compatible Chat Completions for a local, explicitly chosen server."""
from urllib.parse import urlsplit
from .base import (BackendError, BackendRefusal, INSTRUCTIONS, PlanRequest,
                   PlanResponse, fail_transport, usage)

class CompatibleBackend:
    def __init__(self, model: str, *, base_url: str, client=None, json_mode: bool = False):
        u = urlsplit(base_url)
        if (u.scheme not in {"http", "https"} or u.hostname not in {"127.0.0.1", "::1", "localhost"}
                or u.username or u.password or u.query or u.fragment or u.path.rstrip("/") != "/v1"):
            raise ValueError("compatible backend requires an explicit loopback /v1 URL")
        self.model, self.base_url, self.client, self.json_mode = model, base_url, client, json_mode

    def generate(self, request: PlanRequest) -> PlanResponse:
        try:
            if self.client is None:
                import httpx
                from openai import OpenAI
                self.client = OpenAI(base_url=self.base_url, api_key="local", max_retries=0,
                    http_client=httpx.Client(trust_env=False, follow_redirects=False))
            args = {"response_format": {"type": "json_object"}} if self.json_mode else {}
            result = self.client.with_options(timeout=request.timeout_s, max_retries=0).chat.completions.create(
                model=self.model, max_tokens=request.max_output_tokens, messages=[
                    {"role": "system", "content": INSTRUCTIONS},
                    {"role": "user", "content": request.payload()}], **args)
        except ImportError:
            raise BackendError("sdk_missing") from None
        except Exception as exc:
            raise fail_transport(exc) from None
        if not result.choices:
            raise BackendError("empty_response")
        choice = result.choices[0]
        if getattr(choice.message, "refusal", None) or choice.finish_reason == "content_filter":
            raise BackendRefusal("provider_refusal")
        if choice.finish_reason != "stop" or getattr(choice.message, "tool_calls", None):
            raise BackendError("incomplete_response")
        u = getattr(result, "usage", None)
        return PlanResponse(choice.message.content or "", usage(getattr(u, "prompt_tokens", None)),
                            usage(getattr(u, "completion_tokens", None)))
