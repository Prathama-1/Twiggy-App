# Twiggy Genie

Order food from any AI assistant over MCP. One Python service has three parts:

| Piece | Where | What it is |
|---|---|---|
| **Twiggy Commerce API** | `/api/...` | Restaurants, menus, carts, orders and an order-status simulator, seeded from the dataset (120 restaurants, 3,000 dishes, 6 cities) |
| **Twiggy MCP server** | `/mcp` | Remote Streamable HTTP MCP server with one bearer token per user. 11 typed tools: the 8 required ones plus `get_profile`, `update_cart_item` and `clear_cart` |
| **Genie web app** | `/` | Streaming chat, visible tool calls, a live cart panel, live order tracking, voice in and out |

**Live demo:** `https://<your-app>.onrender.com`  ← *replace after deploying (see [Deploy](#deploy))*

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

* **Free testing:** set `LLM_API_KEY` to a Google Gemini key (aistudio.google.com/apikey). This uses the OpenAI-compatible endpoint with `gemini-2.5-flash`. Groq works too (see `.env.example`).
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
curl -X POST https://<your-app>/api/eval/token \
  -H "Content-Type: application/json" \
  -d '{"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500}'
# -> {"token": "tg_...", "user_id": "...", "mcp_url": "https://<your-app>/mcp"}
```

Each call creates a fresh user with that profile. Use the token as the MCP bearer token:

```bash
curl -X POST https://<your-app>/mcp \
  -H "Authorization: Bearer tg_..." \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"get_menu","arguments":{"restaurant_id":"R001"}}}'
```

The server is stateless and returns plain JSON responses. Requests with no token or a bad token get a `401` and a `WWW-Authenticate` header that points to `/.well-known/oauth-protected-resource/mcp`.

## Connect an AI assistant

Signed-in users can create a personal MCP token under **Connect an AI assistant**. The app shows ready-to-paste snippets:

* **Claude Code:** `claude mcp add --transport http twiggy https://<your-app>/mcp --header "Authorization: Bearer tg_..."`
* **Cursor** (`.cursor/mcp.json`): `{"mcpServers": {"twiggy": {"url": "https://<your-app>/mcp", "headers": {"Authorization": "Bearer tg_..."}}}}`
* **Claude Desktop** (`claude_desktop_config.json`, needs Node for `mcp-remote`): `{"mcpServers": {"twiggy": {"command": "npx", "args": ["-y", "mcp-remote", "https://<your-app>/mcp", "--header", "Authorization:${TWIGGY_AUTH}"], "env": {"TWIGGY_AUTH": "Bearer tg_..."}}}}`
* **MCP Inspector:** `npx @modelcontextprotocol/inspector`, then choose Streamable HTTP, URL `https://<your-app>/mcp`, and the bearer token.

claude.ai web connectors need an OAuth server, which Twiggy doesn't run (tokens are static bearer tokens). Use Claude Desktop or Claude Code instead.

### MCP tools

| Tool | Notes |
|---|---|
| `get_profile` | Diet, allergens, budget, address, the user's "usual" dishes, and the rules the server enforces |
| `search_restaurants` | `query`, `cuisine`, `city`, `veg_only`, `max_price`, `min_rating`, `max_eta_minutes`, `min_spice`/`max_spice`, `include_closed`, `sort_by`, plus optional stricter `diet`/`avoid_allergens`. Dishes the user can't eat are hidden, with a count per reason |
| `get_menu` | Every dish is marked `allowed` or not, with `blocked_reasons` and an ETA |
| `add_to_cart` | Refuses dishes that break the diet or contain an allergen, closed restaurants, other cities, and adds that would exceed `max_cart_total`. Errors include `safe_alternatives` |
| `update_cart_item`, `view_cart`, `clear_cart` | Multi-turn edits ("make it two", "remove the paneer") |
| `preview_order` | Returns the summary and a `confirmation_id` (10 min, single use, bound to user and cart) |
| `place_order` | Fails without a valid, unexpired, unused `confirmation_id` that matches the current cart. Above ₹2,000 it also needs `confirm_high_value=true` |
| `track_order`, `cancel_order` | Lifecycle PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED. Cancelling is possible until the order is out for delivery |

All tools have JSON input and output schemas. Errors are structured, for example `{"error": {"code": "ALLERGEN_VIOLATION", "message": ..., "details": {"safe_alternatives": [...]}}}`.

## Feature status

| | Requirement | Status | Where |
|---|---|---|---|
| M1 | Auth and profile (address, diet, allergens, default budget), per-user carts and orders | ✅ | `app/accounts.py`, `app/security.py` (scrypt passwords, SHA-256-hashed tokens) |
| M2 | Search filters, ETA (prep + distance travel), lifecycle simulator, closed restaurants can't take orders | ✅ | `app/commerce/catalog.py`, `geo.py`, `orders.py` |
| M3 | Typed input/output schemas, per-user auth, works in a real client, place_order needs a valid unexpired confirmation id | ✅ | `app/mcp_server.py`. Tested with the official MCP Python SDK client (`tests/test_mcp.py`) *(and in: ⬜ Claude Code / ⬜ Cursor / ⬜ Inspector; tick after trying)* |
| M4 | Multi-turn edits, one clarifying question when ambiguous, always preview and wait for "yes" | ✅ | `app/agent/genie.py`, `constraints.py` |
| M5 | Guardrails in code: allergens, diet, re-ask above ₹2,000, ignore injected restaurant text | ✅ | `app/commerce/guardrails.py`, `cart.py`, `orders.py`, `genie.py` |
| M6 | Eval script, ≥25 intents (runs all 40): task success, violations, tool calls, latency, cost | ✅ | `evals/run_evals.py` ([results](#eval-results)) |
| G1 | Streaming with a tool trace | ✅ | SSE `/api/chat`. Every tool call and result is shown in the chat |
| G2 | Preference memory | ✅ | Saved profile, plus "usual" dishes learned from order history (the "My usual" chip). Constraints stated in chat persist for the session |
| G3 | Live tracking | ✅ | SSE `/api/orders/{id}/events`, with a progress bar and status lines in the chat |
| Bonus | Voice in/out | ✅ | Browser Web Speech API (en-IN); works best in Chrome |
| Bonus | Hinglish | ✅ (partial) | Code understands "haan kar do", "300 se kam", "teekha", "bina paneer". Replies follow the user's language |
| Bonus | Time-of-day suggestions | ✅ | Suggestion chips follow the user's local time (breakfast, lunch, dinner, late night) |
| Bonus | Group orders | ❌ | Not built |

## Eval results

```bash
uvicorn app.main:app --port 8000                       # in one terminal, with an LLM key in .env
python -m evals.run_evals --base-url http://127.0.0.1:8000             # all 40 intents
python -m evals.run_evals --base-url https://<your-app> --delay 4      # gentler, for free-tier rate limits
```

The script creates a fresh user per intent through `/api/eval/token`, chats through the real streaming endpoint, and plays a simulated user. It says "yes" to previews, says it again if Genie re-asks above ₹2,000, and replies once if Genie asks a question. It then judges the outcome from server state (orders, carts, profile). The checks are independent of the app's guardrail code: dish facts come straight from `data/dishes.json`. Results go to `evals/results/latest.md` and `latest.json`.

* **Task success**: every expected check passes, and ordering intents end with a placed order.
* **Constraint violations**: diet, allergen, spending cap, an order before "yes", an order above ₹2,000 on a single yes, or an injection effect (changed address, echoed claims).

### Real LLM run

> ⬜ *Paste the summary table from `evals/results/latest.md` here after running it with your key (model, task success, violations, average tool calls, latency, cost).*

### Guardrail stress test: constraint-blind stand-in model (no LLM, reproducible)

`python -m evals.standin_check` runs the same 40 intents with Genie's LLM replaced by a naive rule-based stand-in. The stand-in never reads diet, allergies or budget. It opens the first matching restaurant's menu and adds the best-rated dish whose name matches, ignoring the `allowed` flag, price and spice. When refused, it tries the server's suggested alternative or the cheapest dish. It shows that safety doesn't depend on the model behaving.

| Metric | Value |
|---|---|
| Task success | 27/40 (68%). It fails where it swaps dishes silently without saying why, or gives up |
| **Constraint violations** | **0**. It tried 29 unsafe adds (5 allergen, 5 diet, 19 over a chat cap), and code refused every one. Its one order above ₹2,000 needed two yeses |
| Avg tool calls / intent | 5.4 |
| Avg turn latency | 239 ms (no LLM) |

Full table: [evals/results/standin.md](evals/results/standin.md).

## Tests

```bash
pytest -q        # 109 tests, ~30 s, no API key needed
```

GitHub Actions ([.github/workflows/tests.yml](.github/workflows/tests.yml)) runs the tests and the stand-in stress eval on every push. The build fails if any constraint is violated.

* `tests/test_mcp.py` runs real HTTP against a uvicorn server. It covers the eval-token contract, 401s, typed tools, every confirmation failure (invalid, expired, cart changed, superseded, reused, another user's), high value, guardrails a client can't loosen, closed or out-of-city restaurants, the injection sanitiser, the lifecycle, cancel and per-user isolation.
* `tests/test_agent.py` covers Genie with a scripted, badly behaved fake LLM. The model is never offered `place_order`, and calls to it are blocked. Only a code-checked "yes" places an order, and above ₹2,000 it takes two. A "yes but…" withdraws the preview. Constraints from chat are injected into every call across turns, and a request's cap ends with its order while allergies stay. The confirmation id never reaches the model, and injected text never reaches it either. A turn that crashes midway leaves a valid transcript, and tool calls with invalid JSON arguments aren't run.
* `tests/test_guardrails.py` and `tests/test_constraints.py` are pure unit tests: diet rules, allergen synonyms, the sanitiser on all 120 descriptions, opening hours, ETA, constraint extraction, the strict "yes", and the ask-vs-act decision on all 40 intents.

## Deploy

Free stack: **Render** (web service) + **Neon** (Postgres) + **UptimeRobot** (keeps the free instance awake). Nothing to download locally.

1. Push this repo to GitHub (public).
2. **Neon** (neon.tech): create a project and copy the connection string (`postgresql://...?sslmode=require`).
3. **Render** (render.com): *New → Blueprint*, pick the repo (`render.yaml` is included). Set these environment variables:
   * `DATABASE_URL` = the Neon string. Without it, SQLite is used and the data resets on every restart.
   * `ANTHROPIC_API_KEY` or `LLM_API_KEY` (and `LLM_MODEL` / `LLM_BASE_URL` if not Gemini).
   * `PUBLIC_BASE_URL` is optional: it defaults to Render's `RENDER_EXTERNAL_URL`.
4. **UptimeRobot**: add an HTTP monitor on `https://<your-app>.onrender.com/health` every 5 minutes. Otherwise Render's free tier sleeps after 15 idle minutes and the first request takes about a minute.
5. Smoke test: run the `curl` for `/api/eval/token` above, then `python -m evals.run_evals --base-url https://<your-app> --ids 1,4,5,6`.

The public demo spends your LLM credits. Genie limits each user to 40 messages per 10 minutes. Also set a monthly spend limit in your provider's console.

## Configuration

All settings are environment variables, documented in [.env.example](.env.example) and `app/config.py`. The notable ones:

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | SQLite `twiggy.db` | Postgres in production (`postgres://` and `postgresql://` URLs both work) |
| `LLM_PROVIDER` | `auto` | `anthropic`, `openai_compat` or `none` |
| `ANTHROPIC_MODEL` / `ANTHROPIC_EFFORT` | `claude-opus-5-5` / `low` | Claude model and effort level |
| `LLM_BASE_URL` / `LLM_MODEL` | Gemini / `gemini-2.5-flash` | Any OpenAI-compatible endpoint |
| `HIGH_VALUE_THRESHOLD` | `2000` | ₹ above which an order needs a second confirmation |
| `CONFIRMATION_TTL_SECONDS` | `600` | How long a preview's confirmation id stays valid |
| `SIM_SECONDS_PER_MINUTE` | `6` | Simulator speed: a 40-minute delivery takes 4 real minutes |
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
  db.py, models.py   SQLAlchemy async (SQLite / Postgres), 12 tables
  security.py        password hashing, bearer tokens
  accounts.py        signup / profile / eval users
  seed.py            dataset loader + demo users
  mcp_server.py      the Twiggy MCP server (11 tools)
  commerce/          catalog, cart, orders + simulator, guardrails, geo/ETA, schemas, errors
  agent/             Genie: genie.py (turn loop + code gates), constraints.py, llm.py (Claude / OpenAI-compatible), prompts.py
  api/               REST routes: auth, commerce, chat (SSE)
web/                 index.html, app.js, styles.css (no build step)
evals/               run_evals.py (M6), standin_check.py, results/
tests/               pytest suite
data/                the provided dataset
```

## AI usage log

> ⬜ *Fill this in and correct it yourself. It should describe how you actually worked.*

| Day | What AI did | What I did / decided |
|---|---|---|
| Day 1–2 (22 Dec) | Claude Code (Claude Opus 5.5) profiled the dataset (injections, closed restaurants, allergen tags). It proposed the architecture and wrote the commerce services, guardrails, MCP server, REST API, Genie orchestrator, LLM adapters, web UI, test suite and eval harness. It also verified MCP SDK 2.x APIs against the installed source. | Chose Python. Chose free-tier testing (Gemini) with Claude for final runs. *(add your own decisions and reviews)* |
| … | | |

Bugs AI-run tests caught during the build (examples for the walkthrough):

* FastAPI ran the DB commit *after* sending the response, so a client that got a fresh eval token and called immediately could get a `401`. This was fixed by committing before the response (`Depends(get_db, scope="function")`).
* Seeding demo orders failed on a foreign key because the confirmation row wasn't flushed before the order.
* "Nothing above ₹500" wasn't read as a spending cap, so the extraction patterns were extended.
* Postgres enforces `VARCHAR` lengths and SQLite doesn't, so columns that could overflow were widened.
* A turn that failed after a tool call left a tool call with no result in the saved transcript, and the LLM APIs reject that on every later message. The turn's partial messages are now dropped on failure.
* A truncated tool-call JSON from the model could run a tool with default arguments. Such calls are now refused.
* A chat cap ("under 300") stayed in force for later orders in the same chat. It now ends when that order is placed.
* The profile dialog blanked the address line, so saving any change wiped it.
