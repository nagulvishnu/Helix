from __future__ import annotations

import time
from typing import Any

import httpx

from .. import netguard

from ...schemas import ModelCard
from ...secrets import secrets
from ..base import ErrorKind, LLMRequest, LLMResponse, ProviderAdapter, ProviderError
from .openai_family import map_status


class GoogleAdapter(ProviderAdapter):
    name = "google"
    kind = "cloud"
    default_base_url = "https://generativelanguage.googleapis.com/v1beta"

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
                                "google: no API key configured for this account",
                                self.name, model.id)
        parts_messages: list[dict[str, Any]] = []
        for m in request.messages:
            parts: list[dict[str, Any]] = [{"text": m.content}]
            for img in m.images:
                parts.append({"inline_data": {"mime_type": img.media_type, "data": img.b64()}})
            parts_messages.append({"role": "user" if m.role != "assistant" else "model", "parts": parts})
        body: dict[str, Any] = {
            "contents": parts_messages,
            "generationConfig": {
                "temperature": request.temperature,
                "maxOutputTokens": min(request.max_tokens, model.max_output_tokens),
            },
        }
        if request.system:
            body["systemInstruction"] = {"parts": [{"text": request.system}]}
        if request.json_schema:
            body["generationConfig"]["responseMimeType"] = "application/json"
        model_name = model.id.split(":", 1)[1]
        started = time.time()
        try:
            with netguard.client(request.timeout_s, guarded=secrets.base_url_is_user_supplied(self.name, user_id)) as client:
                r = client.post(
                    f"{self.base_url(user_id)}/models/{model_name}:generateContent",
                    json=body, headers={"x-goog-api-key": key, "content-type": "application/json"})
            if r.status_code >= 400:
                raise ProviderError(map_status(r.status_code, r.text),
                                    f"google HTTP {r.status_code}: {netguard.safe_error_detail(r)}",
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
            cand = data["candidates"][0]
            text = "".join(p.get("text", "") for p in cand["content"]["parts"])
        except Exception:
            raise ProviderError(ErrorKind.BAD_RESPONSE, "unexpected payload shape", self.name, model.id)
        usage = data.get("usageMetadata", {}) or {}
        tin = int(usage.get("promptTokenCount", 0))
        tout = int(usage.get("candidatesTokenCount", 0))
        return LLMResponse(
            text=text, model_id=model.id, provider=self.name, latency_s=time.time() - started,
            input_tokens=tin, output_tokens=tout,
            cost_usd=(tin / 1e6) * model.cost_in_per_mtok + (tout / 1e6) * model.cost_out_per_mtok,
        )
