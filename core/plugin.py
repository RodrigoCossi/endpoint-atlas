"""Plugin interface and registry.

Each API type (REST, GraphQL, then gRPC-web, WebSocket...) is a plugin. The core only knows
this interface: new plugins come in with `@register` and a `priority`, without touching the core.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Callable

from .har import is_json_entry


class Plugin(ABC):
    name: str = "base"
    # Lower number = consulted first. Specific plugins (GraphQL) before generic ones (REST).
    priority: int = 100
    # False = also receives non-JSON traffic (e.g. gRPC-web protobuf).
    json_only: bool = True

    def __init__(self, **options):
        self.options = options

    @abstractmethod
    def detect(self, entry: dict) -> bool:
        """True if the entry belongs to this API type."""

    @abstractmethod
    def ingest(self, entries: list[dict]) -> None:
        """Receives the entries this plugin claimed (already masked)."""

    @abstractmethod
    def emit(self, out_dir: str) -> list[str]:
        """Writes the artifacts to out_dir and returns the created paths."""

    def summary(self) -> dict:
        """Structured summary (for the terminal and for the LLM step)."""
        return {}


_REGISTRY: dict[str, type[Plugin]] = {}


def register(cls: type[Plugin]) -> type[Plugin]:
    _REGISTRY[cls.name] = cls
    return cls


def registered() -> list[type[Plugin]]:
    # Import the built-in plugins so they register themselves.
    from plugins import graphql, grpcweb, rest  # noqa: F401

    return sorted(_REGISTRY.values(), key=lambda c: c.priority)


def dispatch(
    entries: list[dict],
    plugins: list[Plugin],
    prefilter: Callable[[dict], bool] = is_json_entry,
) -> dict[str, list[dict]]:
    """Each entry goes to the first plugin (by priority) that claims it."""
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
