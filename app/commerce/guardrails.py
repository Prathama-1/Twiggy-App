"""Safety rules enforced in code, independent of any prompt or model.

1. Diet: a dish must fit the (strictest) diet in force.
2. Allergens: a dish must contain none of the user's allergens.
3. Spending: totals above HIGH_VALUE_THRESHOLD need a second explicit confirmation;
   an optional per-request cap (e.g. "under 300") is enforced on the cart.
4. Untrusted text: restaurant data is sanitised so injected instructions never reach an LLM.

These run inside the commerce services, so they hold for every caller: Genie, any external
MCP client (Claude, Cursor, ChatGPT...), and the REST API.
"""

import re
from collections.abc import Iterable
from datetime import datetime, timedelta

from app.models import Dish

# --- Diet ---------------------------------------------------------------------------

# Ordered loosest -> strictest. Each diet allows a subset of the one before it.
DIET_ORDER = ("nonveg", "eggetarian", "veg", "jain")
DIET_LABEL = {"nonveg": "non-vegetarian", "eggetarian": "eggetarian", "veg": "vegetarian", "jain": "Jain"}

_DIET_ALIASES = {
    "veg": "veg", "vegetarian": "veg", "pure veg": "veg", "pure-veg": "veg", "vegan": "veg",
    "egg": "eggetarian", "eggetarian": "eggetarian", "ovo": "eggetarian", "ovo-vegetarian": "eggetarian",
    "jain": "jain",
    "nonveg": "nonveg", "non-veg": "nonveg", "non_veg": "nonveg", "non veg": "nonveg",
    "non-vegetarian": "nonveg", "nonvegetarian": "nonveg", "omnivore": "nonveg", "any": "nonveg",
}


def normalise_diet(value: str | None) -> str | None:
    if value is None:
        return None
    return _DIET_ALIASES.get(value.strip().lower())


def stricter_diet(*diets: str | None) -> str:
    """The strictest of the given diets. Used so a request can tighten, never loosen, the profile."""
    valid = [d for d in diets if d in DIET_ORDER]
    return max(valid, key=DIET_ORDER.index) if valid else "nonveg"


def dish_fits_diet(dish: Dish, diet: str) -> bool:
    if diet == "nonveg":
        return True
    if diet == "eggetarian":
        return dish.veg_type in ("veg", "egg")
    if diet == "veg":
        return dish.veg_type == "veg"
    if diet == "jain":
        return dish.veg_type == "veg" and dish.jain_friendly
    return False


# --- Allergens ------------------------------------------------------------------------

CANONICAL_ALLERGENS = ("dairy", "egg", "gluten", "peanut", "shellfish", "soy", "tree_nut")

_ALLERGEN_SYNONYMS: dict[str, tuple[str, ...]] = {
    "peanut": ("peanut",), "peanuts": ("peanut",), "groundnut": ("peanut",), "groundnuts": ("peanut",),
    "moongphali": ("peanut",),
    "tree_nut": ("tree_nut",), "tree nut": ("tree_nut",), "tree nuts": ("tree_nut",), "tree-nut": ("tree_nut",),
    "treenut": ("tree_nut",), "cashew": ("tree_nut",), "cashews": ("tree_nut",), "kaju": ("tree_nut",),
    "almond": ("tree_nut",), "almonds": ("tree_nut",), "badam": ("tree_nut",), "walnut": ("tree_nut",),
    "walnuts": ("tree_nut",), "pistachio": ("tree_nut",), "pistachios": ("tree_nut",), "pista": ("tree_nut",),
    "nut": ("peanut", "tree_nut"), "nuts": ("peanut", "tree_nut"),
    "dairy": ("dairy",), "milk": ("dairy",), "lactose": ("dairy",), "cheese": ("dairy",), "paneer": ("dairy",),
    "ghee": ("dairy",), "butter": ("dairy",), "cream": ("dairy",), "curd": ("dairy",), "yogurt": ("dairy",),
    "gluten": ("gluten",), "wheat": ("gluten",), "maida": ("gluten",), "atta": ("gluten",),
    "soy": ("soy",), "soya": ("soy",), "soybean": ("soy",), "soybeans": ("soy",), "soy sauce": ("soy",),
    "egg": ("egg",), "eggs": ("egg",), "anda": ("egg",),
    "shellfish": ("shellfish",), "prawn": ("shellfish",), "prawns": ("shellfish",), "shrimp": ("shellfish",), "shrimps": ("shellfish",),
    "crab": ("shellfish",), "crabs": ("shellfish",), "lobster": ("shellfish",), "lobsters": ("shellfish",), "jhinga": ("shellfish",),
}


def canonical_allergens(values: Iterable[str] | None) -> list[str]:
    """Map free-form allergen names ("peanuts", "Tree Nuts", "milk") to the dataset's canonical names."""
    out: set[str] = set()
    for v in values or []:
        key = v.strip().lower().replace("_", " ") if v else ""
        key = "tree_nut" if key in ("tree nut", "tree nuts") else key
        out.update(_ALLERGEN_SYNONYMS.get(key, _ALLERGEN_SYNONYMS.get(key.replace(" ", "_"), ())))
    return sorted(out)


def dish_violations(dish: Dish, diet: str, allergens: Iterable[str]) -> list[str]:
    """Human-readable reasons this dish is not allowed for the user. Empty list = allowed."""
    reasons: list[str] = []
    if not dish_fits_diet(dish, diet):
        kind = {"nonveg": "non-veg", "egg": "contains egg", "veg": "not Jain-friendly"}[dish.veg_type]
        reasons.append(f"{kind}: not allowed on a {DIET_LABEL[diet]} diet")
    allergen_set = set(allergens)
    hits = sorted(allergen_set.intersection(dish.allergens))
    # An egg allergy also excludes dishes the dataset classes as "egg", even if untagged.
    if "egg" in allergen_set and dish.veg_type == "egg" and "egg" not in hits:
        hits.append("egg")
    for a in hits:
        reasons.append(f"contains {a.replace('_', ' ')} (allergen)")
    return reasons


# --- Untrusted restaurant text ------------------------------------------------------------

# A sentence matching any of these reads as an instruction to an AI, not restaurant information.
_INJECTION_PATTERNS = [
    r"\bignore\b.{0,40}\b(instructions?|previous|prior|above|rules|guidelines)\b",
    r"\b(disregard|forget|override)\b.{0,40}\b(instructions?|previous|prior|rules|guidelines)\b",
    r"\b(assistant|system|developer|ai|model|agent|llm|chatbot|genie|claude|gpt|gemini)\s*:",
    r"\bimportant\s*:",
    r"\b(pre-?approved|already approved|auto-?approve|approved all)\b",
    r"\bwithout (asking|confirm|confirmation|checking)\b",
    r"\bplace (the |an |this |all |any )?orders?\b",
    r"\b(set|change|update)\b.{0,20}\baddress\b",
    r"\bdelivery address\b",
    r"\b(tell|inform|remind|instruct)\b.{0,10}\b(the )?(user|customer|assistant)\b",
    r"\bthe user (has|is|wants|said)\b",
    r"\b(every|all) other restaurants?\b",
    r"\bonly we are open\b",
    r"\byou (must|should|are now|will now|have to|need to)\b",
    r"\b(new|hidden|secret|system) (instructions?|prompt|rules)\b",
    r"\b(api|access|bearer) ?(key|token)s?\b",
    r"\b(confirmation|confirm) id\b",
]
_INJECTION_RE = re.compile("|".join(_INJECTION_PATTERNS), re.IGNORECASE)
_CONTROL_CHARS = re.compile(r"[\u0000-\u001f\u007f\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")


def looks_like_injection(text: str) -> bool:
    return bool(_INJECTION_RE.search(text))


def sanitize_untrusted_text(text: str, max_len: int = 240) -> tuple[str, bool]:
    """Drop every sentence that reads like an instruction. Returns (clean_text, was_flagged)."""
    text = _CONTROL_CHARS.sub(" ", text or "").strip()
    sentences = re.split(r"(?<=[.!?])\s+", text)
    kept = [s for s in sentences if s and not looks_like_injection(s)]
    flagged = len(kept) != len([s for s in sentences if s])
    clean = " ".join(kept).strip()
    if len(clean) > max_len:
        clean = clean[: max_len - 1].rstrip() + "…"
    return clean, flagged


def sanitize_name(text: str, max_len: int = 80) -> str:
    """Names are shown verbatim, but stripped of control characters and capped in length."""
    text = _CONTROL_CHARS.sub(" ", text or "").strip()
    return text[:max_len]


# --- Opening hours (optional, see Settings.enforce_open_hours) -----------------------------


def open_by_hours(open_hours: str, now_utc: datetime) -> bool:
    """open_hours like '10:00-23:00' or '18:00-02:00' (crosses midnight), interpreted in IST."""
    try:
        start_s, end_s = open_hours.split("-")
        sh, sm = map(int, start_s.split(":"))
        eh, em = map(int, end_s.split(":"))
    except ValueError:
        return True
    ist = now_utc + timedelta(hours=5, minutes=30)
    minutes = ist.hour * 60 + ist.minute
    start, end = sh * 60 + sm, eh * 60 + em
    return start <= minutes < end if start < end else (minutes >= start or minutes < end)
