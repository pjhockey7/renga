"""Google Gemini via google-genai, single turn, with function calling.

Two wire differences from Anthropic, both handled here rather than leaking up:

  * A function response is matched by **name**; `id` exists on both FunctionCall
    and FunctionResponse but may be unset. So we always send the name, pass a
    real id through when the model gave one, and otherwise synthesise an id that
    encodes the name -- which keeps the adapter stateless.
  * FunctionDeclaration takes raw JSON Schema via `parameters_json_schema`, so
    ToolSpec.parameters needs no conversion. There is no `strict` flag.
"""

from __future__ import annotations

from .base import (
    Message,
    Provider,
    ProviderError,
    Reply,
    Request,
    ToolCall,
    ToolSpec,
    Usage,
)

DEFAULT_MODEL = "gemini-4-neon"

SYNTHETIC = "renga:"


def _synth_id(name: str, index: int) -> str:
    """An id that carries the tool name, so no side table is needed."""
    return f"{SYNTHETIC}{index}:{name}"


def _name_from_id(call_id: str, fallback: str = "") -> str:
    if call_id.startswith(SYNTHETIC):
        return call_id.split(":", 2)[-1]
    return fallback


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

    def supports_strict_tools(self) -> bool:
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

    # -- serialisation ----------------------------------------------------

    def _tools(self, tools: list[ToolSpec]):
        types = self._types
        return [
            types.Tool(
                function_declarations=[
                    types.FunctionDeclaration(
                        name=tool.name,
                        description=tool.description,
                        parameters_json_schema=tool.parameters,
                    )
                    for tool in tools
                ]
            )
        ]

    def _content(self, msg: Message):
        native = msg.native_for(self.name)
        if native is not None:
            # Our own earlier response: replay it so thought signatures survive.
            return native
        types = self._types
        parts = []

        for result in msg.tool_results:
            payload = (
                {"error": result.content} if result.is_error else {"output": result.content}
            )
            part = types.Part.from_function_response(
                name=result.name or _name_from_id(result.id),
                response=payload,
            )
            # Pass a real id back; a synthesised one is ours, not the model's.
            if result.id and not result.id.startswith(SYNTHETIC):
                part.function_response.id = result.id
            parts.append(part)

        if msg.text.strip():
            parts.append(types.Part.from_text(text=msg.text))

        for call in msg.tool_calls:
            part = types.Part.from_function_call(name=call.name, args=call.arguments)
            if call.id and not call.id.startswith(SYNTHETIC):
                part.function_call.id = call.id
            parts.append(part)

        return types.Content(
            role="model" if msg.role == "assistant" else "user", parts=parts
        )

    # -- Provider ---------------------------------------------------------

    def complete(self, req: Request) -> Reply:
        client = self.client()
        types = self._types

        contents = [self._content(m) for m in req.messages if not m.empty]
        config_kw: dict = {
            "system_instruction": req.system,
            "max_output_tokens": req.max_tokens,
        }
        if req.tools:
            config_kw["tools"] = self._tools(req.tools)

        try:
            resp = client.models.generate_content(
                model=req.model,
                contents=contents,
                config=types.GenerateContentConfig(**config_kw),
            )
        except Exception as exc:
            raise ProviderError(str(exc)) from exc

        texts: list[str] = []
        calls: list[ToolCall] = []
        index = 0
        candidates = getattr(resp, "candidates", None) or []
        first = getattr(candidates[0], "content", None) if candidates else None
        for candidate in candidates:
            content = getattr(candidate, "content", None)
            for part in getattr(content, "parts", None) or []:
                if getattr(part, "text", None):
                    texts.append(part.text)
                fn = getattr(part, "function_call", None)
                if fn is not None and getattr(fn, "name", None):
                    calls.append(
                        ToolCall(
                            id=getattr(fn, "id", None) or _synth_id(fn.name, index),
                            name=fn.name,
                            arguments=ToolCall.parse_arguments(getattr(fn, "args", None)),
                        )
                    )
                    index += 1

        text = "\n".join(texts).strip()
        if not text and not calls:
            raise ProviderError("empty response")

        meta = getattr(resp, "usage_metadata", None)
        usage = Usage()
        if meta is not None:
            usage = Usage(
                input_tokens=getattr(meta, "prompt_token_count", 0) or 0,
                output_tokens=getattr(meta, "candidates_token_count", 0) or 0,
                cache_read_tokens=getattr(meta, "cached_content_token_count", 0) or 0,
            )

        return Reply(
            text=text,
            model=req.model,
            stop_reason="tool_use" if calls else "end_turn",
            tool_calls=calls,
            usage=usage,
            raw=resp,
            native=(self.name, first) if first is not None else None,
        )


__all__ = ["GoogleProvider", "DEFAULT_MODEL"]
