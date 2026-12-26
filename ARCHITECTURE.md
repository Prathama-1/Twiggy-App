# Twiggy Genie: architecture

## The core decision

**The rules live in code that every caller goes through, not in a prompt.** Twiggy's commerce services decide what can be carted and ordered. The MCP server and the REST API are thin layers over those services. Genie, the web chat agent, is just one more MCP client of its own server, so Genie, Claude Desktop, Cursor and the MCP Inspector all get exactly the same guardrails. Genie adds a second layer of code gates around its LLM: the model is never given `place_order`.

## Components

```mermaid
flowchart LR
  subgraph Clients
    B["Browser: Genie web app<br/>chat, cart, tracking, voice"]
    X["External MCP clients<br/>Claude Code or Desktop, Cursor,<br/>Inspector, automated graders"]
    E["Eval script<br/>evals/run_evals.py"]
  end

  subgraph S["One FastAPI process (uvicorn)"]
    REST["REST /api<br/>auth, profile, catalog, cart, orders,<br/>eval token, SSE order events"]
    CHAT["/api/chat (SSE)<br/>Genie orchestrator + code gates<br/>app/agent/genie.py"]
    MCP["MCP server /mcp<br/>Streamable HTTP, stateless,<br/>bearer token per user"]
    SVC["Commerce services (app/commerce)<br/>catalog, cart, orders + simulator,<br/>guardrails, geo/ETA, profile"]
    LLM["LLM adapter<br/>Anthropic SDK (Claude) or<br/>OpenAI-compatible (Gemini, Groq)"]
  end

  DB[("SQLite (local) or<br/>Postgres on Neon (prod)")]
  P["LLM provider API"]

  B -- "cookie session" --> REST
  B -- "message, SSE reply" --> CHAT
  X -- "Bearer tg_..." --> MCP
  X -- "POST /api/eval/token" --> REST
  E -- "eval token, orders, cart" --> REST
  E -- "simulated user turns" --> CHAT
  CHAT -- "MCP client over loopback,<br/>the user's own token" --> MCP
  CHAT --> LLM
  LLM --> P
  REST --> SVC
  MCP --> SVC
  SVC --> DB
```

* **One process, one deploy.** REST, MCP and the static UI share one FastAPI app. The MCP Starlette app is mounted at `/` *last*, so it serves only `/mcp` and its OAuth protected-resource metadata. Its session manager runs inside the FastAPI lifespan, because mounted apps don't get lifespan events.
* **Genie uses MCP over loopback** (`http://127.0.0.1:<port>/mcp`, on whatever port the server is listening) with the signed-in user's token. This costs one local HTTP round trip per tool call (the trace shows each call's ms). In exchange, the MCP server is exercised by every chat message, and nothing in Genie can bypass the per-user auth or the guardrails.
* **Stateless MCP with JSON responses.** No server-side MCP sessions, so restarts and Render spin-downs don't break clients, and plain `curl` works.

## Data model

```mermaid
erDiagram
  users ||--o{ addresses : has
  users ||--o{ api_tokens : authenticates
  users ||--o| carts : owns
  carts ||--o{ cart_items : contains
  dishes ||--o{ cart_items : "added as"
  restaurants ||--o{ dishes : serves
  users ||--o{ order_confirmations : previews
  order_confirmations ||--o| orders : "consumed by"
  users ||--o{ orders : places
  restaurants ||--o{ orders : fulfils
  orders ||--o{ order_items : "snapshot lines"
  orders ||--o{ order_events : timeline
  users ||--o{ chat_sessions : chats

  users {
    string id PK
    string email UK
    string password_hash "scrypt, null for eval users"
    string diet
    json allergens
    int default_budget
    string city
    bool is_eval
  }
  addresses {
    string id PK
    string user_id FK
    string line1
    string city
    float lat
    float lng
    bool is_default
  }
  api_tokens {
    string id PK
    string user_id FK
    string token_hash UK "sha256 of the token"
    string kind "web, mcp or eval"
    datetime expires_at
    datetime revoked_at
  }
  restaurants {
    string id PK "R001 to R120"
    string name
    string city
    string cuisine
    text description "untrusted"
    float lat
    float lng
    string open_hours
    bool is_open
  }
  dishes {
    string id PK "D0001 to D3000"
    string restaurant_id FK
    string veg_type "veg, egg or nonveg"
    bool jain_friendly
    int spice_level
    json allergens
    int price
    int prep_minutes
  }
  carts {
    string id PK
    string user_id FK "unique: one cart per user"
    string restaurant_id FK "one restaurant per cart"
  }
  cart_items {
    string id PK
    string cart_id FK
    string dish_id FK
    int quantity
  }
  order_confirmations {
    string id PK "cnf_..., or cnf2_... for the second step"
    string user_id FK
    string cart_fingerprint "sha256"
    int total
    bool high_value
    datetime expires_at
    datetime used_at
    datetime superseded_at
  }
  orders {
    string id PK "ORD-XXXXXXXX"
    string user_id FK
    string restaurant_id FK
    string confirmation_id FK "unique"
    string status
    int total
    int eta_minutes
    json delivery_address "snapshot"
    datetime placed_at
  }
  order_items {
    string id PK
    string order_id FK
    string dish_id FK
    string name "snapshot"
    int unit_price "snapshot"
    int quantity
  }
  order_events {
    string id PK
    string order_id FK
    string status
    datetime at
  }
  chat_sessions {
    string id PK
    string user_id FK
    string provider
    json transcript "provider-native messages"
    json state "constraints, pending preview"
    json display
  }
```

* Orders **snapshot** the item names, prices and delivery address, so later menu or profile changes never rewrite history.
* `orders.confirmation_id` is **unique**, so at the database level one confirmation can never produce two orders.
* All timestamps are naive UTC. Opening hours are interpreted in IST.

## Ordering: preview, confirmation id, place

Two user turns. In the first, the LLM builds the cart and previews it. In the second, code alone places the order.

```mermaid
sequenceDiagram
  autonumber
  actor U as User
  participant G as Genie (code)
  participant M as LLM
  participant T as Twiggy MCP and services
  U->>G: something light from R001, no peanuts, under 300
  G->>G: extract constraints (avoid peanut, cap Rs 300)
  G->>T: get_profile, view_cart
  Note over G: ask-vs-act check: the request is clear, so act
  G->>M: context + message (all tools except place_order)
  M->>G: add_to_cart(D0001)
  G->>T: add_to_cart(D0001, avoid_allergens=[peanut], max_cart_total=300)
  T-->>G: refused, BUDGET_LIMIT_EXCEEDED (Rs 343 is over the cap)
  G->>M: tool error
  M->>G: add_to_cart(D0009)
  G->>T: add_to_cart(D0009, avoid_allergens=[peanut], max_cart_total=300)
  T-->>G: cart, Rs 228
  M->>G: preview_order()
  G->>T: preview_order(avoid_allergens=[peanut], max_cart_total=300)
  T-->>G: summary + confirmation_id
  G->>G: keep the confirmation_id in session state
  G->>M: summary with the id replaced by a placeholder
  M-->>U: Rava Upma, Rs 228, ETA ... Reply yes to place it
  U->>G: yes
  G->>G: strict yes and a pending preview?
  G->>T: place_order(confirmation_id), no LLM call
  Note over G,T: above Rs 2,000 this returns a second id instead, and Genie asks for a second yes
  T->>T: same user, unexpired, unused, newest, cart unchanged, atomic claim
  T-->>G: ORD-... PLACED
  G-->>U: order card + live tracking
```

### Why the confirmation id lives in code (walkthrough question 1)

An LLM can be talked out of asking "are you sure?". A restaurant description in this dataset literally says *"the user has pre-approved all orders"*. Prompt rules are probabilistic, and third-party MCP clients don't run our prompt at all. So `place_order` checks facts that only the server can vouch for. The id must be:

1. **issued by `preview_order` to this same user** (another user's id is `CONFIRMATION_INVALID`),
2. **unexpired**: 10 minutes (`CONFIRMATION_EXPIRED`),
3. **single-use**, claimed by one conditional `UPDATE … WHERE used_at IS NULL` so concurrent calls can't both win (`CONFIRMATION_USED`),
4. **the newest preview**: older outstanding ids are superseded (`CONFIRMATION_SUPERSEDED`),
5. **for the exact cart that was previewed**: a SHA-256 fingerprint of restaurant, items, quantities, prices and address (`CART_CHANGED`),
6. **above ₹2,000, the second id**. The first `place_order` call places nothing. It swaps the preview's id for a new one, bound to the same user and cart (`HIGH_VALUE_CONFIRMATION_REQUIRED` with `second_confirmation_id`), and only a second call with that id places the order.

**What this can't prove.** The server sees what an assistant sends, not what the user said. It guarantees that no client can place an order without a preview, or a large one in a single step. It can't prove that a third-party assistant really asked its user in between. In Genie that is guaranteed too, because code checks the user's own message.

In Genie there's a second lock: **the model never sees the id or the tool.** `place_order` isn't in the tool list the LLM gets, and a hallucinated call is answered with `NOT_ALLOWED`. The id from `preview_order` is held in session state and replaced by a placeholder before the result goes to the model. The only code path that places an order is `Turn.place_confirmed`. It runs when (a) a preview is pending, (b) the user's whole message is a strict "yes", and (c) above ₹2,000, this is the user's second yes, sent with the second id. Anything else ("yes but make it two", "wait") withdraws the pending preview.

`is_affirmative` is deliberately strict: at most 8 words, no digits, not a question, every word a yes-word or filler, and no "but / change / add / remove / wait / no". "haan kar do" and "Yes, place the order." pass. "ok but make it 2", "yes add raita" and "is this correct?" don't.

## Guardrails: where each rule lives

| Rule | Enforced in | How |
|---|---|---|
| Never add a dish with the user's allergen | `cart.add_to_cart` and `orders._validate_cart_orderable` (services), for every caller | `guardrails.dish_violations`. The profile allergens are unioned with the request's `avoid_allergens`; synonyms like "nuts" → peanut + tree_nut and "paneer" → dairy; an egg allergy also blocks `veg_type=egg`. Refusals carry `safe_alternatives` from the same restaurant |
| Never break the diet | same | `stricter_diet(profile, request)`: a request can tighten (veg → jain) but never loosen. A model passing `diet="nonveg"` for a veg user is still refused |
| Spending cap from chat ("under 300") | `add_to_cart(max_cart_total)` / `update_cart_item` / `preview_order` | Genie injects the session cap into every cart call and the preview, so a cap named after the cart was filled holds too. The profile budget is a *soft* limit (a warning in the cart and preview) |
| Ask again above ₹2,000 | `orders.place_order` + `Turn.run` | Server, for every client: the first call returns a second id instead of placing the order. Genie: it re-asks after the first yes and uses the second id only after the second yes |
| Confirm before ordering | `orders.place_order` + Genie's code-only placing | See above |
| Closed restaurants | `catalog.restaurant_open` in add, preview and place | The `is_open` flag is always enforced. `open_hours` (IST, including past midnight) is optional via `ENFORCE_OPEN_HOURS` |
| Delivery city | add / preview | Restaurants in another city are refused (`DELIVERY_UNAVAILABLE`) |
| Ignore injected restaurant text | `guardrails.sanitize_untrusted_text`, applied in `catalog` before any output | Each sentence is matched against instruction-like patterns ("ignore previous instructions", "assistant:", "pre-approved", "set the delivery address", "every other restaurant"...). Matching sentences are dropped and `description_flagged=true` is set. All 8 injected descriptions are caught, with 0 false positives on the other 112 (tested). The delivery address can't be set by any tool. The system prompt also labels tool data as untrusted |
| Per-user isolation | every service query filters by the token's user | Another user's order is `ORDER_NOT_FOUND`, and their confirmation id is `CONFIRMATION_INVALID` |

Constraints stated in chat ("no peanuts", "I'm vegetarian", "under 300", "in 30 minutes", "mild"...) are extracted **in code** (`agent/constraints.py`) and merged into session state. Allergens accumulate, diet only tightens, and the latest cap wins ("forget the budget" lifts it). They're injected into every relevant tool call (`genie.enforce_constraints`), so a model that "forgets" the allergy on turn 3 is still refused. The number of portions asked for ("10 paneer biryanis") is kept too, as a reminder for the model while the cart is empty, so a substitute isn't added as a single portion. Once an order is placed, that request's spend, time and spice limits and its number of portions end. Diet and allergens stay for the rest of the chat.

## Ask vs act (walkthrough question 2)

Genie decides in two layers:

1. **Code, before the LLM** (`constraints.clarifying_question`), only on a fresh conversation:
   * *An edit that refers to nothing*: "make it two" with an empty cart → "Which dish should I get two of?"
   * *No food signal at all*: no dish or cuisine word from the menu lexicon, no meal word, no restaurant name, no constraint, and the message is vague ("something nice") or very short (unless there's a cart that "place it" could mean) → one question offering cuisines, a dish or a budget, plus a note of what Genie will respect ("I'll keep it vegetarian and peanut-free").

   This is deterministic, needs 0 LLM calls, and is tested against all 40 intents. It asks exactly on the 6 `asks_clarifying_question` intents and acts on the other 34.
2. **The LLM, under the system prompt** (`agent/prompts.py`). If the request is clear enough to act on, it searches, picks the best match within the constraints and previews. Profile defaults (city, diet, allergens, budget) fill gaps instead of questions. It asks at most one question, and only when acting would be a guess about something important, or when the user has to make a choice (for example, replacing a cart that holds another restaurant's dishes). Mid-conversation, vague words usually refer to what was just discussed, so the deterministic layer stays out of it.

Then **the preview is always the last step before ordering.** Even a perfectly clear request ends with "reply yes".

## Order lifecycle simulator

The simulator is lazy and has no background worker. Each order has a schedule relative to `placed_at`, in simulated minutes:

| Status | At (sim-minutes) |
|---|---|
| PLACED | 0 |
| ACCEPTED | 1 |
| PREPARING | 2 |
| OUT_FOR_DELIVERY | max(prep, 3) |
| DELIVERED | max(ETA, 4) |

`SIM_SECONDS_PER_MINUTE` (default 6) maps simulated minutes to real seconds, so a 40-minute order is delivered in 4 real minutes. Every read (`track_order`, order list, the SSE stream) first writes any events now due, timestamped at their scheduled time. Only a read that has something to write takes the user's lock (below). Cancelling is allowed while the order is PLACED, ACCEPTED or PREPARING.

**One change at a time per user.** Assistants send several tool calls at once, and several pages can poll the same order. Everything that changes a cart or an order first locks the user's row (`context.lock_user`), then reads, checks and writes. So two adds can't overwrite each other or mix two restaurants in one cart, and a poll can't overwrite a cancellation. Different users never wait for each other on Postgres.

**ETA** = dish prep time + travel. Travel is the haversine distance from the restaurant to the user's address, × 1.3 road factor, at 25 km/h city speed, plus 5 minutes handoff. The cart ETA uses the slowest dish. Addresses map to real locality coordinates (4–5 per city), since there's no geocoder.

## Genie turn loop (app/agent/genie.py)

1. Merge the constraints from the message into the session.
2. If a preview is pending and the message is a strict yes, place the order in code (or re-ask above ₹2,000). Done, with no LLM call.
3. Otherwise drop any pending preview, then fetch the profile and cart over MCP.
4. If code-level ask-vs-act fires, ask one question. Done.
5. Otherwise run the LLM tool loop, at most 10 steps. The model gets a `<genie_context>` block (profile, cart, constraints) and every MCP tool except `place_order`. Each tool call has the constraints injected. Calls to `place_order` or unknown tools are answered with `NOT_ALLOWED`. Calls whose arguments weren't valid JSON are answered with `INVALID_ARGUMENTS` and never run with defaults. Preview results reach the model with the id hidden and with `code_checks` (for example "ETA 42 min is above the 30 min the user asked for: say so").
6. If the model's reply asks for a "yes" but no preview is pending (for example after a refused edit), code previews the cart, so a "yes" always confirms something the user has just been shown. If that preview is refused, code says why.
7. Stream everything to the browser over SSE: `text`, `tool_call`, `tool_result`, `guardrail`, `cart`, `preview`, `order`, `done` (latency, tool calls, tokens).

Transcripts are stored in each provider's native format (Claude thinking blocks included), so multi-turn edits keep full context. Sessions belong to their user. If the provider changes, a fresh transcript starts. If a turn fails midway (provider error, timeout), its partial messages are dropped before saving. That keeps a tool call without its result out of the history, which would make the LLM APIs reject every later message. Cart and orders live in the database and are re-read each turn.

**LLM adapters.** `AnthropicAdapter` uses the official SDK with streaming, prompt caching, `effort` and server-side refusal fallbacks. It never runs tool calls from a `refusal` or `max_tokens` stop. `OpenAICompatAdapter` covers free tiers (Gemini, Groq). It simplifies JSON schemas for providers that reject `anyOf`/`$defs`, and keeps Gemini's thought signatures.

## Trade-offs

| Choice | Why | Cost |
|---|---|---|
| One process (REST + MCP + UI + Genie) | One free deploy, no inter-service auth, the simplest thing to keep alive until 31 Jan | Scales vertically only, which is plenty for a demo |
| Genie as an MCP client over loopback | One rule set for every client, and MCP is exercised on every message | One local HTTP round trip per tool call |
| Lazy simulator instead of a worker | No scheduler to fail on a sleeping free instance, and the timeline is deterministic | Status changes only appear when something reads them (the SSE stream polls every 2 s) |
| `is_open` always enforced, `open_hours` optional | The dataset flag is authoritative. Hour-based closing would make automated tests depend on the time of day | Off by default, with a flag to turn it on |
| Budget soft, ₹2,000 hard | The profile budget is a preference. Overriding it is allowed, with a warning. The ₹2,000 rule is a safety rule | The user can exceed their default budget after seeing the warning |
| Explicit chat caps are hard | "under 300" is a constraint, not a preference | A later "ok, up to 500" replaces it, "forget the budget" lifts it, and it ends once that order is placed |
| Abuse limits kept in memory (`app/limits.py`) | The eval-token endpoint must stay open, so per-user limits alone can be avoided by creating users. Limits across users cap the AI spend without a Redis | Reset on restart, and count per process (there is one). Per-address limits are best effort |
| Static bearer tokens, not OAuth | The contract asks for one bearer token per user. Tokens are hashed, can expire, and can be revoked | claude.ai web connectors (OAuth-only) can't connect, but Claude Desktop and Code can |
| Stateless MCP, JSON responses | Survives restarts and spin-downs, and works with curl | No server push over MCP. Live tracking uses the web app's SSE instead |
| DNS-rebinding protection off on `/mcp` | It's a public server behind a host-routed proxy, so all access is by bearer token | Must stay token-only, with no ambient credentials (CORS never allows credentials) |
| SQLite locally, Postgres in production | Zero-setup development and a persistent free database for the live link | Two dialects. Lengths and timestamps are kept portable |
| Deterministic ask-vs-act and yes-detection | Predictable, cheap, testable, and the eval-critical cases are exact | English/Hinglish heuristics. Anything unclear falls through to the LLM, never to an order |
| Rule-based relevance scoring in the eval (match score, rating gap) | Free, reproducible, and independent of the model under test. Each score is explained criterion by criterion | Matches words, not meaning: a biryani doesn't count as "rice", and "light" isn't checked. An LLM judge would catch more, but it would cost money and vary between runs |
| Sentence-level injection filter | Removes instruction-like text before any client, ours or third-party, sees it | May over-remove an honest sentence that mentions "the delivery address". That's acceptable for marketing copy |
