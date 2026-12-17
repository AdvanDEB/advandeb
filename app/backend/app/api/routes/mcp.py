"""
The MCP endpoint: ``POST /api/mcp`` (Streamable HTTP, stateless, JSON responses).

Authentication is a bearer connector token — a personal token from Settings ›
Claude connector, or an OAuth access token — resolved by
app.services.api_token_service. Browser session JWTs are not accepted here:
the connector has its own, separately revocable credentials.

A request without a valid token gets 401 with an RFC 6750 / RFC 9728
challenge pointing at the protected-resource metadata, which is how Claude
discovers the OAuth server and starts the sign-in flow.
"""
from __future__ import annotations

import json
import logging
import time
from collections import defaultdict, deque
from typing import Deque, Dict, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from app.core.config import settings
from app.mcp.server import (
    INVALID_REQUEST,
    PARSE_ERROR,
    SUPPORTED_PROTOCOL_VERSIONS,
    counts_against_rate_limit,
    handle_payload,
)
from app.mcp.tools import McpContext
from app.services.api_token_service import ApiTokenError, record_use, resolve_api_token
from app.services.oauth_service import protected_resource_metadata_url

router = APIRouter()
logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 1_000_000


def _challenge(error: Optional[str] = None, description: Optional[str] = None) -> str:
    parts = ['Bearer realm="advandeb"',
             f'resource_metadata="{protected_resource_metadata_url()}"',
             'scope="kb:read"']
    if error:
        parts.append(f'error="{error}"')
    if description:
        parts.append('error_description="{}"'.format(description.replace('"', "'")))
    return ", ".join(parts)


def _rpc_error_response(status: int, code: int, message: str, headers: Optional[dict] = None) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"jsonrpc": "2.0", "id": None, "error": {"code": code, "message": message}},
        headers=headers,
    )


class _RateLimiter:
    """Sliding one-minute window per token. In-process: one uvicorn worker."""

    def __init__(self) -> None:
        self._calls: Dict[str, Deque[float]] = defaultdict(deque)

    def allow(self, key: str, cost: int, limit: int) -> Optional[int]:
        """None when allowed, else seconds until a slot frees up."""
        now = time.monotonic()
        window = self._calls[key]
        while window and now - window[0] > 60:
            window.popleft()
        if len(window) + cost > limit:
            return max(1, int(60 - (now - window[0])) + 1) if window else 60
        window.extend([now] * cost)
        return None

    def reset(self) -> None:
        self._calls.clear()


rate_limiter = _RateLimiter()


def _bearer(request: Request) -> Optional[str]:
    header = request.headers.get("authorization") or ""
    if header.lower().startswith("bearer "):
        return header[7:].strip() or None
    return None


@router.post("")
@router.post("/")
async def mcp_post(request: Request):
    if not settings.MCP_ENABLED:
        return _rpc_error_response(503, INVALID_REQUEST, "The MCP connector is disabled on this server")

    token = _bearer(request)
    try:
        user, rec = await resolve_api_token(token)
    except ApiTokenError as exc:
        headers = {"WWW-Authenticate": _challenge(
            None if token is None else exc.error, None if token is None else exc.description)}
        return JSONResponse(status_code=exc.status, headers=headers,
                            content={"error": exc.error, "error_description": exc.description})

    version = request.headers.get("mcp-protocol-version")
    if version and version not in SUPPORTED_PROTOCOL_VERSIONS:
        return _rpc_error_response(400, INVALID_REQUEST, f"Unsupported MCP-Protocol-Version: {version}")

    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        return _rpc_error_response(413, INVALID_REQUEST, "Request body too large")
    try:
        payload = json.loads(raw or b"null")
    except (ValueError, UnicodeDecodeError):
        return _rpc_error_response(400, PARSE_ERROR, "Parse error")
    if not isinstance(payload, (dict, list)):
        return _rpc_error_response(400, INVALID_REQUEST, "Expected a JSON-RPC message")

    cost = counts_against_rate_limit(payload)
    if cost:
        wait = rate_limiter.allow(str(rec["_id"]), cost, settings.MCP_RATE_LIMIT_PER_MINUTE)
        if wait is not None:
            return _rpc_error_response(
                429, INVALID_REQUEST,
                f"Rate limit of {settings.MCP_RATE_LIMIT_PER_MINUTE} calls per minute reached; "
                f"retry in {wait} s", headers={"Retry-After": str(wait)})

    status, body = await handle_payload(payload, McpContext(user=user, token=rec))
    if cost:
        await record_use(rec)
    if body is None:
        return Response(status_code=202)
    return JSONResponse(status_code=status, content=body)


@router.get("")
@router.get("/")
@router.delete("")
@router.delete("/")
async def mcp_not_streaming(request: Request):
    """No server-to-client stream and no sessions to end: POST only."""
    return Response(status_code=405, headers={"Allow": "POST"})
