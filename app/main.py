# app/main.py — FastAPI application

from __future__ import annotations

import pathlib
import secrets
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routes import health_router
from app.api.routes import router as api_router
from app.config.loader import ConfigLoader
from app.db.database import get_db, init_db
from app.github.client import GitHubClient
from app.github.webhooks import WebhookRouter
from app.scheduler.jobs import BotScheduler
from app.utils.logger import get_logger, setup_logging
from app.utils.ratelimit import RateLimitMiddleware
from app.utils.settings import settings
from app.vcs.auth import AuthContext
from app.vcs.github import GitHubAdapter, register_github_client
from app.vcs.registry import VCSClientRegistry

setup_logging(level=settings.log_level, log_format=settings.log_format)
log = get_logger("main")

# Singletons
_gh: GitHubClient | None = None
_config_loader: ConfigLoader | None = None
_scheduler: BotScheduler | None = None

ROOT = pathlib.Path(__file__).resolve().parent.parent
TEMPLATES_DIR = ROOT / "dashboard" / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
BRAND_KIT = ROOT / "branding" / "serpent-brand-kit"
# Serve only the dashboard artwork, never the full asset library or its HTML.
BRAND_ASSETS = {
    "logo.svg": BRAND_KIT / "01-vector/hydra-primary-white.svg",
    "symbol.svg": BRAND_KIT / "01-vector/hydra-symbol-white.svg",
    "favicon.svg": BRAND_KIT / "07-web/favicon.svg",
    "apple-touch-icon.png": BRAND_KIT / "07-web/apple-touch-icon-180.png",
}


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _gh, _config_loader, _scheduler

    log.info("Starting Hydra Maintainer")
    await init_db()

    # The registry owns the client. Workflows use the adapter's transport
    # until they move to the normalized interface.
    registry = VCSClientRegistry()
    register_github_client(registry)
    scheduler: BotScheduler | None = None
    try:
        adapter = registry.create_client("github.com", AuthContext())
        assert isinstance(adapter, GitHubAdapter)
        _gh = adapter.client
        _config_loader = ConfigLoader(_gh)
        _scheduler = scheduler = BotScheduler(_gh, _config_loader)

        if settings.enable_scheduler:
            scheduler.start()

        log.info("Bot ready on port %d", settings.port)
        yield
    finally:
        # Also runs when startup fails part-way.
        if scheduler:
            scheduler.shutdown()
        await registry.dispose()
    log.info("Bot shut down cleanly")


from app.auth.oauth import router as auth_router
from app.billing.stripe_webhooks import router as stripe_router

app = FastAPI(
    title="Hydra Maintainer",
    description="Review pull request health, contributor activity and automation history for GitHub repositories.",
    version="2.0.0",
    lifespan=lifespan,
    openapi_url=None if settings.is_production else "/openapi.json",
    docs_url=None if settings.is_production else "/docs",
    redoc_url=None if settings.is_production else "/redoc",
)

# CORS Middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Swagger UI and ReDoc load assets from a CDN and use inline scripts and
# styles without nonces, so they need a looser policy than the rest of the
# app. These pages are disabled in production (see docs_url/redoc_url above).
DOCS_PATHS = tuple(
    path
    for path in (
        app.docs_url,
        app.redoc_url,
        app.swagger_ui_oauth2_redirect_url,
    )
    if path is not None
)
DOCS_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' "
    "https://cdn.jsdelivr.net https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com; "
    "img-src 'self' data: https://fastapi.tiangolo.com https://cdn.redoc.ly; "
    "connect-src 'self'; "
    "worker-src 'self' blob:; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)

# Security Headers Middleware
@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    nonce = secrets.token_urlsafe(16)
    request.state.csp_nonce = nonce

    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        f"script-src 'self' 'nonce-{nonce}' https://cdn.jsdelivr.net; "
        f"style-src 'self' 'nonce-{nonce}' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' https://avatars.githubusercontent.com data:; "
        "connect-src 'self'; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "form-action 'self'; "
        "frame-ancestors 'none'"
    )
    if request.url.path in DOCS_PATHS and not settings.is_production:
        response.headers["Content-Security-Policy"] = DOCS_CSP
    if settings.is_production:
        response.headers["Strict-Transport-Security"] = (
            "max-age=31536000; includeSubDomains"
        )
    return response


# Global Exception Handler
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    log.error(
        "Unhandled server exception on %s %s: %s",
        request.method,
        request.url.path,
        exc,
        exc_info=exc,
    )
    return JSONResponse(
        status_code=500,
        content={"detail": "An internal server error occurred."},
    )


app.add_middleware(RateLimitMiddleware)

from app.auth.dependencies import get_current_user_optional
from app.db.models import User

app.include_router(auth_router)
app.include_router(stripe_router)
app.include_router(health_router)
app.include_router(api_router)


# ── Webhook endpoint ──────────────────────────────────────────


@app.post("/webhook")
async def webhook(request: Request, db: AsyncSession = Depends(get_db)):
    assert _config_loader and _gh, "App not initialized"
    router = WebhookRouter(_gh, _config_loader)
    return await router.handle(request, db)


# ── Dashboard ─────────────────────────────────────────────────


@app.get("/brand/{filename}", include_in_schema=False)
async def brand_asset(filename: str) -> FileResponse:
    asset = BRAND_ASSETS.get(filename)
    if asset is None:
        raise HTTPException(status_code=404)
    return FileResponse(asset, headers={"Cache-Control": "public, max-age=3600"})


@app.get("/", response_class=HTMLResponse)
async def dashboard(
    request: Request,
    user: User | None = Depends(get_current_user_optional),
):
    csp_nonce = getattr(request.state, "csp_nonce", "")
    if not user:
        return templates.TemplateResponse(
            request, "login.html", {"csp_nonce": csp_nonce}
        )
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {"user": user, "csp_nonce": csp_nonce},
    )


# ── Health Check (Deep) ───────────────────────────────────────


@app.get("/healthz")
async def healthz(db: AsyncSession = Depends(get_db)):
    db_status = "ok"
    try:
        await db.execute(text("SELECT 1"))
    except Exception as e:
        log.error("Database health check failed: %s", e)
        db_status = "error"

    status_code = 200 if db_status == "ok" else 503
    return JSONResponse(
        status_code=status_code,
        content={
            "status": "ok" if db_status == "ok" else "degraded",
            "database": db_status,
            "version": "2.0.0",
        },
    )
