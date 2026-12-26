"""Abuse limits for the public demo: how many users one address can create, and how many LLM calls
Genie makes in total and per address. Per-user limits alone don't help, because anyone can create
a new user (sign-up, or the eval-token endpoint the contract requires).

Counters are in memory: one process serves the app, and a restart resets them. A limit of 0 means off.
"""

import time
from collections import defaultdict, deque

from fastapi import HTTPException, Request

from app.config import get_settings


class Window:
    """Sliding-window counter per key."""

    def __init__(self, seconds: int) -> None:
        self.seconds = seconds
        self.hits: dict[str, deque[float]] = defaultdict(deque)

    def full(self, key: str, limit: int) -> bool:
        q, now = self.hits[key], time.monotonic()
        while q and now - q[0] > self.seconds:
            q.popleft()
        return bool(limit) and len(q) >= limit

    def add(self, key: str) -> None:
        if len(self.hits) > 10_000:  # forget keys with nothing recent, so memory stays bounded
            cutoff = time.monotonic() - self.seconds
            for k in [k for k, q in self.hits.items() if not q or q[-1] < cutoff]:
                del self.hits[k]
        self.hits[key].append(time.monotonic())


class LLMLimitReached(Exception):
    def __init__(self, daily: bool) -> None:
        super().__init__("daily LLM limit" if daily else "per-minute LLM limit")
        self.daily = daily


messages_per_user = Window(600)
new_users_per_ip = Window(600)
llm_per_minute = Window(60)
llm_per_day = Window(86_400)


def client_ip(request: Request) -> str:
    """Render's edge (Cloudflare) sets CF-Connecting-IP; elsewhere use the peer address. Best effort: a
    determined abuser can use many addresses, which is why there is also a limit across all users."""
    return request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "unknown")


def check_new_user(request: Request) -> None:
    ip = client_ip(request)
    if new_users_per_ip.full(ip, get_settings().new_users_per_ip_per_10_min):
        raise HTTPException(status_code=429, detail="Too many new accounts from this address; please wait a few minutes.",
                            headers={"Retry-After": "600"})
    new_users_per_ip.add(ip)


def check_message(user_id: str) -> None:
    if messages_per_user.full(user_id, get_settings().messages_per_user_per_10_min):
        raise HTTPException(status_code=429, detail="Too many messages; please wait a few minutes.",
                            headers={"Retry-After": "600"})
    messages_per_user.add(user_id)


def take_llm_call(ip: str) -> None:
    """Called before every LLM request. Raises LLMLimitReached instead of spending more."""
    s = get_settings()
    if llm_per_day.full("all", s.llm_calls_per_day) or llm_per_day.full(f"ip:{ip}", s.llm_calls_per_ip_per_day):
        raise LLMLimitReached(daily=True)
    if llm_per_minute.full("all", s.llm_calls_per_minute):
        raise LLMLimitReached(daily=False)
    llm_per_minute.add("all")
    llm_per_day.add("all")
    llm_per_day.add(f"ip:{ip}")
