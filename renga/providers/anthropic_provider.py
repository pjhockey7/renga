"""Anthropic Messages API, single turn, with tool calling."""

from __future__ import annotations

from typing import Any

from .base import (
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

DEFAULT_MODEL = "claude-opus-5-5"

# Models that accept server-side refusal fallbacks (`fallbacks: "default"`).
FALLBACK_MODELS = {
    "claude-opus-5-5",
    "claude-opus-5",
    "claude-sonnet-5-5",
    "claude-fable-5-2",
    "claude-fable-5-1",
}
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class AnthropicProvider(Provider):
    name = "anthropic"

    def __init__(self) -> None:
        self._client = None

    def default_model(self) -> str:
        return DEFAULT_MODEL

    def supports_prefix_cache(self) -> bool:
        return True

    def supports_strict_tools(self) -> bool:
        return True

    def client(self):
        if self._client is None:
            try:
                import anthropic
            except ImportError as exc:  # pragma: no cover
                raise ProviderError("anthropic SDK not installed") from exc
            # Zero-arg: picks up ANTHROPIC_API_KEY or an `ant auth login` profile.
            self._client = anthropic.Anthropic()
        return self._client

    # -- serialisation ----------------------------------------------------

    def _system_blocks(self, req: Request) -> list[dict]:
        block: dict = {"type": "text", "text": req.system}
        if req.cache_system:
            # Must be first in the prefix and >= ~1024 tokens to cache at all.
            # Anything volatile above or inside it silently invalidates the
            # cache for every thread in the project.
            cc: dict = {"type": "ephemeral"}
            if req.cache_ttl:
                cc["ttl"] = req.cache_ttl
            block["cache_control"] = cc
        return [block]

    def _tools(self, tools: list[ToolSpec]) -> list[dict]:
        out = []
        for tool in tools:
            spec: dict[str, Any] = {
                "name": tool.name,
                "description": tool.description,
                "input_schema": tool.parameters,
            }
            if tool.strict:
                # `strict` belongs on the tool definition, not on tool_choice.
                spec["strict"] = True
            out.append(spec)
        return out

    def _message(self, msg: Message) -> dict:
        native = msg.native_for(self.name)
        if native is not None:
            # Our own earlier response, thinking blocks included: replay as-is.
            return {"role": msg.role, "content": native}
        # Results first, then any text. Every result for one assistant turn
        # must ride in this single user message.
        blocks: list[dict] = [
            {
                "type": "tool_result",
                "tool_use_id": r.id,
                "content": r.content,
                "is_error": r.is_error,
            }
            for r in msg.tool_results
        ]
        if msg.text.strip():
            blocks.append({"type": "text", "text": msg.text})
        blocks.extend(
            {"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments}
            for c in msg.tool_calls
        )
        if len(blocks) == 1 and blocks[0]["type"] == "text":
            return {"role": msg.role, "content": msg.text}
        return {"role": msg.role, "content": blocks}

    def _params(self, req: Request, *, with_ttl: bool) -> dict:
        system = self._system_blocks(req)
        if not with_ttl:
            for block in system:
                block.get("cache_control", {}).pop("ttl", None)
        params: dict = {
            "model": req.model,
            "max_tokens": req.max_tokens,
            "system": system,
            "messages": [self._message(m) for m in req.messages if not m.empty],
            # Adaptive is the only supported on-mode on current models; the old
            # {"type": "enabled", "budget_tokens": N} form is a 400 on Opus 5.
            "thinking": {"type": "adaptive"},
        }
        if req.tools:
            params["tools"] = self._tools(req.tools)
            # A tool loop resends the whole conversation every round. A second
            # breakpoint on the newest message caches it, so each round reads
            # the earlier rounds from cache instead of paying for them again.
            self._cache_last_message(params["messages"])
        # Via extra_body/extra_headers: the pinned SDK (0.75) predates these as
        # keywords and would reject them.
        extra: dict = {}
        if req.effort:
            extra["output_config"] = {"effort": req.effort}
        if req.model in FALLBACK_MODELS:
            # If a safety classifier declines, the API retries on a model it
            # picks by refusal category instead of failing the thread.
            extra["fallbacks"] = "default"
            params["extra_headers"] = {"anthropic-beta": FALLBACK_BETA}
        if extra:
            params["extra_body"] = extra
        return params

    @staticmethod
    def _cache_last_message(messages: list[dict]) -> None:
        if not messages:
            return
        last = messages[-1]
        content = last["content"]
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        if not isinstance(content, list) or not content or not isinstance(content[-1], dict):
            return  # SDK objects from a native replay; leave them untouched
        content = [*content[:-1], {**content[-1], "cache_control": {"type": "ephemeral"}}]
        messages[-1] = {**last, "content": content}

    # -- Provider ---------------------------------------------------------

    def complete(self, req: Request) -> Reply:
        client = self.client()
        try:
            resp = client.messages.create(**self._params(req, with_ttl=True))
        except Exception as exc:
            # Extended cache TTLs are not available on every account/model.
            # Retry once at the default TTL rather than failing the thread.
            if req.cache_ttl and "ttl" in str(exc).lower():
                try:
                    resp = client.messages.create(**self._params(req, with_ttl=False))
                except Exception as exc2:
                    raise ProviderError(str(exc2)) from exc2
            else:
                raise ProviderError(str(exc)) from exc

        stop_reason = getattr(resp, "stop_reason", None) or "end_turn"
        if stop_reason == "refusal":
            details = getattr(resp, "stop_details", None)
            raise ProviderError(f"refused: {getattr(details, 'category', 'unknown')}")

        texts: list[str] = []
        calls: list[ToolCall] = []
        for block in resp.content:
            kind = getattr(block, "type", "")
            if kind == "text":
                texts.append(block.text)
            elif kind == "tool_use":
                calls.append(
                    ToolCall(
                        id=block.id,
                        name=block.name,
                        arguments=ToolCall.parse_arguments(block.input),
                    )
                )

        u = resp.usage
        return Reply(
            text="\n".join(texts).strip(),
            model=req.model,
            stop_reason=stop_reason,
            tool_calls=calls,
            usage=Usage(
                input_tokens=getattr(u, "input_tokens", 0) or 0,
                output_tokens=getattr(u, "output_tokens", 0) or 0,
                cache_read_tokens=getattr(u, "cache_read_input_tokens", 0) or 0,
                cache_write_tokens=getattr(u, "cache_creation_input_tokens", 0) or 0,
            ),
            raw=resp,
            native=(self.name, resp.content),
        )


__all__ = ["AnthropicProvider", "DEFAULT_MODEL", "ToolResult"]
