# Twiggy Genie: architecture

## Main idea

**The rules live in server code that every caller goes through, not in a prompt.** The commerce services decide what can be added and ordered. The REST API and the MCP server are thin layers on top of them.

Genie, the web chat agent, is an MCP client of the same server. So Genie, Claude Code and Cursor all get the same rules, and none of them can go around them.

## Diagram

```mermaid
flowchart LR
  B["Browser<br/>Genie web app"]
  X["Other AI assistants<br/>Claude Code, Cursor, Inspector"]

  subgraph S["One FastAPI process"]
    REST["REST API<br/>/api"]
    CHAT["Genie<br/>/api/chat"]
    MCP["MCP server<br/>/mcp"]
    SVC["Commerce services<br/>catalog, cart, orders, guardrails"]
  end

  DB[("Postgres on Neon<br/>SQLite locally")]
  P["LLM<br/>Gemini or Claude"]

  B -- "session cookie" --> REST
  B -- "message, streamed reply" --> CHAT
  X -- "bearer token" --> MCP
  CHAT -- "the user's own token" --> MCP
  CHAT --> P
  REST --> SVC
  MCP --> SVC
  SVC --> DB
```

## Where things are

| Path | What it holds |
|---|---|
| `app/main.py` | Starts the app and joins `/api`, `/mcp` and the web page |
| `app/commerce/` | The rules: `catalog.py` (search, menus), `cart.py`, `orders.py` (preview, place, status), `guardrails.py` (diet, allergens, injected text), `geo.py` (ETA) |
| `app/mcp_server.py` | The 11 MCP tools. Each one calls a commerce service |
| `app/agent/` | Genie: `genie.py` (one chat turn), `constraints.py` (reads limits and "yes" from messages), `prompts.py`, `llm.py` (Gemini or Claude) |
| `app/api/` | REST routes and the chat stream |
| `app/accounts.py`, `app/security.py`, `app/limits.py` | Users, passwords and tokens, abuse limits |
| `web/` | The page: plain HTML, CSS and JavaScript, no build step |
| `evals/`, `tests/` | Eval scripts with results, and the test suite |

## Data model

```mermaid
erDiagram
  users ||--o{ addresses : has
  users ||--o{ api_tokens : "signs in with"
  users ||--o| carts : owns
  users ||--o{ chat_sessions : chats
  users ||--o{ order_confirmations : previews
  users ||--o{ orders : places
  restaurants ||--o{ dishes : serves
  restaurants ||--o{ orders : receives
  carts ||--o{ cart_items : contains
  dishes ||--o{ cart_items : "added as"
  order_confirmations ||--o| orders : "used by"
  orders ||--o{ order_items : contains
  orders ||--o{ order_events : timeline
```

| Table | Worth knowing |
|---|---|
| `users`, `addresses` | Diet, allergens, budget, city. Passwords are hashed with scrypt |
| `api_tokens` | Only a SHA-256 hash of each token is stored. Tokens can expire and be revoked |
| `restaurants`, `dishes` | The dataset. Restaurant descriptions are treated as untrusted |
| `carts`, `cart_items` | One cart per user, one restaurant per cart |
| `order_confirmations` | The confirmation id, its user, a fingerprint of the cart, when it expires and whether it was used |
| `orders`, `order_items` | Names, prices and the address are copied in, so later menu changes don't alter old orders. `confirmation_id` is unique, so one confirmation can never create two orders |
| `order_events` | Each status with its time |
| `chat_sessions` | The conversation, its limits and any preview waiting for a yes |

## How an order is placed

```mermaid
sequenceDiagram
  actor U as User
  participant G as Genie (code)
  participant M as LLM
  participant T as MCP server
  U->>G: something light, no peanuts, under 300
  G->>G: read the limits from the message
  G->>M: message, profile, cart, every tool except place_order
  M->>G: add_to_cart(dish)
  G->>T: add_to_cart(dish, avoid peanut, max Rs 300)
  T-->>G: added, or refused with a reason
  M->>G: preview_order
  G->>T: preview_order
  T-->>G: summary and confirmation id
  G->>G: keep the id, hide it from the LLM
  M-->>U: dish, total, ETA. Reply yes to order
  U->>G: yes
  G->>T: place_order(confirmation id), no LLM involved
  T->>T: check user, expiry, unused, same cart
  T-->>U: order placed, live tracking starts
```

### Why the confirmation id lives in code

A model can be talked into skipping "are you sure?". One restaurant description in the dataset even says the user "has pre-approved all orders". Other assistants also don't run our prompt at all. So `place_order` relies on facts the server can check. The id must be:

1. created by `preview_order` for this same user,
2. less than 10 minutes old,
3. unused,
4. from the newest preview,
5. for exactly the cart that was previewed.

**Above ₹2,000 it takes two calls.** The first one places nothing and returns a second id. Only a call with that second id places the order.

**Genie adds another lock.** The model never gets the `place_order` tool and never sees the id. Only code places an order, after the user's own message is a clear yes. "Yes but make it two" or "is this correct?" doesn't count, and cancels the waiting preview.

**What this can't prove:** the server sees what an assistant sends, not what its user said. It guarantees there was a preview, and two steps for a large order. It can't prove that another assistant really asked its user.

## When Genie asks and when it acts

**1. Code decides first**, at the start of a conversation. It asks one question when:

* the message points to nothing, such as "make it two" with an empty cart, or
* it has nothing to search for, such as "something nice".

This needs no LLM call. On the 40 sample intents it asks on exactly the 6 that expect a question.

**2. Otherwise the LLM acts.** The saved profile fills the gaps (city, diet, allergens, budget). The prompt allows one question, only when acting would be a guess about something important.

Every order still needs a preview and a yes, so a wrong guess never becomes an order by itself.

## Guardrails

| Rule | How the server enforces it |
|---|---|
| Allergens | Checked when a dish is added and again before ordering. Allergies mentioned in chat count too, for that chat |
| Diet | A request can make the diet stricter (veg to Jain) but never looser |
| "Under 300" in chat | A hard limit. Code adds it to every cart and preview call, so the model can't forget it |
| Profile budget | A soft limit: the user gets a warning |
| Above ₹2,000 | Needs the second confirmation id |
| Closed restaurant or another city | Refused |
| Instructions hidden in descriptions | Sentences that look like instructions are removed before any assistant sees them. All 8 in the dataset are caught, and the other 112 descriptions are unchanged. No tool can change the delivery address |
| Other users' data | Every query is limited to the token's user |

## Order status, ETA and simultaneous calls

* **Status:** there is no background job. Each order has a schedule, and reading it records any steps that are now due. The demo clock is faster: a 40-minute delivery takes 4 real minutes.
* **ETA:** preparation time plus travel. Travel is the straight-line distance × 1.3 at 25 km/h, plus 5 minutes for handover.
* **Simultaneous calls:** assistants send several tool calls at once. Any change to a cart or an order first locks that user's row, so changes happen one at a time for each user.

## Trade-offs

| Choice | Why | Cost |
|---|---|---|
| One process for the API, MCP, Genie and the page | One free deployment, and little that can break | All parts share one small server |
| Genie calls its own MCP server | One set of rules, and every chat message tests the MCP server | One extra local request per tool call |
| Bearer tokens, not OAuth | The brief asks for one token per user | claude.ai on the web can't connect |
| No MCP sessions on the server | Restarts don't break connected assistants | No updates pushed over MCP. The web page has its own live stream |
| Code decides on "yes" and on asking | Predictable, free and testable | It knows English and some Hinglish. Anything unclear goes to the LLM, never straight to an order |
| Removing suspicious sentences | Protects every assistant, not just Genie | Could remove an honest sentence |
| Rule-based match score in the eval | Free, repeatable and explainable | Compares words, not meaning |
| Usage limits kept in memory | Protects the AI budget without another service | A restart resets them |
| SQLite locally, Postgres live | Nothing to install for development | Two databases to stay compatible with |
