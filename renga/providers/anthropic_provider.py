"""Anthropic Messages API, single turn."""

from __future__ import annotations

from .base import Message, Provider, ProviderError, Reply, Request, Usage

DEFAULT_MODEL = "claude-opus-5"


class AnthropicProvider(Provider):
    name = "anthropic"

    def __init__(self) -> None:
        self._client = None

    def default_model(self) -> str:
        return DEFAULT_MODEL

    def supports_prefix_cache(self) -> bool:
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

    def _system_blocks(self, req: Request) -> list[dict]:
        block: dict = {"type": "text", "text": req.system}
        if req.cache_system:
            # Must be the first thing in the prefix and >= ~1024 tokens to cache
            # at all. Anything volatile above or inside this block silently
            # invalidates it for every thread.
            cc: dict = {"type": "ephemeral"}
            if req.cache_ttl:
                cc["ttl"] = req.cache_ttl
            block["cache_control"] = cc
        return [block]

    def _params(self, req: Request, *, with_ttl: bool) -> dict:
        system = self._system_blocks(req)
        if not with_ttl:
            for block in system:
                block.get("cache_control", {}).pop("ttl", None)
        params: dict = {
            "model": req.model,
            "max_tokens": req.max_tokens,
            "system": system,
            "messages": [{"role": m.role, "content": m.text} for m in req.messages],
            # Adaptive is the only supported on-mode on current models; the old
            # {"type": "enabled", "budget_tokens": N} form is a 400 on Opus 5.
            "thinking": {"type": "adaptive"},
        }
        if req.effort:
            params["output_config"] = {"effort": req.effort}
        return params

    def complete(self, req: Request) -> Reply:
        client = self.client()
        try:
            resp = client.messages.create(**self._params(req, with_ttl=True))
        except Exception as exc:
            # Extended cache TTLs are not available on every account/model. Retry
            # once at the default TTL rather than failing the thread outright.
            if req.cache_ttl and "ttl" in str(exc).lower():
                try:
                    resp = client.messages.create(**self._params(req, with_ttl=False))
                except Exception as exc2:
                    raise ProviderError(str(exc2)) from exc2
            else:
                raise ProviderError(str(exc)) from exc

        if getattr(resp, "stop_reason", None) == "refusal":
            details = getattr(resp, "stop_details", None)
            raise ProviderError(f"refused: {getattr(details, 'category', 'unknown')}")

        text = "\n".join(
            block.text for block in resp.content if getattr(block, "type", "") == "text"
        ).strip()

        u = resp.usage
        return Reply(
            text=text,
            model=req.model,
            usage=Usage(
                input_tokens=getattr(u, "input_tokens", 0) or 0,
                output_tokens=getattr(u, "output_tokens", 0) or 0,
                cache_read_tokens=getattr(u, "cache_read_input_tokens", 0) or 0,
                cache_write_tokens=getattr(u, "cache_creation_input_tokens", 0) or 0,
            ),
            raw=resp,
        )


__all__ = ["AnthropicProvider", "Message", "DEFAULT_MODEL"]
