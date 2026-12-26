"""The per-request view of a user that every commerce service works from."""

from dataclasses import dataclass

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.commerce.geo import CITY_CENTRES
from app.commerce.guardrails import canonical_allergens, normalise_diet, stricter_diet
from app.commerce.schemas import AddressOut
from app.models import Address, User


@dataclass(frozen=True)
class UserContext:
    user: User
    address: AddressOut
    diet: str  # effective diet: the profile's, possibly tightened for this request
    allergens: tuple[str, ...]  # profile allergens + any extra ones named in this request

    @property
    def city(self) -> str:
        return self.address.city


async def lock_user(db: AsyncSession, ctx: UserContext) -> None:
    """Let one request at a time change this user's cart and orders; the others wait until it commits.
    Assistants do send several tool calls at once, and each one reads, checks and then writes. An UPDATE that changes
    nothing takes the row lock on Postgres and the write lock on SQLite (which has no SELECT ... FOR UPDATE)."""
    await db.execute(update(User).where(User.id == ctx.user.id).values(is_eval=User.is_eval)
                     .execution_options(synchronize_session=False))


async def default_address(db: AsyncSession, user: User) -> AddressOut:
    addr = (
        await db.execute(
            select(Address).where(Address.user_id == user.id).order_by(Address.is_default.desc()).limit(1)
        )
    ).scalar_one_or_none()
    if addr:
        return AddressOut(label=addr.label, line1=addr.line1, city=addr.city, lat=addr.lat, lng=addr.lng)
    lat, lng = CITY_CENTRES.get(user.city, CITY_CENTRES["Bengaluru"])
    return AddressOut(label="Default", line1=f"City centre, {user.city}", city=user.city, lat=lat, lng=lng)


async def build_context(
    db: AsyncSession, user: User, *, diet: str | None = None, avoid_allergens: list[str] | None = None
) -> UserContext:
    """Request-level constraints can only tighten the profile: a stricter diet, more allergens."""
    return UserContext(
        user=user,
        address=await default_address(db, user),
        diet=stricter_diet(user.diet, normalise_diet(diet)),
        allergens=tuple(sorted(set(user.allergens) | set(canonical_allergens(avoid_allergens)))),
    )
