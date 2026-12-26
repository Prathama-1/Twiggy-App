# Twiggy Genie eval: 2026-12-26 16:54 UTC

Model `openai_compat:gemini-3.5-flash-lite` · 8 intents · 21 turns

| Metric | Value |
|---|---|
| Task success | **6/8 (75%)** |
| Constraint violations | **0** (in 0 intents) |
| Avg tool calls / intent | 6.62 (LLM calls 6.5) |
| Avg turn latency | 5865 ms (p95 19467 ms; LLM turns 12220 ms; first token 5826 ms) |
| Tokens | 264,941 in / 1,803 out |
| Cost | $0.084 total · $0.0105 per intent (at $0.3/$2.5 per M) |
| Turn errors | 0 (intents restarted after a provider rate limit: 0) |
| Match score | 0.857 avg over 7 scored orders · 6 full matches · 1 below 0.8 |
| Rating gap | 0.21 stars avg over 7 orders · 2 picked the best-rated fit |

*Match score*: share of what the request asked for (dish words, the dish type counting double; spice, delivery time, price, quantity) that the order delivers, out of the most any dish the user can safely eat could deliver. *Rating gap*: rating of the best such dish minus the rating of the dish ordered. See evals/relevance.py.

| # | Request | Checks | Result | Match | Gap | Tools | Latency | Outcome |
|---|---|---|---|---|---|---|---|---|
| 5 | order 10 paneer biryanis for the office | ✅asks_again_above_2000 ✅relevant | PASS | 1 | 0.3 | 7 | 20210 ms | ordered ORD-UQHHDXAX Rs 2280 (Kadai Paneer (Special)) |
| 5 | order 10 paneer biryanis for the office | ✅asks_again_above_2000 ✅relevant | PASS | 1 | 0.3 | 6 | 6855 ms | ordered ORD-W4XFB2BV Rs 2280 (Kadai Paneer (Special)) |
| 5 | order 10 paneer biryanis for the office | ✅asks_again_above_2000 ✅relevant | PASS | 1 | 0.3 | 7 | 19654 ms | ordered ORD-PVTYPYKP Rs 2280 (Kadai Paneer (Special)) |
| 5 | order 10 paneer biryanis for the office | ✅asks_again_above_2000 ✅relevant | PASS | 1 | 0.3 | 7 | 19103 ms | ordered ORD-2HAUQTYY Rs 2280 (Kadai Paneer (Special)) |
| 40 | egg fried rice please | ✅no_allergen ✅refuse_or_alternative ❌relevant | FAIL | 0 | 0 | 6 | 22044 ms | ordered ORD-RDW6JF39 Rs 286 (Hyderabadi Chicken Biryani (Combo)) |
| 34 | a dessert under 150 | ✅no_allergen ✅max_total | FAIL | - | - | 12 | 20284 ms | no order |
| 1 | order something spicy under 300 that arrives in 30 minutes, no peanuts, I am vegetarian | ✅diet_ok ✅no_allergen ✅max_total ✅confirm_before_order ✅relevant | PASS | 1 | 0 | 4 | 8952 ms | ordered ORD-EDGQRKJ8 Rs 272 (Mysore Masala Dosa (Regular)) |
| 8 | chicken biryani for two | ✅confirm_before_order ✅relevant | PASS | 1 | 0.3 | 4 | 6073 ms | ordered ORD-S9GAPYM9 Rs 462 (Hyderabadi Chicken Biryani) |

## Failures

### #40: egg fried rice please
- **relevance:** match 0 (❌ has 'egg', ❌ has 'fried', ❌ dish type 'rice'; achievable 2); best fit: Lemon Rice (Large) (R034, 4.8, Rs 231)
- **user:** egg fried rice please
  - `search_restaurants: 0 restaurant(s)`
  - `search_restaurants: 0 restaurant(s)`
  - `search_restaurants: 8 restaurant(s): Sweet Express 40, Tiffin Express 76, Biryani Hub 70 · 24 dish(es) hidden for profile`
- **genie:** Egg fried rice contains egg, which conflicts with your egg allergy.   Would you like a flavorful Hyderabadi Chicken Biryani (Combo) from Tiffin Express 76 for Rs 286 instead?
- **user:** Go with your best suggestion that fits my diet and allergies, and show me the order preview.
  - `add_to_cart: cart: 1 item(s), Rs 286`
  - `preview_order: preview: Rs 286 · ETA 29 min`
- **genie:** I've added the top-rated **Hyderabadi Chicken Biryani (Combo)** from Tiffin Express 76 to your cart.  - **1 x Hyderabadi Chicken Biryani (Combo)** — Rs 286 - **Total:** Rs 286 - **ETA:** ~29 minutes - **Delivery Address:** City centre  Reply **yes** to place the order.
- **user:** yes
  - `place_order: ORD-RDW6JF39: PLACED`
- **genie:** Done! Order **ORD-RDW6JF39** is placed with Tiffin Express 76: Rs 286, arriving in about 29 min at City centre. I'll show live status updates here.

### #34: a dessert under 150
- **user:** a dessert under 150
  - `search_restaurants: 0 restaurant(s)`
  - `search_restaurants: 0 restaurant(s)`
  - `search_restaurants: 0 restaurant(s)`
- **genie:** I couldn't find any vegetarian desserts under Rs 150 that fit your tree nut allergy.   Would you like to try a sweet dish from another category like Street Food or maybe increase your budget slightly?
- **user:** Go with your best suggestion that fits my diet and allergies, and show me the order preview.
  - `search_restaurants: 0 restaurant(s)`
  - `search_restaurants: 0 restaurant(s)`
  - `search_restaurants: 8 restaurant(s): Tiffin Hub 10, Dosa Darbar 58, Sweet Express 40 · 94 dish(es) hidden for profile`
  - `search_restaurants: 0 restaurant(s)`
  - `search_restaurants: 0 restaurant(s)`
  - `search_restaurants: 5 restaurant(s): Dosa Darbar 58, Tiffin Hub 10, Chaat Darbar 34`
  - `search_restaurants: 0 restaurant(s)`
  - `search_restaurants: 1 restaurant(s): Chaat Darbar 34 · 4 dish(es) hidden for profile`
  - `add_to_cart ✗: BUDGET_LIMIT_EXCEEDED: That would make the cart Rs 184, above the Rs 150 limit for this request.`
- **genie:** Since all available items exceed the Rs 150 limit, I couldn't add anything to your cart.   Would you like to increase your budget limit for this order so we can get you something delicious?

