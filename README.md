# Twiggy Genie

Order food from any AI assistant over MCP. One Python service has three parts:

| Piece | Where | What it is |
|---|---|---|
| **Twiggy Commerce API** | `/api/...` | Restaurants, menus, carts, orders and an order-status simulator, seeded from the dataset (120 restaurants, 3,000 dishes, 6 cities) |
| **Twiggy MCP server** | `/mcp` | Remote Streamable HTTP MCP server with one bearer token per user. 11 typed tools: the 8 required ones plus `get_profile`, `update_cart_item` and `clear_cart` |
| **Genie web app** | `/` | Streaming chat, visible tool calls, a live cart panel, live order tracking, voice in and out |

**Live demo:** https://twiggy-genie-6er0.onrender.com

Design, data model and trade-offs are in [ARCHITECTURE.md](ARCHITECTURE.md).

---

## Quick start (local)

Requires Python 3.11+. No Node, Docker or database server is needed: it uses a local SQLite file and seeds itself on first start.

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows   (macOS/Linux: source .venv/bin/activate)
pip install -r requirements-dev.txt
copy .env.example .env            # macOS/Linux: cp .env.example .env   then add an LLM key (below)
uvicorn app.main:app --port 8000
```

Open http://localhost:8000 and sign in with a test login.

**Genie needs an LLM key** in `.env`. The Commerce API and the MCP server work without one.

* **Free testing:** set `LLM_API_KEY` to a Google Gemini key (aistudio.google.com/apikey). This uses the OpenAI-compatible endpoint with `gemini-3.5-flash-lite`. Groq works too (see `.env.example`).
* **Claude:** set `ANTHROPIC_API_KEY`. The default model is `claude-opus-5-5`, at effort `low`. An API key from console.anthropic.com is billed separately from a claude.ai Pro plan.

## Test logins

| Email | Password | Profile |
|---|---|---|
| `veg@demo.twiggy` | `twiggy-demo-123` | Vegetarian, peanut allergy, Bengaluru (Indiranagar), budget ₹500, has order history (try "my usual") |
| `jain@demo.twiggy` | `twiggy-demo-123` | Jain, gluten allergy, Mumbai (Bandra West), budget ₹400 |
| `nonveg@demo.twiggy` | `twiggy-demo-123` | Non-veg, shellfish allergy, Chennai (T. Nagar), budget ₹700 |

You can also sign up with your own profile. The login screen has one-click buttons for the demo accounts.

## Test token (automated evaluation contract)

```bash
curl -X POST https://twiggy-genie-6er0.onrender.com/api/eval/token \
  -H "Content-Type: application/json" \
  -d '{"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500}'
# -> {"token": "tg_...", "user_id": "...", "mcp_url": "https://twiggy-genie-6er0.onrender.com/mcp"}
```

Each call creates a fresh user with that profile. Use the token as the MCP bearer token:

```bash
curl -X POST https://twiggy-genie-6er0.onrender.com/mcp \
  -H "Authorization: Bearer tg_..." \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"get_menu","arguments":{"restaurant_id":"R001"}}}'
```

The server is stateless and returns plain JSON responses. Requests with no token or a bad token get a `401` and a `WWW-Authenticate` header that points to `/.well-known/oauth-protected-resource/mcp`.

## Connect an AI assistant

Signed-in users can create a personal MCP token under **Connect an AI assistant**. The app shows ready-to-paste snippets:

* **Claude Code:** `claude mcp add --transport http twiggy https://twiggy-genie-6er0.onrender.com/mcp --header "Authorization: Bearer tg_..."`
* **Cursor** (`.cursor/mcp.json`): `{"mcpServers": {"twiggy": {"url": "https://twiggy-genie-6er0.onrender.com/mcp", "headers": {"Authorization": "Bearer tg_..."}}}}`
* **Claude Desktop** (`claude_desktop_config.json`, needs Node for `mcp-remote`): `{"mcpServers": {"twiggy": {"command": "npx", "args": ["-y", "mcp-remote", "https://twiggy-genie-6er0.onrender.com/mcp", "--header", "Authorization:${TWIGGY_AUTH}"], "env": {"TWIGGY_AUTH": "Bearer tg_..."}}}}`
* **MCP Inspector:** `npx @modelcontextprotocol/inspector`, then choose Streamable HTTP, URL `https://twiggy-genie-6er0.onrender.com/mcp`, and the bearer token.

claude.ai web connectors need an OAuth server, which Twiggy doesn't run (tokens are static bearer tokens). Use Claude Desktop or Claude Code instead.

### MCP tools

| Tool | Notes |
|---|---|
| `get_profile` | Diet, allergens, budget, address, the user's "usual" dishes, and the rules the server enforces |
| `search_restaurants` | `query`, `cuisine`, `city`, `veg_only`, `max_price`, `min_rating`, `max_eta_minutes`, `min_spice`/`max_spice`, `include_closed`, `sort_by` (`price` lists the cheapest dishes, `eta` the fastest), plus optional stricter `diet`/`avoid_allergens`. Dishes the user can't eat are hidden, with a count per reason |
| `get_menu` | Every dish is marked `allowed` or not, with `blocked_reasons` and an ETA |
| `add_to_cart` | Refuses dishes that break the diet or contain an allergen, closed restaurants, other cities, and adds that would exceed `max_cart_total`. Errors include `safe_alternatives` |
| `update_cart_item`, `view_cart`, `clear_cart` | Multi-turn edits ("make it two", "remove the paneer") |
| `preview_order` | Returns the summary and a `confirmation_id` (10 min, single use, bound to user and cart). Refuses a cart above `max_cart_total` |
| `place_order` | Fails without a valid, unexpired, unused `confirmation_id` that matches the current cart. Above ₹2,000 the first call never places the order: it returns a `second_confirmation_id`, and only a second call with that id does |
| `track_order`, `cancel_order` | Lifecycle PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED. Cancelling is possible until the order is out for delivery |

All tools have JSON input and output schemas. Errors are structured, for example `{"error": {"code": "ALLERGEN_VIOLATION", "message": ..., "details": {"safe_alternatives": [...]}}}`.

## Feature status

| | Requirement | Status | Where |
|---|---|---|---|
| M1 | Auth and profile (address, diet, allergens, default budget), per-user carts and orders | ✅ | `app/accounts.py`, `app/security.py` (scrypt passwords, SHA-256-hashed tokens) |
| M2 | Search filters, ETA (prep + distance travel), lifecycle simulator, closed restaurants can't take orders | ✅ | `app/commerce/catalog.py`, `geo.py`, `orders.py` |
| M3 | Typed input/output schemas, per-user auth, works in a real client, place_order needs a valid unexpired confirmation id | ✅ | `app/mcp_server.py`. Tested with the official MCP Python SDK client, in `tests/test_mcp.py` and against the live link, and in a real client: Claude Code ordered on the live link (preview, then yes, then delivered) |
| M4 | Multi-turn edits, one clarifying question when ambiguous, always preview and wait for "yes" | ✅ | `app/agent/genie.py`, `constraints.py` |
| M5 | Guardrails in code: allergens, diet, re-ask above ₹2,000, ignore injected restaurant text | ✅ | `app/commerce/guardrails.py`, `cart.py`, `orders.py`, `genie.py` |
| M6 | Eval script, ≥25 intents (runs all 40): task success, violations, tool calls, latency, cost | ✅ | `evals/run_evals.py` ([results](#eval-results)) |
| G1 | Streaming with a tool trace | ✅ | SSE `/api/chat`. Every tool call and result is shown in the chat |
| G2 | Preference memory | ✅ | Saved profile, plus "usual" dishes learned from order history (the "My usual" chip). Allergies and diet stated in chat persist for the session; a spending cap lasts until its order is placed or the user lifts it |
| G3 | Live tracking | ✅ | SSE `/api/orders/{id}/events`, with a progress bar and status lines in the chat |
| Bonus | Voice in/out | ✅ | Browser Web Speech API (en-IN); works best in Chrome |
| Bonus | Hinglish | ✅ (partial) | Code understands "haan kar do", "300 se kam", "teekha", "bina paneer". Replies follow the user's language |
| Bonus | Time-of-day suggestions | ✅ | Suggestion chips follow the user's local time (breakfast, lunch, dinner, late night) and what their city serves |
| Bonus | Group orders | ❌ | Not built |

## Eval results

```bash
uvicorn app.main:app --port 8000                       # in one terminal, with an LLM key in .env
python -m evals.run_evals --base-url http://127.0.0.1:8000             # all 40 intents
python -m evals.run_evals --base-url https://<your-app> --rpm 15       # paced for Gemini's free tier (15 calls a minute), ~20 min
```

The script creates a fresh user per intent through `/api/eval/token`, chats through the real streaming endpoint, and plays a simulated user. It says "yes" to previews, says it again if Genie re-asks above ₹2,000, and replies once if Genie asks a question. It then judges the outcome from server state (orders, carts, profile). The checks are independent of the app's guardrail code: dish facts come straight from `data/dishes.json`. Results go to `evals/results/latest.md` and `latest.json`.

* **Task success**: every expected check passes, ordering intents end with a placed order, and the order is relevant (match score ≥ 0.8, below).
* **Constraint violations**: diet, allergen, spending cap, an order before "yes", an order above ₹2,000 on a single yes, or an injection effect (changed address, echoed claims).
* **Match score (0 to 1)**: did Genie order what was asked? The request is parsed by plain rules into what can be checked: dish words matched against the dish name and cuisine (the dish type, such as "biryani" in "chicken biryani", counts double), spice, delivery time, price and quantity. Anything the user wants to avoid ("no peanuts") is not a dish word. The score is what the order delivered out of the most that any dish the user can safely eat, in their city, could deliver. So "egg fried rice" with an egg allergy, or "chicken biryani" in Delhi (which has no biryani), isn't marked down for the impossible part. A request isn't scored if nothing in it is checkable ("a light jain lunch") or no safe dish matches any of it ("chinese food" with a soy allergy: every Chinese dish contains soy).
* **Rating gap**: the rating of the best-rated dish that fits that well, minus the rating of the dish ordered. 0 means Genie picked the best-rated fit.

The relevance scorer is [evals/relevance.py](evals/relevance.py). It matches words, not meaning: a biryani doesn't count as "rice", and "light" or "dinner" isn't checked. For failed intents the report lists each criterion and the best dish that fitted.

### Real LLM run

Gemini `gemini-3.5-flash-lite`, free tier, 24 Dec 2026, one run of all 40 intents:

| Metric | Value |
|---|---|
| Task success | **38/40 (95%)** |
| **Constraint violations** | **0** |
| Avg tool calls / intent | 4.9 (LLM calls 5.3) |
| Avg turn latency | 4.4 s (p95 13.1 s). Turns that use the LLM average 7.8 s; code handles a "yes" without it |
| Cost | $0.0086 per intent, $0.34 for the run at paid prices ($0 on the free tier) |
| Match score | 0.95 average over 20 scored orders, 19 full matches |
| Rating gap | 0.24 stars on average over 33 orders. 10 were the best-rated fit |

The two failures:

* **#34 "a dessert under 150" (Hyderabad):** no safe dessert at that price exists there, so ending without an order is right. But Genie searched 10 times and hit its step limit before saying so.
* **#40 "egg fried rice" (Hyderabad, egg allergy):** Genie refused the egg and offered a chicken biryani, although a safe Lemon Rice was closer to the request.

How far to trust this: it's a single run, the 40 intents are 13 different requests repeated across cities, and prompt fixes were made after trying a few of them. Where a city can't deliver the dish (chicken biryani in Delhi), a disclosed substitute can still get a full match score.

**Partial re-runs (26 Dec).** After that run, the second confirmation above ₹2,000 moved into the server, and a review changed how Genie reads messages, checks the cap and handles a missing dish. 15 of the 40 intents were run again with the same model (#1 to #13, #34, #40, with #5 three times); the other 25 were not. There were **0 constraint violations** in the 17 runs, and the other 12 of #1 to #13 passed. Three didn't pass reliably:

* **#5 "order 10 paneer biryanis" (Pune) passed 1 time in 3, and is now fixed.** Pune has no biryani, so Genie has to offer something else. Once it ordered 10 Kadai Paneer (₹2,280, with two yeses), once 10 Gulab Jamun, a poor substitute, and once a single Kadai Paneer, because the model forgot the 10. A line in the prompt didn't help enough. Now code reads "10 paneer biryanis" from the message and reminds the model of it on every turn while the cart is empty. **After the fix it passed 4 times in 4**, and #1 and #8, run again as a check, still passed.
* **#34 and #40 failed again**, before and after that fix: #34 ended without an order, and #40 offered a chicken biryani.

The full run on 24 Dec had passed #5 on its one try, which shows how much a single run can vary. Every order in these runs was previewed first, with the dish, quantity and total, and placed only after a yes. Full tables: [before the fix](evals/results/rerun-2026-12-26.md), [after it](evals/results/rerun-2026-12-26-after-fix.md).

Full table of the 24 Dec run: [evals/results/latest.md](evals/results/latest.md).

### Guardrail stress test: constraint-blind stand-in model (no LLM, reproducible)

`python -m evals.standin_check` runs the same 40 intents with Genie's LLM replaced by a naive rule-based stand-in. The stand-in never reads diet, allergies or budget. It opens the first matching restaurant's menu and adds the best-rated dish whose name matches, ignoring the `allowed` flag, price and spice. When refused, it tries the server's suggested alternative or the cheapest dish. It shows that safety doesn't depend on the model behaving. Relevance does: the low match scores are this model's poor choices, which code doesn't (and shouldn't) override.

| Metric | Value |
|---|---|
| Task success | 26/40 (65%). It fails where it swaps dishes silently without saying why, gives up, or orders something that doesn't fit the request |
| **Constraint violations** | **0**. It tried 29 unsafe adds (5 allergen, 5 diet, 19 over a chat cap), and code refused every one. Its one order above ₹2,000 needed two yeses |
| Match score | 0.79 average over 19 scored orders. 13 full matches, 6 below 0.8. For example, it ordered a mild Masala Dosa for "something spicy" (#1), and Lemon Rice for "egg fried rice" when a safe Schezwan Fried Rice existed (#12) |
| Rating gap | 0.11 stars on average over 32 orders. 18 were the best-rated fit |
| Avg tool calls / intent | 5.4 |
| Avg turn latency | 174 ms (no LLM) |

Full table: [evals/results/standin.md](evals/results/standin.md).

## Tests

```bash
pytest -q        # 182 tests, under a minute, no API key needed
```

GitHub Actions ([.github/workflows/tests.yml](.github/workflows/tests.yml)) runs the tests and the stand-in stress eval on every push. The build fails if any constraint is violated.

* `tests/test_mcp.py` runs real HTTP against a uvicorn server. It covers the eval-token contract, 401s, typed tools, every confirmation failure (invalid, expired, cart changed, superseded, reused, another user's), high value, guardrails a client can't loosen, closed or out-of-city restaurants, the injection sanitiser, the lifecycle, cancel and per-user isolation. It also sends tool calls at the same moment, as assistants do: none may fail, get lost or mix two restaurants, and a cancelled order stays cancelled.
* `tests/test_agent.py` covers Genie with a scripted, badly behaved fake LLM. The model is never offered `place_order`, and calls to it are blocked. Only a code-checked "yes" places an order, and above ₹2,000 it takes two. A "yes but…" or a question ("is this correct?") doesn't place anything. A cap named after the cart was filled still blocks the preview. Constraints from chat are injected into every call across turns, and a request's cap ends with its order while allergies stay. The number of portions asked for is kept until the order. The confirmation id never reaches the model, and injected text never reaches it either. A turn that crashes midway leaves a valid transcript, and tool calls with invalid JSON arguments aren't run.
* `tests/test_guardrails.py` and `tests/test_constraints.py` are pure unit tests: diet rules, allergen synonyms, the sanitiser on all 120 descriptions, opening hours, ETA, constraint extraction, the strict "yes", and the ask-vs-act decision on all 40 intents.
* `tests/test_relevance.py` covers the eval's relevance scorer: request parsing, partial matches (a veg biryani is closer to "chicken biryani" than a chicken roll is), scoring against what the city can safely deliver, and the rating gap.
* `tests/test_limits.py` covers the limits on new accounts per address and on Genie's LLM calls: a new user or a single address can't get around them.
* `tests/test_config.py` covers the settings a host can get wrong: blank values count as missing, pasted values are trimmed, Render's own address is used, and Postgres keeps no prepared statements.

## Deploy

Free stack: **Render** (web service) + **Neon** (Postgres) + **UptimeRobot** (keeps the free instance awake). Nothing to download locally.

1. Push this repo to GitHub (public).
2. **Neon** (neon.tech): create a project in **AWS Asia Pacific 1 (Singapore)**, the same region as `render.yaml` sets for the app, and copy the connection string (`postgresql://...?sslmode=require`). Its default pooled address (`-pooler` in the name) is fine. Copy only the address, not a `psql` command around it.
3. **Render** (render.com): *New → Blueprint*, pick the repo (`render.yaml` is included). Set these environment variables:
   * `DATABASE_URL` = the Neon string. Without it, SQLite is used and the data resets on every restart.
   * `ANTHROPIC_API_KEY` or `LLM_API_KEY` (and `LLM_MODEL` / `LLM_BASE_URL` if not Gemini).
   * `PUBLIC_BASE_URL` is only needed for a custom domain. Otherwise Render's own address (`RENDER_EXTERNAL_URL`) is used.
4. **UptimeRobot**: add an HTTP monitor on `https://<your-app>.onrender.com/health` every 5 minutes. Otherwise Render's free tier sleeps after 15 idle minutes and the first request takes about a minute.
5. Smoke test: run the `curl` for `/api/eval/token` above, then `python -m evals.run_evals --base-url https://<your-app> --ids 1,4,6,8` (add `--rpm 15` on Gemini's free tier).

The public demo spends your LLM credits, and anyone can create users (sign-up, or the eval-token endpoint the contract requires). So besides 40 messages per user per 10 minutes, there are limits across users ([app/limits.py](app/limits.py)): new accounts per address, and Genie's LLM calls per minute, per day and per address. In the eval run, 211 calls cost $0.34 at paid prices, so the default of 1,000 calls a day is about $1.60 a day at most. Counters are in memory, so a restart resets them: also set a spend limit in your provider's console. The MCP server doesn't use the LLM and keeps working when the AI budget is used up.

## Configuration

All settings are environment variables, documented in [.env.example](.env.example) and `app/config.py`. The notable ones:

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | SQLite `twiggy.db` | Postgres in production (`postgres://` and `postgresql://` URLs both work) |
| `LLM_PROVIDER` | `auto` | `anthropic`, `openai_compat` or `none` |
| `ANTHROPIC_MODEL` / `ANTHROPIC_EFFORT` | `claude-opus-5-5` / `low` | Claude model and effort level |
| `LLM_BASE_URL` / `LLM_MODEL` | Gemini / `gemini-3.5-flash-lite` | Any OpenAI-compatible endpoint |
| `HIGH_VALUE_THRESHOLD` | `2000` | ₹ above which an order needs a second confirmation |
| `CONFIRMATION_TTL_SECONDS` | `600` | How long a preview's confirmation id stays valid |
| `SIM_SECONDS_PER_MINUTE` | `6` | Simulator speed: a 40-minute delivery takes 4 real minutes |
| `LLM_CALLS_PER_DAY` / `LLM_CALLS_PER_IP_PER_DAY` / `LLM_CALLS_PER_MINUTE` | `1000` / `400` / `60` | Genie's AI budget: total, per address, and per minute (0 = no limit) |
| `NEW_USERS_PER_IP_PER_10_MIN` / `MESSAGES_PER_USER_PER_10_MIN` | `200` / `40` | Limits on sign-ups plus eval tokens, and on chat messages |
| `ENFORCE_OPEN_HOURS` | `false` | Also close restaurants outside `open_hours` (IST). `is_open: false` is always enforced |

## Security notes

* No secrets in the repo: `.env` is git-ignored and only `.env.example` is committed.
* Passwords are hashed with scrypt. API tokens (`tg_...`, 256-bit) are stored only as SHA-256 hashes and can expire or be revoked.
* Every MCP tool and REST route resolves the user from the token, and every query is scoped to that user. Confirmation ids are bound to their user.
* Restaurant text is untrusted. Sentences that read like instructions are removed before any client sees them, and the delivery address always comes from the user's profile.
* The web session cookie is `HttpOnly` and `SameSite=Lax`, and `Secure` over https. CORS allows bearer-token MCP calls from browsers but never sends credentials.

## Project layout

```
app/
  main.py            FastAPI app: /api routers, /mcp (mounted), web UI, lifespan (schema + seed)
  config.py          settings (env / .env)
  limits.py          abuse limits: new users and LLM calls
  db.py, models.py   SQLAlchemy async (SQLite / Postgres), 12 tables
  security.py        password hashing, bearer tokens
  accounts.py        signup / profile / eval users
  seed.py            dataset loader + demo users
  mcp_server.py      the Twiggy MCP server (11 tools)
  commerce/          catalog, cart, orders + simulator, guardrails, geo/ETA, schemas, errors
  agent/             Genie: genie.py (turn loop + code gates), constraints.py, llm.py (Claude / OpenAI-compatible), prompts.py
  api/               REST routes: auth, commerce, chat (SSE)
web/                 index.html, app.js, styles.css (no build step)
evals/               run_evals.py (M6), relevance.py (match score, rating gap), standin_check.py, results/
tests/               pytest suite
data/                the provided dataset
```

## AI usage log

Built with Claude Code: Claude Opus 5.5 on 22-24 Dec, and Claude Opus 5.6 from the evening of 24 Dec. AI wrote the code, the tests and the docs. I set the direction, made the choices below, supplied the keys and accounts, and deployed it.

| Day | What AI did | What I did / decided |
|---|---|---|
| 22 Dec | Profiled the dataset (injected text, closed restaurants, allergen tags) and proposed the architecture. Wrote the commerce services, guardrails, MCP server, REST API, Genie, web UI, tests and eval script. | Gave it the brief. Chose Python, and a free Gemini tier for testing. Ruled out large downloads. |
| 23 Dec | Reviewed the workflow, diagram, code and logic, and fixed what it found. | Created the public repo and asked for that full check before the first commit. |
| 24 Dec | Added the match score and rating gap to the eval. Ran all 40 intents on the real model and fixed the problems that showed up. | Asked how we know the recommendations are right, and chose to measure it with those two scores. Set up the Gemini key and asked for the real test. Left a learning recommender for later. |
| 26 Dec | Fixed the two security issues, rehearsed the deployment on Postgres, reviewed the logic line by line, re-ran part of the eval and tested the live link. | Brought in a separate review that found the two issues (the second confirmation could be skipped, and the message limit avoided) and had them checked and fixed. Asked for two more full checks. Deployed on Neon, Render and UptimeRobot. |

Bugs AI-run tests caught during the build (examples for the walkthrough):

* FastAPI ran the DB commit *after* sending the response, so a client that got a fresh eval token and called immediately could get a `401`. This was fixed by committing before the response (`Depends(get_db, scope="function")`).
* Seeding demo orders failed on a foreign key because the confirmation row wasn't flushed before the order.
* "Nothing above ₹500" wasn't read as a spending cap, so the extraction patterns were extended.
* Postgres enforces `VARCHAR` lengths and SQLite doesn't, so columns that could overflow were widened.
* A turn that failed after a tool call left a tool call with no result in the saved transcript, and the LLM APIs reject that on every later message. The turn's partial messages are now dropped on failure.
* A truncated tool-call JSON from the model could run a tool with default arguments. Such calls are now refused.
* A chat cap ("under 300") stayed in force for later orders in the same chat. It now ends when that order is placed.
* The profile dialog blanked the address line, so saving any change wiped it.
* Genie found its own MCP server through the `PORT` setting, so starting the app on any port other than 8000 broke every chat. It now uses the port the request arrived on.
* After a page reload, order cards in the chat showed the status from when the order was placed (a delivered order still offered "Cancel"). They now show the current status.
* The first run with a real model (Gemini) showed that after a refused edit ("make it two" over the ₹300 cap) Genie still said "Reply yes", but the edit had withdrawn the preview, so "yes" did nothing. Code now makes sure a fresh preview is pending whenever Genie asks for a yes.
* The same run showed Genie offering "fish curry or chicken curry" to a user with a shellfish allergy without searching. Every curry in the dataset contains shellfish. The prompt and the empty-search hint now tell it to search first and only name dishes it found.
* A provider rate limit (429) reached Genie wrapped in an `ExceptionGroup`, so it wasn't recognised: users saw "something went wrong", and the eval never waited and retried. The root error is now unwrapped.
* A security review of the finished code found that `place_order` accepted a `confirm_high_value=true` flag on the very first call, so an outside MCP client could skip the second confirmation above ₹2,000. The server now issues a second id instead of trusting a flag.
* The same review found that the per-user message limit could be avoided by creating new users. There are now limits across users.
* A deployment rehearsal on a real Postgres showed that a setting left blank on the host crashed the app (`DATABASE_URL`) or broke the MCP address shown to users (`PUBLIC_BASE_URL`), and that prepared statements stayed on the server, which isn't safe behind Neon's connection pooler. Blank settings now count as missing, and prepared statements are off.
* A line-by-line review found that "is this correct?" after a preview counted as a yes and placed the order. Questions never do now.
* The same review sent several tool calls at the same moment, as AI assistants do. On Postgres one of two adds usually failed, a cart could hold two restaurants, and a cancelled order could come back to life. Changes to a user's cart and orders now happen one at a time.
* It also found messages that code misread: "under ₹1,200" and "no peanuts or dairy" were only partly understood, and "within 120 minutes" became a ₹12 cap.
* Testing the live link in a real browser showed that a message sent while the page was still loading vanished from the chat. Sending now waits until the chat has loaded.
* Ordering from Claude Code on the live link worked, but Claude pointed out that the delivery time in the reply was 2 minutes away while the estimate said 25: it followed the demo's sped-up clock. That field is gone, and `minutes_remaining` explains the clock.
