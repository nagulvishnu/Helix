"""Data-driven model catalogue.

Adding a model is a JSON edit (``models.json``) or a runtime registration — no
platform code changes.  Capability vectors are the contract the router scores
against.
"""
from __future__ import annotations

import json
from pathlib import Path

from ..schemas import Capability, ModelCard

CATALOG_PATH = Path(__file__).with_name("models.json")


class ModelCatalog:
    def __init__(self) -> None:
        self._models: dict[str, ModelCard] = {}
        self.load()

    def load(self, path: Path | None = None) -> None:
        raw = json.loads((path or CATALOG_PATH).read_text())
        for entry in raw.get("models", []):
            caps = {Capability(k): float(v) for k, v in entry.get("capabilities", {}).items()}
            card = ModelCard(**{**entry, "capabilities": caps})
            self._models[card.id] = card

    def register(self, card: ModelCard) -> None:
        self._models[card.id] = card

    def get(self, model_id: str) -> ModelCard | None:
        return self._models.get(model_id)

    def all(self) -> list[ModelCard]:
        return list(self._models.values())

    def by_provider(self, provider: str) -> list[ModelCard]:
        return [m for m in self._models.values() if m.provider == provider]

    def providers(self) -> list[str]:
        return sorted({m.provider for m in self._models.values()})


catalog = ModelCatalog()
