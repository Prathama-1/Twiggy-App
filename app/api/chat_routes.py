"""Genie chat endpoints. POST /api/chat streams the turn as Server-Sent Events:
session, text (deltas), tool_call, tool_result, guardrail, cart, preview, order, error, done."""

import asyncio
import json

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.genie import run_turn
from app.api.deps import current_user, raw_token
from app.config import get_settings
from app.db import get_db
from app.limits import check_message, client_ip
from app.models import ChatSession, User

router = APIRouter(prefix="/api/chat")

_background: set[asyncio.Task] = set()


def _own_mcp_url(request: Request) -> str:
    """Genie calls this same server's /mcp. Use the port the server really listens on, so it works
    whatever --port was given; the PORT setting is only a fallback (e.g. a Unix socket has no port)."""
    port = (request.scope.get("server") or (None, None))[1]
    return f"http://127.0.0.1:{port}/mcp" if port else get_settings().internal_mcp_url


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    session_id: str | None = None


@router.post("")
async def chat(body: ChatIn, request: Request, user: User = Depends(current_user)):
    check_message(user.id)
    token, mcp_url, client = raw_token(request), _own_mcp_url(request), client_ip(request)
    queue: asyncio.Queue = asyncio.Queue()

    async def emit(event: str, data: dict) -> None:
        await queue.put((event, data))

    async def runner() -> None:
        try:
            await run_turn(user_id=user.id, token=token or "", session_id=body.session_id,
                           message=body.message.strip(), emit=emit, mcp_url=mcp_url, client=client)
        finally:
            await queue.put(None)

    # The turn runs as its own task so it finishes (and saves state) even if the browser disconnects.
    task = asyncio.create_task(runner())
    _background.add(task)
    task.add_done_callback(_background.discard)

    async def stream():
        while (item := await queue.get()) is not None:
            event, data = item
            yield f"event: {event}\ndata: {json.dumps(data, default=str, ensure_ascii=False)}\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/history")
async def history(session_id: str | None = None, user: User = Depends(current_user), db: AsyncSession = Depends(get_db, scope="function")) -> dict:
    stmt = select(ChatSession).where(ChatSession.user_id == user.id)
    stmt = stmt.where(ChatSession.id == session_id) if session_id else stmt.order_by(ChatSession.updated_at.desc())
    chat = (await db.execute(stmt.limit(1))).scalar_one_or_none()
    if chat is None:
        return {"session_id": None, "messages": []}
    return {"session_id": chat.id, "messages": chat.display}
