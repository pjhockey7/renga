"""Provider-neutral model semantics.

Everything above this layer speaks only in Message/Reply/Usage. Adding a provider
means implementing Provider and registering it; nothing else changes.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Literal

Role = Literal["user", "assistant"]


@dataclass
class Message:
    role: Role
    text: str


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    @property
    def cached(self) -> bool:
        """True if the shared prefix was served from cache.

        If this is False across repeated runs, something volatile is sitting in
        the prefix and every thread is paying full price for it.
        """
        return self.cache_read_tokens > 0

    def __add__(self, other: "Usage") -> "Usage":
        return Usage(
            self.input_tokens + other.input_tokens,
            self.output_tokens + other.output_tokens,
            self.cache_read_tokens + other.cache_read_tokens,
            self.cache_write_tokens + other.cache_write_tokens,
        )


@dataclass
class Reply:
    text: str
    model: str
    usage: Usage = field(default_factory=Usage)
    raw: Any = None


@dataclass
class Request:
    """One turn. No loop, no tool round-trips yet.

    `system` is the shared project prefix and is the only thing a provider should
    try to cache -- it is byte-identical across every thread in a project.
    """

    model: str
    system: str
    messages: list[Message]
    max_tokens: int = 16000
    effort: str | None = None
    cache_system: bool = True
    cache_ttl: str = "1h"


class ProviderError(RuntimeError):
    """A provider failed in a way the caller may want to report per-thread."""


class Provider(ABC):
    """One remote model family.

    Implementations must not import their SDK at module import time -- a missing
    optional dependency for one provider must not break the others.
    """

    name: str

    @abstractmethod
    def complete(self, req: Request) -> Reply:
        """Single turn, no streaming. Raises ProviderError on failure."""

    @abstractmethod
    def default_model(self) -> str:
        """Model used when a project names the provider but not a model."""

    def supports_prefix_cache(self) -> bool:
        """Whether `cache_system` is honoured explicitly.

        False does not mean uncached -- some providers cache implicitly.
        """
        return False

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Provider {self.name}>"
