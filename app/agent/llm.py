"""LLM adapters. Each keeps the transcript in its provider's native format (so nothing is lost,
e.g. Claude thinking blocks) behind one small interface the Genie loop uses:

    add_user(transcript, text)            add_assistant_text(transcript, text)
    await step(system, transcript, tools, on_text) -> StepResult   (appends the assistant turn)
    add_tool_results(transcript, [(call, result_text, is_error), ...])

AnthropicAdapter uses the official Anthropic SDK. OpenAICompatAdapter talks to any
OpenAI-compatible endpoint (Gemini, Groq, OpenRouter) for free-tier testing.
"""

import json
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from app.config import Settings

OnText = Callable[[str], Awaitable[None]]

# USD per 1M tokens (input, output), for the eval report's cost column only.
PRICES: dict[str, tuple[float, float]] = {
    "claude-opus-5-5": (4.00, 20.00), "claude-sonnet-5-5": (2.00, 10.00), "claude-haiku-5-5": (0.10, 0.50),
    "claude-haiku-4-5": (1.00, 5.00), "gemini-3.5-flash-lite": (0.30, 2.50), "gemini-2.5-flash-lite": (0.10, 0.40),
    "openai/gpt-oss-120b": (0.15, 0.60), "llama-3.3-70b-versatile": (0.59, 0.79),
}


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class StepResult:
    text: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    stop_reason: str = ""


class LLMAdapter(Protocol):
    provider: str
    model: str

    def add_user(self, transcript: list, text: str) -> None: ...
    def add_assistant_text(self, transcript: list, text: str) -> None: ...
    async def step(self, system: str, transcript: list, tools: list[dict], on_text: OnText) -> StepResult: ...
    def add_tool_results(self, transcript: list, results: list[tuple[ToolCall, str, bool]]) -> None: ...


def price_for(settings: Settings, model: str) -> tuple[float, float]:
    if settings.llm_price_input_per_m is not None and settings.llm_price_output_per_m is not None:
        return settings.llm_price_input_per_m, settings.llm_price_output_per_m
    return PRICES.get(model, (0.0, 0.0))


# --- Claude (official Anthropic SDK) ------------------------------------------------------

def _anthropic_block(block: Any) -> dict:
    """Serialise a response content block so it can be stored as JSON and sent back unchanged."""
    t = block.type
    if t == "text":
        return {"type": "text", "text": block.text}
    if t == "tool_use":
        return {"type": "tool_use", "id": block.id, "name": block.name, "input": block.input}
    if t == "thinking":
        return {"type": "thinking", "thinking": block.thinking, "signature": block.signature}
    if t == "redacted_thinking":
        return {"type": "redacted_thinking", "data": block.data}
    return block.model_dump(mode="json", exclude_none=True)  # e.g. fallback blocks: echo back as-is


class AnthropicAdapter:
    provider = "anthropic"

    def __init__(self, settings: Settings) -> None:
        import anthropic

        self.model = settings.anthropic_model
        self.effort = settings.anthropic_effort
        self.client = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key)

    def add_user(self, transcript: list, text: str) -> None:
        transcript.append({"role": "user", "content": text})

    def add_assistant_text(self, transcript: list, text: str) -> None:
        transcript.append({"role": "assistant", "content": [{"type": "text", "text": text}]})

    async def step(self, system: str, transcript: list, tools: list[dict], on_text: OnText) -> StepResult:
        kwargs: dict[str, Any] = dict(
            model=self.model, max_tokens=16000, system=system, messages=transcript,
            tools=[{"name": t["name"], "description": t["description"], "input_schema": t["input_schema"],
                    "eager_input_streaming": True} for t in tools],
            output_config={"effort": self.effort},
            cache_control={"type": "ephemeral"},  # system prompt + tools are identical across turns
            # Server-side refusal fallback: if a safety classifier declines, the API re-runs the request on
            # the model's default fallback. On models without fallback support this is a no-op.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        async with self.client.beta.messages.stream(**kwargs) as stream:
            async for event in stream:
                if event.type == "text":
                    await on_text(event.text)
            msg = await stream.get_final_message()

        transcript.append({"role": "assistant", "content": [_anthropic_block(b) for b in msg.content]})
        text = "".join(b.text for b in msg.content if b.type == "text")
        calls: list[ToolCall] = []
        if msg.stop_reason not in ("refusal", "max_tokens"):  # never run a truncated / refused tool call
            calls = [ToolCall(b.id, b.name, b.input if isinstance(b.input, dict) else {})
                     for b in msg.content if b.type == "tool_use"]
        if msg.stop_reason == "refusal" and not text:
            text = "Sorry, I can't help with that request."
            await on_text(text)
        usage = msg.usage
        input_tokens = (usage.input_tokens or 0) + (getattr(usage, "cache_read_input_tokens", 0) or 0) \
            + (getattr(usage, "cache_creation_input_tokens", 0) or 0)
        return StepResult(text=text, tool_calls=calls, input_tokens=input_tokens,
                          output_tokens=usage.output_tokens or 0, stop_reason=msg.stop_reason or "")

    def add_tool_results(self, transcript: list, results: list[tuple[ToolCall, str, bool]]) -> None:
        # All results for one assistant turn go back in a single user message.
        if not results:
            return
        transcript.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": call.id, "content": text, "is_error": is_error}
            for call, text, is_error in results
        ]})


# --- OpenAI-compatible (Gemini / Groq / OpenRouter) ---------------------------------------

_KEEP_SCHEMA_KEYS = {"type", "properties", "required", "items", "enum", "description", "minimum", "maximum",
                     "maxLength", "minLength"}


def simplify_schema(schema: Any) -> Any:
    """Some OpenAI-compatible endpoints (notably Gemini's) reject JSON-Schema features like anyOf/null,
    $defs, titles or additionalProperties. Collapse Optional[X] to X and keep a safe subset of keys."""
    if isinstance(schema, list):
        return [simplify_schema(s) for s in schema]
    if not isinstance(schema, dict):
        return schema
    if "anyOf" in schema:
        options = [s for s in schema["anyOf"] if s.get("type") != "null"]
        merged = {**(options[0] if options else {}), **{k: v for k, v in schema.items() if k != "anyOf"}}
        return simplify_schema(merged)
    out: dict[str, Any] = {}
    for k, v in schema.items():
        if k not in _KEEP_SCHEMA_KEYS:
            continue
        if k == "properties":
            out[k] = {name: simplify_schema(p) for name, p in v.items()}
        elif k == "items":
            out[k] = simplify_schema(v)
        else:
            out[k] = v
    if out.get("type") == "object":
        out.setdefault("properties", {})
    return out


class OpenAICompatAdapter:
    provider = "openai_compat"

    def __init__(self, settings: Settings) -> None:
        from openai import AsyncOpenAI

        self.model = settings.llm_model
        self.client = AsyncOpenAI(base_url=settings.llm_base_url, api_key=settings.llm_api_key)

    def add_user(self, transcript: list, text: str) -> None:
        transcript.append({"role": "user", "content": text})

    def add_assistant_text(self, transcript: list, text: str) -> None:
        transcript.append({"role": "assistant", "content": text})

    async def step(self, system: str, transcript: list, tools: list[dict], on_text: OnText) -> StepResult:
        stream = await self.client.chat.completions.create(
            model=self.model,
            messages=[{"role": "system", "content": system}, *transcript],
            tools=[{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                                      "parameters": simplify_schema(t["input_schema"])}} for t in tools],
            stream=True,
            stream_options={"include_usage": True},
            temperature=0.2,
        )
        text_parts: list[str] = []
        slots: dict[int, dict[str, Any]] = {}
        usage = None
        finish = ""
        async for chunk in stream:
            if chunk.usage:
                usage = chunk.usage
            if not chunk.choices:
                continue
            choice = chunk.choices[0]
            finish = choice.finish_reason or finish
            delta = choice.delta
            if delta.content:
                text_parts.append(delta.content)
                await on_text(delta.content)
            for tc in delta.tool_calls or []:
                index = tc.index if tc.index is not None else len(slots)
                slot = slots.setdefault(index, {"id": "", "name": "", "args": "", "extra": {}})
                slot["id"] = tc.id or slot["id"]
                if tc.function and tc.function.name:
                    slot["name"] = tc.function.name if not slot["name"] else slot["name"]
                if tc.function and tc.function.arguments:
                    slot["args"] += tc.function.arguments
                # Gemini returns a thought signature that must be sent back with the call.
                extra = getattr(tc, "model_extra", None) or {}
                if "extra_content" in extra:
                    slot["extra"]["extra_content"] = extra["extra_content"]

        calls: list[ToolCall] = []
        wire_calls: list[dict] = []
        for _, slot in sorted(slots.items()):
            call_id = slot["id"] or "call_" + secrets.token_hex(6)
            try:
                args = json.loads(slot["args"] or "{}")
            except json.JSONDecodeError:
                args = {"__invalid_json__": slot["args"][:200]}
            calls.append(ToolCall(call_id, slot["name"], args if isinstance(args, dict) else {}))
            wire_calls.append({"id": call_id, "type": "function",
                               "function": {"name": slot["name"], "arguments": slot["args"] or "{}"}, **slot["extra"]})
        text = "".join(text_parts)
        msg: dict[str, Any] = {"role": "assistant", "content": text or None}
        if wire_calls:
            msg["tool_calls"] = wire_calls
        transcript.append(msg)
        return StepResult(text=text, tool_calls=calls, stop_reason=finish,
                          input_tokens=getattr(usage, "prompt_tokens", 0) or 0,
                          output_tokens=getattr(usage, "completion_tokens", 0) or 0)

    def add_tool_results(self, transcript: list, results: list[tuple[ToolCall, str, bool]]) -> None:
        for call, text, _ in results:
            transcript.append({"role": "tool", "tool_call_id": call.id, "content": text})


def _resolve_provider(settings: Settings) -> str:
    provider = settings.llm_provider
    if provider == "auto":
        provider = "anthropic" if settings.anthropic_api_key else "openai_compat" if settings.llm_api_key else "none"
    if provider == "anthropic" and settings.anthropic_api_key:
        return "anthropic"
    if provider == "openai_compat" and settings.llm_api_key:
        return "openai_compat"
    return "none"


def llm_label(settings: Settings) -> str:
    """e.g. 'anthropic:claude-opus-5-5', or 'none' when no key is configured (never includes secrets)."""
    provider = _resolve_provider(settings)
    model = {"anthropic": settings.anthropic_model, "openai_compat": settings.llm_model}.get(provider)
    return f"{provider}:{model}" if model else "none"


def make_adapter(settings: Settings) -> LLMAdapter | None:
    provider = _resolve_provider(settings)
    if provider == "anthropic":
        return AnthropicAdapter(settings)
    if provider == "openai_compat":
        return OpenAICompatAdapter(settings)
    return None
