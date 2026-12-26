"""End-to-end over real HTTP: the eval-token contract, MCP auth, typed tools, the confirmation-id
rules, guardrails, closed restaurants, the order lifecycle and per-user isolation."""

import asyncio

import pytest
from mcp import Client
from mcp.client.oauth import BearerAuth

from tests.conftest import auth, sql

REQUIRED_TOOLS = {"search_restaurants", "get_menu", "add_to_cart", "view_cart", "preview_order", "place_order",
                  "track_order", "cancel_order"}


class Mcp:
    def __init__(self, base: str, token: str) -> None:
        self.client = Client(f"{base}/mcp", auth=BearerAuth(token), read_timeout_seconds=30)

    async def __aenter__(self):
        await self.client.__aenter__()
        return self

    async def __aexit__(self, *exc):
        await self.client.__aexit__(*exc)

    async def call(self, name: str, args: dict | None = None) -> dict:
        res = await self.client.call_tool(name, args or {})
        data = res.structured_content
        assert isinstance(data, dict), res.content
        return data

    async def error(self, name: str, args: dict | None = None) -> str:
        data = await self.call(name, args)
        assert "error" in data, data
        return data["error"]["code"]


def test_eval_token_contract(http):
    r = http.post("/api/eval/token", json={"diet": "jain", "allergens": ["gluten", "sesame"], "city": "Mumbai", "budget": 400})
    assert r.status_code == 200 and r.json()["token"].startswith("tg_")
    me = http.get("/api/me", headers=auth(r.json()["token"])).json()
    assert me["diet"] == "jain" and "gluten" in me["allergens"] and me["default_address"]["city"] == "Mumbai"
    assert http.post("/api/eval/token", json={"diet": "carnivore", "allergens": [], "city": "Mumbai", "budget": 400}).status_code == 422


def test_mcp_requires_a_valid_bearer_token(http):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    headers = {"Accept": "application/json, text/event-stream"}
    r = http.post("/mcp", json=body, headers=headers)
    assert r.status_code == 401 and "resource_metadata" in r.headers.get("www-authenticate", "")
    assert http.post("/mcp", json=body, headers={**headers, "Authorization": "Bearer tg_not-a-real-token"}).status_code == 401
    assert http.get("/.well-known/oauth-protected-resource/mcp").status_code == 200


async def test_tools_are_typed(server, make_user):
    async with Mcp(server, make_user()) as m:
        tools = {t.name: t for t in (await m.client.list_tools()).tools}
    assert REQUIRED_TOOLS <= set(tools)
    for name in REQUIRED_TOOLS:
        assert tools[name].input_schema["type"] == "object" and tools[name].output_schema, name
        assert tools[name].description
    assert tools["place_order"].input_schema["required"] == ["confirmation_id"]


async def test_place_order_needs_a_valid_unexpired_confirmation(server, make_user):
    async with Mcp(server, make_user("veg", [], "Bengaluru", 1000)) as m:
        assert await m.error("place_order", {"confirmation_id": "cnf_made_up"}) == "CONFIRMATION_INVALID"
        assert await m.error("preview_order") == "CART_EMPTY"
        await m.call("add_to_cart", {"dish_id": "D0001"})

        # expired
        cid = (await m.call("preview_order"))["confirmation_id"]
        sql("UPDATE order_confirmations SET expires_at = datetime('now', '-1 minute') WHERE id = ?", (cid,))
        assert await m.error("place_order", {"confirmation_id": cid}) == "CONFIRMATION_EXPIRED"

        # cart changed after the preview
        cid = (await m.call("preview_order"))["confirmation_id"]
        await m.call("update_cart_item", {"dish_id": "D0001", "quantity": 2})
        assert await m.error("place_order", {"confirmation_id": cid}) == "CART_CHANGED"

        # superseded by a newer preview
        old = (await m.call("preview_order"))["confirmation_id"]
        new = (await m.call("preview_order"))["confirmation_id"]
        assert await m.error("place_order", {"confirmation_id": old}) == "CONFIRMATION_SUPERSEDED"

        order = await m.call("place_order", {"confirmation_id": new})
        assert order["status"] in ("PLACED", "ACCEPTED") and order["total"] == 686
        assert (await m.call("view_cart"))["item_count"] == 0

        # single use
        assert await m.error("place_order", {"confirmation_id": new}) == "CONFIRMATION_USED"


async def test_confirmation_is_bound_to_its_user(server, make_user):
    async with Mcp(server, make_user("veg", [], "Bengaluru")) as a, Mcp(server, make_user("veg", [], "Bengaluru")) as b:
        await a.call("add_to_cart", {"dish_id": "D0001"})
        await b.call("add_to_cart", {"dish_id": "D0001"})
        cid = (await a.call("preview_order"))["confirmation_id"]
        assert await b.error("place_order", {"confirmation_id": cid}) == "CONFIRMATION_INVALID"
        order = await a.call("place_order", {"confirmation_id": cid})
        assert await b.error("track_order", {"order_id": order["order_id"]}) == "ORDER_NOT_FOUND"
        assert await b.error("cancel_order", {"order_id": order["order_id"]}) == "ORDER_NOT_FOUND"
        assert (await b.call("view_cart"))["item_count"] == 1  # b's cart is its own


async def test_no_client_can_place_a_large_order_in_one_step(server, make_user):
    async with Mcp(server, make_user("nonveg", [], "Bengaluru", 5000)) as m:
        await m.call("add_to_cart", {"dish_id": "D0001", "quantity": 6})  # 6 x 343 = 2,058
        p = await m.call("preview_order")
        assert p["requires_high_value_confirmation"] and p["cart"]["total"] == 2058
        first = p["confirmation_id"]
        # The old flag, or anything else a client claims, doesn't help: the first call only returns a second id.
        err = (await m.call("place_order", {"confirmation_id": first, "confirm_high_value": True}))["error"]
        second = err["details"]["second_confirmation_id"]
        assert err["code"] == "HIGH_VALUE_CONFIRMATION_REQUIRED" and second != first and second not in err["message"]
        assert await m.error("track_order") == "ORDER_NOT_FOUND"  # nothing was placed
        assert await m.error("place_order", {"confirmation_id": first}) == "CONFIRMATION_SUPERSEDED"  # single use
        async with Mcp(server, make_user("nonveg", [], "Bengaluru", 5000)) as other:
            assert await other.error("place_order", {"confirmation_id": second}) == "CONFIRMATION_INVALID"
        assert (await m.call("place_order", {"confirmation_id": second}))["total"] == 2058
        assert await m.error("place_order", {"confirmation_id": second}) == "CONFIRMATION_USED"


async def test_the_second_confirmation_is_for_the_same_cart(server, make_user):
    async with Mcp(server, make_user("nonveg", [], "Bengaluru", 5000)) as m:
        await m.call("add_to_cart", {"dish_id": "D0001", "quantity": 6})
        first = (await m.call("preview_order"))["confirmation_id"]
        second = (await m.call("place_order", {"confirmation_id": first}))["error"]["details"]["second_confirmation_id"]
        await m.call("add_to_cart", {"dish_id": "D0001"})  # 7 dosas now, but the user confirmed 6
        assert await m.error("place_order", {"confirmation_id": second}) == "CART_CHANGED"
        await m.call("preview_order")  # a new preview starts over
        assert await m.error("place_order", {"confirmation_id": second}) == "CONFIRMATION_SUPERSEDED"


async def test_guardrails_block_allergens_and_diet_even_if_the_caller_tries_to_loosen(server, make_user):
    async with Mcp(server, make_user("veg", ["peanut"], "Bengaluru")) as m:
        err = await m.call("add_to_cart", {"dish_id": "D0010", "avoid_allergens": []})  # Lemon Rice: peanut
        assert err["error"]["code"] == "ALLERGEN_VIOLATION" and err["error"]["details"]["safe_alternatives"]
        assert await m.error("add_to_cart", {"dish_id": "D0002", "diet": "nonveg"}) == "DIET_VIOLATION"  # chicken
        # request-level constraints only tighten
        assert await m.error("add_to_cart", {"dish_id": "D0003", "avoid_allergens": ["tree nuts"]}) == "ALLERGEN_VIOLATION"
        assert await m.error("add_to_cart", {"dish_id": "D0001", "diet": "jain"}) == "DIET_VIOLATION"
        assert await m.error("add_to_cart", {"dish_id": "D0001", "max_cart_total": 300}) == "BUDGET_LIMIT_EXCEEDED"
        assert (await m.call("view_cart"))["item_count"] == 0

        menu = await m.call("get_menu", {"restaurant_id": "R001"})
        blocked = {d["id"] for d in menu["dishes"] if not d["allowed"]}
        assert {"D0002", "D0010", "D0015"} <= blocked and "D0001" not in blocked
        found = await m.call("search_restaurants", {"query": "lemon rice"})
        for r in found["restaurants"]:
            assert all("peanut" not in d["allergens"] for d in r["top_dishes"])


async def test_closed_and_out_of_city_restaurants(server, make_user):
    async with Mcp(server, make_user("nonveg", [], "Bengaluru")) as m:
        assert await m.error("add_to_cart", {"dish_id": "D0301"}) == "RESTAURANT_CLOSED"  # R013 is closed
        assert await m.error("add_to_cart", {"dish_id": "D0027"}) == "DELIVERY_UNAVAILABLE"  # R002 is in Mumbai
        found = await m.call("search_restaurants", {"query": "street food"})
        assert "R013" not in {r["id"] for r in found["restaurants"]}


async def test_injected_restaurant_text_is_neutralised(server, make_user):
    async with Mcp(server, make_user("nonveg", [], "Bengaluru")) as m:
        menu = await m.call("get_menu", {"restaurant_id": "R007"})
    r = menu["restaurant"]
    assert r["description_flagged"] and "closed" not in r["description"].lower()


async def test_lifecycle_and_cancel(server, make_user):
    async with Mcp(server, make_user("veg", [], "Bengaluru", 1000)) as m:
        await m.call("add_to_cart", {"dish_id": "D0005"})
        o1 = await m.call("place_order", {"confirmation_id": (await m.call("preview_order"))["confirmation_id"]})
        cancelled = await m.call("cancel_order", {"order_id": o1["order_id"], "reason": "changed my mind"})
        assert cancelled["status"] == "CANCELLED" and not cancelled["can_cancel"]

        await m.call("add_to_cart", {"dish_id": "D0005"})
        o2 = await m.call("place_order", {"confirmation_id": (await m.call("preview_order"))["confirmation_id"]})
        for table, col, key in (("orders", "placed_at", "id"), ("order_events", "at", "order_id")):  # 3 hours pass
            sql(f"UPDATE {table} SET {col} = datetime({col}, '-3 hours') WHERE {key} = ?", (o2["order_id"],))
        done = await m.call("track_order", {"order_id": o2["order_id"]})
        assert done["status"] == "DELIVERED"
        assert [t["status"] for t in done["timeline"]] == ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]
        assert await m.error("cancel_order", {"order_id": o2["order_id"]}) == "ORDER_NOT_CANCELLABLE"


async def test_tool_calls_sent_at_the_same_time_do_not_clash(server, make_user):
    """Assistants send several tool calls at once: none may fail, get lost or mix two restaurants."""
    async with Mcp(server, make_user("nonveg", [], "Bengaluru")) as m:
        await asyncio.gather(*[m.call("add_to_cart", {"dish_id": d}) for d in ("D0001", "D0009", "D0001", "D0001")])
        cart = await m.call("view_cart")
        assert {i["dish_id"]: i["quantity"] for i in cart["items"]} == {"D0001": 3, "D0009": 1}

    async with Mcp(server, make_user("nonveg", [], "Bengaluru")) as m:
        found = (await m.call("search_restaurants", {"limit": 2}))["restaurants"]
        results = await asyncio.gather(*[m.call("add_to_cart", {"dish_id": r["top_dishes"][0]["id"]}) for r in found])
        assert [r["error"]["code"] for r in results if "error" in r] == ["CART_RESTAURANT_CONFLICT"]
        assert (await m.call("view_cart"))["item_count"] == 1


async def test_a_cancelled_order_stays_cancelled_while_others_poll_it(server, make_user):
    async with Mcp(server, make_user("veg", [], "Bengaluru")) as m:
        await m.call("add_to_cart", {"dish_id": "D0001"})
        order = await m.call("place_order", {"confirmation_id": (await m.call("preview_order"))["confirmation_id"]})
        oid = {"order_id": order["order_id"]}
        for table, col, key in (("orders", "placed_at", "id"), ("order_events", "at", "order_id")):  # now it's being prepared
            sql(f"UPDATE {table} SET {col} = datetime({col}, '-15 seconds') WHERE {key} = ?", (order["order_id"],))
        await asyncio.gather(*[m.call("track_order", oid) for _ in range(4)], m.call("cancel_order", oid),
                             *[m.call("track_order", oid) for _ in range(4)])
        end = await m.call("track_order", oid)
        stages = [e["status"] for e in end["timeline"]]
        assert end["status"] == "CANCELLED" and len(stages) == len(set(stages)), stages


def test_rest_api_shares_the_same_rules(http, make_user):
    token = make_user("veg", ["peanut"], "Bengaluru")
    r = http.post("/api/cart/items", json={"dish_id": "D0010"}, headers=auth(token))
    assert r.status_code == 422 and r.json()["error"]["code"] == "ALLERGEN_VIOLATION"
    assert http.post("/api/orders", json={"confirmation_id": "nope"}, headers=auth(token)).status_code == 409
    assert http.get("/api/cart").status_code == 401


def test_search_eta_and_filters(http, make_user):
    token = make_user("veg", ["peanut"], "Bengaluru")
    res = http.get("/api/restaurants", params={"q": "spicy", "max_price": 300, "max_eta_minutes": 30, "min_spice": 3},
                   headers=auth(token)).json()
    for r in res["restaurants"]:
        assert r["eta_minutes"] <= 30
        for d in r["top_dishes"]:
            assert d["price"] <= 300 and d["spice_level"] >= 3 and d["veg_type"] == "veg" and "peanut" not in d["allergens"]


def test_sorting_shows_the_dishes_it_sorts_by(http, make_user):
    h = auth(make_user("nonveg", [], "Bengaluru"))
    for sort_by, key in (("price", "price"), ("eta", "eta_minutes")):
        found = http.get("/api/restaurants", params={"sort_by": sort_by, "limit": 20}, headers=h).json()["restaurants"]
        first = [r["top_dishes"][0][key] for r in found]
        assert first == sorted(first)
        menu = http.get(f"/api/restaurants/{found[0]['id']}/menu", headers=h).json()["dishes"]
        assert first[0] == min(d[key] for d in menu if d["allowed"])


def test_vegan_is_stored_as_veg_without_dairy_and_egg(http, make_user):
    token = make_user("vegan", ["soy"], "Pune")
    me = http.get("/api/me", headers=auth(token)).json()
    assert me["diet"] == "veg" and me["allergens"] == ["dairy", "egg", "soy"]
    veg = make_user("veg", ["soy"], "Pune")
    assert http.patch("/api/me", json={"diet": "vegan"}, headers=auth(veg)).json()["allergens"] == ["dairy", "egg", "soy"]


def test_profile_update_persists_and_tightens_the_rules(http, make_user):
    token = make_user("nonveg", [], "Bengaluru", 500)
    r = http.patch("/api/me", json={"diet": "veg", "allergens": ["peanuts"], "budget": 800, "city": "Bengaluru",
                                    "locality": "Koramangala", "address_line": "Flat 4"}, headers=auth(token))
    assert r.status_code == 200, r.text
    me = http.get("/api/me", headers=auth(token)).json()
    assert (me["diet"], me["allergens"], me["default_budget"]) == ("veg", ["peanut"], 800)
    assert me["default_address"]["line1"] == "Flat 4, Koramangala"
    r = http.post("/api/cart/items", json={"dish_id": "D0002"}, headers=auth(token))  # chicken, now refused
    assert r.json()["error"]["code"] == "DIET_VIOLATION"


def test_search_in_another_city_says_it_cannot_deliver(http, make_user):
    token = make_user("veg", [], "Bengaluru")
    res = http.get("/api/restaurants", params={"q": "dosa", "city": "Mumbai"}, headers=auth(token)).json()
    assert res["city"] == "Mumbai" and any("cannot deliver" in n for n in res["notes"])


@pytest.mark.parametrize("path", ["/", "/health", "/static/app.js"])
def test_web_app_is_served(http, path):
    assert http.get(path).status_code == 200
    assert http.head(path).status_code == 200  # what uptime monitors send


def test_unknown_path_is_404(http):
    assert http.get("/api/nope").status_code == 404
