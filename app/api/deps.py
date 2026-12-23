"""Auth dependencies: a request is authenticated by `Authorization: Bearer <token>` or the session cookie."""

from fastapi import Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.commerce.context import UserContext, build_context
from app.db import get_db
from app.models import User
from app.security import user_for_token

SESSION_COOKIE = "tg_session"


def raw_token(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.cookies.get(SESSION_COOKIE)


async def current_user(request: Request, db: AsyncSession = Depends(get_db, scope="function")) -> User:
    user = await user_for_token(db, raw_token(request))
    if user is None:
        raise HTTPException(status_code=401, detail="Not signed in")
    return user


async def current_ctx(user: User = Depends(current_user), db: AsyncSession = Depends(get_db, scope="function")) -> UserContext:
    return await build_context(db, user)
