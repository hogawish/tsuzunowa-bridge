# Modified for Tsuzunowa Bridge: local-only HTTP transport and fork identity.
from __future__ import annotations

from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from mcp.server.transport_security import TransportSecuritySettings
from starlette.middleware.trustedhost import TrustedHostMiddleware

from sci_colanode_api.agent import AgentAuthMiddleware, LockedError, create_agent_mcp, router as agent_router
from sci_colanode_api.api.admin_routes import router as admin_router
from sci_colanode_api.api.middleware import AccountAuthMiddleware
from sci_colanode_api.api.routes import router
from sci_colanode_api.config import get_settings
from sci_colanode_api.mcp.tools import create_mcp
from sci_colanode_api.sidecar import ensure_sidecar, reset_sidecar, stop_sidecar
from sci_colanode_api import __version__

STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app() -> FastAPI:
    settings = get_settings()
    mcp = create_mcp()

    transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=settings.local_hosts,
        allowed_origins=settings.local_origins,
    )
    mcp_asgi = mcp.streamable_http_app(
        streamable_http_path="/",
        stateless_http=True,
        transport_security=transport_security,
        host=settings.bridge_host,
    )

    agent_mcp_asgi = create_agent_mcp().streamable_http_app(
        streamable_http_path="/",
        stateless_http=True,
        transport_security=transport_security,
        host=settings.bridge_host,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            if not settings.agent_only:
                await stack.enter_async_context(mcp_asgi.router.lifespan_context(mcp_asgi))
            await stack.enter_async_context(agent_mcp_asgi.router.lifespan_context(agent_mcp_asgi))
            if not settings.agent_only:
                await ensure_sidecar(settings, restart=True)
            try:
                yield
            finally:
                if not settings.agent_only:
                    await reset_sidecar()
                    stop_sidecar()

    app = FastAPI(
        title="Tsuzunowa Bridge",
        version=__version__,
        lifespan=lifespan,
    )
    # Pure ASGI middleware (preserves ContextVar into MCP tool tasks)
    if not settings.agent_only:
        app.add_middleware(AccountAuthMiddleware)
    app.add_middleware(AgentAuthMiddleware)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])
    app.include_router(agent_router)
    if not settings.agent_only:
        app.include_router(router)
        app.include_router(admin_router)
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
        app.mount("/mcp", mcp_asgi)
    app.mount("/agent/mcp", agent_mcp_asgi)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request, exc: RequestValidationError) -> JSONResponse:
        errors = [
            {"loc": error["loc"], "msg": error["msg"], "type": error["type"]}
            for error in exc.errors()
        ]
        return JSONResponse({"detail": errors}, status_code=422)

    @app.exception_handler(LockedError)
    async def locked_error(_request, exc: LockedError) -> JSONResponse:
        return JSONResponse({"detail": exc.detail, "locked": True}, status_code=exc.status_code)

    @app.get("/")
    async def root() -> dict[str, str]:
        if settings.agent_only:
            return {"service": "tsuzunowa-bridge", "rest": "/agent/v1", "mcp": "/agent/mcp/"}
        return {
            "service": "tsuzunowa-bridge",
            "agent_rest": "/agent/v1",
            "agent_mcp": "/agent/mcp/",
            "rest": "/v1",
            "mcp": "/mcp/",
            "admin": "/admin",
            "docs": "/docs",
        }

    @app.get("/admin")
    async def admin_page() -> FileResponse:
        if settings.agent_only:
            raise HTTPException(404)
        return FileResponse(STATIC_DIR / "admin.html")

    @app.get("/admin/")
    async def admin_page_slash() -> RedirectResponse:
        return RedirectResponse(url="../admin", status_code=307)

    return app


app = create_app()


def run() -> None:
    settings = get_settings()
    uvicorn.run(
        "sci_colanode_api.main:app",
        host=settings.bridge_host,
        port=settings.bridge_port,
        reload=False,
        proxy_headers=False,
    )


if __name__ == "__main__":
    run()
