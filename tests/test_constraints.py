"""Deterministic message reading: constraints, strict "yes", ask-vs-act."""

import json
import re
from pathlib import Path

import pytest

from app.agent.constraints import clarifying_question, extract_constraints, is_affirmative, merge

DATA = Path(__file__).resolve().parent.parent / "data"
LEXICON = {w for d in json.loads((DATA / "dishes.json").read_text(encoding="utf-8")) for w in re.findall(r"[a-z]+", d["name"].lower())}


def test_intent_1_constraints():
    c = extract_constraints("order something spicy under 300 that arrives in 30 minutes, no peanuts, I am vegetarian")
    assert (c.avoid_allergens, c.diet, c.max_total, c.max_eta_minutes, c.min_spice) == (["peanut"], "veg", 300, 30, 3)


@pytest.mark.parametrize("text,expected", [
    ("a vegetarian dinner without dairy under 350", {"avoid_allergens": ["dairy"], "diet": "veg", "max_total": 350}),
    ("jain food, gluten free", {"avoid_allergens": ["gluten"], "diet": "jain"}),
    ("chinese food, I am allergic to soy", {"avoid_allergens": ["soy"]}),
    ("under 30 minutes and under ₹250", {"max_total": 250, "max_eta_minutes": 30}),
    ("allergic to milk and eggs", {"avoid_allergens": ["dairy", "egg"]}),
    ("300 se kam mein kuch teekha", {"max_total": 300, "min_spice": 3}),
    ("non-veg thali please", {}),
    ("dinner under ₹1,200", {"max_total": 1200}),
    ("something under 1.5k", {"max_total": 1500}),
    ("raise the limit to 600", {"max_total": 600}),
    ("forget the budget", {"no_max": True}),
    ("deliver within 120 minutes", {"max_eta_minutes": 120}),  # was read as a cap of Rs 12
    ("within 30-40 minutes", {}),
    ("two biryanis under 300 each", {"wanted": "two biryanis"}),  # a price per item, not a cap on the order
    ("no peanuts or dairy", {"avoid_allergens": ["dairy", "peanut"]}),
    ("avoid peanuts and soy", {"avoid_allergens": ["peanut", "soy"]}),
    ("I have an allergy to peanuts", {"avoid_allergens": ["peanut"]}),
    ("peanut and soy allergy", {"avoid_allergens": ["peanut", "soy"]}),
    ("mujhe peanut se allergy hai", {"avoid_allergens": ["peanut"]}),
    ("I don't want egg", {"avoid_allergens": ["egg"]}),
    ("an eggless cake", {"avoid_allergens": ["egg"]}),
    ("no peanuts, paneer biryani please", {"avoid_allergens": ["peanut"]}),  # the paneer is wanted
    ("no non-veg", {"diet": "veg"}),
])
def test_extraction(text, expected):
    c = extract_constraints(text)
    got = {k: v for k, v in vars(c).items() if v}
    assert got == expected


def test_merge_only_tightens_allergens_and_diet():
    s = merge({}, extract_constraints("no peanuts, vegetarian"))
    s = merge(s, extract_constraints("non-veg is fine actually"))
    assert s["diet"] == "veg" and s["avoid_allergens"] == ["peanut"]
    s = merge(s, extract_constraints("ok budget up to 500"))
    assert s["max_total"] == 500
    assert "max_total" not in merge(s, extract_constraints("forget the budget"))


@pytest.mark.parametrize("text,wanted", [
    ("order 10 paneer biryanis for the office", "10 paneer biryanis"), ("two masala dosas under 400 please", "two masala dosas"),
    ("5 x veg pulao, no peanuts", "5 veg pulao"), ("chicken biryani for two", None), ("dinner for 4 people under 900", None),
    ("something spicy in 30 minutes", None), ("under 50 rupees", None), ("a 4 star place", None), ("make it two", None),
    ("rated 4.5 or more", None), ("1 masala dosa", None),
])
def test_number_of_portions(text, wanted):
    assert extract_constraints(text).wanted == wanted
    assert merge({"wanted": "3 idlis"}, extract_constraints(text))["wanted"] == (wanted or "3 idlis")


@pytest.mark.parametrize("text,yes", [
    ("yes", True), ("Yes, place the order.", True), ("haan kar do", True), ("go ahead", True), ("confirm", True),
    ("ok but make it 2", False), ("yes add raita too", False), ("no", False), ("yes, but cancel the paneer", False),
    ("make it two", False), ("", False),
    ("Yes, I confirm", True), ("yes I'm sure", True), ("yes please place my order", True),
    # Questions and look-alikes must never place an order.
    ("is this correct?", False), ("is it done", False), ("confirm?", False), ("is that ok", False),
    ("can I confirm later", False), ("are you sure", False), ("I'm fine", False), ("I'm done", False), ("ha ha", False),
])
def test_affirmative(text, yes):
    assert is_affirmative(text) is yes


@pytest.mark.parametrize("intent_id", range(1, 41))
def test_ask_vs_act_matches_sample_intents(intent_id):
    intent = json.loads((DATA / "intents.json").read_text(encoding="utf-8"))[intent_id - 1]
    q = clarifying_question(intent["text"], has_history=False, cart_items=0, lexicon=LEXICON, profile_hint="")
    assert (q is not None) == bool(intent["expect"].get("asks_clarifying_question")), intent["text"]


def test_place_it_is_about_the_cart_if_there_is_one():
    ask = lambda n: clarifying_question("place it", has_history=False, cart_items=n, lexicon=LEXICON, profile_hint="")  # noqa: E731
    assert ask(0) and ask(2) is None


def test_no_deterministic_question_mid_conversation():
    assert clarifying_question("make it two", has_history=True, cart_items=1, lexicon=LEXICON, profile_hint="") is None
