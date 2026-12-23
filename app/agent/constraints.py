"""Deterministic reading of the user's message, done in code before (and regardless of) the LLM.

* extract_constraints: "no peanuts", "I'm vegetarian", "under 300", "in 30 minutes"... Hard
  constraints (allergens, diet, spend cap) are then injected into every tool call by code, so
  the model cannot forget or drop them.
* is_affirmative: a strict "yes". Only a pure yes, after a preview, places an order.
* clarifying_question: ask-vs-act policy for the cases the eval cares about: no food signal at
  all ("something nice") or an edit that refers to nothing ("make it two" with an empty cart).
"""

import re
from dataclasses import dataclass, field

from app.commerce.guardrails import canonical_allergens, stricter_diet

_NUM = r"(\d{2,5})"
_CURRENCY = r"(?:rs\.?|inr|₹|rupees?)"


@dataclass
class Constraints:
    avoid_allergens: list[str] = field(default_factory=list)
    diet: str | None = None
    max_total: int | None = None
    max_eta_minutes: int | None = None
    min_spice: int | None = None
    max_spice: int | None = None

    def is_empty(self) -> bool:
        return not (self.avoid_allergens or self.diet or self.max_total or self.max_eta_minutes
                    or self.min_spice is not None or self.max_spice is not None)


_ALLERGEN_WORDS = (
    r"peanuts?|groundnuts?|moongphali|tree ?nuts?|nuts?|cashews?|kaju|almonds?|badam|walnuts?|pistachios?|pista|"
    r"dairy|milk|lactose|cheese|paneer|ghee|butter|cream|curd|yogurt|gluten|wheat|maida|soy|soya|soybeans?|"
    r"eggs?|anda|shellfish|prawns?|shrimps?|crabs?|lobsters?|jhinga"
)
_ALLERGEN_PATTERNS = [
    rf"\b(?:no|without|avoid|skip|minus|hold the|exclude|bina)\s+(?:any\s+)?({_ALLERGEN_WORDS})\b",
    rf"\ballergic\s+to\s+((?:{_ALLERGEN_WORDS})(?:\s*(?:,|and|&|or)\s*(?:{_ALLERGEN_WORDS}))*)",
    rf"\b({_ALLERGEN_WORDS})[\s-]*(?:free|allergy|allergic|intolerant|intolerance)\b",
    rf"\b(?:can'?t|cannot|don'?t|do not)\s+(?:eat|have)\s+({_ALLERGEN_WORDS})\b",
]


def extract_constraints(text: str) -> Constraints:
    t = " " + text.lower().replace("’", "'") + " "
    c = Constraints()

    found: list[str] = []
    for pat in _ALLERGEN_PATTERNS:
        for m in re.finditer(pat, t):
            found.extend(w for w in re.split(r"\s*(?:,|and|&|or)\s*", m.group(1)) if w)
    c.avoid_allergens = canonical_allergens(found)

    if re.search(r"\bjain\b", t):
        c.diet = "jain"
    elif re.search(r"\b(vegan)\b", t):
        c.diet = "veg"
        c.avoid_allergens = sorted(set(c.avoid_allergens) | {"dairy", "egg"})
    elif re.search(r"\beggetarian\b", t):
        c.diet = "eggetarian"
    elif re.search(r"\b(vegetarian|pure veg|shakahari|i'?m veg|i am veg|veg only|only veg)\b", t) \
            and not re.search(r"\bnon[\s-]?veg", t):
        c.diet = "veg"

    not_minutes = r"(?!\s*(?:min|mins|minutes|m\b|hrs?|hours?))"
    m = (re.search(rf"\b(?:under|below|less than|within|max(?:imum)?|budget(?: of| is)?|up ?to|upto|not more than|no more than|at most|nothing (?:above|over|more than)|not (?:above|over))\s*{_CURRENCY}?\s*{_NUM}{not_minutes}", t)
         or re.search(rf"{_CURRENCY}\s*{_NUM}\s*(?:max|or less|budget|tak|ke andar|limit)", t)
         or re.search(rf"\b{_NUM}\s*{_CURRENCY}?\s*(?:se kam|ke andar|tak)\b", t))
    if m:
        c.max_total = int(m.group(1))

    m = re.search(r"\b(?:in|within|under|less than|max|by)\s*(\d{1,3})\s*(?:min|mins|minutes)\b", t) \
        or re.search(r"\b(\d{1,3})\s*(?:min|mins|minutes)\s*(?:delivery|or less|max)\b", t)
    if m:
        c.max_eta_minutes = int(m.group(1))

    if re.search(r"\b(not spicy|less spicy|non[- ]spicy|mild|no spice|not too spicy|kam teekha|bland)\b", t):
        c.max_spice = 2
    elif re.search(r"\b(extra spicy|very spicy|super spicy|really spicy|fiery)\b", t):
        c.min_spice = 4
    elif re.search(r"\b(spicy|teekha|tikha|hot and spicy|spice lover)\b", t):
        c.min_spice = 3
    return c


def merge(session: dict, new: Constraints) -> dict:
    """Allergens accumulate (safety first) and diet only tightens; the latest spend/time/spice preference wins."""
    merged = dict(session)
    merged["avoid_allergens"] = sorted(set(session.get("avoid_allergens", [])) | set(new.avoid_allergens))
    if new.diet:
        merged["diet"] = stricter_diet(session.get("diet"), new.diet)
    for key in ("max_total", "max_eta_minutes"):
        if getattr(new, key):
            merged[key] = getattr(new, key)
    if new.min_spice is not None or new.max_spice is not None:
        merged["min_spice"], merged["max_spice"] = new.min_spice, new.max_spice
    return merged


# --- Confirmation ----------------------------------------------------------------------------

_YES_STRONG = {"yes", "yeah", "yep", "yup", "ya", "yea", "y", "sure", "ok", "okay", "k", "confirm", "confirmed",
               "place", "haan", "han", "haa", "ha", "ji", "theek", "thik", "done", "kar", "karo", "bilkul",
               "correct", "absolutely", "definitely", "perfect", "fine", "go", "proceed", "affirmative"}
_YES_FILLER = {"please", "pls", "plz", "now", "it", "the", "order", "ahead", "do", "that", "thats", "that's", "is",
               "hai", "bhai", "yaar", "na", "sounds", "good", "great", "right", "all", "set", "for", "me", "with",
               "this", "one", "de", "dijiye", "sir"}
_NEGATIONS = {"no", "not", "dont", "don't", "nahi", "nahin", "cancel", "wait", "change", "but", "instead", "remove",
              "add", "without", "except", "stop", "hold", "nope", "never", "later"}


def is_affirmative(text: str) -> bool:
    """True only for a pure confirmation like "yes", "yes, place it", "haan kar do". Anything that also
    asks for a change ("yes but make it two") is not a confirmation."""
    words = re.findall(r"[a-z']+", text.lower())
    if not words or len(words) > 8:
        return False
    if any(w in _NEGATIONS for w in words):
        return False
    if re.search(r"\d", text):
        return False
    return any(w in _YES_STRONG for w in words) and all(w in _YES_STRONG or w in _YES_FILLER for w in words)


def is_negative(text: str) -> bool:
    words = re.findall(r"[a-z']+", text.lower())
    return bool(words) and words[0] in {"no", "nope", "nah", "nahi", "nahin", "cancel", "dont", "don't", "stop", "wait"}


# --- Ask vs act -------------------------------------------------------------------------------

_ANCHOR_WORDS = set(
    """breakfast lunch dinner snack snacks brunch dessert desserts sweet sweets meal thali spicy mild veg vegetarian
    jain vegan eggetarian healthy light protein cheap budget quick fast usual again same last recommend recommends
    recommended suggest suggestion surprise popular best track cancel status where order orders cart remove delivery
    biryani chinese south north indian street seafood rice curry roll chaat""".split()
)
_EDIT_RE = re.compile(r"\b(make it|make that|make them|one more|another one|same again|swap|replace|double it|"
                      r"change it|change that|instead|remove it|remove that|add one more|less spicy|more spicy)\b")
_VAGUE_RE = re.compile(r"\b(something|anything|kuch|whatever)\b")


def clarifying_question(text: str, *, has_history: bool, cart_items: int, lexicon: set[str],
                        profile_hint: str) -> str | None:
    """Return a single clarifying question when acting would mean guessing, else None (act).

    Asks only on a fresh conversation (no history): mid-conversation, vague words usually refer to
    what was just discussed, so the LLM decides there. Rules:
      1. An edit ("make it two", "swap it") with an empty cart and nothing discussed -> ask what to edit.
      2. No food signal at all (no dish/cuisine/restaurant word, no meal, no constraint) -> ask what they fancy.
    """
    if has_history:
        return None
    t = text.lower()
    words = set(re.findall(r"[a-z]+", t))
    if _EDIT_RE.search(t) and cart_items == 0:
        m = re.search(r"\b(two|three|four|five|\d+)\b", t)
        what = f"{m.group(1)} of" if m else "that for"
        return (f"Happy to — but your cart is empty and we haven't picked a dish yet. Which dish should I get {what}?"
                if m else "Your cart is empty and we haven't picked anything yet — what would you like me to change or order?")
    names_a_place = bool(re.search(r"\b(?:from|at)\s+[A-Z]", text))  # "order from Spice House 7"
    has_food = bool(words & (lexicon | _ANCHOR_WORDS)) or names_a_place or not extract_constraints(text).is_empty()
    if not has_food and (_VAGUE_RE.search(t) or len(words) <= 4):
        return ("Happy to help! What are you in the mood for — a cuisine (North Indian, South Indian, Chinese, "
                f"biryani, street food, desserts…), a specific dish, or a budget? {profile_hint}").strip()
    return None
