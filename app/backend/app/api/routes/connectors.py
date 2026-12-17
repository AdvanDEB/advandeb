"""
Connector settings: the signed-in user's MCP tokens.

    GET    /api/connectors/info          endpoint URL and limits, for the setup page
    GET    /api/connectors/tokens        personal tokens and OAuth grants
    POST   /api/connectors/tokens        create a personal token (plaintext shown once)
    DELETE /api/connectors/tokens/{id}   revoke one

Outside /api/users/me on purpose: that prefix is open to external-contributor
accounts (app.core.auth), and a connector token opens the knowledge base,
which theirs does not include. Here the central path allowlist refuses them.
"""
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from app.core.auth import get_current_user, load_user_doc
from app.core.config import settings
from app.services import api_token_service as tokens
from app.services.oauth_service import mcp_resource_url

router = APIRouter()


class TokenCreate(BaseModel):
    name: str = Field(default="", max_length=tokens.NAME_MAX_LEN)
    expires_in_days: Optional[int] = Field(default=None, ge=1)


@router.get("/info")
async def connector_info(current_user: dict = Depends(get_current_user)):
    return {
        "enabled": settings.MCP_ENABLED,
        "mcp_url": mcp_resource_url(),
        "default_days": settings.MCP_TOKEN_DEFAULT_DAYS,
        "max_days": settings.MCP_TOKEN_MAX_DAYS,
        "max_tokens": settings.MCP_TOKENS_PER_USER,
        "rate_limit_per_minute": settings.MCP_RATE_LIMIT_PER_MINUTE,
    }


@router.get("/tokens")
async def list_tokens(current_user: dict = Depends(get_current_user)) -> List[dict]:
    return await tokens.list_tokens(current_user["id"])


@router.post("/tokens", status_code=status.HTTP_201_CREATED)
async def create_token(body: TokenCreate, current_user: dict = Depends(get_current_user)):
    if body.expires_in_days is not None and body.expires_in_days > settings.MCP_TOKEN_MAX_DAYS:
        raise HTTPException(status_code=422,
                            detail=f"A token can live at most {settings.MCP_TOKEN_MAX_DAYS} days")
    user_doc = await load_user_doc(current_user["id"])
    if user_doc is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    try:
        plaintext, view = await tokens.create_personal_token(user_doc, body.name, body.expires_in_days)
    except tokens.ApiTokenError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.description)
    except tokens.TokenLimitError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    return {**view, "token": plaintext}


@router.delete("/tokens/{token_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_token(token_id: str, current_user: dict = Depends(get_current_user)):
    if not await tokens.revoke_token(current_user["id"], token_id):
        raise HTTPException(status_code=404, detail="Token not found")
