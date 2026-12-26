"""Test harness: runs the real app (REST + /mcp + Genie) with uvicorn in a background thread on a
fresh SQLite database, so tests exercise real HTTP, real MCP auth and Genie's loopback MCP client."""

import os
import socket
import tempfile
import threading
import time
from pathlib import Path

_tmp = Path(tempfile.mkdtemp(prefix="twiggy-test-"))
DB_PATH = _tmp / "test.db"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


PORT = _free_port()
BASE = f"http://127.0.0.1:{PORT}"
# Must be set before any app module is imported (settings are cached).
os.environ.update({
    "DATABASE_URL": f"sqlite+aiosqlite:///{DB_PATH.as_posix()}",
    "PORT": str(PORT),
    "PUBLIC_BASE_URL": BASE,
    "LLM_PROVIDER": "none",
    "ANTHROPIC_API_KEY": "",
    "LLM_API_KEY": "",
    "LLM_CALLS_PER_MINUTE": "0",  # the suite makes more fake LLM calls a minute than the demo allows
})

import httpx  # noqa: E402
import pytest  # noqa: E402
import uvicorn  # noqa: E402


@pytest.fixture(scope="session")
def server() -> str:
    from app.main import app

    config = uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning", lifespan="on")
    srv = uvicorn.Server(config)
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    deadline = time.time() + 30
    while not srv.started:
        if time.time() > deadline:
            raise RuntimeError("server did not start")
        time.sleep(0.1)
    yield BASE
    srv.should_exit = True
    thread.join(timeout=10)


@pytest.fixture
def http(server: str):
    with httpx.Client(base_url=server, timeout=60) as client:
        yield client


@pytest.fixture
def make_user(http: httpx.Client):
    """Create a fresh eval user via the contract endpoint; returns its bearer token."""

    def _make(diet: str = "veg", allergens: list[str] | None = None, city: str = "Bengaluru", budget: int = 500) -> str:
        r = http.post("/api/eval/token", json={"diet": diet, "allergens": allergens or [], "city": city, "budget": budget})
        assert r.status_code == 200, r.text
        return r.json()["token"]

    return _make


def auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def sql(query: str, params: tuple = ()) -> list:
    """Direct DB access for test setup (e.g. expiring a confirmation). Uses its own sync connection."""
    import sqlite3

    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(query, params).fetchall()
        conn.commit()
    return rows
