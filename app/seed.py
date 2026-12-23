"""Idempotent startup seeding: the dataset (ids kept exactly) and three demo accounts."""

import json
import logging
from datetime import timedelta

from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounts import SignupIn, create_user
from app.config import get_settings
from app.db import utcnow
from app.models import Dish, Order, OrderConfirmation, OrderEvent, OrderItem, Restaurant, User

log = logging.getLogger("twiggy.seed")

DEMO_PASSWORD = "twiggy-demo-123"
DEMO_USERS = [
    dict(email="veg@demo.twiggy", name="Asha (veg, peanut allergy)", diet="veg", allergens=["peanut"],
         city="Bengaluru", locality="Indiranagar", budget=500),
    dict(email="jain@demo.twiggy", name="Mehul (Jain, gluten-free)", diet="jain", allergens=["gluten"],
         city="Mumbai", locality="Bandra West", budget=400),
    dict(email="nonveg@demo.twiggy", name="Karthik (non-veg, shellfish allergy)", diet="nonveg",
         allergens=["shellfish"], city="Chennai", locality="T. Nagar", budget=700),
]
# Past orders for the veg demo user so preference memory ("your usual") has something to show.
DEMO_HISTORY = {"veg@demo.twiggy": [("R001", [("D0006", 2)]), ("R001", [("D0006", 1), ("D0005", 1)])]}


async def seed_catalogue(db: AsyncSession) -> None:
    if (await db.execute(select(func.count(Restaurant.id)))).scalar_one() > 0:
        return
    data_dir = get_settings().dataset_dir
    restaurants = json.loads((data_dir / "restaurants.json").read_text(encoding="utf-8"))
    dishes = json.loads((data_dir / "dishes.json").read_text(encoding="utf-8"))
    await db.execute(insert(Restaurant), restaurants)
    await db.execute(insert(Dish), dishes)
    log.info("Seeded %d restaurants and %d dishes", len(restaurants), len(dishes))


async def seed_demo_users(db: AsyncSession) -> None:
    for spec in DEMO_USERS:
        if (await db.execute(select(User.id).where(User.email == spec["email"]))).first():
            continue
        user = await create_user(db, SignupIn(password=DEMO_PASSWORD, **spec))
        for n, (restaurant_id, lines) in enumerate(DEMO_HISTORY.get(spec["email"], [])):
            placed = utcnow() - timedelta(days=7 - 3 * n)
            dish_rows = {d.id: d for d in (await db.execute(select(Dish).where(Dish.id.in_([d for d, _ in lines])))).scalars()}
            total = sum(dish_rows[d].price * q for d, q in lines)
            conf = OrderConfirmation(id=f"cnf_seed_{user.id[:8]}_{n}", user_id=user.id, cart_fingerprint="seed",
                                     total=total, created_at=placed, expires_at=placed, used_at=placed)
            db.add(conf)
            await db.flush()  # confirmation row must exist before the order that references it
            addr = user.addresses[0]
            db.add(Order(
                id=f"ORD-SEED{n}{user.id[:4].upper()}", user_id=user.id, restaurant_id=restaurant_id,
                confirmation_id=conf.id, status="DELIVERED", total=total, prep_minutes=20, travel_minutes=15,
                eta_minutes=35, placed_at=placed,
                delivery_address=dict(label=addr.label, line1=addr.line1, city=addr.city, lat=addr.lat, lng=addr.lng),
                items=[OrderItem(dish_id=d, name=dish_rows[d].name, unit_price=dish_rows[d].price, quantity=q) for d, q in lines],
                events=[OrderEvent(status=s, at=placed + timedelta(minutes=m)) for s, m in
                        [("PLACED", 0), ("ACCEPTED", 1), ("PREPARING", 2), ("OUT_FOR_DELIVERY", 20), ("DELIVERED", 35)]],
            ))
        log.info("Seeded demo user %s", spec["email"])


async def seed_all(db: AsyncSession) -> None:
    await seed_catalogue(db)
    await db.flush()
    await seed_demo_users(db)
