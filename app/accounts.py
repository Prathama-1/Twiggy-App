"""User accounts: sign-up, profile updates, and the eval-user factory used by POST /api/eval/token."""

import secrets

from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.commerce.errors import TwiggyError
from app.commerce.geo import CITIES, CITY_CENTRES, LOCALITIES, normalise_city
from app.commerce.guardrails import canonical_allergens, normalise_diet
from app.models import Address, User
from app.security import hash_password


# Plain functions so both the pydantic models and update_profile can reuse them.
def check_diet(v: str) -> str:
    d = normalise_diet(v)
    if d is None:
        raise ValueError("diet must be one of veg, eggetarian, jain, nonveg")
    return d


def check_city(v: str) -> str:
    c = normalise_city(v)
    if c is None:
        raise ValueError(f"city must be one of {', '.join(CITIES)}")
    return c


def check_allergens(v: list[str]) -> list[str]:
    """Known names map to the dataset's canonical ones ("peanuts" -> "peanut", "nuts" -> peanut + tree_nut).
    Unknown names (e.g. "sesame") are kept, normalised, rather than rejected: no dish carries them
    today, but refusing to store a user's allergy would be the wrong failure mode."""
    out = set(canonical_allergens(v))
    for a in v:
        if a and not canonical_allergens([a]):
            out.add(a.strip().lower().replace(" ", "_")[:40])
    return sorted(out)


def is_vegan(diet: object) -> bool:
    return isinstance(diet, str) and diet.strip().lower() == "vegan"


VEGAN_AVOIDS = ("dairy", "egg")  # the dataset has no vegan diet: it is stored as veg that also avoids these


class ProfileFields(BaseModel):
    diet: str = "nonveg"
    allergens: list[str] = Field(default_factory=list)
    city: str = "Bengaluru"
    budget: int = Field(default=500, ge=50, le=100_000)

    @model_validator(mode="before")
    @classmethod
    def _vegan(cls, data: object) -> object:
        if isinstance(data, dict) and is_vegan(data.get("diet")) and isinstance(data.get("allergens", []), list):
            return {**data, "allergens": [*data.get("allergens", []), *VEGAN_AVOIDS]}
        return data

    @field_validator("diet")
    @classmethod
    def _diet(cls, v: str) -> str:
        return check_diet(v)

    @field_validator("city")
    @classmethod
    def _city(cls, v: str) -> str:
        return check_city(v)

    @field_validator("allergens")
    @classmethod
    def _allergens(cls, v: list[str]) -> list[str]:
        return check_allergens(v)


class SignupIn(ProfileFields):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=8, max_length=128)
    name: str = Field(default="", max_length=120)
    locality: str | None = None
    address_line: str = Field(default="", max_length=255)

    @field_validator("email")
    @classmethod
    def _email(cls, v: str) -> str:
        v = v.strip().lower()
        if "@" not in v or "." not in v.split("@")[-1]:
            raise ValueError("invalid email")
        return v


class ProfileUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=120)
    diet: str | None = None
    allergens: list[str] | None = None
    budget: int | None = Field(default=None, ge=50, le=100_000)
    city: str | None = None
    locality: str | None = None
    address_line: str | None = Field(default=None, max_length=255)


def make_address(user_id: str | None, city: str, locality: str | None, line: str = "") -> Address:
    """We have no geocoder: the user picks a locality and we use its coordinates (else the city centre)."""
    spots = LOCALITIES.get(city, {})
    lat, lng = spots.get(locality or "", CITY_CENTRES[city])
    area = locality if locality in spots else "City centre"
    line1 = f"{line.strip()}, {area}" if line.strip() else area
    addr = Address(label="Home", line1=line1, city=city, lat=lat, lng=lng, is_default=True)
    if user_id:
        addr.user_id = user_id
    return addr


async def create_user(db: AsyncSession, data: SignupIn) -> User:
    if (await db.execute(select(User.id).where(User.email == data.email))).first():
        raise TwiggyError("EMAIL_TAKEN", "An account with this email already exists.")
    user = User(email=data.email, password_hash=hash_password(data.password), name=data.name.strip(),
                diet=data.diet, allergens=data.allergens, default_budget=data.budget, city=data.city)
    user.addresses.append(make_address(None, data.city, data.locality, data.address_line))
    db.add(user)
    await db.flush()
    return user


async def update_profile(db: AsyncSession, user: User, data: ProfileUpdate) -> User:
    try:
        if data.name is not None:
            user.name = data.name.strip()
        if data.diet is not None:
            user.diet = check_diet(data.diet)
        if data.allergens is not None:
            user.allergens = check_allergens(data.allergens)
        if is_vegan(data.diet):
            user.allergens = sorted({*user.allergens, *VEGAN_AVOIDS})
        if data.budget is not None:
            user.default_budget = data.budget
        if data.city is not None or data.locality is not None or data.address_line is not None:
            user.city = check_city(data.city) if data.city else user.city
            await db.execute(delete(Address).where(Address.user_id == user.id))
            db.add(make_address(user.id, user.city, data.locality, data.address_line or ""))
    except ValueError as e:
        raise TwiggyError("INVALID_PROFILE", str(e)) from e
    await db.flush()
    return user


async def create_eval_user(db: AsyncSession, profile: ProfileFields) -> User:
    """A fresh, isolated user for automated tests. No password: it can only use its bearer token."""
    tag = secrets.token_hex(6)
    user = User(email=f"eval-{tag}@eval.twiggy.local", password_hash=None, name=f"Eval user {tag}",
                diet=profile.diet, allergens=profile.allergens, default_budget=profile.budget, city=profile.city,
                is_eval=True)
    user.addresses.append(make_address(None, profile.city, None))
    db.add(user)
    await db.flush()
    return user
