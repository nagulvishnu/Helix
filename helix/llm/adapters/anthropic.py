from __future__ import annotations

import time
from typing import Any

import httpx

from .. import netguard

from ...schemas import ModelCard
from ...secrets import secrets
from ..base import ErrorKind, LLMRequest, LLMResponse, ProviderAdapter, ProviderError
from .openai_family import map_status


class AnthropicAdapter(ProviderAdapter):
    name = "anthropic"
    kind = "cloud"
    default_base_url = "https://api.anthropic.com/v1"

    def base_url(self, user_id: str | None = None) -> str:
        return (secrets.base_url(self.name, self.default_base_url, user_id)
                or self.default_base_url).rstrip("/")

    def available(self, user_id: str | None = None) -> bool:
        return bool(secrets.resolve(self.name, user_id))

    def complete(self, request: LLMRequest, model: ModelCard,
                 user_id: str | None = None) -> LLMResponse:
        key = secrets.resolve(self.name, user_id)
        if not key:
            raise ProviderError(ErrorKind.NOT_CONFIGURED,
                                "anthropic: no API key configured for this account",
                                self.name, model.id)
        content_messages: list[dict[str, Any]] = []
        for m in request.messages:
            if m.images:
                blocks: list[dict[str, Any]] = []
                for img in m.images:
                    blocks.append({"type": "image", "source": {
                        "type": "base64", "media_type": img.media_type, "data": img.b64()}})
                blocks.append({"type": "text", "text": m.content})
                content_messages.append({"role": m.role, "content": blocks})
            else:
                content_messages.append({"role": m.role, "content": m.content})
        body = {
            "model": model.id.split(":", 1)[1],
            "max_tokens": min(request.max_tokens, model.max_output_tokens),
            "temperature": request.temperature,
            "messages": content_messages,
        }
        if request.system:
            body["system"] = request.system
        headers = {"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"}
        started = time.time()
        try:
            with netguard.client(request.timeout_s, guarded=secrets.base_url_is_user_supplied(self.name, user_id)) as client:
                r = client.post(f"{self.base_url(user_id)}/messages", json=body, headers=headers)
            if r.status_code >= 400:
                raise ProviderError(map_status(r.status_code, r.text),
                                    f"anthropic HTTP {r.status_code}: {netguard.safe_error_detail(r)}",
                                    self.name, model.id, r.status_code)
            data = r.json()
        except ProviderError:
            raise
        except httpx.TimeoutException as exc:
            raise ProviderError(ErrorKind.TIMEOUT, str(exc), self.name, model.id)
        except netguard.UnsafeDestination:
            raise ProviderError(ErrorKind.NETWORK, f"{self.name}: base URL resolves to a "
                                "non-public address; request refused", self.name, model.id)
        except httpx.HTTPError as exc:
            raise ProviderError(ErrorKind.NETWORK, str(exc), self.name, model.id)
        except Exception as exc:
            raise ProviderError(ErrorKind.BAD_RESPONSE, str(exc), self.name, model.id)

        try:
            text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        except Exception:
            raise ProviderError(ErrorKind.BAD_RESPONSE, "unexpected payload shape", self.name, model.id)
        usage = data.get("usage", {}) or {}
        tin, tout = int(usage.get("input_tokens", 0)), int(usage.get("output_tokens", 0))
        return LLMResponse(
            text=text, model_id=model.id, provider=self.name, latency_s=time.time() - started,
            input_tokens=tin, output_tokens=tout,
            cost_usd=(tin / 1e6) * model.cost_in_per_mtok + (tout / 1e6) * model.cost_out_per_mtok,
        )
