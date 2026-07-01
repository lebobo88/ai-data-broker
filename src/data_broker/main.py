"""
FastAPI application entry point.
NFR-3: boots at http://localhost:8000; /docs serves OpenAPI 3.1.
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from data_broker import __version__
from data_broker.api.contacts import router as contacts_router
from data_broker.api.governance import router as governance_router
from data_broker.api.interactions import router as interactions_router
from data_broker.auth.rate_limiter import RateLimitMiddleware
from data_broker.auth.server import token_endpoint
from data_broker.auth.tokens import _get_or_load_broker_keypair, get_jwks
from data_broker.config import Settings, get_settings
from data_broker.database import get_session_factory, init_db
from data_broker.obs.logging import setup_json_logging
from data_broker.obs.middleware import RequestIDMiddleware

# B6: structured JSON logging (ADR-010) — must be installed before any logger is used
setup_json_logging()
logger = logging.getLogger(__name__)


def _seed_consumers(db) -> None:
    """Register default consumers at startup."""
    from data_broker.auth.registry import register_consumer

    # data-reader: client_secret, Tier 1, no PII
    register_consumer(
        db, "reader-client",
        client_secret="reader-secret-1",
        assurance_tier=1,
        granted_scopes=[
            "salesforce:contacts:read",
            "genesys:interactions:read",
            "jira:contacts:read",
            "m365:contacts:read",
        ],
        rate_limit_per_minute=120,
        daily_quota=50000,
        lawful_basis="Legitimate Interest",
    )

    # data-reader-pii: client_secret + (optionally) RSA key, Tier 2, PII
    register_consumer(
        db, "pii-client",
        client_secret="pii-secret-1",
        assurance_tier=2,
        granted_scopes=[
            "salesforce:contacts:read",
            "salesforce:contacts:read:pii",
            "genesys:interactions:read",
            "genesys:interactions:read:pii",
        ],
        rate_limit_per_minute=60,
        daily_quota=10000,
        lawful_basis="Legitimate Interest + DPA signed",
    )

    # data-writer: client_secret, Tier 1, write
    register_consumer(
        db, "writer-client",
        client_secret="writer-secret-1",
        assurance_tier=1,
        granted_scopes=[
            "salesforce:contacts:write",
            "salesforce:contacts:read",
        ],
        rate_limit_per_minute=30,
        daily_quota=5000,
        lawful_basis="Contractual (Art. 6(1)(b))",
    )

    # broker-admin: client_secret + RSA, Tier 2, admin
    register_consumer(
        db, "admin-client",
        client_secret="admin-secret-1",
        assurance_tier=2,
        granted_scopes=[
            "broker:admin:manage",
            "broker:audit:read",
            "salesforce:contacts:read",
            "salesforce:contacts:read:pii",
        ],
        rate_limit_per_minute=30,
        daily_quota=1000,
        lawful_basis="Legal Obligation (Art. 6(1)(c))",
    )

    db.commit()
    logger.info("Consumer registrations seeded")


def _run_ingest(settings) -> None:
    """Seed mock data via ingest pipeline.

    Opens its own session because this runs in a worker thread (see lifespan):
    the ingest pipeline uses ``asyncio.run()`` internally, which cannot be called
    from the already-running event loop of the ASGI lifespan.
    """
    from data_broker.ingest.pipeline import run_full_ingest
    session_factory = get_session_factory()
    with session_factory() as db:
        result = run_full_ingest(db, settings)
        logger.info("Ingest result: %s", result)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """App startup: init DB, seed consumers, run ingest, restore connector modes."""
    settings = get_settings()
    init_db()
    # Load (or generate) the AS signing keypair at startup so the first
    # request doesn't pay the key-generation cost, and so the kid is stable.
    _get_or_load_broker_keypair(settings)
    session_factory = get_session_factory()
    with session_factory() as db:
        _seed_consumers(db)
    # Ingest pipeline calls asyncio.run() internally; run it off the event loop
    # thread so it has no running loop to collide with.
    await asyncio.to_thread(_run_ingest, settings)
    # Restore connector modes persisted in SourceConnection (admin UI toggles survive restart)
    from data_broker.connectors.registry import init_connector_modes
    init_connector_modes()
    logger.info("Data Broker v%s ready at http://localhost:8000", __version__)
    yield
    logger.info("Data Broker shutting down")


app = FastAPI(
    title="Enterprise Data Broker API",
    version=__version__,
    description=(
        "Single governed integration surface — Zero Trust, "
        "broker-owned RBAC, server-side PII redaction, GDPR controls."
    ),
    openapi_version="3.1.0",
    lifespan=lifespan,
)

# ── Middleware ─────────────────────────────────────────────────────────────────
# B6: correlation-ID middleware must be outermost so all log records carry the ID
app.add_middleware(RateLimitMiddleware)
app.add_middleware(RequestIDMiddleware)

# ── Routes ────────────────────────────────────────────────────────────────────
app.post("/oauth/token", tags=["auth"])(token_endpoint)
app.include_router(contacts_router)
app.include_router(interactions_router)
app.include_router(governance_router)

# ── UI routes + static files ──────────────────────────────────────────────────
from data_broker.ui.routes import admin_router, portal_router  # noqa: E402

_UI_STATIC = Path(__file__).parent / "ui" / "static"
app.mount("/static", StaticFiles(directory=str(_UI_STATIC)), name="static")
app.include_router(admin_router)
app.include_router(portal_router)


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    """Bare root → interactive OpenAPI docs (DX convenience)."""
    return RedirectResponse(url="/docs")


@app.get("/health", tags=["ops"])
def health() -> dict:
    return {"status": "ok", "version": __version__}


@app.get("/metrics", tags=["ops"])
def metrics_endpoint() -> dict:
    """
    B6: Lightweight in-process metrics (non-PII counters + latency).
    Open endpoint — no auth required (non-PII aggregate counts only).
    """
    from data_broker.obs.metrics import get_metrics
    return get_metrics()


@app.get("/.well-known/jwks.json", tags=["ops"])
def jwks_endpoint(settings: Settings = Depends(get_settings)) -> dict:
    """
    RFC 7517 JWK Set — broker's RS256 public key for external token verification.
    Use the `kid` to match a key when a token has a `kid` header.
    """
    return get_jwks(settings)


@app.exception_handler(Exception)
async def generic_exception_handler(request: Request, exc: Exception):
    # Log full detail server-side; return only a generic message to the client
    # (A6: prevents internal exception strings leaking to untrusted callers).
    logger.exception("Unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={"error": "internal_error", "detail": "An unexpected error occurred"},
    )


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("data_broker.main:app", host="0.0.0.0", port=8000, reload=False)
