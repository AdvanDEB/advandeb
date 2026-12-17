"""
Database connection management.

Three data stores:
  MongoDB (advandeb)            : users, auth, chat sessions/messages,
                                  user submissions, scenarios, models
  MongoDB (advandeb_kb)         : KB workflow/runtime metadata
                                  (ingestion_batches, ingestion_jobs,
                                   graph_artifact_meta)
  ArangoDB (advandeb_kb)        : all KB knowledge data — documents, facts,
                                  stylized_facts, taxa, chunks, graph edges,
                                  provenance traces

Public API:
  connect_to_mongo() / close_mongo_connection()  — called from lifespan
  get_database()      → app MongoDB (advandeb)
  get_kb_database()   → KB MongoDB (ingestion workflow state only)
  get_arango_db()     → ArangoDB KB client (all KB reads/writes)
  ensure_app_indexes() — called from lifespan to set up submission indexes
"""
import logging
from motor.motor_asyncio import AsyncIOMotorClient
from typing import Optional

from app.core.config import settings

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# MongoDB
# ---------------------------------------------------------------------------

class Database:
    client: Optional[AsyncIOMotorClient] = None


db = Database()


def redact_uri(uri: str) -> str:
    """``mongodb://user:secret@host`` → ``mongodb://user:***@host`` for logs."""
    scheme, sep, rest = uri.partition("://")
    if not sep or "@" not in rest:
        return uri
    userinfo, _, hostpart = rest.rpartition("@")
    user = userinfo.split(":", 1)[0]
    return f"{scheme}://{user}:***@{hostpart}"


async def connect_to_mongo():
    """Connect to MongoDB."""
    db.client = AsyncIOMotorClient(
        settings.MONGODB_URI,
        maxPoolSize=settings.MONGO_MAX_POOL_SIZE,
    )
    logger.info("Connected to MongoDB at %s", redact_uri(settings.MONGODB_URI))


async def close_mongo_connection():
    """Close MongoDB connection."""
    if db.client:
        db.client.close()
        logger.info("Closed MongoDB connection")


def get_database():
    """Return the app MongoDB database (advandeb)."""
    return db.client[settings.MONGODB_DB_NAME]


def get_kb_database():
    """Return the KB MongoDB database (advandeb_knowledge_builder_kb).

    Used for KB workflow/runtime metadata such as ingestion state and
    graph artifact metadata.
    All KB knowledge data (documents, facts, taxa, etc.) lives in ArangoDB.
    """
    return db.client[settings.KB_DB_NAME]


# ---------------------------------------------------------------------------
# ArangoDB — KB primary store
# ---------------------------------------------------------------------------

_arango_db = None


def get_arango_db():
    """Return a connected ArangoDB database handle (python-arango synchronous client).

    The client is created once and reused.  Thread-safe for read-only queries;
    writes from async code should be dispatched via run_in_executor.
    """
    global _arango_db
    if _arango_db is None:
        from advandeb_kb.database.arango_client import ArangoDatabase

        client = ArangoDatabase(
            url=settings.ARANGO_URL,
            db_name=settings.ARANGO_DB_NAME,
            username=settings.ARANGO_USERNAME,
            password=settings.ARANGO_PASSWORD,
        )
        client.connect()
        _arango_db = client
        logger.info(
            "Connected to ArangoDB at %s / %s",
            settings.ARANGO_URL,
            settings.ARANGO_DB_NAME,
        )
    return _arango_db


# ---------------------------------------------------------------------------
# App MongoDB indexes
# ---------------------------------------------------------------------------

async def ensure_app_indexes(app_db) -> None:
    """Create indexes on the app MongoDB submission collections.

    Idempotent — safe to call on every startup.
    """
    # document_submissions
    await app_db.document_submissions.create_index(
        [("uploader_id", 1), ("created_at", -1)],
        background=True,
        name="doc_sub_uploader_created",
    )
    await app_db.document_submissions.create_index(
        [("status", 1), ("created_at", -1)],
        background=True,
        name="doc_sub_status_created",
    )
    await app_db.document_submissions.create_index(
        [("title", "text")],
        background=True,
        name="doc_sub_title_text",
    )

    # fact_submissions
    await app_db.fact_submissions.create_index(
        [("creator_id", 1), ("created_at", -1)],
        background=True,
        name="fact_sub_creator_created",
    )
    await app_db.fact_submissions.create_index(
        [("status", 1), ("created_at", -1)],
        background=True,
        name="fact_sub_status_created",
    )

    # sf_submissions
    await app_db.sf_submissions.create_index(
        [("creator_id", 1), ("created_at", -1)],
        background=True,
        name="sf_sub_creator_created",
    )
    await app_db.sf_submissions.create_index(
        [("status", 1), ("created_at", -1)],
        background=True,
        name="sf_sub_status_created",
    )

    # revoked_tokens — refresh token revocation list (S9).
    # TTL index on `exp` auto-prunes entries once the token would have expired
    # anyway, so the collection stays bounded.
    await app_db.revoked_tokens.create_index(
        "exp", expireAfterSeconds=0, background=True, name="revoked_tokens_ttl"
    )
    await app_db.revoked_tokens.create_index(
        "jti", unique=True, background=True, name="revoked_tokens_jti"
    )

    # user_llm_keys — BYOK key store. Unique on (user_id, provider, label) so a
    # user gets at most one unlabeled key per provider; additional keys per
    # provider must be distinguished by a label. Matches the duplicate check in
    # LLMKeyService.create_key().
    await app_db.user_llm_keys.create_index(
        [("user_id", 1), ("provider", 1), ("label", 1)],
        unique=True,
        background=True,
        name="user_llm_keys_owner_provider_label",
    )

    # user_oauth_flows — in-progress OAuth device flows. The device code is a
    # short-lived secret; a TTL index auto-prunes abandoned/finished flows so the
    # collection stays bounded (GitHub device codes expire in ~15 min).
    await app_db.user_oauth_flows.create_index(
        "created_at", expireAfterSeconds=900, background=True, name="user_oauth_flows_ttl"
    )
    await app_db.user_oauth_flows.create_index(
        [("flow_id", 1), ("user_id", 1)],
        unique=True,
        background=True,
        name="user_oauth_flows_flow_user",
    )

    # MCP connector: tokens (personal + OAuth grants), OAuth clients and codes.
    from app.services import api_token_service, oauth_service
    await api_token_service.ensure_indexes(app_db)
    await oauth_service.ensure_indexes(app_db)

    await _ensure_unique_user_email(app_db)

    logger.info("ensure_app_indexes: submission collection indexes verified/created")


# Case-insensitive comparison of users.email, shared by the unique index and
# the lookups that should use it.
EMAIL_COLLATION = {"locale": "en", "strength": 2}


async def _ensure_unique_user_email(app_db) -> None:
    """One account per email address, ignoring case.

    Case-insensitive (collation strength 2) because a lookup that ignores case
    is how login finds accounts stored before addresses were normalised; two
    rows differing only in case would make that lookup ambiguous. Partial on
    string emails so a document without one is not a duplicate of another.

    Additive and idempotent. If existing rows already collide the build fails;
    that is logged rather than raised, so startup — and every other index — is
    not held hostage to a data cleanup.
    """
    from pymongo.errors import OperationFailure

    try:
        await app_db.users.create_index(
            "email",
            unique=True,
            name="users_email_unique_ci",
            collation=EMAIL_COLLATION,
            partialFilterExpression={"email": {"$type": "string"}},
        )
    except OperationFailure as exc:
        logger.error(
            "ensure_app_indexes: could not create unique index on users.email "
            "(duplicate addresses differing only in case?): %s", exc)
