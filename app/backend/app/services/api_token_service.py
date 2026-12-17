"""
Connector tokens: the credentials Claude Desktop, Claude Code and other MCP
clients present to ``/api/mcp``.

Two kinds share one store (the ``api_tokens`` collection) and one resolver:

* **personal** — created by the user on Settings › Claude connector, shown
  once, pasted into a client's configuration. Lives up to
  ``MCP_TOKEN_MAX_DAYS``.
* **oauth** — issued by the OAuth flow (app/api/routes/oauth.py) after the
  user approves a client on the consent page. A short-lived access token plus a
  rotating refresh token, both on the same record, so revoking the record ends
  the grant whatever the client still holds.

Only SHA-256 hashes are stored. The tokens are 256-bit random strings, so a
fast hash is the right tool here (a slow password hash would only cost a
lookup per request). The plaintext is returned once, at creation.

A token speaks for its account only while the account would be let in through
the front door: suspended accounts, accounts whose sessions were ended
(``users.token_version``, see app.core.auth.revoke_all_sessions) and
external-contributor-only accounts — who have no knowledge-base access — are
refused, exactly as their browser sessions are.
"""
from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from bson import ObjectId
from bson.errors import InvalidId

from app.core.auth import (
    ACTIVE_STATUS,
    is_external_only,
    load_user_doc,
    user_context,
)
from app.core.config import settings
from app.core.database import get_database

logger = logging.getLogger(__name__)

TOKEN_PREFIX = "adbk_"
TAG_PERSONAL = "pat"
TAG_OAUTH_ACCESS = "oat"
TAG_OAUTH_REFRESH = "ort"

KIND_PERSONAL = "personal"
KIND_OAUTH = "oauth"

SCOPE_KB_READ = "kb:read"
SUPPORTED_SCOPES = (SCOPE_KB_READ,)

NAME_MAX_LEN = 80
# How long a dead record is kept (for the "revoked" / "expired" rows in the UI)
# before the TTL index on ``purge_at`` drops it.
_KEEP_DEAD_DAYS = 30


class ApiTokenError(Exception):
    """A token that does not (or no longer) speaks for an account.

    ``status`` is the HTTP status the MCP endpoint answers with; ``error`` the
    RFC 6750 error code for the ``WWW-Authenticate`` header.
    """

    def __init__(self, description: str, *, status: int = 401, error: str = "invalid_token"):
        super().__init__(description)
        self.description = description
        self.status = status
        self.error = error


class TokenLimitError(Exception):
    """The account already holds the maximum number of live tokens."""


# --------------------------------------------------------------------------- #
# Helpers                                                                      #
# --------------------------------------------------------------------------- #

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    """Motor returns naive UTC datetimes; compare them as aware ones."""
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_secret(tag: str) -> str:
    """``adbk_<tag>_<43 url-safe chars>`` — 256 bits of randomness.

    The fixed prefix lets secret scanners (and people) recognise a leaked
    AdvanDEB token, and lets the resolver reject anything else without a
    database round trip.
    """
    return f"{TOKEN_PREFIX}{tag}_{secrets.token_urlsafe(32)}"


def token_hint(token: str) -> str:
    """What the UI and the logs show for a token: its prefix and first four random chars.

    Split on the first two underscores only: the random part is url-safe
    base64 and may itself contain ``_``, and splitting on the last one would
    put most of the secret into the hint.
    """
    parts = token.split("_", 2)
    if len(parts) != 3:
        return "…"
    return f"{parts[0]}_{parts[1]}_{parts[2][:4]}…"


def _collection():
    return get_database().api_tokens


def _is_live(rec: Dict[str, Any], now: Optional[datetime] = None) -> bool:
    now = now or _now()
    if rec.get("revoked_at"):
        return False
    if rec.get("kind") == KIND_OAUTH:
        # An OAuth grant lives as long as its refresh token can renew it.
        return (_aware(rec.get("refresh_expires_at")) or now) > now
    return (_aware(rec.get("expires_at")) or now) > now


def _status(rec: Dict[str, Any], now: Optional[datetime] = None) -> str:
    if rec.get("revoked_at"):
        return "revoked"
    return "active" if _is_live(rec, now) else "expired"


def public_view(rec: Dict[str, Any]) -> Dict[str, Any]:
    """A token record as the owner may see it — never a hash."""
    now = _now()
    expires = rec.get("refresh_expires_at") if rec.get("kind") == KIND_OAUTH else rec.get("expires_at")
    return {
        "id": str(rec["_id"]),
        "kind": rec.get("kind"),
        "name": rec.get("name") or "",
        "client_id": rec.get("client_id"),
        "token_hint": rec.get("token_hint"),
        "scopes": rec.get("scopes") or [SCOPE_KB_READ],
        "created_at": _aware(rec.get("created_at")),
        "expires_at": _aware(expires),
        "last_used_at": _aware(rec.get("last_used_at")),
        "use_count": int(rec.get("use_count") or 0),
        "revoked_at": _aware(rec.get("revoked_at")),
        "status": _status(rec, now),
    }


async def _user_records(user_id: str) -> List[Dict[str, Any]]:
    return await _collection().find({"user_id": user_id}).to_list(length=None)


async def ensure_capacity(user_id: str) -> None:
    live = [r for r in await _user_records(user_id) if _is_live(r)]
    if len(live) >= settings.MCP_TOKENS_PER_USER:
        raise TokenLimitError(
            f"You already have {len(live)} active connector tokens; revoke one first.")


def ensure_may_hold_tokens(user_doc: Dict[str, Any]) -> None:
    """Refuse accounts that could not use a token anyway."""
    if (user_doc.get("status") or ACTIVE_STATUS) != ACTIVE_STATUS:
        raise ApiTokenError("Account suspended")
    if is_external_only(user_doc.get("roles")):
        raise ApiTokenError(
            "Connector tokens open the knowledge base, which this account does not include.",
            status=403, error="insufficient_scope")


# --------------------------------------------------------------------------- #
# Personal tokens                                                              #
# --------------------------------------------------------------------------- #

async def create_personal_token(
    user_doc: Dict[str, Any], name: str, expires_in_days: Optional[int] = None,
) -> Tuple[str, Dict[str, Any]]:
    """Mint a personal token. Returns ``(plaintext, public view)``."""
    ensure_may_hold_tokens(user_doc)
    user_id = str(user_doc["_id"])
    await ensure_capacity(user_id)

    days = expires_in_days or settings.MCP_TOKEN_DEFAULT_DAYS
    days = max(1, min(int(days), settings.MCP_TOKEN_MAX_DAYS))
    now = _now()
    token = new_secret(TAG_PERSONAL)
    rec = {
        "_id": ObjectId(),
        "user_id": user_id,
        "kind": KIND_PERSONAL,
        "name": (name or "").strip()[:NAME_MAX_LEN] or "Personal token",
        "token_hash": hash_token(token),
        "token_hint": token_hint(token),
        "scopes": [SCOPE_KB_READ],
        "token_version": user_doc.get("token_version", 0),
        "created_at": now,
        "expires_at": now + timedelta(days=days),
        "purge_at": now + timedelta(days=days + _KEEP_DEAD_DAYS),
        "use_count": 0,
    }
    await _collection().insert_one(rec)
    logger.info("api token created: user=%s kind=personal id=%s", user_id, rec["_id"])
    return token, public_view(rec)


# --------------------------------------------------------------------------- #
# OAuth grants                                                                 #
# --------------------------------------------------------------------------- #

def _oauth_pair(now: datetime) -> Dict[str, Any]:
    access, refresh = new_secret(TAG_OAUTH_ACCESS), new_secret(TAG_OAUTH_REFRESH)
    refresh_expires = now + timedelta(days=settings.MCP_OAUTH_REFRESH_TOKEN_DAYS)
    return {
        "access": access,
        "refresh": refresh,
        "fields": {
            "token_hash": hash_token(access),
            "token_hint": token_hint(access),
            "expires_at": now + timedelta(minutes=settings.MCP_OAUTH_ACCESS_TOKEN_MINUTES),
            "refresh_hash": hash_token(refresh),
            "refresh_expires_at": refresh_expires,
            "purge_at": refresh_expires + timedelta(days=_KEEP_DEAD_DAYS),
        },
    }


def _token_response(pair: Dict[str, Any], scopes: List[str]) -> Dict[str, Any]:
    return {
        "access_token": pair["access"],
        "token_type": "Bearer",
        "expires_in": settings.MCP_OAUTH_ACCESS_TOKEN_MINUTES * 60,
        "refresh_token": pair["refresh"],
        "scope": " ".join(scopes),
    }


async def create_oauth_grant(
    user_doc: Dict[str, Any], *, client_id: str, client_name: str,
    scopes: List[str], resource: Optional[str],
) -> Dict[str, Any]:
    """Issue the first token pair of a grant. Returns the OAuth token response."""
    ensure_may_hold_tokens(user_doc)
    user_id = str(user_doc["_id"])
    await ensure_capacity(user_id)
    now = _now()
    pair = _oauth_pair(now)
    rec = {
        "_id": ObjectId(),
        "user_id": user_id,
        "kind": KIND_OAUTH,
        "name": (client_name or "OAuth client")[:NAME_MAX_LEN],
        "client_id": client_id,
        "resource": resource,
        "scopes": scopes,
        "token_version": user_doc.get("token_version", 0),
        "created_at": now,
        "use_count": 0,
        **pair["fields"],
    }
    await _collection().insert_one(rec)
    logger.info("api token created: user=%s kind=oauth client=%s id=%s", user_id, client_id, rec["_id"])
    return _token_response(pair, scopes)


async def refresh_oauth_grant(refresh_token: str, client_id: str) -> Dict[str, Any]:
    """Rotate a grant's token pair. The presented refresh token dies here."""
    if not refresh_token or not refresh_token.startswith(f"{TOKEN_PREFIX}{TAG_OAUTH_REFRESH}_"):
        raise ApiTokenError("Unknown refresh token", status=400, error="invalid_grant")
    rec = await _collection().find_one({"refresh_hash": hash_token(refresh_token)})
    now = _now()
    if (rec is None or rec.get("kind") != KIND_OAUTH or rec.get("client_id") != client_id
            or not _is_live(rec, now)):
        raise ApiTokenError("Refresh token is invalid, expired or revoked",
                            status=400, error="invalid_grant")
    user_doc = await load_user_doc(rec["user_id"])
    _check_user(user_doc, rec)
    pair = _oauth_pair(now)
    # Conditional on the old hash, so two concurrent refreshes with the same
    # token cannot both succeed.
    result = await _collection().update_one(
        {"_id": rec["_id"], "refresh_hash": rec["refresh_hash"]},
        {"$set": pair["fields"]},
    )
    if not result.modified_count:
        raise ApiTokenError("Refresh token already used", status=400, error="invalid_grant")
    return _token_response(pair, rec.get("scopes") or [SCOPE_KB_READ])


async def revoke_by_plaintext(token: str, client_id: Optional[str] = None) -> bool:
    """RFC 7009 revocation: either token of a grant (or a personal token) ends it."""
    if not token or not token.startswith(TOKEN_PREFIX):
        return False
    h = hash_token(token)
    rec = (await _collection().find_one({"token_hash": h})
           or await _collection().find_one({"refresh_hash": h}))
    if rec is None or rec.get("revoked_at"):
        return False
    if client_id and rec.get("client_id") and rec["client_id"] != client_id:
        return False
    await _mark_revoked(rec)
    return True


# --------------------------------------------------------------------------- #
# Listing and revocation (the owner)                                           #
# --------------------------------------------------------------------------- #

async def list_tokens(user_id: str) -> List[Dict[str, Any]]:
    recs = await _user_records(user_id)
    views = [public_view(r) for r in recs]
    order = {"active": 0, "expired": 1, "revoked": 2}
    views.sort(key=lambda v: (order.get(v["status"], 3),
                              -(v["created_at"].timestamp() if v["created_at"] else 0)))
    return views


async def _mark_revoked(rec: Dict[str, Any]) -> None:
    now = _now()
    await _collection().update_one(
        {"_id": rec["_id"]},
        {"$set": {"revoked_at": now, "purge_at": now + timedelta(days=_KEEP_DEAD_DAYS)}},
    )
    logger.info("api token revoked: user=%s kind=%s id=%s", rec.get("user_id"), rec.get("kind"), rec["_id"])


async def revoke_token(user_id: str, token_id: str) -> bool:
    """Revoke one of the user's own tokens. False if there is no such token."""
    try:
        oid = ObjectId(token_id)
    except (InvalidId, TypeError):
        return False
    rec = await _collection().find_one({"_id": oid, "user_id": user_id})
    if rec is None:
        return False
    if not rec.get("revoked_at"):
        await _mark_revoked(rec)
    return True


# --------------------------------------------------------------------------- #
# Resolution (every MCP request)                                               #
# --------------------------------------------------------------------------- #

def _check_user(user_doc: Optional[Dict[str, Any]], rec: Dict[str, Any]) -> None:
    if user_doc is None:
        raise ApiTokenError("The account behind this token no longer exists")
    if (user_doc.get("status") or ACTIVE_STATUS) != ACTIVE_STATUS:
        raise ApiTokenError("Account suspended")
    if rec.get("token_version", 0) != user_doc.get("token_version", 0):
        raise ApiTokenError("The account's sessions were ended; create a new token")
    if is_external_only(user_doc.get("roles")):
        raise ApiTokenError(
            "This account has no knowledge-base access", status=403, error="insufficient_scope")


async def resolve_api_token(token: Optional[str]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """``(current_user, token record)`` for a bearer token, or ApiTokenError."""
    if not token:
        raise ApiTokenError("Missing bearer token", error="invalid_request")
    if not token.startswith(TOKEN_PREFIX) or token.startswith(f"{TOKEN_PREFIX}{TAG_OAUTH_REFRESH}_"):
        raise ApiTokenError("Not an AdvanDEB connector token")
    rec = await _collection().find_one({"token_hash": hash_token(token)})
    if rec is None:
        raise ApiTokenError("Unknown token")
    if rec.get("revoked_at"):
        raise ApiTokenError("Token revoked")
    if (_aware(rec.get("expires_at")) or _now()) <= _now():
        raise ApiTokenError("Token expired")
    user_doc = await load_user_doc(rec.get("user_id"))
    _check_user(user_doc, rec)
    return user_context(user_doc), rec


async def record_use(rec: Dict[str, Any]) -> None:
    """Note a tool call against the token (best effort, never raises)."""
    try:
        await _collection().update_one(
            {"_id": rec["_id"]},
            {"$set": {"last_used_at": _now()}, "$inc": {"use_count": 1}},
        )
    except Exception:  # pragma: no cover — bookkeeping must not fail a call
        logger.debug("api token usage update failed", exc_info=True)


async def ensure_indexes(app_db) -> None:
    await app_db.api_tokens.create_index(
        "token_hash", unique=True, background=True, name="api_tokens_token_hash")
    await app_db.api_tokens.create_index(
        "refresh_hash", unique=True, sparse=True, background=True, name="api_tokens_refresh_hash")
    await app_db.api_tokens.create_index(
        [("user_id", 1), ("created_at", -1)], background=True, name="api_tokens_user")
    await app_db.api_tokens.create_index(
        "purge_at", expireAfterSeconds=0, background=True, name="api_tokens_ttl")
