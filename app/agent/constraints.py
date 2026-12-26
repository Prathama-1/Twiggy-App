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

_NUM = r"(\d{2,6})(?!\d)"
_CURRENCY = r"(?:rs\.?|inr|₹|rupees?)"
_UNIT = r"(?:min|mins|minutes|m|hrs?|hours?|km|kms|kilomet(?:er|re)s?)\b"
# After a number: it isn't a cap on the whole order if it's a time or distance ("30-40 minutes") or a price per item.
_NOT_A_TOTAL = (rf"(?!\s*(?:(?:-|–|to)\s*\d+\s*)?{_UNIT})"
                rf"(?!\s*{_CURRENCY}?\s*(?:each\b|apiece\b|per\s+(?:person|head|plate|dish|item|piece)\b))")


@dataclass
class Constraints:
    avoid_allergens: list[str] = field(default_factory=list)
    diet: str | None = None
    max_total: int | None = None
    max_eta_minutes: int | None = None
    min_spice: int | None = None
    max_spice: int | None = None
    no_max: bool = False  # "forget the budget": drop the cap named earlier
    wanted: str | None = None  # "10 paneer biryanis": kept as a reminder, not a limit

    def is_empty(self) -> bool:
        return not (self.avoid_allergens or self.diet or self.max_total or self.max_eta_minutes
                    or self.min_spice is not None or self.max_spice is not None or self.no_max)


_ALLERGEN_WORDS = (
    r"peanuts?|groundnuts?|moongphali|tree ?nuts?|nuts?|cashews?|kaju|almonds?|badam|walnuts?|pistachios?|pista|"
    r"dairy|milk|lactose|cheese|paneer|ghee|butter|cream|curd|yogurt|gluten|wheat|maida|soy|soya|soybeans?|"
    r"eggs?|anda|shellfish|prawns?|shrimps?|crabs?|lobsters?|jhinga"
)
# Words that rarely start a dish name, so "avoid peanuts and soy" is a list but "no peanuts, paneer biryani" isn't.
_PLAIN_ALLERGENS = r"peanuts?|groundnuts?|tree ?nuts?|nuts?|dairy|milk|lactose|gluten|wheat|maida|soy|soya|eggs?|shellfish"
_ALLERGEN_LIST = (rf"(?:{_ALLERGEN_WORDS})\b(?:\s*(?:,?\s*\b(?:or|nor)\b|/)\s*(?:any\s+)?(?:{_ALLERGEN_WORDS})\b"
                  rf"|\s*(?:,\s*and\b|,|\band\b|&)\s*(?:{_PLAIN_ALLERGENS})\b)*")
_ALLERGEN_PATTERNS = [
    rf"\b(?:no|without|avoid|skip|minus|hold the|exclude|bina)\s+(?:any\s+)?({_ALLERGEN_LIST})",
    rf"\ballerg(?:ic|y|ies)\s*(?:to|:|is|are)\s*(?:both\s+|all\s+)?"
    rf"((?:{_ALLERGEN_WORDS})\b(?:\s*(?:,\s*and\b|,|\band\b|&|\bor\b|/)\s*(?:{_ALLERGEN_WORDS})\b)*)",
    rf"\b((?:(?:{_PLAIN_ALLERGENS})\s*(?:\band\b|&|\bor\b|/)\s*)*(?:{_ALLERGEN_WORDS}))[\s-]*(?:se\s+)?"
    r"(?:free|allergy|allergies|allergic|intolerant|intolerance)\b",
    rf"\b(?:can'?t|cannot|don'?t|do not|never)\s+(?:eat|have|want|add|put|use|include|give me)\s+(?:any\s+)?({_ALLERGEN_LIST})",
]


# "order 10 paneer biryanis" -> "10 paneer biryanis". A number of people, minutes, rupees or stars isn't a number of dishes.
_PORTIONS = re.compile(
    r"\b(\d{1,2}|two|three|four|five|six|seven|eight|nine|ten|twelve|fifteen|twenty)\s+(?:x\s+)?"
    r"((?!(?:min|mins|minutes?|hrs?|hours?|kms?|rs|rupees?|inr|people|persons?|friends|guests|kids|adults|stars?|rating|or|to|and|of|"
    r"max|se|tak|ke|am|pm|for|in|please|more|less|x)\b)[a-z]+"
    r"(?:\s+(?!(?:for|from|in|under|below|within|with|without|that|which|and|or|please|pls|at|to|no|by|on|as|today|tonight|now|but|less|max)\b)[a-z]+){0,3})")
_NOT_PORTIONS_BEFORE = re.compile(r"(?:\b(?:for|in|within|under|below|above|over|than|least|most|level|spice|rs|flat|room|sector|make it)\s*|[.\d₹:/-])$")


def _portions(t: str) -> str | None:
    for m in _PORTIONS.finditer(t):
        if m.group(1) not in ("0", "1") and not _NOT_PORTIONS_BEFORE.search(t[:m.start()]):
            return f"{m.group(1)} {m.group(2)}"
    return None


def _plain_numbers(t: str) -> str:
    """"1,200" and "1,00,000" lose their commas; "2k" and "1.5k" are written out."""
    t = re.sub(r"(?<=\d),(?=\d{2,3}(?!\d))", "", t)
    return re.sub(r"\b(\d{1,3}(?:\.\d+)?)k\b", lambda m: str(round(float(m.group(1)) * 1000)), t)


def extract_constraints(text: str) -> Constraints:
    t = _plain_numbers(" " + text.lower().replace("’", "'") + " ")
    c = Constraints()

    found: list[str] = []
    for pat in _ALLERGEN_PATTERNS:
        for m in re.finditer(pat, t):
            found.extend(re.findall(rf"\b(?:{_ALLERGEN_WORDS})\b", m.group(1)))
    if re.search(r"\begg-?less\b", t):
        found.append("egg")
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
    elif m := re.search(r"\b(?:no|without|avoid|don'?t (?:eat|want))\s+(?:any\s+)?(meat|non[\s-]?veg)", t):
        c.diet = "eggetarian" if m.group(1) == "meat" else "veg"

    m = (re.search(rf"\b(?:under|below|less than|within|max(?:imum)?|(?:budget|limit)(?:\s*(?:'s|:|of|is|to|now|at)(?![a-z]))*|up ?to|upto|not more than|no more than|at most|nothing (?:above|over|more than)|not (?:above|over))\s*{_CURRENCY}?\s*{_NUM}{_NOT_A_TOTAL}", t)
         or re.search(rf"{_CURRENCY}\s*{_NUM}\s*(?:max|or less|budget|tak|ke andar|limit)", t)
         or re.search(rf"\b{_NUM}\s*{_CURRENCY}?\s*(?:se kam|ke andar|tak)\b", t))
    if m:
        c.max_total = int(m.group(1))
    elif re.search(r"\b(?:no|without|forget|ignore|remove|drop)\s+(?:about\s+)?(?:the\s+|my\s+|any\s+)?(?:price\s+|spending\s+)?(?:budget|limit)\b"
                   r"|\b(?:price|cost|budget|money)\s+(?:doesn'?t matter|does not matter|is no issue|is not an issue|no bar)\b", t):
        c.no_max = True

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
    c.wanted = _portions(t)
    return c


def merge(session: dict, new: Constraints) -> dict:
    """Allergens accumulate (safety first) and diet only tightens; the latest spend/time/spice preference wins."""
    merged = dict(session)
    merged["avoid_allergens"] = sorted(set(session.get("avoid_allergens", [])) | set(new.avoid_allergens))
    if new.diet:
        merged["diet"] = stricter_diet(session.get("diet"), new.diet)
    if new.no_max:
        merged.pop("max_total", None)
    for key in ("max_total", "max_eta_minutes"):
        if getattr(new, key):
            merged[key] = getattr(new, key)
    if new.wanted:
        merged["wanted"] = new.wanted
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
_QUESTION_START = {"is", "are", "am", "was", "do", "does", "did", "can", "could", "will", "would", "should", "shall", "kya"}
_CLEAR_YES = {"yes", "yeah", "yep", "yup", "haan", "confirm", "confirmed", "place", "proceed"}
_ME = {"i", "i'm", "im", "am", "my"}  # fine in "yes, I confirm", but "I'm fine" or "I'm done" isn't a yes


def is_affirmative(text: str) -> bool:
    """True only for a pure confirmation like "yes", "yes, place it", "haan kar do". Anything that also
    asks for a change ("yes but make it two") or asks a question ("is this correct?") is not a confirmation."""
    words = re.findall(r"[a-z']+", text.lower().replace("’", "'"))
    if not words or len(words) > 8:
        return False
    if "?" in text or words[0] in _QUESTION_START or words[:2] == ["ha", "ha"]:
        return False
    if any(w in _NEGATIONS for w in words):
        return False
    if re.search(r"\d", text):
        return False
    filler = _YES_FILLER | _ME if _CLEAR_YES & set(words) else _YES_FILLER
    return any(w in _YES_STRONG for w in words) and all(w in _YES_STRONG or w in filler for w in words)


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
         A short message like "place it" is about the cart if there is one, so that goes to the LLM.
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
    if not has_food and (_VAGUE_RE.search(t) or (len(words) <= 4 and cart_items == 0)):
        return ("Happy to help! What are you in the mood for — a cuisine (North Indian, South Indian, Chinese, "
                f"biryani, street food, desserts…), a specific dish, or a budget? {profile_hint}").strip()
    return None
