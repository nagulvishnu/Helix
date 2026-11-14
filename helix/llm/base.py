"""Provider-agnostic inference contract.

Application logic → capability request → router → model card → provider adapter
→ concrete API.  Nothing above the adapter line knows about provider payload
shapes, authentication or error formats.
"""
from __future__ import annotations

import abc
import base64
import json
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from ..schemas import ModelCard


class ErrorKind(str, Enum):
    AUTH = "auth"
    RATE_LIMIT = "rate_limit"
    QUOTA = "quota"
    TIMEOUT = "timeout"
    SERVER = "server"
    NETWORK = "network"
    BAD_RESPONSE = "bad_response"
    UNSUPPORTED = "unsupported"
    NOT_CONFIGURED = "not_configured"
    #: Every candidate provider was attempted (or none had a credential) and
    #: nothing could serve the request. Terminal, and reported to the caller.
    EXHAUSTED = "exhausted"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


RETRYABLE = {
    ErrorKind.RATE_LIMIT, ErrorKind.TIMEOUT, ErrorKind.SERVER,
    ErrorKind.NETWORK, ErrorKind.BAD_RESPONSE,
}
# Kinds that mean "this model will keep failing" → move down the failover chain.
FAILOVER = {
    ErrorKind.AUTH, ErrorKind.QUOTA, ErrorKind.UNSUPPORTED, ErrorKind.NOT_CONFIGURED,
    ErrorKind.RATE_LIMIT, ErrorKind.SERVER, ErrorKind.NETWORK, ErrorKind.TIMEOUT,
    ErrorKind.BAD_RESPONSE,
}


class ProviderError(Exception):
    def __init__(self, kind: ErrorKind, message: str, provider: str = "", model: str = "",
                 status: int | None = None):
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.provider = provider
        self.model = model
        self.status = status

    @property
    def retryable(self) -> bool:
        return self.kind in RETRYABLE

    @property
    def should_failover(self) -> bool:
        return self.kind in FAILOVER

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind.value, "message": self.message, "provider": self.provider,
                "model": self.model, "status": self.status, "retryable": self.retryable}


@dataclass
class ImageRef:
    data: bytes
    media_type: str = "image/png"

    def b64(self) -> str:
        return base64.b64encode(self.data).decode()


@dataclass
class Message:
    role: str  # system | user | assistant
    content: str
    images: list[ImageRef] = field(default_factory=list)


@dataclass
class LLMRequest:
    """A single inference intent.

    ``messages`` drives real LLM providers.  ``task``/``payload`` carry the same
    intent in structured form, which lets the deterministic local engine (and
    future specialised backends) serve the request without prompt parsing.
    """

    task: str
    messages: list[Message] = field(default_factory=list)
    system: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    json_schema: dict[str, Any] | None = None
    max_tokens: int = 4096
    temperature: float = 0.2
    timeout_s: float = 90.0
    needs_vision: bool = False

    def images(self) -> list[ImageRef]:
        return [img for m in self.messages for img in m.images]


@dataclass
class LLMResponse:
    text: str
    model_id: str
    provider: str
    latency_s: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    structured: dict[str, Any] | None = None
    deterministic: bool = False

    def json(self) -> dict[str, Any]:
        if self.structured is not None:
            return self.structured
        return extract_json(self.text)


_FENCE = re.compile(r"```(?:json|JSON)?\s*(.*?)```", re.S)


def extract_json(text: str) -> dict[str, Any]:
    """Tolerant JSON extraction: fenced blocks, prose wrappers, trailing commas."""
    if not text:
        raise ProviderError(ErrorKind.BAD_RESPONSE, "empty model response")
    candidates: list[str] = []
    m = _FENCE.search(text)
    if m:
        candidates.append(m.group(1))
    candidates.append(text)
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start:end + 1])
    for cand in candidates:
        cand = cand.strip()
        for attempt in (cand, re.sub(r",(\s*[}\]])", r"\1", cand)):
            try:
                val = json.loads(attempt)
                if isinstance(val, dict):
                    return val
                if isinstance(val, list):
                    return {"items": val}
            except Exception:
                continue
    raise ProviderError(ErrorKind.BAD_RESPONSE, f"could not parse JSON from response: {text[:200]}")


class ProviderAdapter(abc.ABC):
    """Base class every provider integration implements."""

    name: str = "abstract"
    kind: str = "cloud"      # cloud | compatible | local

    @abc.abstractmethod
    def available(self, user_id: str | None = None) -> bool:
        """True when credentials/endpoint are configured and usable for ``user_id``.

        ``user_id`` selects the credential owner: a bring-your-own-key caller
        must be routed against *their* key, falling back to a platform key only
        when they have not supplied one. ``None`` means the platform scope.
        """

    @abc.abstractmethod
    def complete(self, request: LLMRequest, model: ModelCard,
                 user_id: str | None = None) -> LLMResponse:
        """Perform one inference call; raise ProviderError on any failure."""

    def status(self, user_id: str | None = None) -> dict[str, Any]:
        return {"provider": self.name, "kind": self.kind,
                "available": self.available(user_id)}
