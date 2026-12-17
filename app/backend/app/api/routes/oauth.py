"""
OAuth 2.1 endpoints for the MCP connector (see app/services/oauth_service.py).

    GET  /.well-known/oauth-protected-resource[/api/mcp]   RFC 9728
    GET  /.well-known/oauth-authorization-server[/api/mcp] RFC 8414
    POST /api/oauth/register                               RFC 7591 (DCR)
    GET  /api/oauth/authorize                              → SPA consent page
    GET  /api/oauth/consent                                consent details (signed in)
    POST /api/oauth/consent                                approve / deny (signed in)
    POST /api/oauth/token                                  code + refresh grants
    POST /api/oauth/revoke                                 RFC 7009

The ``/.well-known`` paths sit at the site root, outside ``/api``, because
that is where OAuth clients look. nginx must forward them to this backend
(docs/MCP-CONNECTOR.md).
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
from typing import Any, Dict, Optional, Tuple
from urllib.parse import unquote, urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from app.core.auth import get_current_user, load_user_doc
from app.core.config import settings
from app.core.limiter import limiter
from app.services import oauth_service
from app.services.api_token_service import (
    ApiTokenError,
    TokenLimitError,
    create_oauth_grant,
    ensure_capacity,
    ensure_may_hold_tokens,
    refresh_oauth_grant,
    revoke_by_plaintext,
)
from app.services.oauth_service import OAuthError

router = APIRouter()            # mounted at /api/oauth
wellknown_router = APIRouter()  # mounted at the root
logger = logging.getLogger(__name__)

_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}

SCOPE_DESCRIPTIONS = {
    "kb:read": "Read the AdvanDEB knowledge base: literature passages, documents, facts, "
               "stylized facts, taxa and analytics — and the workshop wikis if your account "
               "has access to them. Nothing can be changed or deleted.",
}


# --------------------------------------------------------------------------- #
# Discovery                                                                    #
# --------------------------------------------------------------------------- #

def _metadata_response(body: Dict[str, Any]) -> JSONResponse:
    return JSONResponse(body, headers={"Cache-Control": "public, max-age=3600",
                                       "Access-Control-Allow-Origin": "*"})


@wellknown_router.get("/.well-known/oauth-protected-resource", include_in_schema=False)
@wellknown_router.get("/.well-known/oauth-protected-resource/api/mcp", include_in_schema=False)
async def protected_resource_metadata():
    return _metadata_response(oauth_service.protected_resource_metadata())


@wellknown_router.get("/.well-known/oauth-authorization-server", include_in_schema=False)
@wellknown_router.get("/.well-known/oauth-authorization-server/api/mcp", include_in_schema=False)
async def authorization_server_metadata():
    return _metadata_response(oauth_service.authorization_server_metadata())


# --------------------------------------------------------------------------- #
# Registration                                                                 #
# --------------------------------------------------------------------------- #

def _oauth_error(exc: OAuthError, headers: Optional[dict] = None) -> JSONResponse:
    return JSONResponse(status_code=exc.status, content=exc.as_dict(), headers={**_NO_STORE, **(headers or {})})


@router.post("/register")
@limiter.limit("20/hour")
async def register(request: Request):
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError):
        return _oauth_error(OAuthError("invalid_client_metadata", "Body must be JSON"))
    if not isinstance(body, dict):
        return _oauth_error(OAuthError("invalid_client_metadata", "Body must be a JSON object"))
    try:
        client = await oauth_service.register_client(body)
    except OAuthError as exc:
        return _oauth_error(exc)
    return JSONResponse(status_code=201, content=client, headers=_NO_STORE)


# --------------------------------------------------------------------------- #
# Authorization                                                                #
# --------------------------------------------------------------------------- #

_AUTH_PARAMS = ("client_id", "redirect_uri", "response_type", "state", "scope",
                "code_challenge", "code_challenge_method", "resource")


def _error_redirect(exc: OAuthError) -> Optional[RedirectResponse]:
    if not getattr(exc, "redirect_ok", False):
        return None
    url = oauth_service.redirect_with(exc.redirect_uri, {  # type: ignore[attr-defined]
        "error": exc.error, "error_description": exc.description,
        "state": getattr(exc, "state", None)})
    return RedirectResponse(url, status_code=302)


@router.get("/authorize")
async def authorize(request: Request):
    """Check the request, then hand the browser to the SPA's consent page.

    The SPA holds the user's session (a bearer token in local storage, not a
    cookie), so consent has to be given there; the page posts back to
    /api/oauth/consent and follows the redirect it returns.
    """
    params = {k: request.query_params.get(k) for k in _AUTH_PARAMS}
    try:
        await oauth_service.check_authorization_request(params)
    except OAuthError as exc:
        redirect = _error_redirect(exc)
        if redirect is not None:
            return redirect
        return _oauth_error(exc)
    query = urlencode({k: v for k, v in params.items() if v is not None})
    return RedirectResponse(f"/connect/authorize?{query}", status_code=302)


class ConsentRequest(BaseModel):
    client_id: str = Field(max_length=200)
    redirect_uri: Optional[str] = Field(default=None, max_length=2000)
    response_type: Optional[str] = Field(default=None, max_length=20)
    state: Optional[str] = Field(default=None, max_length=2000)
    scope: Optional[str] = Field(default=None, max_length=500)
    code_challenge: Optional[str] = Field(default=None, max_length=200)
    code_challenge_method: Optional[str] = Field(default=None, max_length=20)
    resource: Optional[str] = Field(default=None, max_length=2000)
    approve: bool = False


async def _consent_check(params: Dict[str, Any], current_user: dict) -> Tuple[Dict[str, Any], dict]:
    try:
        req = await oauth_service.check_authorization_request(params)
    except OAuthError as exc:
        raise HTTPException(status_code=400, detail=exc.description)
    user_doc = await load_user_doc(current_user["id"])
    if user_doc is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    try:
        ensure_may_hold_tokens(user_doc)
    except ApiTokenError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.description)
    return req, user_doc


@router.get("/consent")
async def consent_details(request: Request, current_user: dict = Depends(get_current_user)):
    params = {k: request.query_params.get(k) for k in _AUTH_PARAMS}
    req, _ = await _consent_check(params, current_user)
    return {
        "client_id": req["client_id"],
        "client_name": req["client_name"],
        "redirect_host": req["redirect_host"],
        "scopes": [{"scope": s, "description": SCOPE_DESCRIPTIONS.get(s, s)} for s in req["scopes"]],
        "account": current_user.get("email"),
    }


@router.post("/consent")
async def consent(body: ConsentRequest, current_user: dict = Depends(get_current_user)):
    params = body.model_dump(exclude={"approve"})
    req, _ = await _consent_check(params, current_user)
    if not body.approve:
        logger.info("oauth consent denied: user=%s client=%s", current_user["id"], req["client_id"])
        return {"redirect_to": oauth_service.redirect_with(req["redirect_uri"], {
            "error": "access_denied", "error_description": "The user declined access",
            "state": req["state"]})}
    try:
        await ensure_capacity(current_user["id"])
    except TokenLimitError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    code = await oauth_service.issue_code(current_user, req)
    logger.info("oauth consent granted: user=%s client=%s", current_user["id"], req["client_id"])
    return {"redirect_to": oauth_service.redirect_with(req["redirect_uri"], {
        "code": code, "state": req["state"], "iss": settings.public_base_url})}


# --------------------------------------------------------------------------- #
# Token and revocation                                                         #
# --------------------------------------------------------------------------- #

async def _form(request: Request) -> Dict[str, str]:
    ctype = request.headers.get("content-type", "")
    if ctype.startswith("application/json"):
        try:
            data = await request.json()
        except ValueError:
            return {}
        return {k: str(v) for k, v in data.items()} if isinstance(data, dict) else {}
    form = await request.form()
    return {k: str(v) for k, v in form.items()}


def _client_credentials(request: Request, form: Dict[str, str]) -> Tuple[Optional[str], Optional[str], bool]:
    """(client_id, client_secret, used_basic) from HTTP Basic or the body."""
    header = request.headers.get("authorization") or ""
    if header.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(header[6:].strip()).decode("utf-8")
            cid, _, secret = decoded.partition(":")
            return unquote(cid), unquote(secret), True
        except (binascii.Error, UnicodeDecodeError):
            return None, None, True
    return form.get("client_id"), form.get("client_secret"), False


async def _authenticated_client(request: Request, form: Dict[str, str]) -> Dict[str, Any]:
    client_id, secret, used_basic = _client_credentials(request, form)
    client = await oauth_service.get_client(client_id)
    if client is None:
        raise OAuthError("invalid_client", "Unknown client", status=401)
    oauth_service.authenticate_client(client, secret)
    return client


@router.post("/token")
@limiter.limit("60/minute")
async def token(request: Request):
    form = await _form(request)
    try:
        client = await _authenticated_client(request, form)
        grant_type = form.get("grant_type")
        if grant_type == "authorization_code":
            code = await oauth_service.redeem_code(
                code=form.get("code") or "", client_id=client["client_id"],
                redirect_uri=form.get("redirect_uri"), code_verifier=form.get("code_verifier"))
            user_doc = await load_user_doc(code["user_id"])
            if user_doc is None:
                raise OAuthError("invalid_grant", "The approving account no longer exists")
            try:
                body = await create_oauth_grant(
                    user_doc, client_id=client["client_id"],
                    client_name=client.get("client_name") or "MCP client",
                    scopes=code.get("scopes") or ["kb:read"], resource=code.get("resource"))
            except (ApiTokenError, TokenLimitError) as exc:
                raise OAuthError("invalid_grant", getattr(exc, "description", str(exc)))
        elif grant_type == "refresh_token":
            try:
                body = await refresh_oauth_grant(form.get("refresh_token") or "", client["client_id"])
            except ApiTokenError as exc:
                raise OAuthError("invalid_grant", exc.description)
        else:
            raise OAuthError("unsupported_grant_type", "grant_type must be authorization_code or refresh_token")
    except OAuthError as exc:
        headers = {"WWW-Authenticate": 'Basic realm="advandeb"'} if exc.status == 401 else None
        return _oauth_error(exc, headers)
    return JSONResponse(body, headers=_NO_STORE)


@router.post("/revoke")
@limiter.limit("60/minute")
async def revoke(request: Request):
    form = await _form(request)
    try:
        client = await _authenticated_client(request, form)
    except OAuthError as exc:
        return _oauth_error(exc)
    await revoke_by_plaintext(form.get("token") or "", client["client_id"])
    # RFC 7009 §2.2: 200 whether or not the token was valid.
    return JSONResponse({}, headers=_NO_STORE)
