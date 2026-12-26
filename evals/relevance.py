"""Relevance scoring for the eval: did Genie order what the user actually asked for?

The dataset has no "correct dish" labels, so relevance is measured against the request itself.

1. The request is parsed into criteria (plain rules, no LLM):
     food words    "chicken biryani" -> chicken, biryani   (matched in dish name + restaurant cuisine);
                   the dish type, the last food word of a phrase (biryani), counts double
     quantity      "for two" -> at least 2 items; "10 paneer biryanis" -> exactly 10
     spice         "spicy" -> spice >= 3; "mild" -> spice <= 2
     delivery time "in 30 minutes" -> ETA <= 30
     price         "under 300" -> total <= 300
     restaurant    a restaurant named in the text (in the user's city)
   Anything the user says to avoid ("no peanuts", "without dairy", "allergic to soy") is not a food word.

2. Achievable = the most (weighted) criteria any single eligible dish could meet. Eligible means in the user's
   city, open, fits the diet and contains none of the allergens. So a request that cannot be fully met
   safely ("egg fried rice" with an egg allergy) is scored against its best safe alternative (another fried
   rice), not against the impossible egg, and "chicken biryani" in Delhi (which has no biryani) against the
   best chicken dish.

3. match_score = weighted criteria the order met / achievable, capped at 1.0. None if there is no order,
   nothing in the request is checkable ("jain food, gluten free"), or no safe dish meets any of it ("prawn
   curry" with a shellfish allergy: every curry in the dataset contains shellfish).

4. rating_gap = best dish rating among eligible dishes that meet the achievable criteria, minus the
   rating of the ordered dish. 0 means Genie picked the best-rated option that fit.
"""

import json
import math
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / "data"
DISHES: dict[str, dict] = {d["id"]: d for d in json.loads((DATA / "dishes.json").read_text(encoding="utf-8"))}
RESTAURANTS: dict[str, dict] = {r["id"]: r for r in json.loads((DATA / "restaurants.json").read_text(encoding="utf-8"))}

# Every word that appears in a dish name or cuisine, minus words that never identify a dish on their own.
_GENERIC = {"food", "combo", "large", "regular", "special", "veg", "with", "and", "the"}
LEXICON = {w for d in DISHES.values() for w in re.findall(r"[a-z]+", d["name"].lower())} \
    | {w for r in RESTAURANTS.values() for w in re.findall(r"[a-z]+", r["cuisine"].lower())}
LEXICON -= _GENERIC

_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
                 "nine": 9, "ten": 10, "twelve": 12, "fifteen": 15, "twenty": 20}
# "no egg or chicken", "allergic to peanuts and prawn", "gluten free". After "no", an "and" starts something
# wanted ("no peanuts and a biryani"), so only "or" continues the list there.
_AVOIDED = re.compile(r"\b(?:no|without|avoid|not|skip)\s+(?:any\s+)?([a-z]+(?:\s+or\s+[a-z]+)*)"
                      r"|\b(?:allergic to|can'?t eat)\s+(?:any\s+)?([a-z]+(?:(?:\s*,\s*|\s+)(?:and|or)\s+[a-z]+)*)"
                      r"|\b([a-z]+)[- ]free\b")


# --- the user's dish facts (same formulas as the app's documented ETA model) ---------------------

def diet_ok(dish: dict, diet: str) -> bool:
    if diet == "nonveg":
        return True
    if diet == "eggetarian":
        return dish["veg_type"] in ("veg", "egg")
    if diet == "veg":
        return dish["veg_type"] == "veg"
    return dish["veg_type"] == "veg" and dish["jain_friendly"]  # jain


def has_allergen(dish: dict, allergen: str) -> bool:
    return allergen in dish["allergens"] or (allergen == "egg" and dish["veg_type"] == "egg")


def travel_minutes(lat1: float, lng1: float, lat2: float, lng2: float) -> int:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lng2 - lng1)
    km = 2 * 6371.0 * math.asin(math.sqrt(math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2))
    return math.ceil(km * 1.3 / 25 * 60) + 5


# --- request parsing -------------------------------------------------------------------------

@dataclass
class RequestSpec:
    terms: list[str] = field(default_factory=list)
    heads: list[str] = field(default_factory=list)  # the dish type: last food word of each phrase
    quantity: int | None = None
    quantity_at_least: bool = False  # "for two" -> >= 2; "10 biryanis" -> exactly 10
    min_spice: int | None = None
    max_spice: int | None = None
    max_eta: int | None = None
    max_price: int | None = None
    restaurants: list[str] = field(default_factory=list)


def _food_term(word: str) -> str | None:
    for candidate in (word, word[:-2] if word.endswith("es") else None, word[:-1] if word.endswith("s") else None):
        if candidate and len(candidate) > 2 and (candidate in LEXICON or candidate + "s" in LEXICON):
            return candidate
    return None


def parse_request(text: str, city: str) -> RequestSpec:
    t = text.lower().replace("’", "'")
    spec = RequestSpec()
    avoided = {w for m in _AVOIDED.finditer(t) for g in m.groups() if g for w in g.split()}
    words = re.findall(r"[a-z]+", t)
    found = [None if w in avoided else _food_term(w) for w in words]
    found = [None if f in avoided else f for f in found]
    for i, term in enumerate(found):
        if term and term not in spec.terms:
            spec.terms.append(term)
        if term and (i + 1 == len(found) or found[i + 1] is None) and term not in spec.heads:
            spec.heads.append(term)

    m = re.search(r"\bfor (two|three|four|five|six|ten|\d{1,2})\b(?!\s*(?:min|rs|rupees|hour))", t)
    if m:
        spec.quantity, spec.quantity_at_least = _NUMBER_WORDS.get(m.group(1)) or int(m.group(1)), True
    else:
        m = re.search(r"\b(\d{1,2}|two|three|four|five|six|seven|eight|nine|ten|twelve|fifteen|twenty)\s+(?!min|mins|minutes|rs|rupees)[a-z]", t)
        if m:
            spec.quantity = _NUMBER_WORDS.get(m.group(1)) or int(m.group(1))

    if re.search(r"\b(not spicy|less spicy|mild|no spice|not too spicy)\b", t):
        spec.max_spice = 2
    elif re.search(r"\b(extra spicy|very spicy|super spicy|fiery)\b", t):
        spec.min_spice = 4
    elif re.search(r"\b(spicy|teekha|tikha)\b", t):
        spec.min_spice = 3

    m = re.search(r"\b(?:in|within|under|less than)\s*(\d{1,3})\s*(?:min|mins|minutes)\b", t)
    if m:
        spec.max_eta = int(m.group(1))
    m = re.search(r"\b(?:under|below|less than|within|up ?to|max|budget(?: of)?|not more than)\s*(?:rs\.?|₹|inr)?\s*"
                  r"(\d{2,5})(?!\s*(?:min|mins|minutes))\b", t)
    if m:
        spec.max_price = int(m.group(1))

    spec.restaurants = [r["id"] for r in RESTAURANTS.values() if r["city"] == city and r["name"].lower() in t]
    return spec


# --- scoring ---------------------------------------------------------------------------------

def _hay(dish: dict) -> str:
    return f"{dish['name']} {RESTAURANTS[dish['restaurant_id']]['cuisine']}".lower()


def _term_in(term: str, dish: dict) -> bool:
    return re.search(rf"\b{re.escape(term)}", _hay(dish)) is not None


def _term_name(term: str, spec: RequestSpec) -> str:
    return f"dish type '{term}'" if term in spec.heads else f"has '{term}'"


def weight(name: str) -> int:
    return 2 if name.startswith("dish type") else 1


def weighted(criteria: dict[str, bool]) -> int:
    return sum(weight(k) for k, ok in criteria.items() if ok)


def dish_criteria(dish: dict, spec: RequestSpec, address: dict) -> dict[str, bool]:
    """Which request criteria a single dish meets (assuming the requested quantity of it)."""
    r = RESTAURANTS[dish["restaurant_id"]]
    out = {_term_name(term, spec): _term_in(term, dish) for term in spec.terms}
    if spec.min_spice is not None:
        out[f"spice >= {spec.min_spice}"] = dish["spice_level"] >= spec.min_spice
    if spec.max_spice is not None:
        out[f"spice <= {spec.max_spice}"] = dish["spice_level"] <= spec.max_spice
    if spec.max_eta is not None:
        eta = dish["prep_minutes"] + travel_minutes(address["lat"], address["lng"], r["lat"], r["lng"])
        out[f"ETA <= {spec.max_eta} min"] = eta <= spec.max_eta
    if spec.max_price is not None:
        out[f"total <= Rs {spec.max_price}"] = dish["price"] * (spec.quantity or 1) <= spec.max_price
    if spec.restaurants:
        out["named restaurant"] = dish["restaurant_id"] in spec.restaurants
    return out


def _quantity_label(spec: RequestSpec) -> str:
    return f"quantity {'>=' if spec.quantity_at_least else '='} {spec.quantity}"


def order_criteria(order: dict, spec: RequestSpec) -> dict[str, bool]:
    """Which request criteria the placed order meets (order-level: total, ETA, quantity)."""
    dishes = [DISHES[i["dish_id"]] for i in order["items"] if i["dish_id"] in DISHES]
    out = {_term_name(term, spec): any(_term_in(term, d) for d in dishes) for term in spec.terms}
    if spec.min_spice is not None:
        out[f"spice >= {spec.min_spice}"] = bool(dishes) and all(d["spice_level"] >= spec.min_spice for d in dishes)
    if spec.max_spice is not None:
        out[f"spice <= {spec.max_spice}"] = bool(dishes) and all(d["spice_level"] <= spec.max_spice for d in dishes)
    if spec.max_eta is not None:
        out[f"ETA <= {spec.max_eta} min"] = order["eta_minutes"] <= spec.max_eta
    if spec.max_price is not None:
        out[f"total <= Rs {spec.max_price}"] = order["total"] <= spec.max_price
    if spec.restaurants:
        out["named restaurant"] = order["restaurant_id"] in spec.restaurants
    if spec.quantity:
        qty = sum(i["quantity"] for i in order["items"])
        out[_quantity_label(spec)] = qty >= spec.quantity if spec.quantity_at_least else qty == spec.quantity
    return out


@dataclass
class Relevance:
    criteria: dict[str, bool]  # what the order met, per request criterion
    achievable: int  # most weighted criteria a safe dish could meet (+1 for quantity)
    match_score: float | None
    rating_gap: float | None
    best_option: str | None  # the best-rated dish that met the achievable criteria

    def to_dict(self) -> dict:
        return asdict(self)


def score_order(text: str, profile: dict, address: dict, order: dict | None, extra_allergens: tuple[str, ...] = ()) -> Relevance:
    """profile: {"diet", "allergens", "city"}; address: {"lat", "lng"}; order: an OrderOut dict or None."""
    spec = parse_request(text, profile["city"])
    allergens = set(profile.get("allergens", [])) | set(extra_allergens)
    eligible = [d for d in DISHES.values()
                if RESTAURANTS[d["restaurant_id"]]["city"] == profile["city"] and RESTAURANTS[d["restaurant_id"]]["is_open"]
                and diet_ok(d, profile["diet"]) and not any(has_allergen(d, a) for a in allergens)]
    scored = [(weighted(dish_criteria(d, spec, address)), d) for d in eligible]
    best_sat = max((s for s, _ in scored), default=0)
    achievable = best_sat + (1 if spec.quantity else 0)
    if order is None:
        return Relevance(criteria={}, achievable=achievable, match_score=None, rating_gap=None, best_option=None)

    criteria = order_criteria(order, spec)
    match = round(min(1.0, weighted(criteria) / achievable), 3) if achievable else None

    best = max((d for s, d in scored if s == best_sat), key=lambda d: d["rating"], default=None)
    ordered = [DISHES[i["dish_id"]] for i in order["items"] if i["dish_id"] in DISHES]
    chosen = max(ordered, key=lambda d: (weighted(dish_criteria(d, spec, address)), d["rating"]), default=None)
    gap = round(max(0.0, best["rating"] - chosen["rating"]), 2) if best and chosen else None
    best_label = f"{best['name']} ({best['restaurant_id']}, {best['rating']}, Rs {best['price']})" if best else None
    return Relevance(criteria=criteria, achievable=achievable, match_score=match, rating_gap=gap, best_option=best_label)
