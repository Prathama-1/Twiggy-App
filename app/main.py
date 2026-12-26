"""One process, three pieces: the Twiggy Commerce API (/api), the Twiggy MCP server (/mcp) and the
Genie web app (/). Run: uvicorn app.main:app --port 8000"""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api import auth_routes, chat_routes, commerce_routes
from app.commerce.errors import TwiggyError
from app.config import ROOT_DIR
from app.db import create_schema, session_scope
from app.mcp_server import build_mcp_app, build_mcp_server
from app.seed import seed_all

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
for noisy in ("httpx", "httpx2", "mcp.server.streamable_http_manager", "mcp.server.lowlevel.server"):
    logging.getLogger(noisy).setLevel(logging.WARNING)  # one line per loopback MCP call otherwise

mcp = build_mcp_server()
mcp_app = build_mcp_app(mcp)  # must be built before the session manager is used
WEB_DIR = ROOT_DIR / "web"


@asynccontextmanager
async def lifespan(_: FastAPI):
    await create_schema()
    async with session_scope() as db:
        await seed_all(db)
    # Mounted sub-apps don't get lifespan events, so we run the MCP session manager here.
    async with mcp.session_manager.run():
        yield


app = FastAPI(title="Twiggy Commerce API", version="1.0.0", lifespan=lifespan)

# Browser-based MCP clients (e.g. MCP Inspector in direct mode) call /mcp cross-origin with a bearer
# token. No cookies are allowed cross-origin, so this does not expose the web session.
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
                   expose_headers=["Mcp-Session-Id", "WWW-Authenticate"], allow_credentials=False)


@app.exception_handler(TwiggyError)
async def twiggy_error_handler(_: Request, exc: TwiggyError) -> JSONResponse:
    return JSONResponse(status_code=exc.http_status, content=exc.to_dict())


app.include_router(auth_routes.router)
app.include_router(commerce_routes.router)
app.include_router(chat_routes.router)


@app.head("/health", include_in_schema=False)  # uptime monitors ping with HEAD
@app.get("/health")
async def health() -> dict:
    return {"ok": True}


@app.head("/", include_in_schema=False)
@app.get("/", include_in_schema=False)
async def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")
# Last: everything not matched above (i.e. /mcp and its OAuth metadata route) goes to the MCP app.
app.mount("/", mcp_app)
