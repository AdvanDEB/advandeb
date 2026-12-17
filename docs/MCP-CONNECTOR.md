# MCP connector

AdvanDEB exposes its knowledge base as a remote [Model Context Protocol](https://modelcontextprotocol.io)
server. Claude Desktop, claude.ai and Claude Code can then search and read the knowledge base
directly, using the signed-in user's own access.

| | |
|---|---|
| Endpoint | `https://advandeb.com/api/mcp` (Streamable HTTP, POST only, JSON responses, stateless) |
| Auth | Bearer connector token: a personal token, or an OAuth 2.1 access token |
| User settings | `/settings/connectors` (sidebar: **Connector**) |
| Access | Any active account except external-contributor-only accounts; workshop-wiki tools need the `workshop_2026` grant |
| Writes | None. Every tool is read-only (`readOnlyHint`) |

## Connecting

**Claude Desktop / claude.ai:** go to Settings → Connectors → *Add custom connector*, enter the endpoint
URL and press *Connect*. Claude discovers the OAuth server and registers itself (dynamic client
registration). It then opens `advandeb.com/connect/authorize`, where the user signs in and approves.

**Claude Code:**

```bash
claude mcp add --transport http advandeb https://advandeb.com/api/mcp
```

Then run `/mcp` → *Authenticate*. With a personal token from the settings page:

```bash
claude mcp add --transport http advandeb https://advandeb.com/api/mcp --header "Authorization: Bearer adbk_pat_…"
```

## What it offers

**Tools:**

- Literature:
  - `search_literature`: hybrid retrieval through the retrieval agent.
  - `get_passage`: a chunk plus at most ±2 neighbours.
  - `search_documents`
  - `get_document`: metadata, abstract, taxa, top extracted facts; never the full text.
  - `search_extracted_facts`
- Stylized facts:
  - `search_stylized_facts`
  - `list_stylized_facts`
  - `get_stylized_fact`: evidence plus the expert verdict.
  - `get_claim_consensus`
  - `rank_stylized_facts`
  - `find_contested_facts`
  - `sf_taxon_coverage`
- Graph:
  - `knowledge_base_overview`
  - `explore_graph_node`
  - `find_taxa_connections`
  - `taxon_subtree_stats`
  - `citation_influence`
- Similarity layer:
  - `find_related_sources`
  - `find_coverage_gaps`
- Platform:
  - `search_platform_docs`
- Workshop wikis, only offered with the grant:
  - `list_workshop_wiki_notes`
  - `search_workshop_wiki`
  - `read_workshop_wiki_note`

**Resources:**

- `advandeb://guide`
- `advandeb://overview`
- Templates:
  - `advandeb://document/{id}`
  - `advandeb://stylized-fact/{n}`
  - `advandeb://passage/{chunk_id}`

**Prompts:**

- `evidence_review`
- `literature_overview`
- `species_evidence`

The tools call the same services the in-app chat uses: `GraphExpansionService`, `GraphAnalyticsService`,
the similarity layer, the platform docs and the wiki store.

## Code

| File | Role |
|---|---|
| `app/backend/app/mcp/server.py` | JSON-RPC dispatch, version negotiation, resources, prompts, server instructions |
| `app/backend/app/mcp/tools.py` | Tool catalogue and handlers |
| `app/backend/app/api/routes/mcp.py` | `POST /api/mcp`: bearer auth, RFC 6750/9728 challenge, per-token rate limit |
| `app/backend/app/services/api_token_service.py` | Token store (`api_tokens`): personal tokens and OAuth grants |
| `app/backend/app/services/oauth_service.py` | OAuth 2.1 server logic (`oauth_clients`, `oauth_codes`) |
| `app/backend/app/api/routes/oauth.py` | `/.well-known/*` metadata and `/api/oauth/*` endpoints |
| `app/backend/app/api/routes/connectors.py` | `/api/connectors/*`: the user's token management |
| `app/frontend/src/views/ConnectorsView.vue` | Settings page |
| `app/frontend/src/views/OAuthConsentView.vue` | Consent page (`/connect/authorize`) |
| `app/backend/tests/test_mcp_connector.py` | Tests: tokens, protocol, tools, full OAuth flow |

The protocol is implemented directly rather than with the `mcp` Python package. That package needs
newer pydantic, anyio and starlette than the production environment runs (pydantic 2.5,
anyio 3.7, starlette 0.27), and upgrading those under the running app is not worth it for a
stateless, read-only server.

## Security model

- **Tokens.**
  - Format: `adbk_pat_…` (personal), `adbk_oat_…` (OAuth access) and `adbk_ort_…` (OAuth refresh).
  - Each token carries 256 bits of randomness.
  - Only SHA-256 hashes are stored. The plaintext is shown once.
- **Lifetime.**
  - Personal tokens: 90 days by default, at most 365.
  - OAuth: access tokens last 60 minutes; refresh tokens last 30 days and rotate on every use.
  - Each account may hold at most 20 live tokens.
- **Tied to the account.** A token is refused once the account:
  - is suspended,
  - has had its sessions ended (`users.token_version`, as on a password change or admin reset),
  - or is external-contributor-only.

  Browser session JWTs are not accepted at `/api/mcp`.
- **OAuth.**
  - Dynamic registration is open, but redirect URIs must be HTTPS on `claude.ai` or `claude.com`
    (`MCP_OAUTH_REDIRECT_HOSTS`) or HTTP loopback.
  - PKCE S256 is mandatory.
  - Codes are hashed, single-use and live 10 minutes.
  - A code is minted only after a signed-in user presses *Approve*.
- **Data.**
  - The connector never returns a document's full text (`documents.content`).
  - Passages come a few chunks at a time, as the web app shows them.
- **Limits.**
  - 90 tool calls per minute per token (`MCP_RATE_LIMIT_PER_MINUTE`).
  - Registration: 20 per hour per IP.
  - Token endpoint: 60 per minute per IP.

## Configuration (`app/backend/.env`)

| Setting | Default |
|---|---|
| `PUBLIC_BASE_URL` | `https://advandeb.com` |
| `MCP_ENABLED` | `true` |
| `MCP_TOKEN_DEFAULT_DAYS` / `MCP_TOKEN_MAX_DAYS` | `90` / `365` |
| `MCP_TOKENS_PER_USER` | `20` |
| `MCP_OAUTH_ACCESS_TOKEN_MINUTES` / `MCP_OAUTH_REFRESH_TOKEN_DAYS` | `60` / `30` |
| `MCP_OAUTH_REDIRECT_HOSTS` | `claude.ai,claude.com` |
| `MCP_RATE_LIMIT_PER_MINUTE` | `90` |

## Deployment: nginx

The endpoint and the OAuth endpoints live under `/api/`, which nginx already forwards. OAuth
discovery is different: clients look for the metadata at the site root, under `/.well-known/`.
nginx would otherwise answer those paths with the SPA's `index.html`. Add this block to
`/etc/nginx/sites-enabled/advandeb`, above `location / {`:

```nginx
    # --- OAuth discovery for the MCP connector → FastAPI ---
    location ^~ /.well-known/oauth- {
        proxy_pass http://127.0.0.1:8400;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
```

Then run `sudo nginx -t && sudo systemctl reload nginx`. Personal tokens work without this
block; Claude Desktop's sign-in does not.

## Checking it

```bash
curl -s https://advandeb.com/.well-known/oauth-protected-resource/api/mcp
curl -s https://advandeb.com/.well-known/oauth-authorization-server
curl -si -X POST https://advandeb.com/api/mcp -H 'Content-Type: application/json' \
     -d '{"jsonrpc":"2.0","id":1,"method":"ping"}'          # 401 + WWW-Authenticate
curl -s -X POST https://advandeb.com/api/mcp -H "Authorization: Bearer $TOKEN" \
     -H 'Content-Type: application/json' -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

Every tool call is logged as `mcp call user=… token=adbk_…… tool=… ms=… error=…`. The settings
page shows each token's last use and call count.
