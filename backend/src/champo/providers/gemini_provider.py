"""Google Gemini AI provider adapter (google-genai aio) and JSON Schema sanitizer."""

from __future__ import annotations

import asyncio
import base64
import copy
import inspect
from collections.abc import AsyncIterator, Callable, Mapping
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
from google import genai
from google.genai import errors as genai_errors
from google.genai import types

from champo.core.errors import ErrorCode, ProviderError
from champo.core.models import (
    FinishReason,
    GenerationOptions,
    Message,
    ModelSpec,
    Role,
    StreamEvent,
    TextDeltaEvent,
    ThinkingLevel,
    ToolCall,
    ToolCallEvent,
    ToolDefinition,
    TurnCompleteEvent,
    Usage,
)
from champo.providers.base import BaseAIProvider, ProviderCapabilities
from champo.security.secrets import SecretStore

GEMINI_DEFAULT_MODEL = "gemini-3.5-flash-lite"

_GEMINI_MODEL_SPECS: tuple[ModelSpec, ...] = (
    ModelSpec(
        id="gemini-3.5-flash-lite",
        supported_thinking_levels=(
            ThinkingLevel.MINIMAL,
            ThinkingLevel.LOW,
            ThinkingLevel.MEDIUM,
            ThinkingLevel.HIGH,
        ),
        omit_sampling_params=True,
    ),
    ModelSpec(
        id="gemini-4-hydrogen",
        supported_thinking_levels=(
            ThinkingLevel.LOW,
            ThinkingLevel.MEDIUM,
            ThinkingLevel.HIGH,
        ),
        omit_sampling_params=True,
    ),
    ModelSpec(
        id="gemini-3.8-flash",
        supported_thinking_levels=(
            ThinkingLevel.LOW,
            ThinkingLevel.MEDIUM,
            ThinkingLevel.HIGH,
        ),
        omit_sampling_params=True,
    ),
)

_THINKING_LEVEL_MAP: dict[ThinkingLevel, types.ThinkingLevel] = {
    ThinkingLevel.MINIMAL: types.ThinkingLevel.MINIMAL,
    ThinkingLevel.LOW: types.ThinkingLevel.LOW,
    ThinkingLevel.MEDIUM: types.ThinkingLevel.MEDIUM,
    ThinkingLevel.HIGH: types.ThinkingLevel.HIGH,
}

_UNSUPPORTED_SCHEMA_KEYS: frozenset[str] = frozenset(
    {
        "$defs",
        "$id",
        "$schema",
        "additionalProperties",
        "default",
        "definitions",
        "title",
    }
)


def _resolve_ref(ref: str, defs: dict[str, Any]) -> dict[str, Any]:
    """Resolve a local JSON pointer such as '#/$defs/Foo' or '#/definitions/Foo'."""
    for prefix in ("#/$defs/", "#/definitions/"):
        if ref.startswith(prefix):
            name = ref[len(prefix) :]
            target = defs.get(name)
            if isinstance(target, dict):
                return copy.deepcopy(target)
    return {}


def _is_null_schema(node: Any) -> bool:
    return isinstance(node, dict) and node.get("type") == "null"


def _sanitize_node(
    node: dict[str, Any],
    defs: dict[str, Any],
    seen_refs: frozenset[str],
) -> dict[str, Any]:
    working: dict[str, Any] = copy.deepcopy(node)

    # Inline local $ref if present.
    ref = working.pop("$ref", None)
    if isinstance(ref, str) and ref not in seen_refs:
        resolved = _resolve_ref(ref, defs)
        merged = {**resolved, **working}
        return _sanitize_node(merged, defs, seen_refs | {ref})

    # Strip unsupported keywords.
    for key in _UNSUPPORTED_SCHEMA_KEYS:
        working.pop(key, None)

    # Flatten JSON Schema 2020-12 union type list: ["string", "null"] -> nullable string.
    raw_type = working.get("type")
    if isinstance(raw_type, list):
        non_null_types = [t for t in raw_type if t != "null"]
        has_null = "null" in raw_type
        if len(non_null_types) == 1:
            working["type"] = non_null_types[0]
            if has_null:
                working["nullable"] = True

    # Flatten Pydantic nullable anyOf: [{"type": T}, {"type": "null"}] -> {..., "nullable": True}
    raw_any_of = working.get("anyOf")
    if isinstance(raw_any_of, list):
        non_null_variants: list[dict[str, Any]] = []
        saw_null = False
        for variant in raw_any_of:
            if _is_null_schema(variant):
                saw_null = True
            elif isinstance(variant, dict):
                non_null_variants.append(_sanitize_node(variant, defs, seen_refs))

        if saw_null and len(non_null_variants) == 1:
            working.pop("anyOf", None)
            flattened = {**non_null_variants[0], **working}
            flattened["nullable"] = True
            return _sanitize_node(flattened, defs, seen_refs)
        if len(non_null_variants) == 1 and not saw_null:
            working.pop("anyOf", None)
            flattened = {**non_null_variants[0], **working}
            return _sanitize_node(flattened, defs, seen_refs)

        working["anyOf"] = non_null_variants
        if saw_null:
            working["nullable"] = True

    # Recursively sanitize properties.
    raw_props = working.get("properties")
    if isinstance(raw_props, dict):
        working["properties"] = {
            prop_name: _sanitize_node(prop_schema, defs, seen_refs)
            if isinstance(prop_schema, dict)
            else prop_schema
            for prop_name, prop_schema in raw_props.items()
        }

    # Recursively sanitize array items.
    raw_items = working.get("items")
    if isinstance(raw_items, dict):
        working["items"] = _sanitize_node(raw_items, defs, seen_refs)

    return working


def sanitize_schema_for_gemini(schema: dict[str, Any]) -> dict[str, Any]:
    """Sanitize a Pydantic v2 JSON Schema into a Gemini-compatible OpenAPI 3.0.3 schema.

    - Recursively resolves and inlines ``$defs`` / ``$ref``.
    - Flattens nullable ``anyOf`` unions (``[T, null]``) into ``nullable: true``.
    - Strips unsupported keywords (``additionalProperties``, ``title``, ``default``,
      ``$defs``, ``$schema``).
    """
    defs: dict[str, Any] = {}
    if isinstance(schema.get("$defs"), dict):
        defs.update(schema["$defs"])
    if isinstance(schema.get("definitions"), dict):
        defs.update(schema["definitions"])
    return _sanitize_node(schema, defs, frozenset())


_SKIP_THOUGHT_SIGNATURE = b"skip_thought_signature_validator"


def _decode_signature(value: Any) -> bytes | None:
    if isinstance(value, str) and value:
        return base64.b64decode(value)
    return None


class GeminiProvider(BaseAIProvider):
    """Google Gemini adapter backed by ``google.genai.Client`` async API."""

    provider_id: str = "gemini"
    label: str = "Google Gemini"
    default_model: str = GEMINI_DEFAULT_MODEL
    capabilities: ProviderCapabilities = ProviderCapabilities(
        streaming=True,
        tool_calling=True,
        vision=True,
        max_context_tokens=1_000_000,
    )

    def __init__(
        self,
        secret_store: SecretStore | None = None,
        *,
        api_key: str | None = None,
        client_factory: Callable[[str], Any] | None = None,
    ) -> None:
        self._secret_store = secret_store
        self._api_key = api_key
        self._client_factory: Callable[[str], Any] = (
            client_factory
            if client_factory is not None
            else (lambda key: genai.Client(api_key=key))
        )
        self._client: Any | None = None
        self._client_key: str | None = None

    def model_specs(self) -> list[ModelSpec]:
        return list(_GEMINI_MODEL_SPECS)

    async def _resolve_api_key(self) -> str:
        key: str | None = self._api_key
        if not key and self._secret_store is not None:
            key = await self._secret_store.get_key(self.provider_id)
        if not key or not key.strip():
            raise ProviderError(
                code=ErrorCode.AUTH,
                message="Missing Gemini API key. Configure keyring or CHAMPO_GEMINI_API_KEY.",
                provider=self.provider_id,
                retryable=False,
            )
        return key.strip()

    async def _get_client(self) -> Any:
        key = await self._resolve_api_key()
        if self._client is not None and self._client_key == key:
            return self._client
        if self._client is not None:
            await self.close()
        self._client = self._client_factory(key)
        self._client_key = key
        return self._client

    def _build_contents(
        self, messages: list[Message], system_prompt: str
    ) -> tuple[list[types.Content], str | None]:
        system_parts: list[str] = [system_prompt] if system_prompt else []
        contents: list[types.Content] = []
        pending_tool_parts: list[types.Part] = []

        def _flush_tool_parts() -> None:
            if pending_tool_parts:
                contents.append(types.Content(role="user", parts=list(pending_tool_parts)))
                pending_tool_parts.clear()

        for msg in messages:
            if msg.role is Role.SYSTEM:
                if msg.content:
                    system_parts.append(msg.content)
                continue

            if msg.role is Role.TOOL:
                tr = msg.tool_result
                if tr is not None:
                    pending_tool_parts.append(
                        types.Part.from_function_response(
                            id=tr.call_id,
                            name=tr.name,
                            response={"ok": tr.ok, "result": tr.content},
                        )
                    )
                continue

            _flush_tool_parts()

            if msg.role is Role.USER:
                user_parts: list[types.Part] = []
                rendered_text = msg.rendered_user_text()
                img_atts = msg.image_attachments()
                if rendered_text:
                    user_parts.append(types.Part.from_text(text=rendered_text))
                elif img_atts:
                    user_parts.append(types.Part.from_text(text="Analyze this image."))
                for att in img_atts:
                    raw_path = str(att.get("path") or "").strip()
                    if not raw_path:
                        continue
                    img_path = Path(raw_path)
                    try:
                        if img_path.is_file() and img_path.stat().st_size <= 15 * 1024 * 1024:
                            mime = str(att.get("mime_type") or "image/png").strip() or "image/png"
                            user_parts.append(
                                types.Part.from_bytes(
                                    data=img_path.read_bytes(),
                                    mime_type=mime,
                                )
                            )
                    except OSError:
                        continue
                if not user_parts:
                    user_parts.append(types.Part.from_text(text=msg.content))
                contents.append(types.Content(role="user", parts=user_parts))
            elif msg.role is Role.ASSISTANT:
                parts: list[types.Part] = []
                gemini_meta = msg.provider_metadata.get("gemini")
                msg_sigs: list[bytes] = []
                if isinstance(gemini_meta, Mapping):
                    sigs = gemini_meta.get("thought_signatures")
                    if isinstance(sigs, list):
                        for raw_sig in sigs:
                            decoded = _decode_signature(raw_sig)
                            if decoded is not None:
                                msg_sigs.append(decoded)
                    elif "thought_signature" in gemini_meta:
                        decoded = _decode_signature(gemini_meta.get("thought_signature"))
                        if decoded is not None:
                            msg_sigs.append(decoded)

                if msg.content:
                    if msg_sigs:
                        parts.append(types.Part(text=msg.content, thought_signature=msg_sigs[0]))
                        for extra_sig in msg_sigs[1:]:
                            parts.append(types.Part(thought_signature=extra_sig))
                    else:
                        parts.append(types.Part.from_text(text=msg.content))
                else:
                    for sig_bytes in msg_sigs:
                        parts.append(types.Part(thought_signature=sig_bytes))

                for tc in msg.tool_calls:
                    tc_meta = tc.provider_metadata.get("gemini")
                    tc_sig_bytes: bytes | None = None
                    if isinstance(tc_meta, Mapping):
                        tc_sig_bytes = _decode_signature(tc_meta.get("thought_signature"))
                    fc = types.FunctionCall(id=tc.id, name=tc.name, args=dict(tc.arguments))
                    parts.append(
                        types.Part(
                            function_call=fc,
                            thought_signature=(
                                tc_sig_bytes
                                if tc_sig_bytes is not None
                                else _SKIP_THOUGHT_SIGNATURE
                            ),
                        )
                    )

                if parts:
                    contents.append(types.Content(role="model", parts=parts))

        _flush_tool_parts()
        merged_system = "\n\n".join(system_parts) if system_parts else None
        return contents, merged_system

    def _build_config(
        self,
        *,
        model: str,
        system_instruction: str | None,
        tools: list[ToolDefinition],
        options: GenerationOptions | None,
    ) -> types.GenerateContentConfig:
        spec = self.get_model_spec(model)
        config_kwargs: dict[str, Any] = {}

        if system_instruction:
            config_kwargs["system_instruction"] = system_instruction

        if tools:
            declarations = [
                types.FunctionDeclaration(
                    name=tool.name,
                    description=tool.description,
                    parameters=types.Schema.model_validate(
                        sanitize_schema_for_gemini(tool.parameters_schema)
                    ),
                )
                for tool in tools
            ]
            config_kwargs["tools"] = [types.Tool(function_declarations=declarations)]

        # Gemini 3.5+/4 contract: omit temperature, top_p, top_k when omit_sampling_params is True.
        omit_sampling = spec.omit_sampling_params if spec is not None else True
        if not omit_sampling and options is not None and options.temperature is not None:
            config_kwargs["temperature"] = options.temperature

        # Validate and map thinking_level (never use thinking_budget).
        if options is not None and options.thinking_level is not None:
            if spec is not None and options.thinking_level not in spec.supported_thinking_levels:
                supported = ", ".join(lvl.value for lvl in spec.supported_thinking_levels)
                raise ProviderError(
                    code=ErrorCode.INVALID_REQUEST,
                    message=(
                        f"Thinking level '{options.thinking_level.value}' is not supported by "
                        f"model '{model}' (supported: {supported})."
                    ),
                    provider=self.provider_id,
                    retryable=False,
                )
            config_kwargs["thinking_config"] = types.ThinkingConfig(
                thinking_level=_THINKING_LEVEL_MAP[options.thinking_level]
            )

        return types.GenerateContentConfig(**config_kwargs)

    def _normalize_error(self, exc: Exception) -> ProviderError:
        if isinstance(exc, ProviderError):
            return exc

        if isinstance(exc, genai_errors.APIError):
            status = exc.code if isinstance(exc.code, int) else None
            msg = exc.message or str(exc) or "Gemini API error."
            lower = msg.lower()

            if status in (401, 403):
                return ProviderError(
                    code=ErrorCode.AUTH,
                    message=msg,
                    provider=self.provider_id,
                    retryable=False,
                    status_code=status,
                )
            if status == 429:
                return ProviderError(
                    code=ErrorCode.RATE_LIMIT,
                    message=msg,
                    provider=self.provider_id,
                    retryable=True,
                    status_code=status,
                )
            if status == 400:
                if any(tok in lower for tok in ("schema", "function_declaration", "tool")):
                    code = ErrorCode.TOOL_SCHEMA
                elif ("context" in lower or "token" in lower) and any(
                    tok in lower for tok in ("limit", "exceed", "too long", "maximum")
                ):
                    code = ErrorCode.CONTEXT_LENGTH
                else:
                    code = ErrorCode.BAD_REQUEST
                return ProviderError(
                    code=code,
                    message=msg,
                    provider=self.provider_id,
                    retryable=False,
                    status_code=status,
                )
            if status in (408, 504):
                return ProviderError(
                    code=ErrorCode.TIMEOUT,
                    message=msg,
                    provider=self.provider_id,
                    retryable=True,
                    status_code=status,
                )
            if status is not None and status >= 500:
                return ProviderError(
                    code=ErrorCode.NETWORK,
                    message=msg,
                    provider=self.provider_id,
                    retryable=True,
                    status_code=status,
                )
            return ProviderError(
                code=ErrorCode.UNKNOWN,
                message=msg,
                provider=self.provider_id,
                retryable=False,
                status_code=status,
            )

        if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
            return ProviderError(
                code=ErrorCode.TIMEOUT,
                message=str(exc) or "Gemini request timed out.",
                provider=self.provider_id,
                retryable=True,
            )

        if isinstance(exc, (ConnectionError, OSError, httpx.TransportError, httpx.StreamError)):
            return ProviderError(
                code=ErrorCode.NETWORK,
                message=str(exc) or "Gemini network error.",
                provider=self.provider_id,
                retryable=True,
            )

        return ProviderError(
            code=ErrorCode.UNKNOWN,
            message=str(exc) or "Unexpected Gemini provider error.",
            provider=self.provider_id,
            retryable=False,
        )

    async def stream_turn(
        self,
        *,
        messages: list[Message],
        system_prompt: str,
        model: str,
        tools: list[ToolDefinition],
        options: GenerationOptions | None = None,
    ) -> AsyncIterator[StreamEvent]:
        contents, merged_system = self._build_contents(messages, system_prompt)
        config = self._build_config(
            model=model,
            system_instruction=merged_system,
            tools=tools,
            options=options,
        )
        client = await self._get_client()

        usage = Usage()
        has_tool_calls = False
        raw_finish_reason: Any = None
        non_tool_thought_signatures: list[str] = []

        try:
            stream = await client.aio.models.generate_content_stream(
                model=model,
                contents=contents,
                config=config,
            )
            async for chunk in stream:
                usage_meta = getattr(chunk, "usage_metadata", None)
                if usage_meta is not None:
                    prompt_tokens = getattr(usage_meta, "prompt_token_count", None)
                    completion_tokens = getattr(usage_meta, "candidates_token_count", None)
                    usage = Usage(
                        prompt_tokens=int(prompt_tokens or 0),
                        completion_tokens=int(completion_tokens or 0),
                    )

                candidates = getattr(chunk, "candidates", None) or []
                for candidate in candidates:
                    cand_finish = getattr(candidate, "finish_reason", None)
                    if cand_finish is not None:
                        raw_finish_reason = cand_finish

                    content = getattr(candidate, "content", None)
                    parts = getattr(content, "parts", None) or []
                    for part in parts:
                        raw_sig = getattr(part, "thought_signature", None)
                        sig_b64 = (
                            base64.b64encode(bytes(raw_sig)).decode("ascii")
                            if isinstance(raw_sig, (bytes, bytearray)) and len(raw_sig) > 0
                            else None
                        )

                        if getattr(part, "thought", False):
                            if sig_b64 is not None:
                                non_tool_thought_signatures.append(sig_b64)
                            continue

                        fc = getattr(part, "function_call", None)
                        if fc is not None:
                            has_tool_calls = True
                            call_id = getattr(fc, "id", None) or f"gemini_call_{uuid4().hex[:12]}"
                            raw_args = getattr(fc, "args", None)
                            args: dict[str, Any] = (
                                dict(raw_args) if isinstance(raw_args, Mapping) else {}
                            )
                            tc_meta: dict[str, Any] = (
                                {"gemini": {"thought_signature": sig_b64}}
                                if sig_b64 is not None
                                else {}
                            )
                            yield ToolCallEvent(
                                tool_call=ToolCall(
                                    id=str(call_id),
                                    name=str(getattr(fc, "name", "") or ""),
                                    arguments=args,
                                    provider_metadata=tc_meta,
                                )
                            )
                            continue

                        text = getattr(part, "text", None)
                        if text:
                            if sig_b64 is not None:
                                non_tool_thought_signatures.append(sig_b64)
                            yield TextDeltaEvent(delta=str(text))
                        elif sig_b64 is not None:
                            non_tool_thought_signatures.append(sig_b64)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise self._normalize_error(exc) from exc

        finish_reason: FinishReason
        if has_tool_calls:
            finish_reason = "tool_calls"
        elif raw_finish_reason in (types.FinishReason.MAX_TOKENS, "MAX_TOKENS"):
            finish_reason = "length"
        else:
            finish_reason = "stop"

        turn_meta: dict[str, Any] = (
            {"gemini": {"thought_signatures": non_tool_thought_signatures}}
            if non_tool_thought_signatures
            else {}
        )
        yield TurnCompleteEvent(
            finish_reason=finish_reason,
            usage=usage,
            provider_metadata=turn_meta,
        )

    async def close(self) -> None:
        client = self._client
        self._client = None
        self._client_key = None
        if client is None:
            return
        aio = getattr(client, "aio", None)
        aclose_fn = getattr(aio, "aclose", None) if aio is not None else None
        if callable(aclose_fn):
            result = aclose_fn()
            if inspect.isawaitable(result):
                await result
        close_fn = getattr(client, "close", None)
        if callable(close_fn):
            result = close_fn()
            if inspect.isawaitable(result):
                await result
