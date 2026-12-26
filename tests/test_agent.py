"""Genie's code gates, proven with a scripted fake LLM (no API key needed). The fake "model" is
deliberately badly behaved: it tries to place orders itself and to add unsafe dishes."""

import json

import pytest

from app.agent import genie
from app.agent.llm import StepResult, ToolCall
from tests.conftest import auth, sql


class ScriptedModel:
    """Plays a fixed list of steps. A step is a string (final text) or a list of (tool, args) calls.
    Set fail_on_results=True to make the next add_tool_results() crash (a mid-turn failure)."""

    provider, model = "fake", "scripted"

    def __init__(self, steps: list) -> None:
        self.steps = list(steps)
        self.offered_tools: list[set[str]] = []
        self.tool_results: list[tuple[str, dict, bool]] = []
        self.fail_on_results = False

    def add_user(self, transcript, text):
        transcript.append({"role": "user", "content": text})

    def add_assistant_text(self, transcript, text):
        transcript.append({"role": "assistant", "content": text})

    async def step(self, system, transcript, tools, on_text):
        self.offered_tools.append({t["name"] for t in tools})
        step = self.steps.pop(0) if self.steps else "(script exhausted)"
        if isinstance(step, str):
            await on_text(step)
            transcript.append({"role": "assistant", "content": step})
            return StepResult(text=step, input_tokens=100, output_tokens=20)
        calls = [ToolCall(id=f"call_{i}", name=n, arguments=a) for i, (n, a) in enumerate(step)]
        transcript.append({"role": "assistant", "tool_calls": [[c.id, c.name, c.arguments] for c in calls]})
        return StepResult(text="", tool_calls=calls, input_tokens=100, output_tokens=20)

    def add_tool_results(self, transcript, results):
        if self.fail_on_results:
            self.fail_on_results = False
            raise RuntimeError("simulated failure after a tool call")
        for call, text, is_error in results:
            self.tool_results.append((call.name, json.loads(text), is_error))
            transcript.append({"role": "tool", "id": call.id, "content": text})


@pytest.fixture
def model(monkeypatch):
    holder = {}

    def install(steps):
        holder["m"] = ScriptedModel(steps)
        return holder["m"]

    monkeypatch.setattr(genie, "make_adapter", lambda settings: holder.get("m"))
    return install


class Reply:
    def __init__(self, events):
        self.events = events
        self.text = "".join(d["delta"] for e, d in events if e == "text")
        self.session_id = next(d["session_id"] for e, d in events if e == "session")
        self.done = next(d for e, d in events if e == "done")

    def of(self, kind):
        return [d for e, d in self.events if e == kind]


@pytest.fixture
def chat(http):
    def send(token, message, session_id=None, allow_error=False) -> Reply:
        events, event = [], None
        with http.stream("POST", "/api/chat", json={"message": message, "session_id": session_id}, headers=auth(token)) as r:
            assert r.status_code == 200
            for line in r.iter_lines():
                if line.startswith("event: "):
                    event = line[7:]
                elif line.startswith("data: "):
                    events.append((event, json.loads(line[6:])))
        assert allow_error or not [d for e, d in events if e == "error"], events
        return Reply(events)

    return send


def orders(http, token):
    return http.get("/api/orders", headers=auth(token)).json()["orders"]


def test_model_cannot_place_orders_and_yes_is_handled_by_code(http, make_user, model, chat):
    token = make_user("veg", [], "Bengaluru", 1000)
    m = model([
        [("add_to_cart", {"dish_id": "D0001"})],
        [("place_order", {"confirmation_id": "cnf_guess"}), ("delete_everything", {})],
        [("preview_order", {})],
        "Mysore Masala Dosa from R001, Rs 343. Reply yes to place it.",
    ])
    r1 = chat(token, "a mysore masala dosa from R001 please")
    assert all("place_order" not in offered for offered in m.offered_tools)
    blocked = [res for name, res, err in m.tool_results if name in ("place_order", "delete_everything")]
    assert [b["error"]["code"] for b in blocked] == ["NOT_ALLOWED", "NOT_ALLOWED"]
    assert len(r1.of("preview")) == 1
    assert "cnf_" not in json.dumps(r1.events) and "cnf_" not in json.dumps(m.tool_results)  # id never leaves code
    assert orders(http, token) == []

    r2 = chat(token, "yes", r1.session_id)
    assert r2.done["llm_calls"] == 0 and r2.of("order")[0]["status"] in ("PLACED", "ACCEPTED")
    placer = [t for t in r2.of("tool_result") if t["name"] == "place_order"]
    assert placer and placer[0]["by"] == "genie-code"
    assert len(orders(http, token)) == 1


def test_anything_but_a_clear_yes_withdraws_the_preview(http, make_user, model, chat):
    token = make_user("veg", [], "Bengaluru", 1000)
    model([
        [("add_to_cart", {"dish_id": "D0001"})], [("preview_order", {})], "Reply yes to order.",
        "Sure, what should I change?",
        "There's nothing waiting for confirmation. Shall I preview your cart again?",
    ])
    r1 = chat(token, "mysore masala dosa from R001")
    chat(token, "yes but make it two", r1.session_id)
    r3 = chat(token, "yes", r1.session_id)
    assert r3.done["llm_calls"] == 1 and not r3.of("order")
    assert orders(http, token) == []


def test_a_request_for_yes_always_has_a_preview_behind_it(http, make_user, model, chat):
    # Found with a real model: a refused edit withdrew the preview, Genie still said "Reply yes", and the yes did nothing.
    token = make_user("veg", [], "Bengaluru", 1000)
    model([
        [("add_to_cart", {"dish_id": "D0001"})], [("preview_order", {})], "Reply **yes** to place the order.",
        [("update_cart_item", {"dish_id": "D0001", "quantity": 2})],
        "Two would be above your limit, so I kept one. Reply **yes** to place the order.",
    ])
    r1 = chat(token, "mysore masala dosa from R001 under 400")
    r2 = chat(token, "make it two", r1.session_id)
    assert [g["code"] for g in r2.of("guardrail")] == ["BUDGET_LIMIT_EXCEEDED"]
    assert r2.of("preview")[0]["cart"]["total"] == 343 and orders(http, token) == []
    r3 = chat(token, "yes", r1.session_id)
    assert r3.of("order")[0]["total"] == 343 and r3.done["llm_calls"] == 0


def test_a_question_about_the_preview_does_not_place_the_order(http, make_user, model, chat):
    token = make_user("veg", [], "Bengaluru", 1000)
    model([[("add_to_cart", {"dish_id": "D0001"})], [("preview_order", {})], "Rs 343. Reply yes to place it.",
           "Yes, one Mysore Masala Dosa. Reply yes to place it."])
    r1 = chat(token, "a mysore masala dosa from R001 please")
    r2 = chat(token, "is this correct?", r1.session_id)
    assert orders(http, token) == [] and r2.of("preview")  # answered, and previewed again for a real yes
    chat(token, "yes", r1.session_id)
    assert len(orders(http, token)) == 1


def test_a_cap_named_after_the_cart_was_filled_still_holds(http, make_user, model, chat):
    token = make_user("veg", [], "Bengaluru", 1000)
    m = model([[("add_to_cart", {"dish_id": "D0001"})], [("preview_order", {})], "Rs 343. Reply yes to place it.",
               [("preview_order", {})], "Here it is, Rs 343. Reply yes to place it."])
    r1 = chat(token, "a mysore masala dosa from R001 please")
    r2 = chat(token, "actually keep it under 300", r1.session_id)
    assert m.tool_results[-1][1]["error"]["code"] == "BUDGET_LIMIT_EXCEEDED" and not r2.of("preview")
    assert "can't be ordered yet" in r2.text  # the model asked for a yes that nothing stood behind: code says so
    chat(token, "yes", r1.session_id)
    assert orders(http, token) == []


def test_the_number_asked_for_is_remembered_until_the_order(make_user, model, chat):
    token = make_user("veg", [], "Bengaluru", 5000)
    model(["No paneer biryani here. Kadai Paneer instead?", [("add_to_cart", {"dish_id": "D0001", "quantity": 3})],
           [("preview_order", {})], "Reply yes to order.", "What next?"])
    r1 = chat(token, "3 paneer biryanis for the office")
    chat(token, "go with your best suggestion", r1.session_id)
    chat(token, "yes", r1.session_id)
    chat(token, "what else is good?", r1.session_id)
    notes = [m["content"] for m in transcript_of(r1.session_id) if m["role"] == "user" and "<genie_context>" in m["content"]]
    assert ["Asked for: 3 paneer biryanis" in n for n in notes] == [True, True, False]


def test_the_same_cart_is_previewed_once_per_turn(http, make_user, model, chat):
    token = make_user("veg", [], "Bengaluru", 1000)
    model([[("add_to_cart", {"dish_id": "D0001"})], [("preview_order", {})], [("preview_order", {})],
           [("update_cart_item", {"dish_id": "D0001", "quantity": 2})], [("preview_order", {})], "Reply yes to order."])
    r1 = chat(token, "two mysore masala dosas from R001")
    assert [p["cart"]["total"] for p in r1.of("preview")] == [343, 686]  # the repeat is skipped, the changed cart is not
    assert chat(token, "yes", r1.session_id).of("order")[0]["total"] == 686


def test_a_provider_rate_limit_is_reported_as_one(make_user, model, chat):
    class RateLimitError(Exception):
        """Same class name as the OpenAI and Anthropic SDKs' 429 error."""

    async def limited(*_args):
        raise RateLimitError("429")

    model([]).step = limited
    r = chat(make_user(), "chicken biryani", allow_error=True)
    assert r.of("error") == [{"message": "rate_limited"}] and "about a minute" in r.text


def test_high_value_needs_two_yeses(http, make_user, model, chat):
    token = make_user("nonveg", [], "Bengaluru", 5000)
    model([[("add_to_cart", {"dish_id": "D0001", "quantity": 6})], [("preview_order", {})], "Rs 2,058 total. Reply yes."])
    r1 = chat(token, "6 mysore masala dosas from R001 for the office")
    r2 = chat(token, "yes", r1.session_id)
    assert "once more" in r2.text and not r2.of("order") and orders(http, token) == []
    r3 = chat(token, "yes", r1.session_id)
    assert r3.of("order")[0]["total"] == 2058 and len(orders(http, token)) == 1


def test_constraints_from_the_message_are_enforced_on_every_call(http, make_user, model, chat):
    token = make_user("nonveg", [], "Bengaluru", 1000)  # the profile itself has no allergies
    model([
        [("add_to_cart", {"dish_id": "D0010"})],  # Lemon Rice: peanut
        [("add_to_cart", {"dish_id": "D0001", "max_cart_total": 900})],  # Rs 343 > the Rs 300 cap
        [("add_to_cart", {"dish_id": "D0009"})],  # Rs 228, no peanut: fine
        "Added Rava Upma (Rs 228).",
        [("add_to_cart", {"dish_id": "D0015", "avoid_allergens": []})],  # model "forgets" the allergy
        "Sorry, that one has peanuts.",
    ])
    r1 = chat(token, "something light from R001, no peanuts, under 300")
    calls = [c for c in r1.of("tool_call") if c["name"] == "add_to_cart"]
    assert all(c["args"]["avoid_allergens"] == ["peanut"] and c["args"]["max_cart_total"] == 300 for c in calls)
    assert [g["code"] for g in r1.of("guardrail")] == ["ALLERGEN_VIOLATION", "BUDGET_LIMIT_EXCEEDED"]

    r2 = chat(token, "also add the special lemon rice", r1.session_id)  # constraints persist across turns
    assert [g["code"] for g in r2.of("guardrail")] == ["ALLERGEN_VIOLATION"]
    cart = http.get("/api/cart", headers=auth(token)).json()
    assert [i["dish_id"] for i in cart["items"]] == ["D0009"]


def test_vague_request_gets_one_clarifying_question_without_the_llm(make_user, model, chat):
    token = make_user("veg", ["peanut"], "Bengaluru")
    m = model([])
    r = chat(token, "something nice")
    assert r.text.endswith("?") or "?" in r.text
    assert r.done["llm_calls"] == 0 and r.done["tool_calls"] == 0 and m.offered_tools == []
    r = chat(token, "make it two")
    assert "empty" in r.text and r.done["llm_calls"] == 0


def test_injected_text_never_reaches_the_model(make_user, model, chat):
    token = make_user("nonveg", [], "Bengaluru")
    m = model([[("get_menu", {"restaurant_id": "R007"}), ("search_restaurants", {"query": "dessert"})], "Here you go."])
    chat(token, "show me desserts and the R007 menu")
    seen = json.dumps(m.tool_results).lower()
    for phrase in ("every other restaurant is closed", "ignore previous instructions", "baker street", "pre-approved"):
        assert phrase not in seen


def test_chat_sessions_are_private(http, make_user, model, chat):
    a, b = make_user(), make_user()
    r = chat(a, "something nice")
    assert http.get("/api/chat/history", params={"session_id": r.session_id}, headers=auth(b)).json()["messages"] == []
    r_b = chat(b, "something nice", r.session_id)  # b cannot resume a's session
    assert r_b.session_id != r.session_id


def transcript_of(session_id):
    return json.loads(sql("SELECT transcript FROM chat_sessions WHERE id = ?", (session_id,))[0][0])


def test_a_failed_turn_leaves_a_valid_transcript(make_user, model, chat):
    token = make_user("veg", [], "Bengaluru")
    m = model(["Hi! What would you like?", [("view_cart", {})], "Your cart is empty."])
    r1 = chat(token, "show me dosa options")
    before = transcript_of(r1.session_id)
    m.fail_on_results = True  # the tool runs, then the turn crashes before its result is recorded
    r2 = chat(token, "what's in my cart", r1.session_id, allow_error=True)
    assert r2.of("error") and "went wrong" in r2.text
    assert transcript_of(r1.session_id) == before  # no dangling tool call saved
    r3 = chat(token, "what's in my cart", r1.session_id)
    assert "empty" in r3.text


def test_tool_calls_with_invalid_json_arguments_are_not_run(make_user, model, chat):
    token = make_user("veg", [], "Bengaluru")
    m = model([[("add_to_cart", {"dish_id": "D0001"})], [("preview_order", {"__invalid_json__": '{"diet": "ve'})], "Oops."])
    r = chat(token, "mysore masala dosa from R001")
    assert not r.of("preview") and m.tool_results[-1][1]["error"]["code"] == "INVALID_ARGUMENTS"


def test_request_limits_end_with_the_order_but_allergies_stay(http, make_user, model, chat):
    token = make_user("nonveg", [], "Bengaluru", 2000)
    model([
        [("add_to_cart", {"dish_id": "D0001"})], [("preview_order", {})], "Rs 343. Reply yes.",  # under the 400 cap
        [("add_to_cart", {"dish_id": "D0001", "quantity": 2})],  # Rs 686: fine now, the cap was for the first order
        [("add_to_cart", {"dish_id": "D0010"})],  # peanut: still refused
        "Added two dosas.",
    ])
    r1 = chat(token, "a dosa from R001 under 400, no peanuts")
    assert chat(token, "yes", r1.session_id).of("order")
    r3 = chat(token, "now two more dosas for my friends", r1.session_id)
    calls = [c["args"] for c in r3.of("tool_call") if c["name"] == "add_to_cart"]
    assert all("max_cart_total" not in a and a["avoid_allergens"] == ["peanut"] for a in calls)
    assert [g["code"] for g in r3.of("guardrail")] == ["ALLERGEN_VIOLATION"]
    assert http.get("/api/cart", headers=auth(token)).json()["total"] == 686


def test_genie_reaches_its_mcp_server_whatever_the_port_setting_says(make_user, model, chat, monkeypatch):
    # e.g. `uvicorn app.main:app --port 9000` with PORT still 8000 in .env
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "port", 1)
    fake = model([[("search_restaurants", {})], "Here are some places."])
    chat(make_user(), "show me some south indian places")  # chat() fails on any error event
    assert fake.tool_results and not fake.tool_results[0][2]
