"""Abuse limits (app/limits.py): new accounts per address, and Genie's LLM calls across all users."""

import pytest

from app import limits
from app.config import get_settings
from tests.conftest import auth
from tests.test_agent import chat, model  # noqa: F401  (fixtures)

PROFILE = {"diet": "veg", "allergens": [], "city": "Bengaluru", "budget": 500}


@pytest.fixture
def limit(monkeypatch):
    """Set limits for one test, starting and ending with empty counters."""
    windows = (limits.messages_per_user, limits.new_users_per_ip, limits.llm_per_minute, limits.llm_per_day)

    def clear():
        for w in windows:
            w.hits.clear()

    def set_limits(**values):
        for name, value in values.items():
            monkeypatch.setattr(get_settings(), name, value)

    clear()
    yield set_limits
    clear()


def test_new_accounts_are_limited_per_address(http, limit):
    limit(new_users_per_ip_per_10_min=2)

    def token(ip):
        return http.post("/api/eval/token", json=PROFILE, headers={"CF-Connecting-IP": ip}).status_code

    assert [token("1.1.1.1") for _ in range(3)] == [200, 200, 429]
    signup = http.post("/api/auth/signup", headers={"CF-Connecting-IP": "1.1.1.1"},
                       json={**PROFILE, "email": "limited@x.test", "password": "longenough1", "name": "x"})
    assert signup.status_code == 429  # sign-up shares the limit
    assert token("2.2.2.2") == 200  # other addresses aren't affected


def test_a_new_user_does_not_reset_the_ai_budget(http, make_user, model, chat, limit):  # noqa: F811
    limit(llm_calls_per_day=2)
    m = model(["One.", "Two.", "Never sent."])
    chat(make_user(), "paneer please")
    chat(make_user(), "paneer please")
    r = chat(make_user(), "paneer please", allow_error=True)
    assert r.of("error") == [{"message": "daily_limit"}] and "own AI assistant" in r.text
    assert m.steps == ["Never sent."]  # the model wasn't called


def test_one_address_cannot_use_the_whole_ai_budget(http, make_user, model, limit):  # noqa: F811
    limit(llm_calls_per_day=10, llm_calls_per_ip_per_day=1)
    m = model(["One.", "Two."])

    def ask(ip):
        return http.post("/api/chat", json={"message": "paneer please"}, headers={**auth(make_user()), "CF-Connecting-IP": ip}).text

    assert "daily_limit" not in ask("1.1.1.1")
    assert "daily_limit" in ask("1.1.1.1")
    assert "daily_limit" not in ask("2.2.2.2") and m.steps == []


def test_the_per_minute_limit_asks_the_user_to_wait(make_user, model, chat, limit):  # noqa: F811
    limit(llm_calls_per_minute=1)
    model(["One.", "Two."])
    chat(make_user(), "paneer please")
    r = chat(make_user(), "paneer please", allow_error=True)
    assert r.of("error") == [{"message": "rate_limited"}] and "about a minute" in r.text
