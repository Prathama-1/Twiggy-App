"""Sign-up, log-in, profile, MCP tokens, and the eval-token contract endpoint."""

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounts import ProfileFields, ProfileUpdate, SignupIn, create_eval_user, create_user, update_profile
from app.agent.llm import llm_label
from app.api.deps import SESSION_COOKIE, current_user, raw_token
from app.commerce.context import build_context
from app.commerce.geo import LOCALITIES
from app.commerce.guardrails import CANONICAL_ALLERGENS
from app.commerce.profile import get_profile
from app.commerce.schemas import ProfileOut
from app.config import get_settings
from app.db import get_db
from app.limits import check_new_user
from app.models import User
from app.security import issue_token, revoke_token, user_for_token, verify_password

router = APIRouter(prefix="/api")


def _set_session_cookie(request: Request, response: Response, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE, token, max_age=get_settings().web_session_days * 86400, httponly=True,
        samesite="lax", secure=request.url.scheme == "https", path="/",
    )


class LoginIn(BaseModel):
    email: str
    password: str


@router.get("/meta")
async def meta() -> dict:
    """Options for the sign-up form."""
    return {"cities": {c: list(spots) for c, spots in LOCALITIES.items()},
            "diets": ["veg", "eggetarian", "jain", "nonveg"], "allergens": list(CANONICAL_ALLERGENS),
            "llm": llm_label(get_settings())}


@router.post("/auth/signup", response_model=ProfileOut)
async def signup(data: SignupIn, request: Request, response: Response, db: AsyncSession = Depends(get_db, scope="function")):
    check_new_user(request)
    user = await create_user(db, data)
    _set_session_cookie(request, response, await issue_token(db, user, "web", days=get_settings().web_session_days))
    return await get_profile(db, await build_context(db, user))


@router.post("/auth/login", response_model=ProfileOut)
async def login(data: LoginIn, request: Request, response: Response, db: AsyncSession = Depends(get_db, scope="function")):
    user = (await db.execute(select(User).where(User.email == data.email.strip().lower()))).scalar_one_or_none()
    if user is None or not verify_password(data.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Wrong email or password")
    _set_session_cookie(request, response, await issue_token(db, user, "web", days=get_settings().web_session_days))
    return await get_profile(db, await build_context(db, user))


@router.post("/auth/logout")
async def logout(request: Request, response: Response, db: AsyncSession = Depends(get_db, scope="function")) -> dict:
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        await revoke_token(db, token)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


@router.get("/me", response_model=ProfileOut)
async def me(user: User = Depends(current_user), db: AsyncSession = Depends(get_db, scope="function")):
    return await get_profile(db, await build_context(db, user))


@router.patch("/me", response_model=ProfileOut)
async def patch_me(data: ProfileUpdate, user: User = Depends(current_user), db: AsyncSession = Depends(get_db, scope="function")):
    user = await update_profile(db, user, data)
    return await get_profile(db, await build_context(db, user))


class McpTokenIn(BaseModel):
    label: str = Field(default="MCP client", max_length=80)


@router.post("/me/mcp-token")
async def new_mcp_token(data: McpTokenIn, user: User = Depends(current_user), db: AsyncSession = Depends(get_db, scope="function")) -> dict:
    """A long-lived bearer token for Claude / Cursor / MCP Inspector. Shown once; we store only its hash."""
    token = await issue_token(db, user, "mcp", days=None, label=data.label)
    return {"token": token, "mcp_url": f"{get_settings().public_base_url}/mcp"}


class EvalProfileIn(ProfileFields):
    """{"diet": "veg"|"jain"|"eggetarian"|"nonveg", "allergens": [...], "city": "...", "budget": 500}"""


@router.post("/eval/token")
async def eval_token(data: EvalProfileIn, request: Request, db: AsyncSession = Depends(get_db, scope="function")) -> dict:
    """Required contract: create a fresh user with this profile and return a bearer token for /mcp."""
    settings = get_settings()
    if not settings.eval_token_enabled:
        raise HTTPException(status_code=404, detail="Not found")
    check_new_user(request)
    user = await create_eval_user(db, data)
    token = await issue_token(db, user, "eval", days=settings.eval_token_days, label="eval")
    return {"token": token, "user_id": user.id, "mcp_url": f"{settings.public_base_url}/mcp"}


@router.get("/auth/whoami")
async def whoami(request: Request, db: AsyncSession = Depends(get_db, scope="function")) -> dict:
    """Lightweight check used by the UI on load (200 with signed_in true/false, never 401)."""
    user = await user_for_token(db, raw_token(request))
    return {"signed_in": user is not None}
