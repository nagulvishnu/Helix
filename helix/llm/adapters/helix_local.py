"""The deterministic in-process engine.

This is **not** a mock.  It is a real inference backend built from grammar-based
requirement parsing, computer-vision reference analysis and a spec-driven code
synthesiser.  It implements the exact same adapter contract as the cloud
providers, which means:

* the platform is fully functional with zero credentials;
* it is the terminal element of every failover chain, so a provider outage
  degrades quality instead of killing the run;
* its outputs are reproducible, which makes the orchestration layer testable.

Where a hosted frontier model is configured, the router will outrank this
engine for reasoning-heavy work — by design.
"""
from __future__ import annotations

import json
import time

from ...schemas import ModelCard
from ..base import ErrorKind, LLMRequest, LLMResponse, ProviderAdapter, ProviderError


class HelixLocalAdapter(ProviderAdapter):
    name = "helix_local"
    kind = "local"

    def available(self, user_id: str | None = None) -> bool:
        # The deterministic engine needs no credential: it is the floor every
        # account can always fall back to.
        return True

    def complete(self, request: LLMRequest, model: ModelCard,
                 user_id: str | None = None) -> LLMResponse:
        from ...synthesis.engine import dispatch, supports

        started = time.time()
        if not supports(request.task):
            raise ProviderError(ErrorKind.UNSUPPORTED,
                                f"deterministic engine has no handler for task '{request.task}'",
                                self.name, model.id)
        try:
            result = dispatch(request.task, request.payload)
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(ErrorKind.BAD_RESPONSE,
                                f"deterministic engine failure in '{request.task}': {exc}",
                                self.name, model.id)
        return LLMResponse(
            text=json.dumps(result), model_id=model.id, provider=self.name,
            latency_s=time.time() - started, structured=result, deterministic=True,
        )
