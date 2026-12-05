"""Adapters for OpenAI and every OpenAI-compatible endpoint (vLLM, Groq,
Together, OpenRouter, Ollama's /v1 shim, LM Studio...).

One request shape, one error-mapping table, three concrete providers.
"""
from __future__ import annotations

import time
from typing import Any

import httpx

from .. import netguard

from ...schemas import ModelCard
from ...secrets import secrets
from ..base import ErrorKind, LLMRequest, LLMResponse, ProviderAdapter, ProviderError


def map_status(status: int, body: str) -> ErrorKind:
    if status in (401, 403):
        return ErrorKind.AUTH
    if status == 429:
        return ErrorKind.QUOTA if "quota" in body.lower() or "billing" in body.lower() else ErrorKind.RATE_LIMIT
    if status == 404:
        return ErrorKind.UNSUPPORTED
    if status >= 500:
        return ErrorKind.SERVER
    if status == 408:
        return ErrorKind.TIMEOUT
    return ErrorKind.UNKNOWN


class OpenAICompatibleAdapter(ProviderAdapter):
    name = "openai"
    kind = "cloud"
    default_base_url = "https://api.openai.com/v1"
    requires_key = True

    def __init__(self, name: str | None = None, base_url: str | None = None,
                 requires_key: bool | None = None, kind: str | None = None):
        if name:
            self.name = name
        if base_url:
            self.default_base_url = base_url
        if requires_key is not None:
            self.requires_key = requires_key
        if kind:
            self.kind = kind

    # -- configuration ---------------------------------------------------- #
    def base_url(self, user_id: str | None = None) -> str:
        return (secrets.base_url(self.name, self.default_base_url, user_id)
                or self.default_base_url).rstrip("/")

    def api_key(self, user_id: str | None = None) -> str | None:
        """The caller's own key when they brought one, else the platform key."""
        return secrets.resolve(self.name, user_id)

    def available(self, user_id: str | None = None) -> bool:
        if self.requires_key:
            return bool(self.api_key(user_id))
        return bool(self.base_url(user_id))

    # -- inference -------------------------------------------------------- #
    def _messages(self, request: LLMRequest) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if request.system:
            out.append({"role": "system", "content": request.system})
        for m in request.messages:
            if m.images:
                content: list[dict[str, Any]] = [{"type": "text", "text": m.content}]
                for img in m.images:
                    content.append({
                        "type": "image_url",
                        "image_url": {"url": f"data:{img.media_type};base64,{img.b64()}"},
                    })
                out.append({"role": m.role, "content": content})
            else:
                out.append({"role": m.role, "content": m.content})
        return out

    def complete(self, request: LLMRequest, model: ModelCard,
                 user_id: str | None = None) -> LLMResponse:
        key = self.api_key(user_id)
        if self.requires_key and not key:
            raise ProviderError(ErrorKind.NOT_CONFIGURED,
                                f"{self.name}: no API key configured for this account",
                                self.name, model.id)
        model_name = model.id.split(":", 1)[1]
        body: dict[str, Any] = {
            "model": model_name,
            "messages": self._messages(request),
            "max_completion_tokens": min(request.max_tokens, model.max_output_tokens),
        }
        if not model.family.startswith("o-"):
            body["temperature"] = request.temperature
        if request.json_schema and model.supports_json_mode:
            body["response_format"] = {"type": "json_object"}
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        started = time.time()
        try:
            with netguard.client(request.timeout_s, guarded=secrets.base_url_is_user_supplied(self.name, user_id)) as client:
                r = client.post(f"{self.base_url(user_id)}/chat/completions", json=body,
                                headers=headers)
            if r.status_code >= 400:
                raise ProviderError(map_status(r.status_code, r.text),
                                    f"{self.name} HTTP {r.status_code}: {netguard.safe_error_detail(r)}",
                                    self.name, model.id, r.status_code)
            data = r.json()
        except ProviderError:
            raise
        except httpx.TimeoutException as exc:
            raise ProviderError(ErrorKind.TIMEOUT, f"{self.name} timeout: {exc}", self.name, model.id)
        except netguard.UnsafeDestination:
            raise ProviderError(ErrorKind.NETWORK, f"{self.name}: base URL resolves to a "
                                "non-public address; request refused", self.name, model.id)
        except httpx.HTTPError as exc:
            raise ProviderError(ErrorKind.NETWORK, f"{self.name} network error: {exc}", self.name, model.id)
        except Exception as exc:  # malformed JSON etc.
            raise ProviderError(ErrorKind.BAD_RESPONSE, f"{self.name}: {exc}", self.name, model.id)

        try:
            text = data["choices"][0]["message"]["content"] or ""
        except Exception:
            raise ProviderError(ErrorKind.BAD_RESPONSE, f"{self.name}: unexpected payload shape",
                                self.name, model.id)
        usage = data.get("usage", {}) or {}
        tin = int(usage.get("prompt_tokens", 0))
        tout = int(usage.get("completion_tokens", 0))
        return LLMResponse(
            text=text, model_id=model.id, provider=self.name, latency_s=time.time() - started,
            input_tokens=tin, output_tokens=tout,
            cost_usd=(tin / 1e6) * model.cost_in_per_mtok + (tout / 1e6) * model.cost_out_per_mtok,
        )


class OpenAIAdapter(OpenAICompatibleAdapter):
    name = "openai"
    kind = "cloud"


class GenericCompatibleAdapter(OpenAICompatibleAdapter):
    """Any third-party OpenAI-compatible endpoint, configured at runtime."""

    name = "openai_compat"
    kind = "compatible"
    default_base_url = "http://localhost:8000/v1"
    requires_key = False

    def available(self, user_id: str | None = None) -> bool:
        """Keyless endpoints are only 'available' if something actually answers.

        Reporting a configured-but-dead base URL as available would make the
        provider panel lie and would push dead models into failover chains.
        """
        if self.api_key(user_id):
            return True
        try:
            with netguard.client(1.0, guarded=secrets.base_url_is_user_supplied(
                    self.name, user_id)) as client:
                res = client.get(self.base_url(user_id) + "/models")
                return res.status_code < 500
        except Exception:
            return False


class OllamaAdapter(OpenAICompatibleAdapter):
    """Local models through Ollama's OpenAI-compatible surface."""

    name = "ollama"
    kind = "local"
    default_base_url = "http://localhost:11434/v1"
    requires_key = False

    def available(self, user_id: str | None = None) -> bool:
        try:
            with netguard.client(1.5, guarded=secrets.base_url_is_user_supplied(
                    self.name, user_id)) as client:
                return client.get(self.base_url(user_id).replace("/v1", "")
                                  + "/api/tags").status_code == 200
        except Exception:
            return False
