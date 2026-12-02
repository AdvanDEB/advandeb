"""
RetrievalAgent — semantic and hybrid search agent (port 8081).

Tools exposed via MCP:
    semantic_search      — pure vector similarity search
    hybrid_search        — vector + keyword + RRF
    find_similar_chunks  — find chunks similar to a given chunk
    embed_query          — return the embedding vector for a query string
  only with RETRIEVAL_HIERARCHICAL=true and a loadable index (default: off):
    search_within        — best passages inside one document or one section
    document_outline     — the sections of a document

With the hierarchy on, hybrid_search fuses the flat result with the
cluster > document > section > chunk index (HierarchicalRetrievalService) and
every library hit names its section (metadata.section_title, .citation).

Run as standalone process:
    python -m advandeb_kb.agents.retrieval_agent
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

# Load .env so settings are populated when running under systemd
try:
    from dotenv import load_dotenv as _load_dotenv
    _load_dotenv(Path(__file__).resolve().parents[4] / "app" / "backend" / ".env")
except Exception:
    pass

from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import MongoClient

from advandeb_kb.agents.base_agent import BaseAgent
from advandeb_kb.config.settings import settings
from advandeb_kb.database.arango_client import ArangoDatabase
from advandeb_kb.services.cache_service import CacheService
from advandeb_kb.services.chromadb_service import ChromaDBService
from advandeb_kb.services.embedding_service import EmbeddingService
from advandeb_kb.services.hierarchical_retrieval_service import (
    HierarchicalRetrievalService,
    load_index_from_settings,
)
from advandeb_kb.services.hybrid_retrieval_service import DOMAINS, HybridRetrievalService

logger = logging.getLogger(__name__)

AGENT_PORT = 8081

DOMAIN_FILTER_SCHEMA = {
    "type": "string",
    "enum": list(DOMAINS),
    "description": (
        "Restrict the corpus: 'deb' = full-text DEB literature library, "
        "'reproduction' = OpenAlex abstracts on reproduction. Omit to search both."
    ),
}


class RetrievalAgent(BaseAgent):
    """
    Agent specialized in semantic and hybrid document chunk retrieval.

    Combines:
      - EmbeddingService (sentence-transformers)
      - ChromaDBService (embedded vector store)
      - HybridRetrievalService (vector + keyword + RRF)
    """

    def __init__(self, port: int = AGENT_PORT, host: str = "localhost"):
        super().__init__(name="retrieval_agent", port=port, host=host)
        self._embedding_svc: Optional[EmbeddingService] = None
        self._chroma_svc: Optional[ChromaDBService] = None
        self._retrieval_svc: Optional[HybridRetrievalService] = None
        self._hier_svc: Optional[HierarchicalRetrievalService] = None
        self._mongo_client: Optional[MongoClient] = None
        self._arango: Optional[ArangoDatabase] = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def initialize(self) -> None:
        """Load embedding model and connect to ChromaDB and MongoDB."""
        import asyncio
        loop = asyncio.get_running_loop()

        # Load embedding model in thread pool (blocking)
        self._embedding_svc = EmbeddingService()
        await loop.run_in_executor(None, self._embedding_svc._load)

        self._chroma_svc = ChromaDBService()
        self._chroma_svc._ensure_connected()

        # Keyword search: BM25 over the ArangoSearch view on Arango `chunks`
        # (the same corpus the vector arm searches). MongoDB $text over the
        # legacy chunks collection stays as the fallback until the view exists.
        try:
            self._arango = ArangoDatabase()
            self._arango.connect()
        except Exception as exc:
            logger.warning("RetrievalAgent: ArangoDB unavailable for keyword search: %s", exc)
            self._arango = None
        self._mongo_client = MongoClient(settings.MONGODB_URI)
        mongo_db = self._mongo_client[settings.KB_DB_NAME]

        cache = CacheService(
            redis_url=settings.REDIS_URL if settings.REDIS_URL else None,
        )

        self._retrieval_svc = HybridRetrievalService(
            embedding_svc=self._embedding_svc,
            chromadb_svc=self._chroma_svc,
            cache=cache,
            arango_db=self._arango,
            mongo_db=mongo_db,
        )

        self._hier_svc = self._load_hierarchy()

        logger.info(
            "RetrievalAgent initialized — model=%s chromadb_count=%d hierarchical=%s",
            self._embedding_svc.model_name,
            self._chroma_svc.count(),
            f"{self._hier_svc.mode} (diversify={self._hier_svc.diversify})" if self._hier_svc else "off",
        )

    def _load_hierarchy(self) -> Optional[HierarchicalRetrievalService]:
        """The hierarchical service when RETRIEVAL_HIERARCHICAL is on and its index loads; else None (flat)."""
        index = load_index_from_settings()
        if index is None:
            return None
        try:
            return HierarchicalRetrievalService(
                self._retrieval_svc,
                index,
                mode=settings.RETRIEVAL_HIERARCHY_MODE,
                diversify=settings.RETRIEVAL_HIERARCHY_DIVERSIFY,
            )
        except ValueError as exc:
            logger.warning("RetrievalAgent: hierarchical retrieval disabled: %s", exc)
            return None

    def register_tools(self) -> None:
        self.server.register_tool(
            name="semantic_search",
            handler=self._semantic_search,
            description=(
                "Search the knowledge base by embedding similarity alone (no keyword "
                "matching). Returns the most similar text chunks for a given query."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Natural language search query"},
                    "top_k": {"type": "integer", "default": 10, "description": "Number of results"},
                    "domain_filter": DOMAIN_FILTER_SCHEMA,
                },
                "required": ["query"],
            },
        )
        self.server.register_tool(
            name="hybrid_search",
            handler=self._hybrid_search,
            description=(
                "Hybrid search combining vector similarity and keyword matching "
                "with Reciprocal Rank Fusion. Optionally applies LLM reranking."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Natural language search query"},
                    "top_k": {"type": "integer", "default": 10},
                    "domain_filter": DOMAIN_FILTER_SCHEMA,
                    "use_reranking": {"type": "boolean", "default": False},
                },
                "required": ["query"],
            },
        )
        if self._hier_svc is not None:
            self.server.register_tool(
                name="search_within",
                handler=self._search_within,
                description=(
                    "Search inside ONE document or ONE section of the full-text library: "
                    "the passages of that scope most similar to the query. Give document_id "
                    "(from a previous hit) or section_key (metadata.section_key of a hit, or "
                    "from document_outline)."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Natural language search query"},
                        "document_id": {"type": "string", "description": "Document to search in"},
                        "section_key": {"type": "string", "description": "Section to search in"},
                        "top_k": {"type": "integer", "default": 10},
                    },
                    "required": ["query"],
                },
            )
            self.server.register_tool(
                name="document_outline",
                handler=self._document_outline,
                description="List the sections (title, kind, number of chunks) of a full-text library document.",
                input_schema={
                    "type": "object",
                    "properties": {"document_id": {"type": "string"}},
                    "required": ["document_id"],
                },
            )
        self.server.register_tool(
            name="find_similar_chunks",
            handler=self._find_similar_chunks,
            description="Find chunks similar to a given chunk ID.",
            input_schema={
                "type": "object",
                "properties": {
                    "chunk_id": {"type": "string", "description": "Source chunk ID"},
                    "top_k": {"type": "integer", "default": 5},
                },
                "required": ["chunk_id"],
            },
        )
        self.server.register_tool(
            name="embed_query",
            handler=self._embed_query,
            description="Return the embedding vector for a query string.",
            input_schema={
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                },
                "required": ["text"],
            },
        )

    # ------------------------------------------------------------------
    # Tool implementations (async)
    # ------------------------------------------------------------------

    async def _semantic_search(
        self,
        query: str,
        top_k: int = 10,
        domain_filter: Optional[str] = None,
    ) -> dict:
        try:
            results = await self._retrieval_svc.vector_search(
                query=query,
                top_k=top_k,
                domain_filter=domain_filter,
            )
        except ValueError as exc:
            return {"query": query, "error": str(exc), "count": 0, "chunks": []}
        return {
            "query": query,
            "count": len(results),
            "chunks": [r.to_dict() for r in results],
        }

    async def _hybrid_search(
        self,
        query: str,
        top_k: int = 10,
        domain_filter: Optional[str] = None,
        use_reranking: bool = False,
    ) -> dict:
        svc = self._hier_svc or self._retrieval_svc
        try:
            results = await svc.retrieve(
                query=query,
                top_k=top_k,
                domain_filter=domain_filter,
                use_reranking=use_reranking,
            )
        except ValueError as exc:
            return {"query": query, "error": str(exc), "count": 0, "chunks": []}
        out = {
            "query": query,
            "count": len(results),
            "chunks": [r.to_dict() for r in results],
            "reranked": use_reranking,
        }
        if self._hier_svc is not None:
            out["hierarchical"] = self._hier_svc.mode
        return out

    async def _search_within(
        self,
        query: str,
        document_id: Optional[str] = None,
        section_key: Optional[str] = None,
        top_k: int = 10,
    ) -> dict:
        scope = {"document_id": document_id, "section_key": section_key}
        if self._hier_svc is None:
            return {"query": query, **scope, "error": "hierarchical retrieval is not enabled", "count": 0, "chunks": []}
        try:
            results = await self._hier_svc.search_within(
                query, document_id=document_id, section_key=section_key, top_k=top_k)
        except (KeyError, ValueError) as exc:
            return {"query": query, **scope, "error": str(exc.args[0] if exc.args else exc), "count": 0, "chunks": []}
        return {"query": query, **scope, "count": len(results), "chunks": [r.to_dict() for r in results]}

    async def _document_outline(self, document_id: str) -> dict:
        if self._hier_svc is None:
            return {"document_id": document_id, "error": "hierarchical retrieval is not enabled", "sections": []}
        try:
            sections = self._hier_svc.outline(document_id)
        except KeyError as exc:
            return {"document_id": document_id, "error": str(exc.args[0]), "sections": []}
        return {"document_id": document_id, "count": len(sections), "sections": sections}

    async def _find_similar_chunks(
        self, chunk_id: str, top_k: int = 5
    ) -> dict:
        # Fetch the source chunk embedding then search for neighbours
        source = self._chroma_svc.get_chunk(chunk_id)
        if not source:
            return {"error": f"Chunk not found: {chunk_id}", "chunks": []}

        import asyncio
        loop = asyncio.get_running_loop()
        query_vec = await loop.run_in_executor(
            None, self._embedding_svc.embed_text, source["text"]
        )
        hits = await loop.run_in_executor(
            None, lambda: self._chroma_svc.search(query_vec, n_results=top_k + 1)
        )
        # Exclude the source chunk itself
        similar = [h for h in hits if h["id"] != chunk_id][:top_k]
        return {"source_chunk_id": chunk_id, "count": len(similar), "chunks": similar}

    async def _embed_query(self, text: str) -> dict:
        import asyncio
        loop = asyncio.get_running_loop()
        vec = await loop.run_in_executor(None, self._embedding_svc.embed_text, text)
        return {"text": text, "dimension": len(vec), "embedding": vec}


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import logging
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    agent = RetrievalAgent()
    agent.run()
