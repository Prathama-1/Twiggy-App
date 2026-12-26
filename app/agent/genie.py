"""Genie: Twiggy's own agent. It is just another MCP client of our /mcp endpoint, authenticated as
the signed-in user, so it uses exactly the tools (and guardrails) external assistants get.

One user turn:
  1. Code reads the message: hard constraints (allergens, diet, spend cap) are merged into the
     session state, and a pure "yes" is recognised.
  2. If a preview is pending and the user said "yes", CODE places the order (twice-confirmed above
     Rs 2,000). The model is never given place_order.
  3. If acting would be a guess (fresh chat, no food signal / edit with empty cart), code asks one
     clarifying question.
  4. Otherwise the LLM runs a tool loop. Code injects the session constraints into every tool call
     and records the confirmation id from preview_order (hidden from the model).
"""

import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from mcp import Client
from mcp.client.oauth import BearerAuth
from sqlalchemy import select

from app.agent.constraints import clarifying_question, extract_constraints, is_affirmative, merge
from app.agent.llm import LLMAdapter, ToolCall, make_adapter
from app.agent.prompts import SYSTEM_PROMPT
from app.commerce.guardrails import DIET_LABEL, stricter_diet
from app.config import get_settings
from app.db import session_scope
from app.limits import LLMLimitReached, take_llm_call
from app.models import ChatSession, Dish, Restaurant

log = logging.getLogger("twiggy.genie")

Emit = Callable[[str, dict], Awaitable[None]]

CODE_ONLY_TOOLS = {"place_order"}  # never offered to the model
CART_TOOLS = {"add_to_cart", "update_cart_item", "clear_cart"}
CONSTRAINT_TOOLS = {"search_restaurants", "get_menu", "add_to_cart", "preview_order"}  # accept diet/avoid_allergens
CAP_TOOLS = {"add_to_cart", "update_cart_item", "preview_order"}  # accept max_cart_total
CONFIRMATION_PLACEHOLDER = "(held by Genie: the order is placed only when the user replies yes)"


class McpToolbox:
    """Thin wrapper over the official MCP client, pointed at our own /mcp with the user's token."""

    def __init__(self, url: str, token: str) -> None:
        self._client = Client(url, auth=BearerAuth(token), read_timeout_seconds=30)
        self.tools: list[dict] = []

    async def __aenter__(self) -> "McpToolbox":
        await self._client.__aenter__()
        listed = await self._client.list_tools()
        self.tools = [{"name": t.name, "description": t.description or "", "input_schema": t.input_schema}
                      for t in listed.tools]
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self._client.__aexit__(*exc)

    async def call(self, name: str, args: dict) -> tuple[dict, bool]:
        result = await self._client.call_tool(name, args)
        data = result.structured_content
        if not isinstance(data, dict):
            text = "".join(getattr(c, "text", "") for c in result.content)
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                data = {"error": {"code": "TOOL_ERROR", "message": text[:300]}} if result.is_error else {"text": text}
        return data, bool(result.is_error)


@dataclass
class TurnStats:
    llm_calls: int = 0
    tool_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


# --- Code gates ------------------------------------------------------------------------------


def enforce_constraints(name: str, args: dict, constraints: dict) -> dict:
    """Inject the session's hard constraints into a tool call, whatever the model passed.
    Only ever tightens: allergens are unioned, diet takes the stricter, the cap takes the lower."""
    args = dict(args)
    if name in CONSTRAINT_TOOLS:
        named = args.get("avoid_allergens") or []
        extra = sorted(set([named] if isinstance(named, str) else named) | set(constraints.get("avoid_allergens") or []))
        if extra:
            args["avoid_allergens"] = extra
        if constraints.get("diet") or args.get("diet"):
            args["diet"] = stricter_diet(args.get("diet"), constraints.get("diet"))
    if name in CAP_TOOLS and constraints.get("max_total"):
        cap = constraints["max_total"]
        args["max_cart_total"] = min(args.get("max_cart_total") or cap, cap)
    return args


def summarize(name: str, data: dict, is_error: bool) -> str:
    """One-line, human-readable result for the visible tool-call trace."""
    if is_error:
        err = data.get("error", {})
        return f"{err.get('code', 'ERROR')}: {err.get('message', '')[:140]}"
    if name == "search_restaurants":
        hidden = sum((data.get("hidden_for_your_profile") or {}).values())
        names = ", ".join(r["name"] for r in data.get("restaurants", [])[:3])
        return f"{data.get('count', 0)} restaurant(s){': ' + names if names else ''}" + (f" · {hidden} dish(es) hidden for profile" if hidden else "")
    if name == "get_menu":
        r = data.get("restaurant", {})
        return f"{r.get('name')}: {data.get('allowed_count')} allowed, {data.get('blocked_count')} blocked for profile"
    if name in CART_TOOLS or name == "view_cart":
        return f"cart: {data.get('item_count', 0)} item(s), Rs {data.get('total', 0)}"
    if name == "preview_order":
        c = data.get("cart", {})
        return f"preview: Rs {c.get('total')} · ETA {c.get('eta_minutes')} min" + (" · needs double confirmation" if data.get("requires_high_value_confirmation") else "")
    if name in ("place_order", "track_order", "cancel_order"):
        return f"{data.get('order_id')}: {data.get('status')}"
    if name == "get_profile":
        return f"{data.get('diet')} · allergens: {', '.join(data.get('allergens') or []) or 'none'}"
    return "ok"


def context_block(profile: dict, cart: dict, constraints: dict) -> str:
    """Fresh facts for the model each turn, in a tagged block before the user's message."""
    allergens = ", ".join(a.replace("_", " ") for a in profile.get("allergens", [])) or "none"
    addr = (profile.get("default_address") or {}).get("line1", "")
    lines = ["<genie_context>",
             f"User: {profile.get('name') or 'user'}; diet {DIET_LABEL.get(profile.get('diet', ''), profile.get('diet'))} (enforced); "
             f"allergens: {allergens} (enforced); default budget Rs {profile.get('default_budget')} (soft); "
             f"city {profile.get('city')}; delivers to {addr}."]
    limits = []
    extra = sorted(set(constraints.get("avoid_allergens") or []) - set(profile.get("allergens") or []))
    if extra:
        limits.append(f"also avoid {', '.join(extra)} (enforced)")
    if constraints.get("diet") and constraints["diet"] != profile.get("diet"):
        limits.append(f"diet {constraints['diet']} for this chat (enforced)")
    if constraints.get("max_total"):
        limits.append(f"cart total at most Rs {constraints['max_total']} (enforced)")
    if constraints.get("max_eta_minutes"):
        limits.append(f"wants delivery within {constraints['max_eta_minutes']} min (pass max_eta_minutes)")
    if constraints.get("min_spice") is not None:
        limits.append(f"wants spicy (min_spice={constraints['min_spice']})")
    if constraints.get("max_spice") is not None:
        limits.append(f"wants mild (max_spice={constraints['max_spice']})")
    lines.append("This chat: " + ("; ".join(limits) if limits else "no extra limits stated") + ".")
    if cart.get("items"):
        items = ", ".join(f"{i['quantity']}x {i['name']} ({i['dish_id']}, spice {i['spice_level']}, Rs {i['unit_price']})" for i in cart["items"])
        lines.append(f"Cart from {cart.get('restaurant_name')} ({cart.get('restaurant_id')}): {items}; total Rs {cart.get('total')}; ETA {cart.get('eta_minutes')} min.")
    else:
        lines.append("Cart: empty.")
        if constraints.get("wanted"):  # models forget the number, or the dish, once the first choice isn't available
            lines.append(f"Asked for: {constraints['wanted']}. If you offer something else instead, keep that number of portions and "
                         "pick the closest dish (search the main words one by one), unless the user has since changed the request.")
    usual = [u for u in profile.get("usual", []) if u.get("still_allowed")]
    if usual:
        lines.append("Usual orders: " + "; ".join(f"{u['dish_name']} ({u['dish_id']}) from {u['restaurant_name']} ({u['restaurant_id']}), {u['times_ordered']}x" for u in usual))
    lines.append("</genie_context>")
    return "\n".join(lines)


# "Reply **yes** to place the order", "say yes", "yes reply karein": Genie is asking for the final go-ahead.
_ASKS_FOR_YES = re.compile(r"\b(?:reply|say|type|respond|answer)\b[^.\n]{0,15}\byes\b"
                           r"|\byes\b\W{0,4}(?:to (?:place|confirm|order)|reply|bol|likh|kar)", re.I)

_lexicon: set[str] | None = None


async def food_lexicon() -> set[str]:
    """Every word that appears in a dish name or cuisine: the 'food signal' for ask-vs-act."""
    global _lexicon
    if _lexicon is None:
        async with session_scope() as db:
            names = (await db.execute(select(Dish.name))).scalars().all()
            cuisines = (await db.execute(select(Restaurant.cuisine).distinct())).scalars().all()
        words = set()
        for text in [*names, *cuisines]:
            words |= {w for w in re.findall(r"[a-z]+", text.lower()) if len(w) > 2}
        _lexicon = words - {"regular", "large", "combo", "special", "the", "and"}
    return _lexicon


# --- The turn ----------------------------------------------------------------------------------


class Turn:
    def __init__(self, adapter: LLMAdapter | None, mcp: McpToolbox, transcript: list, state: dict, emit: Emit, client: str) -> None:
        self.client = client  # the caller's address, for the LLM limits
        self.adapter, self.mcp, self.transcript, self.state, self.emit = adapter, mcp, transcript, state, emit
        self.stats = TurnStats()
        self.reply: list[str] = []
        self.trace: list[dict] = []
        self.preview: dict | None = None
        self.order: dict | None = None

    async def say(self, text: str) -> None:
        self.reply.append(text)
        await self.emit("text", {"delta": text})

    async def tool(self, name: str, args: dict, *, by: str = "model", call_id: str = "") -> tuple[dict, bool]:
        """Run one MCP tool call with tracing; also updates Genie's state from the result."""
        shown_args = {k: (CONFIRMATION_PLACEHOLDER if k == "confirmation_id" else v) for k, v in args.items()}
        await self.emit("tool_call", {"id": call_id, "name": name, "args": shown_args, "by": by})
        started = time.perf_counter()
        data, is_error = await self.mcp.call(name, args)
        self.stats.tool_calls += 1
        entry = {"id": call_id, "name": name, "args": shown_args, "ok": not is_error, "by": by,
                 "summary": summarize(name, data, is_error), "ms": round((time.perf_counter() - started) * 1000)}
        self.trace.append(entry)
        await self.emit("tool_result", entry)
        if is_error:
            code = data.get("error", {}).get("code", "")
            if code.endswith("_VIOLATION") or code in ("ITEM_NOT_ALLOWED", "BUDGET_LIMIT_EXCEEDED"):
                await self.emit("guardrail", {"code": code, "message": data["error"].get("message", "")})
            return data, True
        if name in CART_TOOLS:
            self.state["pending"] = None  # the cart changed: any earlier preview no longer applies
            await self.emit("cart", data)
        elif name == "preview_order":
            self.state["pending"] = {"confirmation_id": data["confirmation_id"], "total": data["cart"]["total"]}
            self.preview = {k: v for k, v in data.items() if k != "confirmation_id"}
            await self.emit("preview", self.preview)
            await self.emit("cart", data["cart"])
        elif name in ("place_order", "track_order", "cancel_order"):
            self.order = data
            await self.emit("order", data)
        return data, False

    def remember(self, user_text: str, reply: str) -> None:
        """Record a turn that code answered (no LLM call) so the model sees it next time."""
        if self.adapter:
            self.adapter.add_user(self.transcript, user_text)
            self.adapter.add_assistant_text(self.transcript, reply)

    async def place_confirmed(self, user_text: str) -> None:
        """The ONLY code path that calls place_order: a pending preview + the user's explicit yes."""
        pending = self.state["pending"]
        data, is_error = await self.tool("place_order", {"confirmation_id": pending["confirmation_id"]},
                                         by="genie-code", call_id="code-place")
        second_id = data.get("error", {}).get("details", {}).get("second_confirmation_id") if is_error else None
        if second_id:  # above the threshold: the server placed nothing and wants a second yes
            self.state["pending"] = {**pending, "confirmation_id": second_id}
            text = (f"Just to double-check: this order is Rs {pending['total']:,}, above the Rs "
                    f"{get_settings().high_value_threshold:,} safety limit. Reply **yes** once more to place it, "
                    "or tell me what to change.")
            await self.say(text)
            self.remember(user_text, text)
            return
        self.state["pending"] = None
        if not is_error:
            self.state["last_order_id"] = data["order_id"]
            # That request is done: its spend/time/spice limits and number of portions end here. Diet and allergens stay for the chat.
            c = self.state.get("constraints", {})
            self.state["constraints"] = {k: c[k] for k in ("avoid_allergens", "diet") if c.get(k)}
            cart, _ = await self.mcp.call("view_cart", {})
            await self.emit("cart", cart)
            text = (f"Done! Order **{data['order_id']}** is placed with {data['restaurant_name']}: Rs {data['total']:,}, "
                    f"arriving in about {data['eta_minutes']} min at {data['delivery_address']['line1']}. "
                    "I'll show live status updates here.")
        else:
            err = data.get("error", {})
            if err.get("code") in ("CART_CHANGED", "CONFIRMATION_EXPIRED", "CONFIRMATION_SUPERSEDED", "CONFIRMATION_USED"):
                fresh, failed = await self.tool("preview_order", self._constraint_args("preview_order"),
                                                by="genie-code", call_id="code-repreview")
                text = (f"Nothing was ordered: the preview was out of date. Here's the current cart, Rs {fresh['cart']['total']:,}. "
                        "Reply **yes** to place it." if not failed else f"I couldn't place the order: {err.get('message')}")
            else:
                text = f"I couldn't place the order: {err.get('message', 'unknown error')}"
        await self.say(text)
        self.remember(user_text, text)

    def _constraint_args(self, name: str) -> dict:
        return enforce_constraints(name, {}, self.state.get("constraints", {}))

    async def run(self, message: str) -> None:
        settings = get_settings()
        self.state["constraints"] = merge(self.state.get("constraints", {}), extract_constraints(message))

        # 1-2. A pending preview + an explicit yes: code places the order (above Rs 2,000 the server asks for a second yes).
        pending = self.state.get("pending")
        if pending:
            if is_affirmative(message):
                await self.place_confirmed(message)
                return
            self.state["pending"] = None  # anything but a clear yes withdraws the confirmation

        profile, _ = await self.mcp.call("get_profile", {})
        cart, _ = await self.mcp.call("view_cart", {})

        # 3. Ask vs act (deterministic part).
        allergens = ", ".join(a.replace("_", " ") for a in profile.get("allergens", []))
        hint = f"(I'll keep it {DIET_LABEL.get(profile.get('diet', ''), 'safe')}{' and ' + allergens + '-free' if allergens else ''}.)"
        question = clarifying_question(message, has_history=bool(self.transcript), cart_items=cart.get("item_count", 0),
                                       lexicon=await food_lexicon(), profile_hint=hint)
        if question:
            await self.say(question)
            self.remember(message, question)
            return

        if self.adapter is None:
            text = ("Genie's language model isn't configured on this server yet (set ANTHROPIC_API_KEY or LLM_API_KEY). "
                    "The Twiggy MCP server and REST API work without it.")
            await self.say(text)
            return

        # 4. The LLM tool loop.
        self.adapter.add_user(self.transcript, context_block(profile, cart, self.state["constraints"]) + "\n\n" + message)
        tools = [t for t in self.mcp.tools if t["name"] not in CODE_ONLY_TOOLS]
        tool_names = {t["name"] for t in tools}
        need_break = False

        async def on_text(delta: str) -> None:
            nonlocal need_break
            if need_break and self.reply and not self.reply[-1].endswith("\n"):
                await self.say("\n\n")
            need_break = False
            await self.say(delta)

        for _ in range(settings.agent_max_steps):
            take_llm_call(self.client)
            step = await self.adapter.step(SYSTEM_PROMPT, self.transcript, tools, on_text)
            self.stats.llm_calls += 1
            self.stats.input_tokens += step.input_tokens
            self.stats.output_tokens += step.output_tokens
            if not step.tool_calls:
                await self._back_yes_with_preview()
                return
            need_break = True
            results: list[tuple[ToolCall, str, bool]] = []
            for call in step.tool_calls:
                if call.name not in tool_names:  # includes place_order: the model cannot order
                    data = {"error": {"code": "NOT_ALLOWED", "message": (
                        "Orders are placed by Genie's code only after the user replies yes to a preview. "
                        "Call preview_order and ask the user to reply yes.") if call.name in CODE_ONLY_TOOLS
                        else f"Unknown tool {call.name}."}}
                    await self.emit("guardrail", {"code": "NOT_ALLOWED", "message": f"Blocked model call to {call.name}."})
                    results.append((call, json.dumps(data), True))
                    continue
                if "__invalid_json__" in call.arguments:  # truncated/garbled arguments: never run with defaults
                    data = {"error": {"code": "INVALID_ARGUMENTS",
                                      "message": "The tool arguments were not valid JSON. Call the tool again with valid arguments."}}
                    results.append((call, json.dumps(data), True))
                    continue
                if call.name == "preview_order" and self.preview and self.state.get("pending"):
                    # Already previewed in this turn and the cart hasn't changed since: don't show it twice.
                    data = {"note": "This cart is already previewed and shown to the user. Present it and ask for yes.",
                            "cart": self.preview["cart"]}
                    results.append((call, json.dumps(data, ensure_ascii=False), False))
                    continue
                data, is_error = await self.tool(call.name, enforce_constraints(call.name, call.arguments,
                                                 self.state["constraints"]), call_id=call.id)
                if call.name == "preview_order" and not is_error:
                    data = {**data, "confirmation_id": CONFIRMATION_PLACEHOLDER}
                    data["code_checks"] = self._preview_checks(data)
                results.append((call, json.dumps(data, separators=(",", ":"), ensure_ascii=False)[:15000], is_error))
            self.adapter.add_tool_results(self.transcript, results)

        text = "\n\n(I hit my step limit for this message. Tell me how you'd like to continue.)"
        await self.say(text)
        self.adapter.add_assistant_text(self.transcript, text.strip())

    async def _back_yes_with_preview(self) -> None:
        """If the model asked for a "yes" with no preview pending (e.g. after a refused edit, which withdrew the
        earlier one), preview the cart now. Otherwise the user's "yes" would have nothing to confirm."""
        if self.state.get("pending") or not _ASKS_FOR_YES.search("".join(self.reply)):
            return
        cart, is_error = await self.mcp.call("view_cart", {})
        if not is_error and cart.get("items"):
            data, refused = await self.tool("preview_order", self._constraint_args("preview_order"), by="genie-code", call_id="code-preview")
            if refused:  # so a "yes" would order nothing: say why
                await self.say(f"\n\nActually, this can't be ordered yet: {data.get('error', {}).get('message', 'the preview failed')}")

    def _preview_checks(self, preview: dict) -> list[str]:
        """Facts code verified about the previewed cart, so the model reports them honestly."""
        c = self.state.get("constraints", {})
        cart = preview["cart"]
        notes = []
        if c.get("max_eta_minutes") and (cart.get("eta_minutes") or 0) > c["max_eta_minutes"]:
            notes.append(f"ETA {cart['eta_minutes']} min is above the {c['max_eta_minutes']} min the user asked for: say so.")
        if cart.get("over_budget"):
            notes.append(f"Total is above the user's default budget of Rs {cart.get('budget')}: mention it.")
        if preview.get("requires_high_value_confirmation"):
            notes.append("Above Rs 2,000: the user will be asked to confirm twice.")
        return notes


def root_cause(exc: BaseException) -> BaseException:
    """The MCP client's task group wraps errors raised inside it (e.g. the LLM's 429) in ExceptionGroups."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return exc


async def run_turn(*, user_id: str, token: str, session_id: str | None, message: str, emit: Emit, mcp_url: str,
                   client: str) -> None:
    settings = get_settings()
    adapter = make_adapter(settings)
    provider_key = (f"{adapter.provider}:{adapter.model}" if adapter else "none")[:120]
    started = time.perf_counter()

    async with session_scope() as db:
        chat = await db.get(ChatSession, session_id) if session_id else None
        if chat is None or chat.user_id != user_id:  # never resume another user's session
            chat = ChatSession(user_id=user_id, provider=provider_key, transcript=[], state={}, display=[])
            db.add(chat)
            await db.flush()
        if chat.provider != provider_key:  # transcript formats differ per provider: start a fresh one
            chat.transcript, chat.provider = [], provider_key
        chat_id, transcript, state, display = chat.id, list(chat.transcript), dict(chat.state), list(chat.display)
    await emit("session", {"session_id": chat_id})

    turn: Turn | None = None
    turn_start = len(transcript)
    try:
        async with McpToolbox(mcp_url, token) as mcp:
            turn = Turn(adapter, mcp, transcript, state, emit, client)
            await turn.run(message)
    except Exception as exc:  # keep the chat usable; details stay in the server log
        cause = root_cause(exc)
        if isinstance(cause, LLMLimitReached):
            log.warning("Genie turn stopped: %s", cause)
        else:
            log.exception("Genie turn failed")
        # Drop this turn's partial transcript (e.g. a tool call without its result), which the LLM APIs
        # would reject on every later message. The cart/order state lives in the DB and is re-read anyway.
        del transcript[turn_start:]
        name = type(cause).__name__
        daily = isinstance(cause, LLMLimitReached) and cause.daily
        rate_limited = "RateLimit" in name or (isinstance(cause, LLMLimitReached) and not daily)
        text = ("Genie has used up its AI budget for today. You can still order from your own AI assistant: see "
                "\"Connect an AI assistant\" at the top." if daily
                else "I'm getting too many requests right now. Please try again in about a minute." if rate_limited
                else "Sorry, something went wrong on my side. Please try again.")
        if turn:
            await turn.say(text)
        else:
            await emit("text", {"delta": text})
        await emit("error", {"message": "daily_limit" if daily else "rate_limited" if rate_limited else name})

    reply = "".join(turn.reply) if turn else ""
    display.append({"role": "user", "text": message})
    display.append({"role": "assistant", "text": reply, "trace": turn.trace if turn else [],
                    "preview": turn.preview if turn else None, "order": turn.order if turn else None})
    async with session_scope() as db:
        chat = await db.get(ChatSession, chat_id)
        if chat is not None:
            chat.transcript, chat.state, chat.display = transcript, state, display[-80:]
    stats = turn.stats if turn else TurnStats()
    await emit("done", {"latency_ms": round((time.perf_counter() - started) * 1000), "llm_calls": stats.llm_calls,
                        "tool_calls": stats.tool_calls, "input_tokens": stats.input_tokens,
                        "output_tokens": stats.output_tokens, "model": provider_key})
