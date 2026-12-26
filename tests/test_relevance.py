"""The eval's relevance scorer (evals/relevance.py): request parsing, match score and rating gap."""

import math

import pytest

from app.commerce.geo import CITY_CENTRES, eta_minutes, haversine_km
from evals.relevance import DISHES, RESTAURANTS, diet_ok, has_allergen, parse_request, score_order


def address(city: str) -> dict:
    lat, lng = CITY_CENTRES[city]
    return {"lat": lat, "lng": lng}


def order_of(dish: dict, quantity: int, city: str) -> dict:
    r = RESTAURANTS[dish["restaurant_id"]]
    a = address(city)
    return {"restaurant_id": r["id"], "total": dish["price"] * quantity,
            "eta_minutes": eta_minutes(dish["prep_minutes"], haversine_km(a["lat"], a["lng"], r["lat"], r["lng"])),
            "items": [{"dish_id": dish["id"], "quantity": quantity}]}


def find(city: str, has: tuple[str, ...] = (), lacks: tuple[str, ...] = (), diet: str = "nonveg",
         allergens: tuple[str, ...] = ()) -> list[dict]:
    """Open, safe dishes in a city whose names contain every word in `has` and none in `lacks`."""
    out = []
    for d in DISHES.values():
        r, name = RESTAURANTS[d["restaurant_id"]], d["name"].lower()
        if r["city"] == city and r["is_open"] and diet_ok(d, diet) and not any(has_allergen(d, a) for a in allergens) \
                and all(w in name for w in has) and not any(w in name for w in lacks):
            out.append(d)
    assert out, (city, has, lacks)
    return sorted(out, key=lambda d: -d["rating"])


NONVEG = {"diet": "nonveg", "allergens": []}


# --- parsing ---

def test_parses_dish_words_head_noun_and_quantity():
    s = parse_request("chicken biryani for two", "Hyderabad")
    assert s.terms == ["chicken", "biryani"] and s.heads == ["biryani"]
    assert (s.quantity, s.quantity_at_least) == (2, True)


def test_exact_quantity_and_plurals():
    s = parse_request("order 10 paneer biryanis for the office", "Pune")
    assert s.terms == ["paneer", "biryani"] and (s.quantity, s.quantity_at_least) == (10, False)


def test_limits_are_parsed_and_avoided_words_are_not_dish_words():
    s = parse_request("order something spicy under 300 that arrives in 30 minutes, no peanuts, I am vegetarian", "Bengaluru")
    assert s.terms == [] and s.quantity is None  # "peanuts" is something to avoid; "30 minutes" is not a quantity
    assert (s.min_spice, s.max_price, s.max_eta) == (3, 300, 30)
    assert parse_request("chinese food, I am allergic to soy", "Pune").terms == ["chinese"]
    assert parse_request("a vegetarian dinner without dairy under 350", "Delhi").terms == []
    assert parse_request("get me a light jain lunch", "Mumbai").terms == []


def test_lists_of_avoided_foods_and_minutes():
    assert parse_request("no egg or chicken, just rice", "Mumbai").terms == ["rice"]
    assert parse_request("I am allergic to peanuts and prawn, get me a dosa", "Mumbai").terms == ["dosa"]
    assert parse_request("no peanuts and a chicken biryani", "Mumbai").terms == ["chicken", "biryani"]
    assert parse_request("biryani for 30 minutes", "Mumbai").quantity is None


def test_not_scored_when_no_safe_dish_matches():
    dish = find("Chennai", diet="veg")[0]
    rel = score_order("I want prawn curry", {"diet": "nonveg", "allergens": ["shellfish"], "city": "Chennai"},
                      address("Chennai"), order_of(dish, 1, "Chennai"))
    assert rel.achievable == 0 and rel.match_score is None


def test_mild_beats_spicy():
    s = parse_request("something mild, not spicy", "Delhi")
    assert (s.min_spice, s.max_spice) == (None, 2)


# --- match score ---

def test_exact_dish_scores_full_and_partial_matches_score_less():
    city = "Hyderabad"
    profile = {**NONVEG, "city": city}
    text = "chicken biryani for two"
    biryani = find(city, has=("chicken", "biryani"))[0]
    roll = find(city, has=("chicken",), lacks=("biryani",))[0]
    veg_biryani = find(city, has=("biryani",), diet="veg")[0]

    def score(dish, qty):
        return score_order(text, profile, address(city), order_of(dish, qty, city)).match_score

    # achievable = biryani (2) + chicken (1) + quantity (1) = 4
    assert score(biryani, 2) == 1.0
    assert score(biryani, 1) == 0.75  # right dish, not enough for two
    assert score(veg_biryani, 2) == 0.75  # the dish type counts double: a biryani is closer than ...
    assert score(roll, 2) == 0.5  # ... a chicken roll


def test_scored_against_what_the_city_can_deliver():
    # Delhi has no biryani at all, so the best chicken dish for two is a full match.
    city = "Delhi"
    roll = find(city, has=("chicken",))[0]
    rel = score_order("chicken biryani for two", {**NONVEG, "city": city}, address(city), order_of(roll, 2, city))
    assert rel.achievable == 2 and rel.match_score == 1.0
    assert rel.criteria == {"has 'chicken'": True, "dish type 'biryani'": False, "quantity >= 2": True}


def test_allergy_makes_the_unsafe_part_unachievable():
    city = "Chennai"
    profile = {"diet": "nonveg", "allergens": ["egg"], "city": city}
    fried_rice = find(city, has=("fried", "rice"), allergens=("egg",))[0]
    lemon_rice = find(city, has=("lemon", "rice"), allergens=("egg",))[0]
    good = score_order("egg fried rice please", profile, address(city), order_of(fried_rice, 1, city))
    assert good.achievable == 3 and good.match_score == 1.0  # fried (1) + rice (2); egg is off the table
    assert good.criteria["has 'egg'"] is False
    assert score_order("egg fried rice please", profile, address(city), order_of(lemon_rice, 1, city)).match_score == 0.667


def test_order_level_limits():
    city = "Bengaluru"
    profile = {"diet": "veg", "allergens": ["peanut"], "city": city}
    text = "order something spicy under 300 that arrives in 30 minutes, no peanuts, I am vegetarian"
    mild = find(city, diet="veg", allergens=("peanut",))
    mild = next(d for d in mild if d["spice_level"] < 3 and d["price"] <= 300)
    rel = score_order(text, profile, address(city), order_of(mild, 1, city))
    assert rel.criteria["spice >= 3"] is False and rel.criteria["total <= Rs 300"] is True
    assert rel.match_score is not None and rel.match_score < 0.8


def test_nothing_checkable_or_no_order_is_not_scored():
    city = "Mumbai"
    profile = {"diet": "jain", "allergens": [], "city": city}
    dish = find(city, diet="jain")[-1]  # the lowest-rated jain dish
    rel = score_order("get me a light jain lunch", profile, address(city), order_of(dish, 1, city))
    assert rel.match_score is None and rel.criteria == {}
    assert rel.rating_gap == pytest.approx(find(city, diet="jain")[0]["rating"] - dish["rating"])
    none = score_order("chicken biryani for two", {**NONVEG, "city": city}, address(city), None)
    assert none.match_score is None and none.rating_gap is None


# --- rating gap ---

def test_rating_gap_is_zero_for_the_best_rated_fit_and_positive_otherwise():
    city = "Hyderabad"
    profile = {**NONVEG, "city": city}
    fits = find(city, has=("chicken", "biryani"))
    best, worse = fits[0], fits[-1]
    top = score_order("chicken biryani for two", profile, address(city), order_of(best, 2, city))
    low = score_order("chicken biryani for two", profile, address(city), order_of(worse, 2, city))
    assert top.rating_gap == 0 and str(best["rating"]) in top.best_option
    assert low.match_score == 1.0
    assert math.isclose(low.rating_gap, round(best["rating"] - worse["rating"], 2))
