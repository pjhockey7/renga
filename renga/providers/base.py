"""Provider-neutral model semantics.

Everything above this layer speaks only in the types defined here. Adding a
provider means implementing Provider and registering it; nothing else changes.

Tool calling is represented once, neutrally:

    ToolSpec    what the model may call           (declaration)
    ToolCall    what the model asked for          (request from the model)
    ToolResult  what happened when you ran it     (reply to the model)

Pairing a result back to its call is by `id`. Providers that supply their own
ids pass them through; providers that do not get a synthetic id that encodes the
tool name, so no adapter has to keep per-request state.
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field, replace
from typing import Any, Literal

Role = Literal["user", "assistant"]

END_TURN = "end_turn"
TOOL_USE = "tool_use"
MAX_TOKENS = "max_tokens"
REFUSAL = "refusal"


# -- tools ----------------------------------------------------------------


@dataclass
class ToolSpec:
    """One callable tool.

    `parameters` is a JSON Schema object. For strict validation it needs
    "additionalProperties": False and a "required" list; `strict` is honoured by
    providers that support it and ignored by those that don't.
    """

    name: str
    description: str
    parameters: dict[str, Any]
    strict: bool = True

    @classmethod
    def simple(cls, name: str, description: str, **params: str) -> "ToolSpec":
        """One-liner for all-string, all-required parameters."""
        return cls(
            name=name,
            description=description,
            parameters={
                "type": "object",
                "properties": {k: {"type": "string", "description": v} for k, v in params.items()},
                "required": list(params),
                "additionalProperties": False,
            },
        )


@dataclass
class ToolCall:
    """A call the model asked for. `arguments` is always a parsed dict.

    Never string-match the serialized arguments -- escaping varies between
    models and providers. Compare parsed values.
    """

    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)

    @staticmethod
    def parse_arguments(raw: Any) -> dict[str, Any]:
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, (str, bytes)) and raw:
            try:
                parsed = json.loads(raw)
            except (ValueError, TypeError):
                return {}
            return parsed if isinstance(parsed, dict) else {}
        return {}

    def result(self, content: str, *, is_error: bool = False) -> "ToolResult":
        return ToolResult(id=self.id, name=self.name, content=content, is_error=is_error)


@dataclass
class ToolResult:
    """The outcome of one call.

    A failed tool must still come back as a result with is_error=True. Dropping
    the result entirely leaves the model with a dangling call it cannot resolve.
    """

    id: str
    name: str
    content: str
    is_error: bool = False


# -- messages -------------------------------------------------------------


@dataclass
class Message:
    """One turn.

    An assistant turn may carry `tool_calls`; a user turn may carry
    `tool_results`. All results for one assistant turn belong in a *single*
    user Message -- splitting them across messages teaches models to stop
    issuing parallel calls.
    """

    role: Role
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_results: list[ToolResult] = field(default_factory=list)
    # (provider name, provider-native content) for an assistant turn that came
    # back from a provider. Replayed verbatim to that same provider, because the
    # neutral fields above cannot carry what tool loops need returned intact:
    # Anthropic thinking blocks and their signatures, Gemini thought signatures.
    # Any other provider ignores it and serialises the neutral fields.
    native: tuple[str, Any] | None = None

    @property
    def empty(self) -> bool:
        return not (
            self.text.strip() or self.tool_calls or self.tool_results or self.native
        )

    def native_for(self, provider: str) -> Any:
        if self.native is not None and self.native[0] == provider:
            return self.native[1]
        return None


# -- usage ----------------------------------------------------------------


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


# -- request / reply ------------------------------------------------------


@dataclass
class Request:
    """One turn's worth of input.

    `system` is the shared project prefix and the only thing worth caching -- it
    is byte-identical across every thread in a project.
    """

    model: str
    system: str
    messages: list[Message]
    tools: list[ToolSpec] = field(default_factory=list)
    max_tokens: int = 16000
    effort: str | None = None
    cache_system: bool = True
    cache_ttl: str = "1h"

    def followup(self, reply: "Reply", results: list[ToolResult]) -> "Request":
        """Build the next request: this one, plus the model's turn and the results.

        The whole of a one-round tool exchange:

            reply = provider.complete(req)
            if reply.wants_tools:
                results = [run(call) for call in reply.tool_calls]
                reply = provider.complete(req.followup(reply, results))
        """
        return replace(
            self,
            messages=[
                *self.messages,
                reply.to_message(),
                Message(role="user", tool_results=list(results)),
            ],
        )


@dataclass
class Reply:
    text: str
    model: str
    stop_reason: str = END_TURN
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    raw: Any = None
    native: tuple[str, Any] | None = None  # see Message.native

    @property
    def wants_tools(self) -> bool:
        return bool(self.tool_calls)

    @property
    def truncated(self) -> bool:
        """Hit max_tokens mid-thought. The text is a fragment, not an answer."""
        return self.stop_reason == MAX_TOKENS

    def to_message(self) -> Message:
        """The assistant turn, for replay in a follow-up request.

        Must be appended verbatim: a provider pairs results to the calls in this
        message, so dropping the calls and keeping only the text breaks the
        exchange.
        """
        return Message(
            role="assistant",
            text=self.text,
            tool_calls=list(self.tool_calls),
            native=self.native,
        )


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
        """Single turn, no streaming, no looping. Raises ProviderError."""

    @abstractmethod
    def default_model(self) -> str:
        """Model used when a project names the provider but not a model."""

    def supports_prefix_cache(self) -> bool:
        """Whether `cache_system` is honoured explicitly.

        False does not mean uncached -- some providers cache implicitly.
        """
        return False

    def supports_strict_tools(self) -> bool:
        """Whether ToolSpec.strict is enforced rather than advisory."""
        return False

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Provider {self.name}>"
