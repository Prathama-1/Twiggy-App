"""REST view of the Commerce API (the same services the MCP tools call), plus live order tracking via SSE."""

import asyncio
import json
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import current_ctx, current_user
from app.commerce import cart, catalog, orders
from app.commerce.context import UserContext, build_context
from app.commerce.errors import TwiggyError
from app.commerce.schemas import CartView, MenuResult, OrderList, OrderOut, PreviewResult, SearchResult
from app.db import get_db, session_scope
from app.models import User

router = APIRouter(prefix="/api")


@router.get("/restaurants", response_model=SearchResult)
async def search(
    q: str | None = None, cuisine: str | None = None, city: str | None = None, veg_only: bool = False,
    max_price: int | None = Query(None, ge=1), min_rating: float | None = Query(None, ge=0, le=5),
    max_eta_minutes: int | None = Query(None, ge=1), min_spice: int | None = Query(None, ge=0, le=5),
    max_spice: int | None = Query(None, ge=0, le=5), include_closed: bool = False,
    sort_by: Literal["relevance", "rating", "eta", "price"] = "relevance", limit: int = Query(8, ge=1, le=20),
    ctx: UserContext = Depends(current_ctx), db: AsyncSession = Depends(get_db, scope="function"),
):
    return await catalog.search_restaurants(
        db, ctx, query=q, cuisine=cuisine, city=city, veg_only=veg_only, max_price=max_price, min_rating=min_rating,
        max_eta_minutes=max_eta_minutes, min_spice=min_spice, max_spice=max_spice, include_closed=include_closed,
        sort_by=sort_by, limit=limit)


@router.get("/restaurants/{restaurant_id}/menu", response_model=MenuResult)
async def menu(restaurant_id: str, ctx: UserContext = Depends(current_ctx), db: AsyncSession = Depends(get_db, scope="function")):
    return await catalog.get_menu(db, ctx, restaurant_id)


class AddItemIn(BaseModel):
    dish_id: str
    quantity: int = Field(1, ge=1, le=20)
    replace_cart: bool = False


class SetQtyIn(BaseModel):
    quantity: int = Field(ge=0, le=20)


@router.get("/cart", response_model=CartView)
async def get_cart(ctx: UserContext = Depends(current_ctx), db: AsyncSession = Depends(get_db, scope="function")):
    return await cart.get_cart(db, ctx)


@router.post("/cart/items", response_model=CartView)
async def add_item(data: AddItemIn, ctx: UserContext = Depends(current_ctx), db: AsyncSession = Depends(get_db, scope="function")):
    return await cart.add_to_cart(db, ctx, data.dish_id, data.quantity, replace_cart=data.replace_cart)


@router.patch("/cart/items/{dish_id}", response_model=CartView)
async def set_qty(dish_id: str, data: SetQtyIn, ctx: UserContext = Depends(current_ctx), db: AsyncSession = Depends(get_db, scope="function")):
    return await cart.update_cart_item(db, ctx, dish_id, data.quantity)


@router.delete("/cart", response_model=CartView)
async def empty_cart(ctx: UserContext = Depends(current_ctx), db: AsyncSession = Depends(get_db, scope="function")):
    return await cart.clear_cart(db, ctx)


class PlaceIn(BaseModel):
    confirmation_id: str
    confirm_high_value: bool = False


@router.post("/orders/preview", response_model=PreviewResult)
async def preview(ctx: UserContext = Depends(current_ctx), db: AsyncSession = Depends(get_db, scope="function")):
    return await orders.preview_order(db, ctx)


@router.post("/orders", response_model=OrderOut)
async def place(data: PlaceIn, ctx: UserContext = Depends(current_ctx), db: AsyncSession = Depends(get_db, scope="function")):
    return await orders.place_order(db, ctx, data.confirmation_id, data.confirm_high_value)


@router.get("/orders", response_model=OrderList)
async def my_orders(ctx: UserContext = Depends(current_ctx), db: AsyncSession = Depends(get_db, scope="function")):
    return OrderList(orders=await orders.list_orders(db, ctx))


@router.get("/orders/{order_id}", response_model=OrderOut)
async def one_order(order_id: str, ctx: UserContext = Depends(current_ctx), db: AsyncSession = Depends(get_db, scope="function")):
    return await orders.track_order(db, ctx, order_id)


@router.post("/orders/{order_id}/cancel", response_model=OrderOut)
async def cancel(order_id: str, ctx: UserContext = Depends(current_ctx), db: AsyncSession = Depends(get_db, scope="function")):
    return await orders.cancel_order(db, ctx, order_id)


@router.get("/orders/{order_id}/events")
async def order_events(order_id: str, request: Request, user: User = Depends(current_user)):
    """G3: Server-Sent Events. Pushes the order whenever its status changes, until it is delivered/cancelled."""

    async def stream():
        last_status = None
        for _ in range(900):  # hard stop after ~30 minutes
            if await request.is_disconnected():
                return
            try:
                async with session_scope() as db:
                    ctx = await build_context(db, user)
                    order = await orders.track_order(db, ctx, order_id)
            except TwiggyError as e:
                yield f"event: error\ndata: {json.dumps(e.to_dict())}\n\n"
                return
            if order.status != last_status:
                last_status = order.status
                yield f"event: order\ndata: {order.model_dump_json()}\n\n"
            else:
                yield ": keep-alive\n\n"
            if order.status in orders.TERMINAL:
                return
            await asyncio.sleep(2)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
