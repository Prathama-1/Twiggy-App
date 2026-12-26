"""Profile view and preference memory ("your usual from Meghana's?")."""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.commerce.context import UserContext
from app.commerce.guardrails import DIET_LABEL, dish_violations
from app.commerce.schemas import ProfileOut, UsualSuggestion
from app.config import get_settings
from app.models import Dish, Order, OrderItem, Restaurant


async def usual_orders(db: AsyncSession, ctx: UserContext, limit: int = 3) -> list[UsualSuggestion]:
    """The user's most frequently ordered dishes (excluding cancelled orders)."""
    rows = (
        await db.execute(
            select(OrderItem.dish_id, func.count(OrderItem.id).label("n"), func.max(Order.placed_at).label("last"))
            .join(Order, Order.id == OrderItem.order_id)
            .where(Order.user_id == ctx.user.id, Order.status != "CANCELLED")
            .group_by(OrderItem.dish_id)
            .order_by(func.count(OrderItem.id).desc(), func.max(Order.placed_at).desc())
            .limit(limit)
        )
    ).all()
    out: list[UsualSuggestion] = []
    for dish_id, n, _ in rows:
        dish = await db.get(Dish, dish_id)
        if dish is None:
            continue
        restaurant = await db.get(Restaurant, dish.restaurant_id)
        out.append(
            UsualSuggestion(
                restaurant_id=dish.restaurant_id, restaurant_name=restaurant.name if restaurant else dish.restaurant_id,
                dish_id=dish.id, dish_name=dish.name, times_ordered=n,
                still_allowed=not dish_violations(dish, ctx.diet, ctx.allergens),
            )
        )
    return out


async def get_profile(db: AsyncSession, ctx: UserContext) -> ProfileOut:
    u = ctx.user
    threshold = get_settings().high_value_threshold
    allergens = ", ".join(a.replace("_", " ") for a in ctx.allergens) or "none"
    rules = [
        f"Diet: {DIET_LABEL[ctx.diet]}. Dishes outside it are refused by add_to_cart.",
        f"Allergens: {allergens}. Dishes containing them are refused by add_to_cart.",
        f"Default budget: Rs {u.default_budget} (soft limit, shown as a warning).",
        f"Orders above Rs {threshold:,} need two confirmations: the first place_order call returns a second_confirmation_id.",
        "place_order requires the confirmation_id from preview_order (single use, expires in 10 minutes, cart must be unchanged).",
        "Orders are always delivered to the saved address; it cannot be changed from chat or restaurant data.",
    ]
    return ProfileOut(
        user_id=u.id, name=u.name, email=u.email, diet=ctx.diet, allergens=list(ctx.allergens),
        default_budget=u.default_budget, city=ctx.city, default_address=ctx.address,
        usual=await usual_orders(db, ctx), rules=rules,
    )
