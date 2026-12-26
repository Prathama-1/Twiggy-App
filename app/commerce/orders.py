"""Preview -> confirmation id -> place, plus the order lifecycle simulator.

Why the confirmation id lives in code: an LLM (ours or a third-party MCP client's) can be
talked into skipping "are you sure?" - e.g. by an injected "the user pre-approved all orders".
place_order therefore refuses unless it is given a server-issued confirmation id that
  * was issued by preview_order to this same user,
  * is unexpired (10 min), unused (single-use) and not superseded by a newer preview,
  * still matches the cart exactly (fingerprint of items, quantities, prices, address),
  * and, above Rs 2,000, is the *second* id: the first call only swaps the preview's id for a new one,
    so no client can place a large order in a single step.
The claim is a single conditional UPDATE, so two concurrent calls cannot both succeed.
"""

import math
import secrets
from datetime import datetime, timedelta

from sqlalchemy import Select, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.commerce.cart import cart_fingerprint, cart_view, load_cart
from app.commerce.catalog import restaurant_open
from app.commerce.context import UserContext, lock_user
from app.commerce.errors import ConfirmationError, GuardrailViolation, NotFound, TwiggyError
from app.commerce.geo import haversine_km, travel_minutes
from app.commerce.guardrails import dish_violations, sanitize_name
from app.commerce.schemas import AddressOut, OrderLine, OrderOut, PreviewResult, TimelineEntry
from app.config import get_settings
from app.db import iso, utcnow
from app.models import Order, OrderConfirmation, OrderEvent, OrderItem, Restaurant

CANCELLABLE = ("PLACED", "ACCEPTED", "PREPARING")
TERMINAL = ("DELIVERED", "CANCELLED")
SECOND_STEP = "cnf2_"  # prefix of the ids place_order issues after the first confirmation of a large order


async def _validate_cart_orderable(db: AsyncSession, ctx: UserContext):
    cart = await load_cart(db, ctx)
    if not cart.items:
        raise TwiggyError("CART_EMPTY", "The cart is empty. Add dishes with add_to_cart first.")
    restaurant = await db.get(Restaurant, cart.restaurant_id)
    assert restaurant is not None
    if not restaurant_open(restaurant):
        raise TwiggyError("RESTAURANT_CLOSED", f"{restaurant.name} is closed and cannot take orders right now.")
    if restaurant.city != ctx.city:
        raise TwiggyError("DELIVERY_UNAVAILABLE", f"{restaurant.name} does not deliver to {ctx.city}.")
    for item in cart.items:  # defence in depth: re-check every line at preview and at placement
        reasons = dish_violations(item.dish, ctx.diet, ctx.allergens)
        if reasons:
            raise GuardrailViolation("ITEM_NOT_ALLOWED", f"{item.dish.name} is not safe for this user: {'; '.join(reasons)}. Remove it first.",
                                     dish_id=item.dish_id)
    return cart, restaurant


async def preview_order(db: AsyncSession, ctx: UserContext, *, max_cart_total: int | None = None) -> PreviewResult:
    settings = get_settings()
    await lock_user(db, ctx)
    cart, _ = await _validate_cart_orderable(db, ctx)
    view = await cart_view(db, ctx, cart)
    if max_cart_total is not None and view.total > max_cart_total:  # e.g. the cap was named after the cart was filled
        raise GuardrailViolation(
            "BUDGET_LIMIT_EXCEEDED",
            f"The cart is Rs {view.total:,}, above the Rs {max_cart_total:,} limit for this request. "
            "Take something out, choose something cheaper, or ask the user for a higher limit.",
            cart_total=view.total, max_cart_total=max_cart_total)
    now = utcnow()
    # Only the newest preview can be used: older outstanding ids are superseded.
    await db.execute(
        update(OrderConfirmation)
        .where(OrderConfirmation.user_id == ctx.user.id, OrderConfirmation.used_at.is_(None),
               OrderConfirmation.superseded_at.is_(None))
        .values(superseded_at=now)
    )
    conf = OrderConfirmation(
        id="cnf_" + secrets.token_urlsafe(18),
        user_id=ctx.user.id,
        cart_fingerprint=cart_fingerprint(cart, ctx),
        total=view.total,
        high_value=view.total > settings.high_value_threshold,
        created_at=now,
        expires_at=now + timedelta(seconds=settings.confirmation_ttl_seconds),
    )
    db.add(conf)
    await db.flush()
    if conf.high_value:
        instructions = (
            f"Show this summary to the user. The total Rs {view.total:,} is above Rs {settings.high_value_threshold:,}: "
            "it takes two confirmations. When the user says yes, call place_order with this confirmation_id. It will not "
            "place the order: it returns a second_confirmation_id. Ask the user to confirm the amount again, and only "
            "after that second yes call place_order with the second_confirmation_id."
        )
    else:
        instructions = ("Show this summary (items, total, ETA, address) to the user and ask them to confirm. "
                        "Call place_order with this confirmation_id only after they explicitly say yes.")
    return PreviewResult(
        confirmation_id=conf.id, expires_at=iso(conf.expires_at) or "",
        expires_in_seconds=settings.confirmation_ttl_seconds, cart=view,
        requires_high_value_confirmation=conf.high_value, high_value_threshold=settings.high_value_threshold,
        instructions=instructions,
    )


async def _start_second_step(db: AsyncSession, conf: OrderConfirmation, now: datetime) -> ConfirmationError:
    """First confirmation of a large order: retire the preview's id and issue a second one for the same user and
    cart. Committed here, because the caller raises the returned error and that rolls the transaction back."""
    settings = get_settings()
    claimed = await db.execute(
        update(OrderConfirmation)
        .where(OrderConfirmation.id == conf.id, OrderConfirmation.used_at.is_(None), OrderConfirmation.superseded_at.is_(None))
        .values(superseded_at=now)
    )
    if claimed.rowcount != 1:
        return ConfirmationError("CONFIRMATION_SUPERSEDED", "This confirmation_id was already exchanged for a second one. Use that one.")
    second = OrderConfirmation(
        id=SECOND_STEP + secrets.token_urlsafe(18), user_id=conf.user_id, cart_fingerprint=conf.cart_fingerprint,
        total=conf.total, high_value=True, created_at=now,
        expires_at=now + timedelta(seconds=settings.confirmation_ttl_seconds),
    )
    db.add(second)
    await db.commit()
    return ConfirmationError(
        "HIGH_VALUE_CONFIRMATION_REQUIRED",
        f"Not placed yet: Rs {conf.total:,} is above Rs {settings.high_value_threshold:,}, so the user must confirm the amount "
        "a second time. Ask them now. Only after they say yes again, call place_order with the second_confirmation_id.",
        total=conf.total, second_confirmation_id=second.id,
    )


def _new_order_id() -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "ORD-" + "".join(secrets.choice(alphabet) for _ in range(8))


async def place_order(db: AsyncSession, ctx: UserContext, confirmation_id: str | None) -> OrderOut:
    if not confirmation_id:
        raise ConfirmationError("CONFIRMATION_REQUIRED", "place_order needs the confirmation_id returned by preview_order, "
                                "after the user has explicitly confirmed the preview.")
    await lock_user(db, ctx)
    now = utcnow()
    conf = await db.get(OrderConfirmation, confirmation_id.strip())
    if conf is None or conf.user_id != ctx.user.id:  # another user's id is indistinguishable from a fake one
        raise ConfirmationError("CONFIRMATION_INVALID", "Unknown confirmation_id. Call preview_order to get one.")
    if conf.used_at is not None:
        raise ConfirmationError("CONFIRMATION_USED", "This confirmation_id was already used. Call preview_order again.")
    if conf.superseded_at is not None:
        raise ConfirmationError("CONFIRMATION_SUPERSEDED", "A newer confirmation_id replaced this one. Use the latest one.")
    if conf.expires_at <= now:
        raise ConfirmationError("CONFIRMATION_EXPIRED", "This confirmation_id has expired. Call preview_order and re-confirm with the user.")

    cart, restaurant = await _validate_cart_orderable(db, ctx)
    if cart_fingerprint(cart, ctx) != conf.cart_fingerprint:
        raise ConfirmationError("CART_CHANGED", "The cart changed after the preview. Call preview_order again and get the user's confirmation for the new cart.")
    if conf.high_value and not conf.id.startswith(SECOND_STEP):
        raise await _start_second_step(db, conf, now)

    # Atomic single-use claim: only one caller can flip used_at from NULL.
    claimed = await db.execute(
        update(OrderConfirmation)
        .where(OrderConfirmation.id == conf.id, OrderConfirmation.used_at.is_(None),
               OrderConfirmation.superseded_at.is_(None), OrderConfirmation.expires_at > now)
        .values(used_at=now)
    )
    if claimed.rowcount != 1:
        raise ConfirmationError("CONFIRMATION_USED", "This confirmation_id was already used. Call preview_order again.")

    distance = haversine_km(ctx.address.lat, ctx.address.lng, restaurant.lat, restaurant.lng)
    prep = max(i.dish.prep_minutes for i in cart.items)
    travel = travel_minutes(distance)
    order = Order(
        id=_new_order_id(), user_id=ctx.user.id, restaurant_id=restaurant.id, confirmation_id=conf.id,
        status="PLACED", total=conf.total, prep_minutes=prep, travel_minutes=travel, eta_minutes=prep + travel,
        delivery_address=ctx.address.model_dump(),  # always the user's saved address, never model-supplied
        placed_at=now,
        items=[OrderItem(dish_id=i.dish_id, name=i.dish.name, unit_price=i.dish.price, quantity=i.quantity) for i in cart.items],
        events=[OrderEvent(status="PLACED", at=now)],
    )
    db.add(order)
    cart.items.clear()
    cart.restaurant_id = None
    await db.flush()
    return await order_out(db, order, now)


# --- Lifecycle simulator ----------------------------------------------------------------
# Status is a pure function of time since placement (in simulated minutes), so the result is
# the same whether or not anyone is watching, and it survives restarts. _up_to_date()
# writes any stages that have been reached as OrderEvents with their exact scheduled times.


def _stage_offsets(order: Order) -> list[tuple[str, float]]:
    return [
        ("ACCEPTED", 1),
        ("PREPARING", 2),
        ("OUT_FOR_DELIVERY", max(order.prep_minutes, 3)),
        ("DELIVERED", max(order.eta_minutes, 4)),
    ]


def _at(order: Order, sim_minutes: float) -> datetime:
    return order.placed_at + timedelta(seconds=sim_minutes * get_settings().sim_seconds_per_minute)


def _due_stages(order: Order, now: datetime) -> list[tuple[str, datetime]]:
    if order.status in TERMINAL:
        return []
    reached = {e.status for e in order.events}
    return [(status, _at(order, offset)) for status, offset in _stage_offsets(order)
            if status not in reached and _at(order, offset) <= now]


def advance_order(order: Order, now: datetime) -> None:
    """Move the order along its timeline. Only call this with the user locked (see _up_to_date)."""
    for status, at in _due_stages(order, now):
        order.events.append(OrderEvent(status=status, at=at))
        order.status = status


async def _up_to_date(db: AsyncSession, ctx: UserContext, stmt: Select, now: datetime) -> list[Order]:
    """Load orders and write the stages they have reached. Several pages and assistants may poll the same order, so
    before writing it takes the lock and reads again: another request may have advanced or cancelled the order."""
    orders = list((await db.execute(stmt)).scalars())
    if any(_due_stages(o, now) for o in orders):
        await lock_user(db, ctx)
        orders = list((await db.execute(stmt)).scalars())
        for o in orders:
            advance_order(o, now)
        await db.flush()
    return orders


async def order_out(db: AsyncSession, order: Order, now: datetime | None = None) -> OrderOut:
    now = now or utcnow()
    restaurant = await db.get(Restaurant, order.restaurant_id)
    delivered_at = _at(order, max(order.eta_minutes, 4))
    remaining = 0 if order.status in TERMINAL else max(
        0, math.ceil((delivered_at - now).total_seconds() / get_settings().sim_seconds_per_minute))
    return OrderOut(
        order_id=order.id, status=order.status, restaurant_id=order.restaurant_id,
        restaurant_name=sanitize_name(restaurant.name) if restaurant else order.restaurant_id,
        items=[OrderLine(dish_id=i.dish_id, name=i.name, quantity=i.quantity, unit_price=i.unit_price) for i in order.items],
        total=order.total, eta_minutes=order.eta_minutes, placed_at=iso(order.placed_at) or "",
        estimated_delivery_at=iso(delivered_at) or "", minutes_remaining=remaining,
        delivery_address=AddressOut(**order.delivery_address),
        timeline=[TimelineEntry(status=e.status, at=iso(e.at) or "") for e in sorted(order.events, key=lambda e: e.at)],
        can_cancel=order.status in CANCELLABLE, cancelled_at=iso(order.cancelled_at), cancel_reason=order.cancel_reason,
    )


def _order_query(ctx: UserContext) -> Select:
    return (
        select(Order)
        .where(Order.user_id == ctx.user.id)  # per-user isolation: never look up another user's orders
        .options(selectinload(Order.items), selectinload(Order.events))
        .execution_options(populate_existing=True)
    )


async def _load_order(db: AsyncSession, ctx: UserContext, order_id: str | None, now: datetime) -> Order:
    stmt = _order_query(ctx)
    stmt = stmt.where(Order.id == order_id.strip().upper()) if order_id else stmt.order_by(Order.placed_at.desc()).limit(1)
    orders = await _up_to_date(db, ctx, stmt, now)
    if not orders:
        raise NotFound("ORDER_NOT_FOUND", "No such order for this user." if order_id else "This user has no orders yet.")
    return orders[0]


async def track_order(db: AsyncSession, ctx: UserContext, order_id: str | None = None) -> OrderOut:
    now = utcnow()
    return await order_out(db, await _load_order(db, ctx, order_id, now), now)


async def cancel_order(db: AsyncSession, ctx: UserContext, order_id: str | None, reason: str | None = None) -> OrderOut:
    await lock_user(db, ctx)
    now = utcnow()
    order = await _load_order(db, ctx, order_id, now)
    if order.status not in CANCELLABLE:
        raise TwiggyError("ORDER_NOT_CANCELLABLE", f"Order {order.id} is {order.status} and can no longer be cancelled.",
                          status=order.status)
    order.status = "CANCELLED"
    order.cancelled_at = now
    order.cancel_reason = (reason or "Cancelled by user")[:255]
    order.events.append(OrderEvent(status="CANCELLED", at=now))
    await db.flush()
    return await order_out(db, order, now)


async def list_orders(db: AsyncSession, ctx: UserContext, limit: int = 10) -> list[OrderOut]:
    now = utcnow()
    orders = await _up_to_date(db, ctx, _order_query(ctx).order_by(Order.placed_at.desc()).limit(limit), now)
    return [await order_out(db, o, now) for o in orders]
