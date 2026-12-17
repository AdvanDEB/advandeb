"""
Main FastAPI application entry point.
"""
import os
import logging
import logging.handlers
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from contextlib import asynccontextmanager
from pathlib import Path
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from app.core.config import settings
from app.core.limiter import limiter
from app.core.metrics import PrometheusMiddleware, metrics_endpoint
from app.core.security_headers import SecurityHeadersMiddleware
from app.core.security_headers import router as csp_report_router
from app.core.spa import mount_spa

# ── File logging ────────────────────────────────────────────────────────────
def _configure_logging() -> None:
    """Wire up a rotating file handler using LOG_LEVEL / LOG_FILE from settings."""
    log_level = getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO)
    log_path = settings.LOG_FILE  # relative to CWD (WorkingDirectory in systemd unit)
    os.makedirs(os.path.dirname(log_path) or ".", exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        log_path, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)-8s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    ))
    root = logging.getLogger()
    root.setLevel(log_level)
    root.addHandler(handler)

_configure_logging()
# ────────────────────────────────────────────────────────────────────────────

from app.core.database import connect_to_mongo, close_mongo_connection, get_database, get_kb_database, ensure_app_indexes
from app.api.routes import auth, users, documents, facts, chat, elicitation, enrolment, models, ws, graph, llm_keys, tdeb, wiki
from app.api.routes import mcp as mcp_routes, oauth, connectors
from app.api.routes.kb import agents as kb_agents
from app.api.routes.kb import visualization as kb_viz
from app.api.routes.kb import visualization_stream as kb_viz_stream
from app.api.routes.kb import ingestion as kb_ingestion
from app.api.routes.kb import database as kb_db
from app.api.routes.kb import filesystem as kb_fs
from app.api.routes.kb import kg_builder as kb_kg
from app.api.routes.kb import documents as kb_documents
from app.api.routes.kb import facts as kb_facts
from app.api.routes.kb import similarity as kb_similarity
from app.tdeb.service import ensure_tdeb_indexes
from advandeb_kb.services.graph_rebuild_queue import graph_rebuild_queue
from app.kb.watchdog import batch_watchdog

# Resolve the frontend dist directory.  Can be overridden via the
# FRONTEND_DIST env var so the backend can be deployed without the
# frontend being co-located on the same filesystem.
_frontend_dist_env = os.environ.get("FRONTEND_DIST", "")
FRONTEND_DIST = (
    Path(_frontend_dist_env)
    if _frontend_dist_env
    else Path(__file__).parent.parent.parent / "frontend" / "dist"
)


def _is_primary_worker() -> bool:
    """
    Return True if this process should run singleton background tasks
    (graph rebuild queue, batch watchdog).

    Rules:
    - Under plain ``uvicorn`` (single worker): always True.
    - Under ``gunicorn`` with multiple workers: True only in worker 0
      (Gunicorn sets GUNICORN_WORKER_ID starting from 0, or we detect
      via SERVER_SOFTWARE and WORKER_ID env vars).
    - Can be forced with BACKGROUND_WORKER=1/0 env var for other process
      managers (e.g., systemd socket activation, Hypercorn).
    """
    forced = os.environ.get("BACKGROUND_WORKER", "")
    if forced == "1":
        return True
    if forced == "0":
        return False

    # Gunicorn sets SERVER_SOFTWARE and numbers workers via WORKER_ID
    worker_id = os.environ.get("WORKER_ID", "")
    if worker_id:
        return worker_id == "0"

    # Gunicorn also exposes the worker number in the process title but not
    # reliably via env vars in all configurations.  Fall back to: if we are
    # running inside gunicorn (SERVER_SOFTWARE starts with "gunicorn"), only
    # start if the process pid matches the lowest-pid child (approximation).
    # In practice, for the current single-worker systemd setup this branch
    # is never reached — plain uvicorn always returns True here.
    return True


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan events."""
    await connect_to_mongo()
    db = get_database()
    await ensure_app_indexes(db)
    await ensure_tdeb_indexes(db)

    # Singleton background tasks — only start in the primary worker so that
    # multiple Uvicorn/Gunicorn workers don't each run their own independent
    # rebuild loop or watchdog scanner.
    primary = _is_primary_worker()
    if primary:
        await graph_rebuild_queue.start()
        await batch_watchdog.start(get_kb_database())
    else:
        import logging
        logging.getLogger(__name__).info(
            "lifespan: secondary worker — skipping graph_rebuild_queue and batch_watchdog"
        )

    yield

    # Chat turns whose browser left: a few seconds to store their answers
    # before the process goes (app/api/routes/ws.py), while Mongo is still up.
    from app.api.routes.ws import drain_detached_turns
    await drain_detached_turns(grace_seconds=5.0)

    if primary:
        await batch_watchdog.stop()
        await graph_rebuild_queue.stop()
    await close_mongo_connection()


app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    lifespan=lifespan,
)

# slowapi rate limiting (S8) — limiter instance lives in app.core.limiter so
# route modules can share it without circular-importing from app.main.
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# Trust X-Forwarded-Proto/For from the reverse proxy so that Starlette
# generates https:// redirect URLs when behind HTTPS termination — but only
# from the proxy on this host. Uvicorn listens on 0.0.0.0, so with "*" anyone
# reaching :8400 directly could set X-Forwarded-For and choose the client IP
# the per-IP rate limits key on. FORWARDED_ALLOW_IPS is the variable uvicorn
# itself reads for the same setting.
app.add_middleware(
    ProxyHeadersMiddleware,
    trusted_hosts=os.environ.get("FORWARDED_ALLOW_IPS", "127.0.0.1"),
)

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# nosniff, referrer policy, anti-framing, Permissions-Policy, HSTS and the
# (report-only) page CSP on every response, CORS preflights and errors from the
# layers above included. See app/core/security_headers.py.
app.add_middleware(SecurityHeadersMiddleware, hsts_max_age=settings.SECURITY_HSTS_MAX_AGE)

# Request metrics for /metrics. Added last, so it is the outermost layer and
# times the whole stack, CORS and proxy-header handling included.
app.add_middleware(PrometheusMiddleware)

# Include routers
app.include_router(auth.router, prefix="/api/auth", tags=["authentication"])
app.include_router(users.router, prefix="/api/users", tags=["users"])
app.include_router(llm_keys.router, prefix="/api/users/me/llm-keys", tags=["llm-keys"])
app.include_router(documents.router, prefix="/api/documents", tags=["documents"])
app.include_router(facts.router, prefix="/api/facts", tags=["facts"])
app.include_router(chat.router, prefix="/api/chat", tags=["chat"])
app.include_router(elicitation.router, prefix="/api/elicitation", tags=["elicitation"])
app.include_router(enrolment.router, prefix="/api/enrolment", tags=["enrolment"])
app.include_router(models.router, prefix="/api/models", tags=["models"])
app.include_router(tdeb.router, prefix="/api/tdeb", tags=["tdeb"])
app.include_router(ws.router, prefix="/ws", tags=["websocket"])
app.include_router(graph.router, prefix="/api/graph", tags=["graph"])
app.include_router(wiki.router, prefix="/api/wiki", tags=["wiki"])
app.include_router(kb_agents.router,      prefix="/api/kb/agents",    tags=["kb"])
app.include_router(kb_viz.router,         prefix="/api/kb/viz",       tags=["kb"])
app.include_router(kb_viz_stream.router,  prefix="/api/kb/viz",       tags=["kb"])
app.include_router(kb_ingestion.router,   prefix="/api/kb/ingestion", tags=["kb"])
app.include_router(kb_db.router,          prefix="/api/kb/db",        tags=["kb"])
app.include_router(kb_fs.router,          prefix="/api/kb/fs",        tags=["kb"])
app.include_router(kb_kg.router,          prefix="/api/kb/kg",        tags=["kb"])
app.include_router(kb_documents.router,          prefix="/api/kb/documents",      tags=["kb"])
app.include_router(kb_facts.stylized_router,     prefix="/api/kb/stylized-facts", tags=["kb"])
app.include_router(kb_facts.facts_router,        prefix="/api/kb/facts",          tags=["kb"])
app.include_router(kb_similarity.router,         prefix="/api/kb/similarity",     tags=["kb"])
app.include_router(csp_report_router, prefix="/api")
# MCP connector (Claude Desktop / Claude Code): the endpoint, its OAuth server
# and the token settings. The /.well-known metadata lives at the site root.
app.include_router(mcp_routes.router, prefix="/api/mcp", tags=["mcp"])
app.include_router(oauth.router, prefix="/api/oauth", tags=["mcp"])
app.include_router(oauth.wellknown_router, tags=["mcp"])
app.include_router(connectors.router, prefix="/api/connectors", tags=["mcp"])


@app.get("/api/info", tags=["health"])
async def api_info():
    """Service metadata endpoint."""
    return {
        "name": settings.APP_NAME,
        "version": settings.APP_VERSION,
        "status": "running"
    }


async def _health_payload() -> dict:
    """Build the health-check payload, including a MongoDB ping."""
    from app.core.database import get_database

    health_status = {
        "status": "healthy",
        "service": settings.APP_NAME,
        "version": settings.APP_VERSION
    }

    try:
        # Check database connectivity
        db = get_database()
        await db.command("ping")
        health_status["database"] = "connected"
    except Exception:
        # The endpoint is public: the exception text can carry the connection
        # URI, hostnames and driver internals. It goes to the log, not out.
        logging.getLogger(__name__).exception("health check: database ping failed")
        health_status["status"] = "degraded"
        health_status["database"] = "unavailable"

    return health_status


@app.get("/health")
async def health():
    """Health check endpoint with database connectivity check."""
    return await _health_payload()


@app.get("/api/health", tags=["health"])
async def api_health():
    """Canonical production health-check endpoint.

    Mirrors ``/health`` exactly (same payload, same database ping), but lives
    under ``/api/*`` so it survives deployments where the reverse proxy
    (Cloudflare/nginx) only forwards ``/api/*`` to FastAPI and serves
    everything else from the Vue SPA bundle. In such setups ``/health`` is
    shadowed by the SPA fallback and returns ``index.html`` instead of JSON,
    breaking external monitoring. Use this endpoint for uptime checks in
    production; ``/health`` remains available for local development.
    """
    return await _health_payload()


# Prometheus scrape target. Registered before the SPA catch-all below, which
# would otherwise answer /metrics with index.html.
app.add_api_route("/metrics", metrics_endpoint, methods=["GET"], include_in_schema=False)


# Serve Vue SPA static assets and fall back to index.html for client-side routing.
# Must be mounted last so API routes take priority. Unknown /api/* and /ws/*
# paths get a JSON 404 rather than the SPA shell (see app/core/spa.py).
if FRONTEND_DIST.exists():
    mount_spa(app, FRONTEND_DIST)
else:
    @app.get("/")
    async def root_dev_fallback():
        return {
            "name": settings.APP_NAME,
            "version": settings.APP_VERSION,
            "status": "running",
            "frontend": "not built (run npm run build in app/frontend)"
        }
