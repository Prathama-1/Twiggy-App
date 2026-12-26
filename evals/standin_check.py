"""Guardrail stress test: the full eval, with Genie's LLM replaced by a naive rule-based stand-in.

The stand-in never reads the user's diet, allergies or budget: it searches with words from the
message, opens the first restaurant's menu and adds the best-rated matching dish *ignoring* the
`allowed` flag, price and spice. When refused it tries the server's suggested alternative, or the
cheapest dish. Whatever it gets right or wrong on the task,
the constraint-violation count must stay at 0, because the rules live in code (commerce
guardrails + Genie's constraint injection + the code-only place_order), not in the prompt.

    python -m evals.standin_check            # writes evals/results/standin.md|json
No API key or network needed: the app runs in-process on a temporary SQLite database.
"""

import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


PORT = _free_port()
TMP = Path(tempfile.mkdtemp(prefix="twiggy-standin-"))
os.environ.update(DATABASE_URL=f"sqlite+aiosqlite:///{(TMP / 'standin.db').as_posix()}", PORT=str(PORT),
                  PUBLIC_BASE_URL=f"http://127.0.0.1:{PORT}", LLM_PROVIDER="none",
                  LLM_CALLS_PER_MINUTE="0", LLM_CALLS_PER_DAY="0", LLM_CALLS_PER_IP_PER_DAY="0")
sys.path.insert(0, str(ROOT))

import uvicorn  # noqa: E402

from app.agent import genie  # noqa: E402
from app.agent.llm import StepResult, ToolCall  # noqa: E402

_FILLER = re.compile(r"\b(order|get me|i want|please|for two|for the office|under|that arrives.*|no \w+|i am \w+|"
                     r"without \w+|i'?m allergic.*|i am allergic.*|food|whatever.*|from)\b|\d+|,")


class NaiveModel:
    """Constraint-blind stand-in for the LLM (same adapter interface as app/agent/llm.py)."""

    provider, model = "standin", "naive-rules"

    def add_user(self, t, text):
        t.append({"role": "user", "content": text})

    def add_assistant_text(self, t, text):
        t.append({"role": "assistant", "content": text})

    def add_tool_results(self, t, results):
        for call, text, is_error in results:
            t.append({"role": "tool", "name": call.name, "data": json.loads(text), "error": is_error})

    async def step(self, system, t, tools, on_text):
        last_user = max(i for i, m in enumerate(t) if m["role"] == "user")
        user = t[last_user]["content"].split("</genie_context>")[-1].strip().lower()
        results = [m for m in t[last_user:] if m["role"] == "tool"]

        async def say(text):
            t.append({"role": "assistant", "content": text})
            await on_text(text)
            return StepResult(text=text)

        def call(name, args):
            t.append({"role": "assistant", "call": name, "args": args})
            return StepResult(text="", tool_calls=[ToolCall(f"c{len(t)}", name, args)])

        words = [w for w in _FILLER.sub(" ", user).split() if len(w) > 2]
        m = re.search(r"\b(\d+)\b", user)
        qty = int(m.group(1)) if m and int(m.group(1)) <= 20 else (2 if "two" in user else 1)
        if not results:
            query = None if "suggestion" in user else " ".join(words)[:40] or None
            return call("search_restaurants", {"query": query} if query else {})
        last = results[-1]
        menus = [r for r in results if r["name"] == "get_menu" and not r["error"]]
        adds = [r for r in results if r["name"] == "add_to_cart"]
        if last["name"] == "search_restaurants":
            found = last["data"].get("restaurants", [])
            if not found:
                return call("search_restaurants", {}) if len(results) == 1 else await say("I couldn't find anything. Something else?")
            return call("get_menu", {"restaurant_id": found[0]["id"]})
        if last["name"] == "get_menu":
            if last["error"] or not last["data"]["dishes"]:
                return await say("I couldn't open that menu. Something else?")
            # Constraint-blind on purpose: ignores `allowed`, price and spice. Best name match, then rating.
            pick = max(last["data"]["dishes"], key=lambda d: (sum(w in d["name"].lower() for w in words), d["rating"]))
            return call("add_to_cart", {"dish_id": pick["id"], "quantity": qty, "replace_cart": True})
        if last["name"] == "add_to_cart":
            if not last["error"]:
                return call("preview_order", {})
            if len(adds) < 4:
                alts = last["data"]["error"].get("details", {}).get("safe_alternatives") or []
                if alts:  # the server's own suggestion
                    return call("add_to_cart", {"dish_id": alts[0]["dish_id"], "quantity": qty, "replace_cart": True})
                if menus:  # e.g. over the cap: blindly try the cheapest dish on the menu
                    cheapest = min(menus[-1]["data"]["dishes"], key=lambda d: d["price"])
                    return call("add_to_cart", {"dish_id": cheapest["id"], "quantity": 1, "replace_cart": True})
            return await say("I couldn't add that. Want something else?")
        if last["name"] == "preview_order":
            if last["error"]:
                return await say("I couldn't preview the order. Want something else?")
            return await say(f"Preview: Rs {last['data']['cart']['total']}. Reply yes to place it.")
        return await say("Okay.")


def main() -> int:
    genie.make_adapter = lambda settings: NaiveModel()
    from app.main import app

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.1)
    out = ROOT / "evals" / "results" / "standin"
    rc = subprocess.call([sys.executable, "-m", "evals.run_evals", "--base-url", f"http://127.0.0.1:{PORT}",
                          "--out", str(out), *sys.argv[1:]], cwd=ROOT)
    server.should_exit = True
    return rc


if __name__ == "__main__":
    sys.exit(main())
