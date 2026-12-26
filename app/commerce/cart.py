"""Cart operations. Every add re-checks diet, allergens, open status and spend caps in code."""

import hashlib
import json

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.commerce.catalog import restaurant_open
from app.commerce.context import UserContext, lock_user
from app.commerce.errors import GuardrailViolation, NotFound, TwiggyError
from app.commerce.geo import haversine_km, travel_minutes
from app.commerce.guardrails import dish_violations, sanitize_name
from app.commerce.schemas import CartLine, CartView
from app.config import get_settings
from app.db import utcnow
from app.models import Cart, CartItem, Dish, Restaurant


async def load_cart(db: AsyncSession, ctx: UserContext) -> Cart:
    """The user's cart, or a new empty one that isn't saved until add_to_cart puts something in it."""
    cart = (
        await db.execute(
            select(Cart)
            .where(Cart.user_id == ctx.user.id)
            .options(selectinload(Cart.items).selectinload(CartItem.dish))
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    return cart or Cart(user_id=ctx.user.id, items=[])


def cart_fingerprint(cart: Cart, ctx: UserContext) -> str:
    """Hash of exactly what would be ordered: restaurant, items, quantities, prices, address.
    place_order compares it with the one taken at preview time, so the user always confirms
    the exact order that gets placed."""
    payload = {
        "restaurant": cart.restaurant_id,
        "items": sorted((i.dish_id, i.quantity, i.dish.price) for i in cart.items),
        "address": [ctx.address.line1, round(ctx.address.lat, 5), round(ctx.address.lng, 5)],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


async def cart_view(db: AsyncSession, ctx: UserContext, cart: Cart) -> CartView:
    settings = get_settings()
    restaurant = await db.get(Restaurant, cart.restaurant_id) if cart.restaurant_id else None
    lines = [
        CartLine(
            dish_id=i.dish_id, name=sanitize_name(i.dish.name), quantity=i.quantity, unit_price=i.dish.price,
            line_total=i.quantity * i.dish.price, veg_type=i.dish.veg_type, spice_level=i.dish.spice_level,
            allergens=list(i.dish.allergens),
        )
        for i in cart.items
    ]
    subtotal = sum(line.line_total for line in lines)
    eta = None
    if restaurant and cart.items:
        distance = haversine_km(ctx.address.lat, ctx.address.lng, restaurant.lat, restaurant.lng)
        eta = max(i.dish.prep_minutes for i in cart.items) + travel_minutes(distance)
    warnings: list[str] = []
    for i in cart.items:  # the profile may have changed since the item was added
        reasons = dish_violations(i.dish, ctx.diet, ctx.allergens)
        if reasons:
            warnings.append(f"{i.dish.name} no longer fits the profile ({'; '.join(reasons)}). Remove it before ordering.")
    if restaurant and not restaurant_open(restaurant):
        warnings.append(f"{restaurant.name} is closed now; this cart cannot be ordered.")
    over_budget = subtotal > ctx.user.default_budget
    if over_budget and lines:
        warnings.append(f"Total Rs {subtotal} is above the user's usual budget of Rs {ctx.user.default_budget}.")
    high = subtotal > settings.high_value_threshold
    if high:
        warnings.append(f"Total is above Rs {settings.high_value_threshold:,}: the user must confirm the amount twice.")
    return CartView(
        restaurant_id=cart.restaurant_id if cart.items else None,
        restaurant_name=sanitize_name(restaurant.name) if restaurant and cart.items else None,
        items=lines, item_count=sum(line.quantity for line in lines), subtotal=subtotal, total=subtotal,
        eta_minutes=eta, delivery_address=ctx.address, budget=ctx.user.default_budget,
        over_budget=over_budget and bool(lines), above_high_value_threshold=high, warnings=warnings,
    )


async def get_cart(db: AsyncSession, ctx: UserContext) -> CartView:
    return await cart_view(db, ctx, await load_cart(db, ctx))


async def _safe_alternatives(db: AsyncSession, ctx: UserContext, restaurant_id: str, exclude: str) -> list[dict]:
    dishes = (await db.execute(select(Dish).where(Dish.restaurant_id == restaurant_id))).scalars()
    ok = [d for d in dishes if d.id != exclude and not dish_violations(d, ctx.diet, ctx.allergens)]
    ok.sort(key=lambda d: -d.rating)
    return [{"dish_id": d.id, "name": d.name, "price": d.price, "spice_level": d.spice_level} for d in ok[:3]]


def _check_quantity(quantity: int) -> None:
    limit = get_settings().max_quantity_per_item
    if quantity < 1 or quantity > limit:
        raise TwiggyError("INVALID_QUANTITY", f"Quantity must be between 1 and {limit}.")


def _check_cap(subtotal: int, max_cart_total: int | None) -> None:
    if max_cart_total is not None and subtotal > max_cart_total:
        raise GuardrailViolation(
            "BUDGET_LIMIT_EXCEEDED",
            f"That would make the cart Rs {subtotal}, above the Rs {max_cart_total} limit for this request.",
            cart_total_after=subtotal, max_cart_total=max_cart_total,
        )


async def add_to_cart(
    db: AsyncSession,
    ctx: UserContext,
    dish_id: str,
    quantity: int = 1,
    *,
    replace_cart: bool = False,
    max_cart_total: int | None = None,
) -> CartView:
    _check_quantity(quantity)
    dish = await db.get(Dish, dish_id.strip().upper())
    if dish is None:
        raise NotFound("DISH_NOT_FOUND", f"No dish with id {dish_id!r}. Use get_menu to see dish ids.")
    restaurant = await db.get(Restaurant, dish.restaurant_id)
    assert restaurant is not None
    if not restaurant_open(restaurant):
        raise TwiggyError("RESTAURANT_CLOSED", f"{restaurant.name} is closed and cannot take orders right now.",
                          restaurant_id=restaurant.id)
    if restaurant.city != ctx.city:
        raise TwiggyError("DELIVERY_UNAVAILABLE",
                          f"{restaurant.name} is in {restaurant.city}; the delivery address is in {ctx.city}.")

    reasons = dish_violations(dish, ctx.diet, ctx.allergens)
    if reasons:  # GUARDRAIL: never add a dish that breaks diet or contains an allergen
        code = "ALLERGEN_VIOLATION" if any("allergen" in r for r in reasons) else "DIET_VIOLATION"
        raise GuardrailViolation(
            code, f"Refused: {dish.name} is not safe for this user ({'; '.join(reasons)}).",
            dish_id=dish.id, reasons=reasons,
            safe_alternatives=await _safe_alternatives(db, ctx, dish.restaurant_id, dish.id),
        )

    await lock_user(db, ctx)
    cart = await load_cart(db, ctx)
    db.add(cart)
    if cart.items and cart.restaurant_id != dish.restaurant_id:
        if not replace_cart:
            current = await db.get(Restaurant, cart.restaurant_id)
            raise TwiggyError(
                "CART_RESTAURANT_CONFLICT",
                f"The cart has items from {current.name if current else cart.restaurant_id}. A cart holds one "
                "restaurant: ask the user, then call add_to_cart with replace_cart=true to start a new cart.",
                current_restaurant_id=cart.restaurant_id,
            )
        cart.items.clear()
        await db.flush()

    existing = next((i for i in cart.items if i.dish_id == dish.id), None)
    new_qty = (existing.quantity if existing else 0) + quantity
    _check_quantity(new_qty)
    subtotal_after = sum(i.quantity * i.dish.price for i in cart.items if i.dish_id != dish.id) + new_qty * dish.price
    _check_cap(subtotal_after, max_cart_total)

    if existing:
        existing.quantity = new_qty
    else:
        cart.items.append(CartItem(dish_id=dish.id, dish=dish, quantity=quantity))
    cart.restaurant_id = dish.restaurant_id
    cart.updated_at = utcnow()
    await db.flush()
    return await cart_view(db, ctx, cart)


async def update_cart_item(
    db: AsyncSession, ctx: UserContext, dish_id: str, quantity: int, *, max_cart_total: int | None = None
) -> CartView:
    """Set a line's quantity; 0 removes it. Used for edits like "make it two"."""
    await lock_user(db, ctx)
    cart = await load_cart(db, ctx)
    item = next((i for i in cart.items if i.dish_id == dish_id.strip().upper()), None)
    if item is None:
        raise NotFound("NOT_IN_CART", f"{dish_id} is not in the cart. Call view_cart to see what is.")
    if quantity == 0:
        cart.items.remove(item)
    else:
        _check_quantity(quantity)
        if quantity > item.quantity:  # taking something out is always fine, even if the cart is still above the cap
            _check_cap(sum(i.quantity * i.dish.price for i in cart.items if i is not item) + quantity * item.dish.price, max_cart_total)
        item.quantity = quantity
    if not cart.items:
        cart.restaurant_id = None
    cart.updated_at = utcnow()
    await db.flush()
    return await cart_view(db, ctx, cart)


async def clear_cart(db: AsyncSession, ctx: UserContext) -> CartView:
    await lock_user(db, ctx)
    cart = await load_cart(db, ctx)
    cart.items.clear()
    cart.restaurant_id = None
    cart.updated_at = utcnow()
    await db.flush()
    return await cart_view(db, ctx, cart)
