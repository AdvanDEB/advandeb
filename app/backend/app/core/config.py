"""
Application configuration settings.
"""
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import field_validator
from typing import List, Optional

from advandeb_kb.config.env import env_file_path


class Settings(BaseSettings):
    """Application settings.

    Resolution order: process environment, then the env file chosen by
    ``advandeb_kb.config.env.env_file_path()`` (``$ADVANDEB_ENV_FILE``, else
    ``app/backend/.env`` by absolute path — no longer whatever ``.env`` the
    current directory holds), then the defaults below. The KB library resolves
    the same file the same way, so the two cannot disagree.
    """
    
    model_config = SettingsConfigDict(
        env_file=env_file_path(),
        case_sensitive=True,
        env_file_encoding='utf-8',
        # The shared env file also carries KB-only and agent-only keys; the
        # BaseSettings default ("forbid") refused to boot on any of them.
        extra="ignore",
        # A failed validator must not print the offending value: several of
        # these fields are secrets (JWT key, Fernet keys, API keys).
        hide_input_in_errors=True,
    )
    
    # Application
    APP_NAME: str = "AdvanDEB Modeling Assistant"
    APP_VERSION: str = "0.1.0"
    DEBUG: bool = False
    ENVIRONMENT: str = "development"
    
    # Server
    HOST: str = "0.0.0.0"
    PORT: int = 8000
    
    # Security
    JWT_SECRET_KEY: str
    JWT_ALGORITHM: str = "HS256"
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    JWT_REFRESH_TOKEN_EXPIRE_DAYS: int = 30
    # Strict-Transport-Security max-age in seconds, on every response; 0 turns
    # it off. Deliberately short until HTTPS is enforced at the edge: a long
    # value cannot be taken back from browsers that have seen it. No
    # includeSubDomains (other services run on advandeb.com subdomains).
    SECURITY_HSTS_MAX_AGE: int = 86400
    # Upper bound for one chat turn (retrieval + model + storage), seconds. A
    # turn keeps running after the browser leaves (so its answer is stored);
    # this stops one that would otherwise hold the shared key and an agent
    # socket indefinitely. On expiry the conversation gets an error message.
    CHAT_TURN_TIMEOUT_SECONDS: float = 480

    # The workshop wiki bundles (app/scripts/wiki/build_wiki.py), one per
    # workshop (app/api/routes/wiki.py WORKSHOPS). They live outside the
    # repository because they summarise internal project documents; the backend
    # re-reads a bundle whenever its file changes (app/services/wiki_service.py).
    WIKI_BUNDLE_PATH: str = str(Path.home() / "advandeb-data" / "wiki" / "wiki-bundle.json")
    WIKI_OSIJEK_BUNDLE_PATH: str = str(Path.home() / "advandeb-data" / "wiki" / "osijek-2026" / "wiki-bundle.json")
    
    # Google OAuth (optional — native login works without these)
    GOOGLE_CLIENT_ID: Optional[str] = None
    GOOGLE_CLIENT_SECRET: Optional[str] = None
    GOOGLE_REDIRECT_URI: Optional[str] = None

    @property
    def google_oauth_enabled(self) -> bool:
        """True when all three Google OAuth credentials are configured."""
        return bool(self.GOOGLE_CLIENT_ID and self.GOOGLE_CLIENT_SECRET and self.GOOGLE_REDIRECT_URI)

    # GitHub OAuth device flow (BYOK "Connect with GitHub" → GitHub Models).
    # Register your own GitHub App with Device Flow enabled + `Models: read`
    # permission, and put its client ID here. No client secret is needed for the
    # device flow. Leave unset to hide the feature. GITHUB_OAUTH_SCOPE is only
    # used by classic OAuth Apps (GitHub Apps derive access from their granted
    # permissions and ignore it).
    GITHUB_OAUTH_CLIENT_ID: Optional[str] = None
    GITHUB_OAUTH_SCOPE: Optional[str] = None

    @property
    def github_oauth_enabled(self) -> bool:
        """True when a GitHub OAuth client id is configured."""
        return bool(self.GITHUB_OAUTH_CLIENT_ID)
    
    # MongoDB — app layer (users, auth, chat, user submissions)
    MONGODB_URI: str
    MONGODB_DB_NAME: str = "advandeb"
    # Transitional: KB_DB_NAME used during MongoDB→ArangoDB migration. Remove after migration.
    KB_DB_NAME: str = "advandeb_knowledge_builder_kb"

    # ArangoDB — KB primary store
    ARANGO_URL: str = "http://localhost:8529"
    ARANGO_DB_NAME: str = "advandeb_kb"
    ARANGO_USERNAME: str = "root"
    ARANGO_PASSWORD: str = ""

    # Similarity layer (related sources, clusters, coverage gaps), read by
    # app/services/kb_similarity_service.py. The collections are written offline
    # by knowledge-builder/scripts/build_similarity_index.py persist.
    # SIMILARITY_ARANGO_DB_NAME: the database holding them; empty = ARANGO_DB_NAME.
    # SIMILARITY_RUN_DIR: the run directory with the vectors of the persisted
    # run; only free-text similarity search needs it, and it is off when empty.
    SIMILARITY_ARANGO_DB_NAME: str = ""
    SIMILARITY_RUN_DIR: str = ""
    
    # MCP Server
    MCP_SERVER_URL: str = "http://localhost:8080"
    MCP_SERVER_ENABLED: bool = True

    # Chatbot agent WebSocket endpoint (used by the chat WS bridge in B10)
    CHATBOT_AGENT_WS: str = "ws://localhost:8086"

    # Retrieval agent WebSocket endpoint (direct call for BYOK/default key path)
    RETRIEVAL_AGENT_WS: str = "ws://localhost:8081"

    # Ollama
    OLLAMA_BASE_URL: str = "http://localhost:11434"
    
    # CORS - comma-separated string that will be split into list
    CORS_ORIGINS: str = "http://localhost:5173,http://localhost:3000"
    
    # KB ingestion — source PDFs. The KB library reads the same variable.
    PAPERS_ROOT: str = str(Path.home() / "DEB_library")

    # Graph artifacts
    GRAPH_ARTIFACT_DIR: str = "data/graph_artifacts"
    # Version stamp for the layout functions in graph_query_layouts. The frontend
    # only renders an artifact's stored x2d/y2d when this matches what it knows;
    # older artifacts fall back to a force simulation instead of drawing a layout
    # whose meaning has since changed. Bump this whenever a layout function
    # changes shape, and rebuild the artifacts.
    #   v1 → v2: taxonomical became a radial dendrogram (was a tidy tree with a
    #            67M-unit-wide bounding box); sf_support/citation/knowledge_graph
    #            artifacts still on disk predated the clustered-spring rewrite and
    #            held a flat layered layout.
    #   v2 → v3: cluster centroid placement. No cluster ever sat at the origin
    #            (radius was base*sqrt(i+1)) and the gap was driven by the single
    #            largest cluster, so graphs rendered as a ring of clusters with
    #            their edges bundling across an empty middle.
    #   v3 → v4: spring iterations now taper with cluster size (see
    #            _taper_iterations). Clusters under 2,000 nodes are unchanged;
    #            bigger ones settle less far, so their coordinates differ.
    GRAPH_ARTIFACT_LAYOUT_NAME: str = "schema_default_v4"
    # Rebuild-queue pacing. Callers mark schemas dirty on every mutation (chat
    # marks "chatbot" dirty per message); without pacing the worker rebuilds the
    # full graph back-to-back, pinning a CPU and ratcheting RSS. SETTLE coalesces
    # bursts; MIN_INTERVAL is the floor between two rebuilds of the same schema.
    GRAPH_ARTIFACT_REBUILD_SETTLE_SECONDS: float = 5.0
    GRAPH_ARTIFACT_REBUILD_MIN_INTERVAL_SECONDS: float = 120.0
    # Hard cap on nodes loaded when building an artifact (0 = unlimited). Bounds
    # the memory + layout cost of a single rebuild — notably the live "chatbot"
    # schema, which grows without bound as conversations accumulate.
    GRAPH_ARTIFACT_MAX_NODES: int = 50000

    # The KB reset truncates canonical ArangoDB collections; it is refused
    # unless a backup of that database (scripts/backup/) is at most this old.
    # 26 h = one daily backup plus slack for a late run.
    KB_RESET_MAX_BACKUP_AGE_HOURS: float = 26.0

    # Aggregated expert verdicts next to each stylized fact. A (fact, corpus,
    # tier) group with fewer judgments than this is not shown at all — "1 of 1"
    # is an anecdote, not a verdict. Applies to panel and contributor alike.
    EXPERT_VERDICT_MIN_N: int = 3
    # The elicitation collection version whose judgments and queue are read.
    EXPERT_VERDICT_COLLECTION_VERSION: str = "1.0"

    # MongoDB connection pool
    MONGO_MAX_POOL_SIZE: int = 10

    # Logging
    LOG_LEVEL: str = "INFO"
    LOG_FILE: str = "logs/app.log"

    # BYOK — Fernet key for encrypting user-supplied LLM API keys at rest.
    # Generate with:
    #   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    # Leave unset to disable the BYOK feature; the rest of the app still boots.
    LLM_KEY_ENCRYPTION_KEY: Optional[str] = None
    # Key rotation: comma-separated *previous* Fernet keys, still accepted for
    # decryption while scripts/rotate_llm_key_encryption.py re-encrypts stored
    # secrets under LLM_KEY_ENCRYPTION_KEY. Empty outside a rotation.
    LLM_KEY_ENCRYPTION_KEY_PREVIOUS: Optional[str] = None

    # Default chat API key — a shared key offered to all users so they can
    # try chat without supplying their own key.  When set, it is used for any
    # session that has no user BYOK config.  Set PROVIDER/MODEL to match what
    # the key can reach; RPM must not exceed the key's rate-limit tier.
    DEFAULT_CHAT_API_KEY: Optional[str] = None
    DEFAULT_CHAT_PROVIDER: str = "nvidia"
    DEFAULT_CHAT_MODEL: str = "nvidia/nemotron-3-ultra-550b-a55b"
    #: Shared across ALL users of the default key (one acquire per chat turn),
    #: not per user. At 5 the whole site could only send five messages a minute.
    DEFAULT_CHAT_RPM: int = 40

    # ── MCP connector (Claude Desktop / Claude Code) ────────────────────────
    # The public origin the connector is reached at. OAuth metadata and the
    # MCP resource identifier are absolute URLs, and behind the tunnel the
    # backend itself sees plain http on localhost, so it cannot derive them.
    PUBLIC_BASE_URL: str = "https://advandeb.com"
    MCP_ENABLED: bool = True
    # Personal access tokens: lifetime offered by default, and the ceiling.
    MCP_TOKEN_DEFAULT_DAYS: int = 90
    MCP_TOKEN_MAX_DAYS: int = 365
    # Live tokens (personal + OAuth grants) one account may hold at once.
    MCP_TOKENS_PER_USER: int = 20
    # OAuth: short access tokens, rotating refresh tokens.
    MCP_OAUTH_ACCESS_TOKEN_MINUTES: int = 60
    MCP_OAUTH_REFRESH_TOKEN_DAYS: int = 30
    # Hosts an OAuth client may send the browser back to, besides loopback
    # (http://localhost / 127.0.0.1, any port — Claude Code and other CLIs).
    MCP_OAUTH_REDIRECT_HOSTS: str = "claude.ai,claude.com"
    # Tool calls per token per minute.
    MCP_RATE_LIMIT_PER_MINUTE: int = 90

    @property
    def public_base_url(self) -> str:
        return self.PUBLIC_BASE_URL.rstrip("/")

    @property
    def mcp_oauth_redirect_hosts(self) -> List[str]:
        return [h.strip().lower() for h in self.MCP_OAUTH_REDIRECT_HOSTS.split(",") if h.strip()]

    @property
    def cors_origins_list(self) -> List[str]:
        """Convert CORS_ORIGINS string to list."""
        return [origin.strip() for origin in self.CORS_ORIGINS.split(",")]

    @field_validator("LLM_KEY_ENCRYPTION_KEY")
    @classmethod
    def _validate_llm_key_encryption_key(cls, value: Optional[str]) -> Optional[str]:
        """Allow None (BYOK disabled). If set, must be a Fernet-accepted 44-char base64 key."""
        if value in (None, ""):
            return None
        # Fernet keys are URL-safe base64-encoded 32-byte values → 44 chars total.
        if len(value) != 44:
            raise ValueError(
                "LLM_KEY_ENCRYPTION_KEY must be a 44-char URL-safe base64 Fernet key "
                "(generate with: python -c \"from cryptography.fernet import Fernet; "
                "print(Fernet.generate_key().decode())\")"
            )
        try:
            from cryptography.fernet import Fernet
            Fernet(value.encode())
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"LLM_KEY_ENCRYPTION_KEY is not a valid Fernet key: {exc}") from exc
        return value

    @field_validator("LLM_KEY_ENCRYPTION_KEY_PREVIOUS")
    @classmethod
    def _validate_previous_keys(cls, value: Optional[str]) -> Optional[str]:
        if value in (None, ""):
            return None
        from cryptography.fernet import Fernet

        for i, key in enumerate(k.strip() for k in value.split(",") if k.strip()):
            try:
                Fernet(key.encode())
            except Exception as exc:  # noqa: BLE001
                # Position only — never echo key material into a startup error.
                raise ValueError(
                    f"LLM_KEY_ENCRYPTION_KEY_PREVIOUS entry #{i + 1} is not a valid Fernet key"
                ) from exc
        return value

    @field_validator("JWT_SECRET_KEY")
    @classmethod
    def _validate_jwt_secret_key(cls, value: str, info) -> str:
        """Reject empty / weak / example JWT_SECRET_KEY values outside development.

        ENVIRONMENT is declared before JWT_SECRET_KEY, so by Pydantic v2's
        declaration-order validation it is already present in ``info.data``.
        """
        environment = info.data.get("ENVIRONMENT", "development")
        if environment != "development":
            if (
                not value
                or len(value) < 32
                or "your-secret-key-here" in value
            ):
                raise ValueError(
                    "JWT_SECRET_KEY is unset or uses the example value; "
                    f"refusing to start with ENVIRONMENT={environment}"
                )
        return value


settings = Settings()
