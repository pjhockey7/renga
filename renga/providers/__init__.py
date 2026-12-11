"""Provider registry.

Models are addressed as "<provider>/<model>", e.g. "anthropic/claude-opus-5-5" or
"google/gemini-4-neon". A bare "<provider>" resolves to that provider's default.

Registration is lazy: a factory is stored, and the SDK is only imported when that
provider is first used. A missing optional dependency therefore breaks exactly one
provider instead of the whole daemon.
"""

from __future__ import annotations

from typing import Callable

from .base import (
    END_TURN,
    MAX_TOKENS,
    TOOL_USE,
    Message,
    Provider,
    ProviderError,
    Reply,
    Request,
    ToolCall,
    ToolResult,
    ToolSpec,
    Usage,
)

_FACTORIES: dict[str, Callable[[], Provider]] = {}
_INSTANCES: dict[str, Provider] = {}


def register(name: str, factory: Callable[[], Provider]) -> None:
    _FACTORIES[name] = factory


def available() -> list[str]:
    return sorted(_FACTORIES)


def get(name: str) -> Provider:
    if name not in _FACTORIES:
        raise ProviderError(f"unknown provider {name!r}; have {available()}")
    if name not in _INSTANCES:
        _INSTANCES[name] = _FACTORIES[name]()
    return _INSTANCES[name]


def resolve(spec: str) -> tuple[Provider, str]:
    """"anthropic/claude-opus-5-5" -> (AnthropicProvider, "claude-opus-5-5")."""
    provider_name, _, model = spec.partition("/")
    provider = get(provider_name.strip())
    model = model.strip() or provider.default_model()
    return provider, model


def complete(spec: str, system: str, messages: list[Message], **kw) -> Reply:
    """Convenience: resolve a spec and run one turn against it."""
    provider, model = resolve(spec)
    return provider.complete(Request(model=model, system=system, messages=messages, **kw))


def request(spec: str, system: str, messages: list[Message], **kw) -> tuple[Provider, Request]:
    """Build a Request without sending it -- needed for `Request.followup`."""
    provider, model = resolve(spec)
    return provider, Request(model=model, system=system, messages=messages, **kw)


def _register_builtins() -> None:
    def _anthropic() -> Provider:
        from .anthropic_provider import AnthropicProvider

        return AnthropicProvider()

    def _google() -> Provider:
        from .google_provider import GoogleProvider

        return GoogleProvider()

    register("anthropic", _anthropic)
    register("google", _google)


_register_builtins()

__all__ = [
    "END_TURN",
    "MAX_TOKENS",
    "TOOL_USE",
    "Message",
    "Provider",
    "ProviderError",
    "Reply",
    "Request",
    "ToolCall",
    "ToolResult",
    "ToolSpec",
    "Usage",
    "available",
    "complete",
    "get",
    "register",
    "request",
    "resolve",
]
