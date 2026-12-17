"""
The MCP connector: connector tokens, the /api/mcp endpoint and its OAuth server.

Runs against the in-memory Mongo stand-in and a MagicMock ArangoDB (conftest),
never a real store. The OAuth tests walk the whole flow Claude Desktop takes:
discovery → dynamic registration → authorize → consent in the SPA → token
exchange with PKCE → MCP call → refresh → revocation.
"""
import base64
import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import pytest

from app.mcp import tools as mcp_tools

MCP = "/api/mcp"
TOKENS = "/api/connectors/tokens"
CLAUDE_REDIRECT = "https://claude.ai/api/mcp/auth_callback"


@pytest.fixture(autouse=True)
def _fresh_rate_limiter():
    from app.api.routes.mcp import rate_limiter
    rate_limiter.reset()
    yield
    rate_limiter.reset()


def rpc(method, params=None, id_=1):
    msg = {"jsonrpc": "2.0", "id": id_, "method": method}
    if params is not None:
        msg["params"] = params
    return msg


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def explorator(make_user):
    return make_user("explorer@example.org", roles=["knowledge_explorator"])


@pytest.fixture
def make_pat(client, auth_header):
    def _make(user_doc, **body):
        r = client.post(TOKENS, json={"name": "laptop", **body}, headers=auth_header(user_doc))
        assert r.status_code == 201, r.text
        return r.json()
    return _make


# --------------------------------------------------------------------------- #
# Personal tokens                                                              #
# --------------------------------------------------------------------------- #

def test_personal_token_is_shown_once_and_stored_hashed(client, app_db, explorator, auth_header, make_pat):
    created = make_pat(explorator)
    assert created["token"].startswith("adbk_pat_")
    assert created["kind"] == "personal" and created["status"] == "active"

    stored = app_db.api_tokens.docs[0]
    assert created["token"] not in str(stored)
    assert stored["token_hash"] == hashlib.sha256(created["token"].encode()).hexdigest()

    listed = client.get(TOKENS, headers=auth_header(explorator)).json()
    assert len(listed) == 1
    assert "token" not in listed[0] and "token_hash" not in listed[0]
    assert listed[0]["token_hint"].startswith("adbk_pat_")


@pytest.mark.parametrize("token", [
    "adbk_pat_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789-_abcde",
    "adbk_oat_x_y_z_secret_with_many_underscores_0123456789",
    "adbk_pat____________________________________________",
])
def test_token_hint_never_carries_the_secret(token):
    """The random part is url-safe base64 and may contain '_' — the hint must
    still stop four characters into it (it is stored, listed and logged)."""
    from app.services.api_token_service import token_hint
    hint = token_hint(token)
    prefix = "_".join(token.split("_", 2)[:2]) + "_"
    assert hint == prefix + token[len(prefix):len(prefix) + 4] + "…"


def test_token_lifetime_is_capped(client, explorator, auth_header):
    r = client.post(TOKENS, json={"expires_in_days": 10_000}, headers=auth_header(explorator))
    assert r.status_code == 422


def test_initialize_and_list_tools(client, explorator, make_pat):
    token = make_pat(explorator)["token"]
    r = client.post(MCP, json=rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                                 "clientInfo": {"name": "test", "version": "0"}}),
                    headers=bearer(token))
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert result["serverInfo"]["name"] == "advandeb"
    assert "tools" in result["capabilities"]

    names = {t["name"] for t in client.post(MCP, json=rpc("tools/list"), headers=bearer(token)).json()["result"]["tools"]}
    assert {"search_literature", "get_document", "get_stylized_fact", "get_claim_consensus"} <= names
    # No workshop grant → no wiki tools.
    assert not any("wiki" in n for n in names)


def test_unknown_protocol_version_negotiates_to_latest(client, explorator, make_pat):
    from app.mcp.server import LATEST_PROTOCOL_VERSION
    token = make_pat(explorator)["token"]
    r = client.post(MCP, json=rpc("initialize", {"protocolVersion": "1999-01-01"}), headers=bearer(token))
    assert r.json()["result"]["protocolVersion"] == LATEST_PROTOCOL_VERSION


def test_workshop_grant_adds_wiki_tools(client, make_user, make_pat):
    expert = make_user("expert@example.org", capabilities=["workshop_2026"])
    token = make_pat(expert)["token"]
    names = {t["name"] for t in client.post(MCP, json=rpc("tools/list"), headers=bearer(token)).json()["result"]["tools"]}
    assert {"search_workshop_wiki", "read_workshop_wiki_note", "list_workshop_wiki_notes"} <= names


def test_wiki_tool_is_unknown_without_the_grant(client, explorator, make_pat):
    token = make_pat(explorator)["token"]
    r = client.post(MCP, json=rpc("tools/call", {"name": "search_workshop_wiki", "arguments": {"query": "x"}}),
                    headers=bearer(token))
    assert r.json()["error"]["code"] == -32602


# --------------------------------------------------------------------------- #
# Who is refused                                                               #
# --------------------------------------------------------------------------- #

def test_missing_token_gets_oauth_challenge(client):
    r = client.post(MCP, json=rpc("initialize"))
    assert r.status_code == 401
    challenge = r.headers["www-authenticate"]
    assert challenge.startswith("Bearer ")
    assert 'resource_metadata="https://advandeb.com/.well-known/oauth-protected-resource/api/mcp"' in challenge
    assert "error=" not in challenge


def test_session_jwt_is_not_a_connector_token(client, explorator, token_for):
    r = client.post(MCP, json=rpc("initialize"), headers=bearer(token_for(explorator)))
    assert r.status_code == 401
    assert 'error="invalid_token"' in r.headers["www-authenticate"]


def test_revoked_token_is_refused(client, explorator, auth_header, make_pat):
    created = make_pat(explorator)
    assert client.delete(f"{TOKENS}/{created['id']}", headers=auth_header(explorator)).status_code == 204
    assert client.post(MCP, json=rpc("ping"), headers=bearer(created["token"])).status_code == 401
    listed = client.get(TOKENS, headers=auth_header(explorator)).json()
    assert listed[0]["status"] == "revoked"


def test_cannot_revoke_someone_elses_token(client, make_user, auth_header, make_pat):
    alice = make_user("alice@example.org")
    mallory = make_user("mallory@example.org")
    created = make_pat(alice)
    assert client.delete(f"{TOKENS}/{created['id']}", headers=auth_header(mallory)).status_code == 404
    assert client.post(MCP, json=rpc("ping"), headers=bearer(created["token"])).status_code == 200


def test_expired_token_is_refused(client, app_db, explorator, make_pat):
    created = make_pat(explorator)
    app_db.api_tokens.docs[0]["expires_at"] = datetime.now(timezone.utc) - timedelta(seconds=1)
    assert client.post(MCP, json=rpc("ping"), headers=bearer(created["token"])).status_code == 401


def test_suspension_and_ended_sessions_kill_tokens(client, explorator, make_pat):
    created = make_pat(explorator)
    explorator["token_version"] = 1          # "end all sessions"
    assert client.post(MCP, json=rpc("ping"), headers=bearer(created["token"])).status_code == 401
    explorator["token_version"] = 0
    explorator["status"] = "suspended"
    assert client.post(MCP, json=rpc("ping"), headers=bearer(created["token"])).status_code == 401


def test_external_contributor_gets_no_connector(client, personas, auth_header, app_db):
    ext = personas["external_contributor"]
    r = client.post(TOKENS, json={"name": "x"}, headers=auth_header(ext))
    assert r.status_code == 403
    assert app_db.api_tokens.docs == []


def test_external_contributor_token_from_before_is_refused(client, personas, make_pat):
    user = personas["explorator"]
    created = make_pat(user)
    user["roles"] = ["external_contributor"]
    assert client.post(MCP, json=rpc("ping"), headers=bearer(created["token"])).status_code == 403


def test_token_count_is_limited(client, explorator, auth_header, monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "MCP_TOKENS_PER_USER", 2)
    for _ in range(2):
        assert client.post(TOKENS, json={}, headers=auth_header(explorator)).status_code == 201
    assert client.post(TOKENS, json={}, headers=auth_header(explorator)).status_code == 409


# --------------------------------------------------------------------------- #
# Protocol                                                                     #
# --------------------------------------------------------------------------- #

def test_notification_is_accepted_without_body(client, explorator, make_pat):
    token = make_pat(explorator)["token"]
    r = client.post(MCP, json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=bearer(token))
    assert r.status_code == 202 and r.content == b""


def test_bad_json_and_unknown_method(client, explorator, make_pat):
    token = make_pat(explorator)["token"]
    r = client.post(MCP, content=b"{not json", headers={**bearer(token), "Content-Type": "application/json"})
    assert r.status_code == 400 and r.json()["error"]["code"] == -32700
    r = client.post(MCP, json=rpc("frobnicate"), headers=bearer(token))
    assert r.json()["error"]["code"] == -32601


def test_unsupported_protocol_header(client, explorator, make_pat):
    token = make_pat(explorator)["token"]
    r = client.post(MCP, json=rpc("ping"), headers={**bearer(token), "MCP-Protocol-Version": "2000-01-01"})
    assert r.status_code == 400


def test_get_is_not_offered(client):
    assert client.get(MCP).status_code == 405


def test_tool_call_result_error_and_usage(client, app_db, explorator, make_pat, monkeypatch):
    token = make_pat(explorator)["token"]

    async def fake_ok(args, ctx):
        return {"echo": args["query"], "user": ctx.user["email"]}

    async def fake_fail(args, ctx):
        raise mcp_tools.ToolError("nothing there")

    monkeypatch.setattr(mcp_tools.TOOLS_BY_NAME["search_stylized_facts"], "handler", fake_ok)
    monkeypatch.setattr(mcp_tools.TOOLS_BY_NAME["search_literature"], "handler", fake_fail)

    r = client.post(MCP, json=rpc("tools/call", {"name": "search_stylized_facts", "arguments": {"query": "kappa"}}),
                    headers=bearer(token)).json()["result"]
    assert r["isError"] is False
    assert '"echo":"kappa"' in r["content"][0]["text"]
    assert "explorer@example.org" in r["content"][0]["text"]

    r = client.post(MCP, json=rpc("tools/call", {"name": "search_literature", "arguments": {"query": "x"}}),
                    headers=bearer(token)).json()["result"]
    assert r["isError"] is True and r["content"][0]["text"] == "nothing there"

    assert app_db.api_tokens.docs[0]["use_count"] == 2
    assert app_db.api_tokens.docs[0]["last_used_at"] is not None


def test_crashing_tool_does_not_leak_details(client, explorator, make_pat, monkeypatch):
    token = make_pat(explorator)["token"]

    async def boom(args, ctx):
        raise RuntimeError("password=hunter2 at arango://secret")

    monkeypatch.setattr(mcp_tools.TOOLS_BY_NAME["knowledge_base_overview"], "handler", boom)
    r = client.post(MCP, json=rpc("tools/call", {"name": "knowledge_base_overview"}), headers=bearer(token))
    result = r.json()["result"]
    assert result["isError"] is True
    assert "hunter2" not in result["content"][0]["text"]


def test_rate_limit(client, explorator, make_pat, monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "MCP_RATE_LIMIT_PER_MINUTE", 2)

    async def ok(args, ctx):
        return "ok"

    monkeypatch.setattr(mcp_tools.TOOLS_BY_NAME["knowledge_base_overview"], "handler", ok)
    token = make_pat(explorator)["token"]
    call = rpc("tools/call", {"name": "knowledge_base_overview"})
    assert client.post(MCP, json=call, headers=bearer(token)).status_code == 200
    assert client.post(MCP, json=call, headers=bearer(token)).status_code == 200
    r = client.post(MCP, json=call, headers=bearer(token))
    assert r.status_code == 429 and "Retry-After" in r.headers
    # Pings and listings are free.
    assert client.post(MCP, json=rpc("tools/list"), headers=bearer(token)).status_code == 200


def test_resources_and_prompts(client, explorator, make_pat):
    token = make_pat(explorator)["token"]
    res = client.post(MCP, json=rpc("resources/list"), headers=bearer(token)).json()["result"]["resources"]
    assert any(r["uri"] == "advandeb://guide" for r in res)
    guide = client.post(MCP, json=rpc("resources/read", {"uri": "advandeb://guide"}),
                        headers=bearer(token)).json()["result"]["contents"][0]
    assert "search_literature" in guide["text"]
    missing = client.post(MCP, json=rpc("resources/read", {"uri": "advandeb://nope"}), headers=bearer(token)).json()
    assert missing["error"]["code"] == -32002

    prompts = client.post(MCP, json=rpc("prompts/list"), headers=bearer(token)).json()["result"]["prompts"]
    assert {p["name"] for p in prompts} == {"evidence_review", "literature_overview", "species_evidence"}
    got = client.post(MCP, json=rpc("prompts/get", {"name": "evidence_review", "arguments": {"claim": "κ is constant"}}),
                      headers=bearer(token)).json()["result"]
    assert "κ is constant" in got["messages"][0]["content"]["text"]


# --------------------------------------------------------------------------- #
# Tools against a mocked ArangoDB                                              #
# --------------------------------------------------------------------------- #

def test_tool_catalogue_is_well_formed():
    names = [t.name for t in mcp_tools.TOOLS]
    assert len(names) == len(set(names))
    for tool in mcp_tools.TOOLS:
        d = tool.definition()
        assert d["inputSchema"]["type"] == "object"
        assert d["annotations"]["readOnlyHint"] is True
        for req in d["inputSchema"].get("required", []):
            assert req in d["inputSchema"]["properties"]


def test_get_document_never_returns_full_text(client, fake_mongo, explorator, make_pat):
    from app.core import database
    arango = database._arango_db
    arango.get.return_value = {
        "_key": "d1", "title": "Energy budgets", "year": 2011, "doi": "10.1/x",
        "content": "FULL TEXT " * 1000, "referenced_works": ["w"] * 50, "references": ["r1", "r2"],
        "is_retracted": True,
    }
    arango.aql.return_value = [{"taxa": [], "cites_in_kb": 3, "cited_by_in_kb": 1, "facts": []}]
    token = make_pat(explorator)["token"]
    r = client.post(MCP, json=rpc("tools/call", {"name": "get_document", "arguments": {"document_id": "d1"}}),
                    headers=bearer(token)).json()["result"]
    text = r["content"][0]["text"]
    assert r["isError"] is False
    assert "FULL TEXT" not in text and "referenced_works" not in text
    assert '"references_count":2' in text and "retracted" in text
    assert "https://doi.org/10.1/x" in text


def test_get_passage_clips_and_bounds_window(client, fake_mongo, explorator, make_pat):
    from app.core import database
    arango = database._arango_db
    arango.get.side_effect = lambda coll, key: (
        {"_key": "c5", "document_id": "d1", "chunk_index": 5, "text": "x"} if coll == "chunks"
        else {"title": "T", "doi": None})
    arango.aql.return_value = [{"id": f"c{i}", "chunk_index": i, "text": "y" * 10_000} for i in range(3, 8)]
    token = make_pat(explorator)["token"]
    r = client.post(MCP, json=rpc("tools/call", {"name": "get_passage",
                                                 "arguments": {"chunk_id": "c5", "window": 99}}),
                    headers=bearer(token)).json()["result"]
    assert r["isError"] is False
    _, bind = arango.aql.call_args.args
    assert (bind["lo"], bind["hi"]) == (3, 7)          # window clamped to 2
    assert "y" * (mcp_tools.CONTEXT_CHARS + 1) not in r["content"][0]["text"]


def test_missing_required_argument_is_a_tool_error(client, explorator, make_pat):
    token = make_pat(explorator)["token"]
    r = client.post(MCP, json=rpc("tools/call", {"name": "get_stylized_fact", "arguments": {}}),
                    headers=bearer(token)).json()["result"]
    assert r["isError"] is True and "sf_number" in r["content"][0]["text"]


# --------------------------------------------------------------------------- #
# OAuth                                                                        #
# --------------------------------------------------------------------------- #

def pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def register(client, redirect=CLAUDE_REDIRECT, **extra):
    return client.post("/api/oauth/register", json={"client_name": "Claude", "redirect_uris": [redirect], **extra})


def authorize_params(client_id, challenge, redirect=CLAUDE_REDIRECT):
    return {"client_id": client_id, "redirect_uri": redirect, "response_type": "code",
            "code_challenge": challenge, "code_challenge_method": "S256", "state": "st4te",
            "scope": "kb:read", "resource": "https://advandeb.com/api/mcp"}


def approve(client, auth_header, user_doc, params):
    r = client.post("/api/oauth/consent", json={**params, "approve": True}, headers=auth_header(user_doc))
    assert r.status_code == 200, r.text
    q = parse_qs(urlsplit(r.json()["redirect_to"]).query)
    assert q["state"] == ["st4te"]
    return q["code"][0]


def test_discovery_metadata(client):
    pr = client.get("/.well-known/oauth-protected-resource/api/mcp").json()
    assert pr["resource"] == "https://advandeb.com/api/mcp"
    assert pr["authorization_servers"] == ["https://advandeb.com"]
    asm = client.get("/.well-known/oauth-authorization-server").json()
    assert asm["issuer"] == "https://advandeb.com"
    assert asm["code_challenge_methods_supported"] == ["S256"]
    assert asm["registration_endpoint"].endswith("/api/oauth/register")


def test_registration_only_for_claude_and_loopback(client):
    assert register(client).status_code == 201
    assert register(client, "http://localhost:53682/callback").status_code == 201
    assert register(client, "https://evil.example/cb").status_code == 400
    assert register(client, "http://claude.ai/cb").status_code == 400          # not https
    assert register(client, "https://claude.ai.evil.example/cb").status_code == 400


def test_full_oauth_flow(client, app_db, explorator, auth_header):
    reg = register(client).json()
    assert "client_secret" not in reg
    verifier, challenge = pkce()
    params = authorize_params(reg["client_id"], challenge)

    r = client.get("/api/oauth/authorize", params=params, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].startswith("/connect/authorize?")

    details = client.get("/api/oauth/consent", params=params, headers=auth_header(explorator)).json()
    assert details["client_name"] == "Claude" and details["redirect_host"] == "claude.ai"
    assert details["account"] == "explorer@example.org"

    code = approve(client, auth_header, explorator, params)
    tok = client.post("/api/oauth/token", data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": CLAUDE_REDIRECT,
        "client_id": reg["client_id"], "code_verifier": verifier})
    assert tok.status_code == 200, tok.text
    assert tok.headers["cache-control"] == "no-store"
    body = tok.json()
    assert body["token_type"] == "Bearer" and body["access_token"].startswith("adbk_oat_")

    assert client.post(MCP, json=rpc("ping"), headers=bearer(body["access_token"])).status_code == 200
    # The refresh token is not an access token.
    assert client.post(MCP, json=rpc("ping"), headers=bearer(body["refresh_token"])).status_code == 401

    # Codes are single-use.
    again = client.post("/api/oauth/token", data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": CLAUDE_REDIRECT,
        "client_id": reg["client_id"], "code_verifier": verifier})
    assert again.status_code == 400 and again.json()["error"] == "invalid_grant"

    # Refresh rotates both tokens; the old ones die.
    new = client.post("/api/oauth/token", data={
        "grant_type": "refresh_token", "refresh_token": body["refresh_token"], "client_id": reg["client_id"]})
    assert new.status_code == 200, new.text
    new = new.json()
    assert new["access_token"] != body["access_token"]
    assert client.post(MCP, json=rpc("ping"), headers=bearer(body["access_token"])).status_code == 401
    assert client.post(MCP, json=rpc("ping"), headers=bearer(new["access_token"])).status_code == 200
    stale = client.post("/api/oauth/token", data={
        "grant_type": "refresh_token", "refresh_token": body["refresh_token"], "client_id": reg["client_id"]})
    assert stale.status_code == 400

    # The grant shows up beside personal tokens, and revoking it ends it.
    listed = client.get(TOKENS, headers=auth_header(explorator)).json()
    assert [t["kind"] for t in listed] == ["oauth"] and listed[0]["name"] == "Claude"
    assert client.post("/api/oauth/revoke", data={"token": new["refresh_token"],
                                                  "client_id": reg["client_id"]}).status_code == 200
    assert client.post(MCP, json=rpc("ping"), headers=bearer(new["access_token"])).status_code == 401


def test_pkce_is_enforced(client, explorator, auth_header):
    reg = register(client).json()
    _, challenge = pkce()
    params = authorize_params(reg["client_id"], challenge)
    code = approve(client, auth_header, explorator, params)
    r = client.post("/api/oauth/token", data={
        "grant_type": "authorization_code", "code": code, "client_id": reg["client_id"],
        "code_verifier": secrets.token_urlsafe(48)})
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


def test_authorize_rejects_bad_requests(client):
    reg = register(client).json()
    _, challenge = pkce()
    # Unregistered redirect: an error page, never a redirect there.
    bad = authorize_params(reg["client_id"], challenge, redirect="https://claude.ai/other")
    r = client.get("/api/oauth/authorize", params=bad, follow_redirects=False)
    assert r.status_code == 400
    # Trusted redirect, missing PKCE: the error goes back to the client.
    no_pkce = {**authorize_params(reg["client_id"], challenge), "code_challenge": ""}
    r = client.get("/api/oauth/authorize", params=no_pkce, follow_redirects=False)
    assert r.status_code == 302 and "error=invalid_request" in r.headers["location"]
    # plain PKCE is refused.
    plain = {**authorize_params(reg["client_id"], challenge), "code_challenge_method": "plain"}
    r = client.get("/api/oauth/authorize", params=plain, follow_redirects=False)
    assert "error=invalid_request" in r.headers["location"]


def test_loopback_redirect_may_change_port(client, explorator, auth_header):
    reg = register(client, "http://localhost:3118/callback").json()
    _, challenge = pkce()
    params = authorize_params(reg["client_id"], challenge, redirect="http://localhost:49152/callback")
    assert client.get("/api/oauth/authorize", params=params, follow_redirects=False).status_code == 302


def test_deny_sends_access_denied(client, explorator, auth_header, app_db):
    reg = register(client).json()
    _, challenge = pkce()
    r = client.post("/api/oauth/consent", json={**authorize_params(reg["client_id"], challenge), "approve": False},
                    headers=auth_header(explorator))
    assert "error=access_denied" in r.json()["redirect_to"]
    assert app_db.oauth_codes.docs == []


def test_consent_needs_a_session_and_knowledge_access(client, personas, auth_header):
    reg = register(client).json()
    _, challenge = pkce()
    params = authorize_params(reg["client_id"], challenge)
    assert client.get("/api/oauth/consent", params=params).status_code == 401
    assert client.get("/api/oauth/consent", params=params,
                      headers=auth_header(personas["external_contributor"])).status_code == 403


def test_confidential_client_must_authenticate(client, explorator, auth_header):
    reg = register(client, token_endpoint_auth_method="client_secret_post").json()
    assert reg["client_secret"]
    verifier, challenge = pkce()
    params = authorize_params(reg["client_id"], challenge)
    code = approve(client, auth_header, explorator, params)
    form = {"grant_type": "authorization_code", "code": code, "client_id": reg["client_id"],
            "code_verifier": verifier, "redirect_uri": CLAUDE_REDIRECT}
    assert client.post("/api/oauth/token", data=form).status_code == 401
    code = approve(client, auth_header, explorator, params)
    basic = base64.b64encode(f"{reg['client_id']}:{reg['client_secret']}".encode()).decode()
    r = client.post("/api/oauth/token", data={**form, "code": code}, headers={"Authorization": f"Basic {basic}"})
    assert r.status_code == 200, r.text


def test_expired_code(client, app_db, explorator, auth_header):
    reg = register(client).json()
    verifier, challenge = pkce()
    code = approve(client, auth_header, explorator, authorize_params(reg["client_id"], challenge))
    app_db.oauth_codes.docs[0]["expires_at"] = datetime.now(timezone.utc) - timedelta(seconds=1)
    r = client.post("/api/oauth/token", data={"grant_type": "authorization_code", "code": code,
                                              "client_id": reg["client_id"], "code_verifier": verifier})
    assert r.status_code == 400 and "expired" in r.json()["error_description"]
