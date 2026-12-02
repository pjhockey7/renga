"""Google Gemini via google-genai, single turn."""

from __future__ import annotations

from .base import Provider, ProviderError, Reply, Request, Usage

DEFAULT_MODEL = "gemini-4-neon"


class GoogleProvider(Provider):
    name = "google"

    def __init__(self) -> None:
        self._client = None
        self._types = None

    def default_model(self) -> str:
        return DEFAULT_MODEL

    def supports_prefix_cache(self) -> bool:
        # Gemini caches long prefixes implicitly; there is no per-block
        # cache_control to set, so we do not claim explicit support.
        return False

    def client(self):
        if self._client is None:
            try:
                from google import genai
                from google.genai import types
            except ImportError as exc:  # pragma: no cover
                raise ProviderError("google-genai SDK not installed") from exc
            # Reads GEMINI_API_KEY / GOOGLE_API_KEY from the environment.
            self._client = genai.Client()
            self._types = types
        return self._client

    def complete(self, req: Request) -> Reply:
        client = self.client()
        types = self._types

        contents = [
            types.Content(
                role="model" if m.role == "assistant" else "user",
                parts=[types.Part.from_text(text=m.text)],
            )
            for m in req.messages
        ]

        config = types.GenerateContentConfig(
            system_instruction=req.system,
            max_output_tokens=req.max_tokens,
        )

        try:
            resp = client.models.generate_content(
                model=req.model, contents=contents, config=config
            )
        except Exception as exc:
            raise ProviderError(str(exc)) from exc

        text = (getattr(resp, "text", None) or "").strip()
        if not text:
            raise ProviderError("empty response")

        meta = getattr(resp, "usage_metadata", None)
        usage = Usage()
        if meta is not None:
            usage = Usage(
                input_tokens=getattr(meta, "prompt_token_count", 0) or 0,
                output_tokens=getattr(meta, "candidates_token_count", 0) or 0,
                cache_read_tokens=getattr(meta, "cached_content_token_count", 0) or 0,
            )

        return Reply(text=text, model=req.model, usage=usage, raw=resp)


__all__ = ["GoogleProvider", "DEFAULT_MODEL"]
