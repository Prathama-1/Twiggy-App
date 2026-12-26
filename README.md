# Twiggy Genie

Order food by chatting, in Twiggy's own web app or from any AI assistant over MCP. The server enforces each user's diet, allergies and spending limits, so they hold whichever assistant is used.

**Live demo:** https://twiggy-genie-6er0.onrender.com · **Design and trade-offs:** [ARCHITECTURE.md](ARCHITECTURE.md)

| Part | Where | What it does |
|---|---|---|
| Commerce API | `/api` | Restaurants, menus, carts, orders and an order-status simulator, filled from the dataset (120 restaurants, 3,000 dishes, 6 cities) |
| MCP server | `/mcp` | Lets AI assistants order for a user. Streamable HTTP, one bearer token per user |
| Genie web app | `/` | Streaming chat, visible tool calls, live cart, order tracking, voice |

## Try it

### Test logins

The login page has a button for each. The password is `twiggy-demo-123`.

| Email | Profile |
|---|---|
| `veg@demo.twiggy` | Vegetarian, peanut allergy, Bengaluru, budget ₹500, has past orders (try "my usual") |
| `jain@demo.twiggy` | Jain, gluten allergy, Mumbai, budget ₹400 |
| `nonveg@demo.twiggy` | Non-veg, shellfish allergy, Chennai, budget ₹700 |

### Get a test token for MCP

Each call creates a fresh user with this profile:

```bash
curl -X POST https://twiggy-genie-6er0.onrender.com/api/eval/token \
  -H "Content-Type: application/json" \
  -d '{"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500}'
# -> {"token": "tg_...", "user_id": "...", "mcp_url": "https://twiggy-genie-6er0.onrender.com/mcp"}
```

Send it to `/mcp` as `Authorization: Bearer tg_...`.

### Connect an AI assistant

For Claude Code:

```bash
claude mcp add --transport http twiggy https://twiggy-genie-6er0.onrender.com/mcp --header "Authorization: Bearer tg_..."
```

In the web app, **Connect an AI assistant** creates a token for the signed-in user and shows ready-to-paste setup for Claude Code, Claude Desktop, Cursor and MCP Inspector. claude.ai on the web can't connect, because it needs OAuth.

## Run it locally

You need Python 3.11 or newer. It uses a local SQLite file and fills it on first start.

```bash
python -m venv .venv
.venv\Scripts\activate            # macOS/Linux: source .venv/bin/activate
pip install -r requirements-dev.txt
copy .env.example .env            # macOS/Linux: cp .env.example .env
uvicorn app.main:app --port 8000
```

Genie's chat needs an LLM key in `.env`: `LLM_API_KEY` for Gemini (free tier) or `ANTHROPIC_API_KEY` for Claude. The API and the MCP server work without one. [.env.example](.env.example) explains every setting.

## MCP tools

| Tool | What it does |
|---|---|
| `search_restaurants` | Filters by dish, cuisine, veg, price, rating, delivery time and spice. Hides dishes the user can't eat |
| `get_menu` | Marks each dish as allowed or not, with the reason |
| `add_to_cart` | Refuses dishes that break the diet or contain an allergen, closed restaurants and other cities. Suggests safe alternatives |
| `view_cart`, `update_cart_item`, `clear_cart` | See and change the cart |
| `preview_order` | Returns the summary and a `confirmation_id`, valid for 10 minutes and one use |
| `place_order` | Needs that `confirmation_id`. Above ₹2,000 it returns a second id first, and only a second call with it places the order |
| `track_order`, `cancel_order` | Follow an order, or cancel it before it is out for delivery |
| `get_profile` | Diet, allergens, budget, address and usual dishes |

All tools have typed input and output schemas. `get_profile`, `update_cart_item` and `clear_cart` are additions to the 8 required tools.

## Feature status

| | Requirement | Status | Main code |
|---|---|---|---|
| M1 | Sign-up, login, profile, per-user carts and orders | ✅ | `app/accounts.py`, `app/security.py` |
| M2 | Search filters, ETA, order lifecycle, closed restaurants | ✅ | `app/commerce/` |
| M3 | MCP server with typed tools, per-user auth and confirmation ids | ✅ Ordered from Claude Code on the live link | `app/mcp_server.py` |
| M4 | Multi-turn chat, one clarifying question, preview, then "yes" | ✅ | `app/agent/genie.py`, `app/agent/constraints.py` |
| M5 | Guardrails in code | ✅ | `app/commerce/guardrails.py`, `cart.py`, `orders.py` |
| M6 | Eval script and results | ✅ | `evals/run_evals.py` |
| G1 | Streaming replies with a tool trace | ✅ | `app/api/chat_routes.py`, `web/app.js` |
| G2 | Preference memory ("my usual") | ✅ | `app/commerce/profile.py` |
| G3 | Live order tracking in the chat | ✅ | `app/api/commerce_routes.py`, `web/app.js` |
| Bonus | Voice in and out | ✅ Works best in Chrome | `web/app.js` |
| Bonus | Suggestions by time of day | ✅ | `web/app.js` |
| Bonus | Hinglish | Partial: common phrases such as "haan kar do" and "300 se kam" | `app/agent/constraints.py` |
| Bonus | Group orders | ❌ Not built | |

## Eval results

```bash
python -m evals.run_evals --base-url http://127.0.0.1:8000 --rpm 15    # needs a running app and an LLM key
```

The script runs the 40 sample intents through the real chat as fresh users. A simulated user answers one question and says "yes" to previews. The script then checks the saved orders and carts against the dataset, not against the app's own rules.

**Full run, 24 Dec 2026, `gemini-3.5-flash-lite`:**

| Metric | Result |
|---|---|
| Task success | **38/40 (95%)** |
| Constraint violations | **0** |
| Average tool calls per intent | 4.9 |
| Average turn latency | 4.4 s (p95 13.1 s) |
| Cost | $0.0086 per intent at paid prices, $0 on the free tier |
| Match score: did it order what was asked? | 0.95 out of 1, over 20 scored orders |
| Rating gap to the best-rated dish that fits | 0.24 stars, over 33 orders |

**What failed:**

* **#34 "a dessert under 150" (Hyderabad).** No safe dessert at that price exists. Genie was right not to order, but it searched 10 times and hit its step limit before saying so.
* **#40 "egg fried rice" with an egg allergy (Hyderabad).** Genie refused the egg but offered chicken biryani, although a safe Lemon Rice was closer.

**One failure and what changed: #5 "order 10 paneer biryanis" (Pune).** Pune has no biryani, so Genie has to offer something else. It passed on 24 Dec, but only 1 of 3 re-runs passed on 26 Dec: once the model forgot the 10, and once it chose Gulab Jamun. An instruction in the prompt wasn't enough. Now code reads the number from the message and reminds the model of it until something is in the cart. It then passed 4 out of 4.

**How far to trust this:** 38/40 is a single run, and the code has changed since. On 26 Dec, 15 of the 40 intents were run again with 0 violations. #34 and #40 failed again, and the other 25 intents have not been re-run. The 40 intents are 13 different requests repeated across cities.

**Safety without a good model.** `python -m evals.standin_check` replaces the LLM with a simple program that ignores diet, allergies and budget. It tried 29 times to add a dish that broke a rule, the server refused every one, and there were **0 violations**. Its task success was only 26/40: the server keeps orders safe, but a good choice still needs a good model. It needs no key and runs on every push.

Full tables: [24 Dec](evals/results/latest.md) · [26 Dec, before the fix](evals/results/rerun-2026-12-26.md) · [26 Dec, after it](evals/results/rerun-2026-12-26-after-fix.md) · [stand-in](evals/results/standin.md)

## Tests

```bash
pytest -q        # 182 tests, no key needed
```

They cover the MCP contract over real HTTP, every way a confirmation can fail, diet and allergen rules, injected text, simultaneous calls, and Genie with a deliberately misbehaving fake model. GitHub Actions runs them on every push.

## Deployment

Render runs the app, Neon hosts Postgres, and UptimeRobot opens `/health` every 5 minutes so the free instance doesn't sleep.

1. Create a Neon project in Singapore and copy its connection string.
2. In Render, choose *New → Blueprint* and pick this repo. Set `DATABASE_URL` and `LLM_API_KEY` (or `ANTHROPIC_API_KEY`).
3. Add an UptimeRobot HTTP monitor for `https://<your-app>.onrender.com/health`.

## AI usage log

Built with Claude Code (Claude Opus 5.5, then Opus 5.6 from the evening of 24 Dec). AI wrote the code, the tests and the docs. I set the direction, made the decisions below, had the work checked, and deployed it.

| Day | What AI did | What I did |
|---|---|---|
| 22 Dec | Studied the dataset, proposed the design, and wrote the first full version | Gave it the brief. Chose Python and a free Gemini tier |
| 23 Dec | Checked the workflow, code and logic, and fixed what it found | Created the repo and asked for that check before the first commit |
| 24 Dec | Added the match score and rating gap, and ran the eval on the real model | Asked how we know the recommendations are right, and chose those two scores |
| 26 Dec | Fixed two security issues, rehearsed the deployment, re-ran part of the eval | Brought in a separate review that found the two issues. Deployed the app |
| 27 Dec | Shortened these docs | Tested voice in Chrome, and used the live server from Claude Code |

**What broke, and the fix:**

* **An assistant could skip the second confirmation above ₹2,000** by sending a "confirmed" flag on its first call. The server now issues a second id instead of trusting a flag.
* **"Is this correct?" counted as a yes** and placed the order. A question never does now.
* **Simultaneous calls clashed.** Assistants send several at once, so a cart could end up with two restaurants. Changes for one user now happen one at a time.
* **Genie said "Reply yes" when nothing was waiting** after a refused edit. Code now makes sure there is a fresh preview behind every request for a yes.
* **A new token sometimes got a 401**, because the reply was sent before the user was saved. The save now happens first.
