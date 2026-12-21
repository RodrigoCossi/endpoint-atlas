"""Interface de plugin e registro.

Cada tipo de API (REST, GraphQL, depois gRPC-web, WebSocket...) é um plugin. O núcleo só conhece
esta interface: novos plugins entram com `@register` e uma `priority`, sem mexer no núcleo.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Callable

from .har import is_json_entry


class Plugin(ABC):
    name: str = "base"
    # Menor número = consultado antes. Plugins específicos (GraphQL) antes dos genéricos (REST).
    priority: int = 100
    # False = também recebe tráfego que não é JSON (ex.: protobuf do gRPC-web).
    json_only: bool = True

    def __init__(self, **options):
        self.options = options

    @abstractmethod
    def detect(self, entry: dict) -> bool:
        """True se a entrada pertence a este tipo de API."""

    @abstractmethod
    def ingest(self, entries: list[dict]) -> None:
        """Recebe as entradas que este plugin reivindicou (já mascaradas)."""

    @abstractmethod
    def emit(self, out_dir: str) -> list[str]:
        """Escreve os artefatos em out_dir e devolve os caminhos criados."""

    def summary(self) -> dict:
        """Resumo estruturado (para o terminal e para o passo com LLM)."""
        return {}


_REGISTRY: dict[str, type[Plugin]] = {}


def register(cls: type[Plugin]) -> type[Plugin]:
    _REGISTRY[cls.name] = cls
    return cls


def registered() -> list[type[Plugin]]:
    # Importa os plugins embutidos para que se registrem.
    from plugins import graphql, grpcweb, rest  # noqa: F401

    return sorted(_REGISTRY.values(), key=lambda c: c.priority)


def dispatch(
    entries: list[dict],
    plugins: list[Plugin],
    prefilter: Callable[[dict], bool] = is_json_entry,
) -> dict[str, list[dict]]:
    """Cada entrada vai para o primeiro plugin (por prioridade) que a reivindicar."""
    ordered = sorted(plugins, key=lambda p: p.priority)
    claimed: dict[str, list[dict]] = {p.name: [] for p in ordered}
    for e in entries:
        is_json = prefilter(e)
        for p in ordered:
            if p.json_only and not is_json:
                continue
            if p.detect(e):
                claimed[p.name].append(e)
                break
    for p in ordered:
        p.ingest(claimed[p.name])
    return claimed
