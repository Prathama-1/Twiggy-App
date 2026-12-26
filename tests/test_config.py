"""Settings as a hosting dashboard provides them: empty boxes, stray spaces, plain Postgres URLs."""

import asyncio

import pytest
from sqlalchemy import event

from app.config import Settings
from app.db import _make_engine

NEON = "postgresql://u:p@ep-x-pooler.ap-southeast-1.aws.neon.tech/neondb?sslmode=require&channel_binding=require"


@pytest.fixture
def settings(monkeypatch):
    def _settings(**env: str) -> Settings:
        for name in ("DATABASE_URL", "PUBLIC_BASE_URL", "RENDER_EXTERNAL_URL"):
            monkeypatch.delenv(name, raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        return Settings(_env_file=None)

    return _settings


def test_blank_settings_act_like_missing_ones(settings):
    s = settings(DATABASE_URL="", PUBLIC_BASE_URL=" ")
    assert s.async_database_url.startswith("sqlite+aiosqlite:///")
    assert s.public_base_url == "http://localhost:8000"


@pytest.mark.parametrize("own", [{}, {"PUBLIC_BASE_URL": ""}])
def test_render_address_is_used_unless_one_is_set(settings, own):
    render = {"RENDER_EXTERNAL_URL": "https://twiggy-genie-ab12.onrender.com"}
    assert settings(**render, **own).public_base_url == "https://twiggy-genie-ab12.onrender.com"
    assert settings(**render, PUBLIC_BASE_URL="https://food.example/").public_base_url == "https://food.example"


def test_pasted_values_are_trimmed(settings):
    s = settings(DATABASE_URL=f" {NEON}\n", LLM_API_KEY=" key \n")
    assert s.async_database_url == NEON.replace("postgresql://", "postgresql+psycopg://")
    assert s.llm_api_key == "key"


def test_postgres_does_not_keep_prepared_statements(settings):
    """Neon's pooler can move a connection to another server process, where they don't exist."""
    engine = _make_engine(settings(DATABASE_URL=NEON).async_database_url)
    seen: dict = {}

    @event.listens_for(engine.sync_engine, "do_connect")
    def _stop_before_connecting(dialect, record, args, params):
        seen.update(params)
        raise ConnectionAbortedError

    with pytest.raises(ConnectionAbortedError):
        asyncio.run(engine.connect().start())
    assert seen["host"].endswith("neon.tech") and seen["sslmode"] == "require"
    assert seen["prepare_threshold"] is None
