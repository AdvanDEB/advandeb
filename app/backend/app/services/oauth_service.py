"""
OAuth 2.1 authorization server for the MCP connector.

Claude Desktop and claude.ai add a remote MCP server as a "custom connector"
and authenticate with OAuth: they discover this server from the protected
resource metadata, register themselves (RFC 7591 dynamic client registration),
send the user's browser to ``/api/oauth/authorize`` with a PKCE challenge, and
exchange the code at ``/api/oauth/token``. Claude Code does the same with a
loopback redirect.

What this module enforces:

* **Redirect URIs** are restricted to HTTPS on ``MCP_OAUTH_REDIRECT_HOSTS``
  (claude.ai, claude.com) and plain-HTTP loopback. Registration is open — it
  has to be, for DCR — so this is what keeps a registered "client" from
  sending a code anywhere else. An authorization request must repeat one of
  the client's registered URIs exactly.
* **PKCE S256** on every authorization request; ``plain`` is refused.
* **Codes** live ten minutes, are stored hashed, and are spent atomically.
* **Consent** is explicit: a code is only minted when a signed-in AdvanDEB
  user presses Approve on ``/connect/authorize`` in the SPA.

Tokens are issued through app.services.api_token_service, so OAuth grants and
personal tokens are listed and revoked in the same place.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode, urlsplit

from app.core.config import settings
from app.core.database import get_database
from app.services.api_token_service import SCOPE_KB_READ, SUPPORTED_SCOPES, hash_token

logger = logging.getLogger(__name__)

CODE_TTL = timedelta(minutes=10)
AUTH_METHODS = ("none", "client_secret_post", "client_secret_basic")
LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")
_PKCE_VERIFIER_RE = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")
_MAX_REDIRECT_URIS = 10
_CLIENT_NAME_MAX = 100


class OAuthError(Exception):
    """An RFC 6749 error: ``error`` code, human description, HTTP status."""

    def __init__(self, error: str, description: str, status: int = 400):
        super().__init__(description)
        self.error = error
        self.description = description
        self.status = status

    def as_dict(self) -> Dict[str, str]:
        return {"error": self.error, "error_description": self.description}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------- #
# Metadata                                                                     #
# --------------------------------------------------------------------------- #

def mcp_resource_url() -> str:
    return f"{settings.public_base_url}/api/mcp"


def protected_resource_metadata_url() -> str:
    return f"{settings.public_base_url}/.well-known/oauth-protected-resource/api/mcp"


def authorization_server_metadata() -> Dict[str, Any]:
    base = settings.public_base_url
    return {
        "issuer": base,
        "authorization_endpoint": f"{base}/api/oauth/authorize",
        "token_endpoint": f"{base}/api/oauth/token",
        "registration_endpoint": f"{base}/api/oauth/register",
        "revocation_endpoint": f"{base}/api/oauth/revoke",
        "response_types_supported": ["code"],
        "response_modes_supported": ["query"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": list(AUTH_METHODS),
        "revocation_endpoint_auth_methods_supported": list(AUTH_METHODS),
        "scopes_supported": list(SUPPORTED_SCOPES),
        "service_documentation": f"{base}/settings/connectors",
    }


def protected_resource_metadata() -> Dict[str, Any]:
    base = settings.public_base_url
    return {
        "resource": mcp_resource_url(),
        "authorization_servers": [base],
        "scopes_supported": list(SUPPORTED_SCOPES),
        "bearer_methods_supported": ["header"],
        "resource_name": "AdvanDEB knowledge base",
        "resource_documentation": f"{base}/settings/connectors",
    }


# --------------------------------------------------------------------------- #
# Redirect URIs                                                                #
# --------------------------------------------------------------------------- #

def redirect_uri_allowed(uri: str) -> bool:
    """HTTPS on an allowed host, or HTTP loopback (any port). No fragments."""
    if not isinstance(uri, str) or len(uri) > 2000:
        return False
    try:
        parts = urlsplit(uri)
        host = (parts.hostname or "").lower()
        parts.port  # noqa: B018 — raises ValueError for a malformed port
    except ValueError:
        return False
    if parts.fragment or parts.username or parts.password or not host:
        return False
    if parts.scheme == "https":
        return host in settings.mcp_oauth_redirect_hosts
    if parts.scheme == "http":
        return host in LOOPBACK_HOSTS
    return False


def _redirect_matches(registered: List[str], uri: str) -> bool:
    """Exact match, except that a loopback URI may differ in port (RFC 8252 §7.3)."""
    if uri in registered:
        return True
    try:
        want = urlsplit(uri)
    except ValueError:
        return False
    if want.scheme != "http" or (want.hostname or "") not in LOOPBACK_HOSTS:
        return False
    for reg in registered:
        have = urlsplit(reg)
        if (have.scheme, have.hostname, have.path, have.query) == (
                want.scheme, want.hostname, want.path, want.query):
            return True
    return False


# --------------------------------------------------------------------------- #
# Clients (RFC 7591)                                                           #
# --------------------------------------------------------------------------- #

async def register_client(body: Dict[str, Any]) -> Dict[str, Any]:
    redirect_uris = body.get("redirect_uris")
    if (not isinstance(redirect_uris, list) or not redirect_uris
            or len(redirect_uris) > _MAX_REDIRECT_URIS):
        raise OAuthError("invalid_redirect_uri", "redirect_uris must be a non-empty list")
    bad = [u for u in redirect_uris if not redirect_uri_allowed(u)]
    if bad:
        raise OAuthError(
            "invalid_redirect_uri",
            "This server only sends authorization codes to Claude (claude.ai, claude.com) "
            f"or to a loopback address; refused: {bad[0]!s:.200}")

    method = body.get("token_endpoint_auth_method") or "none"
    if method not in AUTH_METHODS:
        raise OAuthError("invalid_client_metadata",
                         f"token_endpoint_auth_method must be one of {', '.join(AUTH_METHODS)}")
    grant_types = body.get("grant_types") or ["authorization_code", "refresh_token"]
    if not isinstance(grant_types, list) or "authorization_code" not in grant_types:
        raise OAuthError("invalid_client_metadata", "grant_types must include authorization_code")
    response_types = body.get("response_types") or ["code"]
    if response_types != ["code"]:
        raise OAuthError("invalid_client_metadata", "response_types must be [\"code\"]")

    name = str(body.get("client_name") or "").strip()[:_CLIENT_NAME_MAX] or "MCP client"
    now = _now()
    client_id = f"adbk_client_{secrets.token_urlsafe(18)}"
    doc: Dict[str, Any] = {
        "client_id": client_id,
        "client_name": name,
        "redirect_uris": redirect_uris,
        "token_endpoint_auth_method": method,
        "grant_types": [g for g in grant_types if g in ("authorization_code", "refresh_token")],
        "client_uri": str(body.get("client_uri") or "")[:300] or None,
        "created_at": now,
    }
    out = {
        "client_id": client_id,
        "client_id_issued_at": int(now.timestamp()),
        "client_name": name,
        "redirect_uris": redirect_uris,
        "token_endpoint_auth_method": method,
        "grant_types": doc["grant_types"],
        "response_types": ["code"],
        "scope": SCOPE_KB_READ,
    }
    if method != "none":
        secret = secrets.token_urlsafe(32)
        doc["client_secret_hash"] = hash_token(secret)
        out["client_secret"] = secret
        out["client_secret_expires_at"] = 0
    await get_database().oauth_clients.insert_one(doc)
    logger.info("oauth client registered: %s (%s) redirects=%s", client_id, name, redirect_uris)
    return out


async def get_client(client_id: Optional[str]) -> Optional[Dict[str, Any]]:
    if not client_id or not isinstance(client_id, str) or len(client_id) > 200:
        return None
    return await get_database().oauth_clients.find_one({"client_id": client_id})


def authenticate_client(client: Dict[str, Any], client_secret: Optional[str]) -> None:
    """Check a confidential client's secret; public clients have none."""
    if client.get("token_endpoint_auth_method", "none") == "none":
        return
    expected = client.get("client_secret_hash") or ""
    if not client_secret or not hmac.compare_digest(hash_token(client_secret), expected):
        raise OAuthError("invalid_client", "Client authentication failed", status=401)


# --------------------------------------------------------------------------- #
# Authorization requests                                                       #
# --------------------------------------------------------------------------- #

def _resource_ok(resource: Optional[str]) -> bool:
    if not resource:
        return True
    want = mcp_resource_url().rstrip("/")
    return resource.rstrip("/") in (want, settings.public_base_url)


def granted_scopes(requested: Optional[str]) -> List[str]:
    """Everything is read-only today: whatever is asked, kb:read is granted."""
    return [SCOPE_KB_READ]


async def check_authorization_request(params: Dict[str, Any]) -> Dict[str, Any]:
    """Validate an authorization request; returns the client and clean params.

    Raises OAuthError. ``redirect_ok`` on the error tells the caller whether the
    redirect URI itself was trusted — only then may the error be sent back to
    the client by redirect (RFC 6749 §4.1.2.1).
    """
    client = await get_client(params.get("client_id"))
    if client is None:
        err = OAuthError("invalid_client", "Unknown client_id. Remove and re-add the connector.")
        err.redirect_ok = False  # type: ignore[attr-defined]
        raise err
    redirect_uri = params.get("redirect_uri") or ""
    if not redirect_uri and len(client["redirect_uris"]) == 1:
        redirect_uri = client["redirect_uris"][0]
    if not _redirect_matches(client["redirect_uris"], redirect_uri):
        err = OAuthError("invalid_request", "redirect_uri does not match the registered client")
        err.redirect_ok = False  # type: ignore[attr-defined]
        raise err

    def fail(error: str, description: str):
        e = OAuthError(error, description)
        e.redirect_ok = True  # type: ignore[attr-defined]
        e.redirect_uri = redirect_uri  # type: ignore[attr-defined]
        e.state = params.get("state")  # type: ignore[attr-defined]
        raise e

    if params.get("response_type") != "code":
        fail("unsupported_response_type", "response_type must be code")
    challenge = params.get("code_challenge") or ""
    if not challenge:
        fail("invalid_request", "PKCE code_challenge is required")
    if (params.get("code_challenge_method") or "plain") != "S256":
        fail("invalid_request", "code_challenge_method must be S256")
    if not re.fullmatch(r"[A-Za-z0-9\-_]{43}", challenge):
        fail("invalid_request", "code_challenge is not a base64url SHA-256 digest")
    if not _resource_ok(params.get("resource")):
        fail("invalid_target", "resource is not this server's MCP endpoint")

    return {
        "client": client,
        "client_id": client["client_id"],
        "client_name": client.get("client_name") or "MCP client",
        "redirect_uri": redirect_uri,
        "redirect_host": urlsplit(redirect_uri).hostname,
        "state": params.get("state"),
        "code_challenge": challenge,
        "scopes": granted_scopes(params.get("scope")),
        "resource": params.get("resource") or mcp_resource_url(),
    }


def redirect_with(redirect_uri: str, params: Dict[str, Optional[str]]) -> str:
    query = urlencode({k: v for k, v in params.items() if v is not None})
    sep = "&" if urlsplit(redirect_uri).query else "?"
    return f"{redirect_uri}{sep}{query}"


async def issue_code(user: Dict[str, Any], req: Dict[str, Any]) -> str:
    code = secrets.token_urlsafe(32)
    now = _now()
    await get_database().oauth_codes.insert_one({
        "code_hash": hash_token(code),
        "client_id": req["client_id"],
        "user_id": user["id"],
        "redirect_uri": req["redirect_uri"],
        "code_challenge": req["code_challenge"],
        "scopes": req["scopes"],
        "resource": req["resource"],
        "created_at": now,
        "expires_at": now + CODE_TTL,
    })
    return code


def _pkce_ok(verifier: Optional[str], challenge: str) -> bool:
    if not verifier or not _PKCE_VERIFIER_RE.match(verifier):
        return False
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return hmac.compare_digest(computed, challenge)


async def redeem_code(*, code: str, client_id: str, redirect_uri: Optional[str],
                      code_verifier: Optional[str]) -> Dict[str, Any]:
    """Spend an authorization code; returns its record. Raises OAuthError."""
    codes = get_database().oauth_codes
    rec = await codes.find_one({"code_hash": hash_token(code or "")})
    if rec is None:
        raise OAuthError("invalid_grant", "Unknown or already used authorization code")
    # Spend it before anything else: a code that fails a check is gone too,
    # and of two concurrent redemptions only the one whose delete lands wins.
    deleted = await codes.delete_one({"_id": rec["_id"]})
    if not deleted.deleted_count:
        raise OAuthError("invalid_grant", "Authorization code already used")
    if (_aware(rec.get("expires_at")) or _now()) <= _now():
        raise OAuthError("invalid_grant", "Authorization code expired")
    if rec["client_id"] != client_id:
        raise OAuthError("invalid_grant", "Authorization code was issued to another client")
    if redirect_uri and redirect_uri != rec["redirect_uri"]:
        raise OAuthError("invalid_grant", "redirect_uri does not match the authorization request")
    if not _pkce_ok(code_verifier, rec["code_challenge"]):
        raise OAuthError("invalid_grant", "PKCE verification failed")
    return rec


async def ensure_indexes(app_db) -> None:
    await app_db.oauth_clients.create_index(
        "client_id", unique=True, background=True, name="oauth_clients_client_id")
    await app_db.oauth_codes.create_index(
        "code_hash", unique=True, background=True, name="oauth_codes_code_hash")
    await app_db.oauth_codes.create_index(
        "expires_at", expireAfterSeconds=0, background=True, name="oauth_codes_ttl")
