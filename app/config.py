"""All runtime configuration, read once from environment variables (or a .env file)."""

import os
from functools import lru_cache
from pathlib import Path

from pydantic import AliasChoices, Field, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT_DIR / ".env", extra="ignore", str_strip_whitespace=True)

    # --- Server -----------------------------------------------------------
    # Public URL of this deployment. Used for MCP OAuth-protected-resource metadata
    # and in the README/UI snippets. No trailing slash.
    # On Render it falls back to RENDER_EXTERNAL_URL, which Render sets automatically.
    public_base_url: str = Field("http://localhost:8000", validation_alias=AliasChoices("public_base_url", "render_external_url"))
    # Fallback for Genie's loopback calls to its own /mcp; normally the port of the incoming request is used.
    port: int = 8000

    # --- Database ---------------------------------------------------------
    # Local default is a SQLite file so the app runs with zero setup.
    # Production: a Postgres URL (Neon/Supabase), e.g. postgresql://user:pass@host/db?sslmode=require
    database_url: str = f"sqlite+aiosqlite:///{(ROOT_DIR / 'twiggy.db').as_posix()}"
    dataset_dir: Path = ROOT_DIR / "data"

    # --- Commerce rules ---------------------------------------------------
    high_value_threshold: int = 2000  # rupees; orders above this need a second explicit confirmation
    confirmation_ttl_seconds: int = 600  # preview_order confirmation ids expire after 10 minutes
    max_quantity_per_item: int = 20
    # Order simulator speed: real seconds per simulated minute (6 => a 40 min order takes 4 real minutes).
    sim_seconds_per_minute: float = 6.0
    # If true, restaurants are also closed outside their open_hours (IST). The dataset's is_open flag
    # is always enforced. Off by default so automated tests behave the same at any time of day.
    enforce_open_hours: bool = False

    # --- Auth ---------------------------------------------------------------
    web_session_days: int = 30
    eval_token_days: int = 60
    # POST /api/eval/token must stay open for the organisers' automated tests.
    eval_token_enabled: bool = True

    # --- LLM (Genie) --------------------------------------------------------
    # "anthropic" uses the official Anthropic SDK. "openai_compat" uses any OpenAI-compatible
    # endpoint (Gemini, Groq, OpenRouter...). "auto" picks whichever has a key configured.
    llm_provider: str = "auto"
    anthropic_api_key: str | None = None
    anthropic_model: str = "claude-opus-5-5"
    anthropic_effort: str = "low"  # low | medium | high - chat ordering does not need deep thinking
    llm_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai/"
    llm_api_key: str | None = None
    llm_model: str = "gemini-3.5-flash-lite"
    # Prices (USD per 1M tokens) used only for the cost column in eval reports.
    # Leave unset to use the built-in table in app/agent/llm.py.
    llm_price_input_per_m: float | None = None
    llm_price_output_per_m: float | None = None
    agent_max_steps: int = 10  # max LLM calls per user turn

    # --- Abuse limits for the public demo (0 = off); see app/limits.py -------
    messages_per_user_per_10_min: int = 40
    new_users_per_ip_per_10_min: int = 200  # generous: automated tests create a user per case from one address
    llm_calls_per_minute: int = 60  # across all users
    llm_calls_per_day: int = 1000  # across all users: the spending cap
    llm_calls_per_ip_per_day: int = 400

    @field_validator("database_url", "public_base_url", mode="before")
    @classmethod
    def _blank_means_unset(cls, v: object, info: ValidationInfo) -> object:
        """Hosting dashboards save an empty box as "": treat it like a setting that isn't there."""
        if not isinstance(v, str) or v.strip():
            return v
        render_url = os.environ.get("RENDER_EXTERNAL_URL") if info.field_name == "public_base_url" else None
        return render_url or cls.model_fields[info.field_name].default

    @field_validator("public_base_url")
    @classmethod
    def _no_trailing_slash(cls, v: str) -> str:
        return v.rstrip("/")

    @property
    def async_database_url(self) -> str:
        """Normalise a plain Postgres URL (as Neon/Render give it) to the async psycopg driver."""
        url = self.database_url
        for prefix in ("postgres://", "postgresql://"):
            if url.startswith(prefix):
                return "postgresql+psycopg://" + url[len(prefix) :]
        return url

    @property
    def internal_mcp_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"


@lru_cache
def get_settings() -> Settings:
    return Settings()
