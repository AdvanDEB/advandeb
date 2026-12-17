"""
The tools the AdvanDEB MCP server offers: read-only views of the knowledge base.

Each tool reuses the service the in-app chat already calls (hybrid retrieval
on the retrieval agent, GraphExpansionService, GraphAnalyticsService, the
similarity layer, the platform docs and the workshop wikis), so a connector
user gets the same evidence the chat gets, through the same queries.

Boundaries, on purpose:

* **Read-only.** Nothing here writes to a store. Every tool is annotated
  ``readOnlyHint``.
* **No full text.** Documents come back as bibliographic metadata, abstract and
  extracted facts; passages come back a chunk (plus at most two neighbours on
  each side) at a time. The corpus includes licensed full text, which the web
  app shows passage by passage and never wholesale; the connector keeps to that.
* **The caller's own access.** The workshop-wiki tools exist only for accounts
  holding the workshop grant, and filter notes by the caller's tier exactly as
  /api/wiki does.

A handler takes the validated arguments and the request context and returns a
JSON-serialisable value; :class:`ToolError` turns into an ``isError`` result
the model can read and act on.
"""
from __future__ import annotations

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional

from app.core.config import settings

logger = logging.getLogger(__name__)

_executor = ThreadPoolExecutor(max_workers=6, thread_name_prefix="mcp-tools")

WORKSHOPS = ("2026Workshop", "2026OsijekWorkshop")
TAXON_RANKS = ["species", "genus", "family", "order", "class", "any"]
PASSAGE_CHARS = 1200        # per chunk in search results
CONTEXT_CHARS = 2500        # per chunk in get_passage


class ToolError(Exception):
    """A failure the model should see as the tool's answer (isError: true)."""


@dataclass
class McpContext:
    user: Dict[str, Any]
    token: Dict[str, Any] = field(default_factory=dict)

    @property
    def can_see_workshop(self) -> bool:
        from app.core.auth import CAP_WORKSHOP_2026
        return ("administrator" in (self.user.get("roles") or [])
                or CAP_WORKSHOP_2026 in (self.user.get("capabilities") or []))


Handler = Callable[[Dict[str, Any], McpContext], Awaitable[Any]]


@dataclass
class Tool:
    name: str
    title: str
    description: str
    input_schema: Dict[str, Any]
    handler: Handler
    visible: Callable[[McpContext], bool] = lambda ctx: True

    def definition(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": self.input_schema,
            "annotations": {
                "title": self.title,
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
        }


# --------------------------------------------------------------------------- #
# Argument helpers                                                             #
# --------------------------------------------------------------------------- #

def _str(args: Dict[str, Any], key: str, *, required: bool = False, max_len: int = 500,
         default: str = "") -> str:
    value = args.get(key, default)
    if value is None:
        value = default
    if not isinstance(value, (str, int, float)):
        raise ToolError(f"'{key}' must be a string")
    value = str(value).strip()
    if required and not value:
        raise ToolError(f"'{key}' is required")
    return value[:max_len]


def _int(args: Dict[str, Any], key: str, default: int, low: int, high: int) -> int:
    value = args.get(key, default)
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise ToolError(f"'{key}' must be an integer")
    return max(low, min(high, value))


def _float(args: Dict[str, Any], key: str, default: float, low: float, high: float) -> float:
    value = args.get(key, default)
    try:
        value = float(value)
    except (TypeError, ValueError):
        raise ToolError(f"'{key}' must be a number")
    return max(low, min(high, value))


def _enum(args: Dict[str, Any], key: str, options: List[str], default: str) -> str:
    value = args.get(key) or default
    if value not in options:
        raise ToolError(f"'{key}' must be one of: {', '.join(options)}")
    return value


async def _run(fn, *args):
    return await asyncio.get_running_loop().run_in_executor(_executor, lambda: fn(*args))


def _arango():
    from app.core.database import get_arango_db
    return get_arango_db()


def _doi_url(doi: Any) -> Optional[str]:
    doi = str(doi or "").strip()
    return f"https://doi.org/{doi}" if doi and doi.lower() != "none" else None


def _clip(text: Any, n: int) -> str:
    text = str(text or "")
    return text if len(text) <= n else text[:n].rstrip() + "…"


def _schema(properties: Dict[str, Any], required: Optional[List[str]] = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        out["required"] = required
    return out


# --------------------------------------------------------------------------- #
# Literature (chunks via the retrieval agent)                                  #
# --------------------------------------------------------------------------- #

async def search_literature(args, ctx):
    query = _str(args, "query", required=True)
    limit = _int(args, "limit", 10, 1, 25)
    from app.clients.mcp_client import MCPClient

    base = getattr(settings, "RETRIEVAL_AGENT_WS", "ws://localhost:8081")
    base = base.replace("ws://", "http://").replace("wss://", "https://")
    try:
        result = await MCPClient(base_url=base).call_tool(
            tool_name="hybrid_search", arguments={"query": query, "top_k": limit})
    except Exception as exc:
        logger.warning("mcp search_literature: retrieval failed: %s", exc)
        raise ToolError("The literature search service is not reachable right now; "
                        "try search_documents or search_stylized_facts instead.")
    passages = []
    for c in (result.get("chunks") or [])[:limit]:
        md = c.get("metadata") or {}
        passages.append({
            "chunk_id": c.get("chunk_id") or c.get("id"),
            "document_id": md.get("document_id") or c.get("document_id"),
            "title": md.get("document_title") or md.get("title"),
            "year": md.get("document_year") or md.get("year"),
            "doi": md.get("doi"),
            "doi_url": _doi_url(md.get("doi")),
            "section": md.get("section_title"),
            "citation": md.get("citation"),
            "score": round(float(c.get("rrf_score") or c.get("score") or 0.0), 4),
            "text": _clip(c.get("text"), PASSAGE_CHARS),
        })
    return {
        "query": query,
        "count": len(passages),
        "passages": passages,
        "note": "Passages are excerpts of single chunks. Use get_passage(chunk_id) for the "
                "surrounding text and get_document(document_id) for the full reference.",
    }


async def get_passage(args, ctx):
    chunk_id = _str(args, "chunk_id", required=True, max_len=200)
    window = _int(args, "window", 1, 0, 2)
    arango = _arango()

    def _fetch():
        chunk = arango.get("chunks", chunk_id)
        if not chunk:
            rows = arango.aql("FOR c IN chunks FILTER c.chunk_id == @id LIMIT 1 RETURN c", {"id": chunk_id})
            chunk = rows[0] if rows else None
        if not chunk:
            return None
        doc_id = chunk.get("document_id") or ""
        idx = int(chunk.get("chunk_index") or 0)
        neighbours = arango.aql(
            """
            FOR c IN chunks
              FILTER c.document_id == @doc AND c.chunk_index >= @lo AND c.chunk_index <= @hi
              SORT c.chunk_index ASC
              RETURN {id: c._key, chunk_index: c.chunk_index, text: c.text}
            """,
            {"doc": doc_id, "lo": max(0, idx - window), "hi": idx + window},
        ) if doc_id else []
        doc = arango.get("documents", doc_id) if doc_id else None
        return chunk, neighbours, doc

    found = await _run(_fetch)
    if found is None:
        raise ToolError(f"No passage with chunk_id '{chunk_id}'.")
    chunk, neighbours, doc = found
    doc = doc or {}
    return {
        "chunk_id": chunk.get("_key"),
        "document": {
            "document_id": chunk.get("document_id"),
            "title": doc.get("title"),
            "authors": doc.get("authors"),
            "year": doc.get("year"),
            "doi": doc.get("doi"),
            "doi_url": _doi_url(doc.get("doi")),
        },
        "passages": [
            {"chunk_id": n["id"], "chunk_index": n["chunk_index"],
             "is_requested": n["id"] == chunk.get("_key"),
             "text": _clip(n.get("text"), CONTEXT_CHARS)}
            for n in neighbours
        ] or [{"chunk_id": chunk.get("_key"), "chunk_index": chunk.get("chunk_index"),
               "is_requested": True, "text": _clip(chunk.get("text"), CONTEXT_CHARS)}],
    }


# --------------------------------------------------------------------------- #
# Documents                                                                    #
# --------------------------------------------------------------------------- #

_DOC_FIELDS = ("title", "authors", "year", "journal", "volume", "issue", "pages", "doi", "pmid",
               "abstract", "keywords", "cited_by_count", "is_retracted", "source_type",
               "processing_status", "general_domain", "num_chunks", "num_facts")


async def search_documents(args, ctx):
    query = _str(args, "query", max_len=200)
    year_from = args.get("year_from")
    year_to = args.get("year_to")
    limit = _int(args, "limit", 15, 1, 50)
    offset = _int(args, "offset", 0, 0, 100000)
    filters, bind = [], {"limit": limit, "offset": offset}
    if query:
        filters.append("(CONTAINS(LOWER(d.title), LOWER(@q)) OR CONTAINS(LOWER(d.doi), LOWER(@q))"
                       " OR CONTAINS(LOWER(d.journal), LOWER(@q)))")
        bind["q"] = query
    if year_from not in (None, ""):
        filters.append("d.year >= @yf")
        bind["yf"] = _int(args, "year_from", 0, 0, 3000)
    if year_to not in (None, ""):
        filters.append("d.year <= @yt")
        bind["yt"] = _int(args, "year_to", 3000, 0, 3000)
    where = "\n".join(f"FILTER {f}" for f in filters)
    aql = f"""
    LET matches = (FOR d IN document_meta {where} RETURN d)
    RETURN {{
      total: LENGTH(matches),
      items: (FOR d IN matches SORT d.year DESC, d._key DESC LIMIT @offset, @limit RETURN {{
        document_id: d._key, title: d.title, authors: SLICE(d.authors || [], 0, 4), year: d.year,
        journal: d.journal, doi: d.doi, processing_status: d.processing_status,
        num_facts: d.num_facts
      }})
    }}
    """
    rows = await _run(_arango().aql, aql, bind)
    out = rows[0] if rows else {"total": 0, "items": []}
    for item in out["items"]:
        item["doi_url"] = _doi_url(item.get("doi"))
    return {"query": query, "offset": offset, **out}


async def get_document(args, ctx):
    document_id = _str(args, "document_id", required=True, max_len=100)
    fact_limit = _int(args, "fact_limit", 15, 0, 50)
    arango = _arango()

    def _fetch():
        doc = arango.get("documents", document_id)
        if doc is None:
            rows = arango.aql("FOR d IN document_meta FILTER d._key == @k LIMIT 1 RETURN d",
                              {"k": document_id})
            doc = rows[0] if rows else None
        if doc is None:
            return None
        handle = f"documents/{document_id}"
        extra = arango.aql(
            """
            RETURN {
              taxa: (FOR e IN knowledge_graph FILTER e._from == @h AND e.relation_type == "studies"
                       LIMIT 20 LET t = DOCUMENT(e._to)
                       RETURN {name: t.name, rank: t.rank, common_names: SLICE(t.common_names || [], 0, 3)}),
              cites_in_kb: LENGTH(FOR e IN citations FILTER e._from == @h RETURN 1),
              cited_by_in_kb: LENGTH(FOR e IN citations FILTER e._to == @h RETURN 1),
              facts: (FOR f IN facts FILTER f.document_id == @k SORT f.confidence DESC LIMIT @n
                        RETURN {fact_id: f._key, content: f.content, page: f.page_number,
                                confidence: f.confidence})
            }
            """,
            {"h": handle, "k": document_id, "n": fact_limit},
        )
        return doc, (extra[0] if extra else {})

    found = await _run(_fetch)
    if found is None:
        raise ToolError(f"No document with id '{document_id}'.")
    doc, extra = found
    out = {"document_id": document_id}
    out.update({k: doc.get(k) for k in _DOC_FIELDS if doc.get(k) is not None})
    out["doi_url"] = _doi_url(doc.get("doi"))
    out["references_count"] = len(doc.get("references") or [])
    out.update(extra)
    if out.get("is_retracted"):
        out["warning"] = "This document is flagged as retracted."
    return out


async def search_extracted_facts(args, ctx):
    query = _str(args, "query", required=True, max_len=200)
    limit = _int(args, "limit", 20, 1, 50)
    aql = """
    FOR f IN facts
      FILTER CONTAINS(LOWER(f.content), LOWER(@q))
      SORT f.confidence DESC
      LIMIT @limit
      LET d = DOCUMENT(CONCAT("documents/", f.document_id))
      RETURN {fact_id: f._key, content: f.content, confidence: f.confidence, page: f.page_number,
              document_id: f.document_id, title: d.title, year: d.year, doi: d.doi}
    """
    rows = await _run(_arango().aql, aql, {"q": query, "limit": limit})
    return {"query": query, "count": len(rows), "facts": rows,
            "note": "Extracted facts are machine-extracted statements from single papers "
                    "(a literal substring match here); check the source before relying on one."}


# --------------------------------------------------------------------------- #
# Stylized facts and claims                                                    #
# --------------------------------------------------------------------------- #

def _expansion():
    from advandeb_kb.services.graph_expansion_service import GraphExpansionService
    return GraphExpansionService(_arango())


async def search_stylized_facts(args, ctx):
    query = _str(args, "query", required=True)
    limit = _int(args, "limit", 10, 1, 25)
    rows = await _run(_expansion().search_stylized_facts, query, limit)
    return {"query": query, "count": len(rows), "stylized_facts": rows}


async def list_stylized_facts(args, ctx):
    category = _str(args, "category", max_len=120)
    search = _str(args, "search", max_len=200)
    limit = _int(args, "limit", 25, 1, 100)
    offset = _int(args, "offset", 0, 0, 100000)
    filters, bind = [], {"limit": limit, "offset": offset}
    if category:
        filters.append("sf.category == @category")
        bind["category"] = category
    if search:
        filters.append("CONTAINS(LOWER(sf.statement), LOWER(@search))")
        bind["search"] = search
    where = "\n".join(f"FILTER {f}" for f in filters)
    aql = f"""
    LET matches = (FOR sf IN stylized_facts {where} RETURN sf)
    RETURN {{
      total: LENGTH(matches),
      items: (FOR sf IN matches SORT sf.sf_number ASC LIMIT @offset, @limit
              RETURN {{sf_number: sf.sf_number, statement: sf.statement, category: sf.category}})
    }}
    """
    rows = await _run(_arango().aql, aql, bind)
    return {"offset": offset, **(rows[0] if rows else {"total": 0, "items": []})}


async def get_stylized_fact(args, ctx):
    if args.get("sf_number") in (None, ""):
        raise ToolError("'sf_number' is required")
    sf_number = _int(args, "sf_number", 0, 0, 10**7)
    evidence = _int(args, "evidence_limit", 8, 0, 25)
    aql = """
    FOR sf IN stylized_facts
      FILTER sf.sf_number == @n
      LIMIT 1
      LET edges = (FOR e IN sf_support FILTER e._to == sf._id RETURN e)
      LET pick = (
        FOR rel IN ["supports", "opposes"]
          RETURN {
            relation: rel,
            count: LENGTH(FOR e IN edges FILTER e.relation_type == rel RETURN 1),
            sample: (
              FOR e IN edges FILTER e.relation_type == rel
                SORT e.confidence DESC LIMIT @k
                LET f = DOCUMENT(e._from)
                LET d = DOCUMENT(CONCAT("documents/", f.document_id))
                RETURN {fact_id: f._key, fact: f.content, confidence: e.confidence,
                        page: f.page_number, document_id: f.document_id,
                        title: d.title, year: d.year, doi: d.doi, is_retracted: d.is_retracted}
            )
          }
      )
      RETURN {sf_number: sf.sf_number, statement: sf.statement, category: sf.category,
              status: sf.status, support_count: pick[0].count, oppose_count: pick[1].count,
              supporting_facts: pick[0].sample, opposing_facts: pick[1].sample}
    """
    rows = await _run(_arango().aql, aql, {"n": sf_number, "k": evidence})
    if not rows:
        raise ToolError(f"No stylized fact SF{sf_number}.")
    out = rows[0]
    try:
        from app.services.expert_verdict_service import ExpertVerdictService
        verdict = await ExpertVerdictService().summary(sf_number, ctx.user)
        out["expert_verdict"] = verdict.model_dump() if hasattr(verdict, "model_dump") else verdict
    except Exception:
        logger.debug("mcp get_stylized_fact: expert verdict unavailable", exc_info=True)
    out["note"] = ("support/oppose counts are sf_support edges from machine-extracted facts; "
                   "they measure how much of the library speaks to the statement, not proof.")
    return out


async def get_claim_consensus(args, ctx):
    claim = _str(args, "claim", required=True, max_len=1000)
    rows = await _run(_expansion().claim_consensus, claim, 3, 30)
    return {"claim": claim, "count": len(rows), "consensus": rows,
            "note": "Matched to the nearest stylized facts by shared terms; each entry lists the "
                    "supporting and opposing extracted facts with their source documents."}


# --------------------------------------------------------------------------- #
# Graph analytics                                                              #
# --------------------------------------------------------------------------- #

def _analytics():
    from app.services.graph_analytics_service import GraphAnalyticsService
    return GraphAnalyticsService(_arango())


async def knowledge_base_overview(args, ctx):
    svc = _analytics()
    stats, categories = await asyncio.gather(
        _run(svc.graph_stats, True), _run(svc.sf_category_breakdown))
    return {"graph": stats, "stylized_fact_categories": categories}


async def explore_graph_node(args, ctx):
    return await _run(_analytics().explore_graph_node,
                      _str(args, "query", required=True, max_len=300),
                      _enum(args, "node_type", ["stylized_fact", "taxon", "document", "auto"], "auto"),
                      _int(args, "depth", 1, 1, 2))


async def find_taxa_connections(args, ctx):
    return await _run(_analytics().find_taxa_connections,
                      _str(args, "concept", required=True, max_len=300),
                      _enum(args, "rank", TAXON_RANKS, "species"),
                      _int(args, "limit", 15, 1, 30))


async def taxon_subtree_stats(args, ctx):
    return await _run(_analytics().taxon_subtree_stats,
                      _str(args, "group_name", required=True, max_len=200),
                      _enum(args, "rank", TAXON_RANKS[:-1], "species"),
                      _int(args, "limit", 20, 1, 50))


async def sf_taxon_coverage(args, ctx):
    return await _run(_analytics().sf_taxon_coverage,
                      _str(args, "query", required=True, max_len=300),
                      _enum(args, "rank", TAXON_RANKS, "any"),
                      _int(args, "limit", 20, 1, 50))


async def rank_stylized_facts(args, ctx):
    rows = await _run(_analytics().analyze_sf_support,
                      _str(args, "category", max_len=120),
                      _enum(args, "sort_by", ["support_count", "oppose_count", "net_support", "support_ratio"],
                            "support_count"),
                      _int(args, "limit", 10, 1, 20))
    return {"count": len(rows), "stylized_facts": rows}


async def find_contested_facts(args, ctx):
    rows = await _run(_analytics().find_contested_facts,
                      _int(args, "min_total", 8, 1, 1000),
                      _float(args, "min_opposition_ratio", 0.10, 0.0, 1.0),
                      _int(args, "limit", 10, 1, 20))
    return {"count": len(rows), "stylized_facts": rows}


async def citation_influence(args, ctx):
    rows = await _run(_analytics().citation_influence,
                      _int(args, "min_citations", 1, 0, 10000),
                      _int(args, "limit", 10, 1, 25))
    return {"count": len(rows), "documents": rows}


# --------------------------------------------------------------------------- #
# Similarity layer                                                             #
# --------------------------------------------------------------------------- #

async def find_related_sources(args, ctx):
    from app.services.similarity_chat_tools import execute_similarity_tool
    return await execute_similarity_tool("find_related_sources", {
        "query": _str(args, "query", required=True, max_len=400),
        "limit": _int(args, "limit", 8, 1, 20),
    })


async def find_coverage_gaps(args, ctx):
    from app.services.similarity_chat_tools import execute_similarity_tool
    return await execute_similarity_tool("find_coverage_gaps", {
        "topic": _str(args, "topic", max_len=400),
        "category": _str(args, "category", max_len=120),
        "limit": _int(args, "limit", 10, 1, 25),
    })


# --------------------------------------------------------------------------- #
# Platform documentation and workshop wikis                                    #
# --------------------------------------------------------------------------- #

async def search_platform_docs(args, ctx):
    from app.services.platform_docs_service import search_platform_docs as _search
    query = _str(args, "query", required=True)
    docs = _search(query, limit=_int(args, "limit", 4, 1, 10))
    return {"query": query, "count": len(docs), "sections": docs}


def _wiki_store(workshop: str):
    from app.api.routes.wiki import WORKSHOPS as WIKI_SETTINGS
    from app.services.wiki_service import get_wiki_store
    return get_wiki_store(getattr(settings, WIKI_SETTINGS[workshop]))


async def _wiki_call(fn, *args):
    from app.services.wiki_service import WikiUnavailable
    try:
        return await _run(fn, *args)
    except WikiUnavailable:
        raise ToolError("This workshop wiki has not been published on the server yet.")


def _wiki_workshop(args) -> str:
    return _enum(args, "workshop", list(WORKSHOPS), WORKSHOPS[0])


async def list_workshop_wiki_notes(args, ctx):
    workshop = _wiki_workshop(args)
    index = await _wiki_call(_wiki_store(workshop).index, ctx.user)
    notes = [{"id": n["id"], "title": n["title"], "section": n["section"], "type": n["type"],
              "tags": n.get("tags", []), "updated": n.get("updated")}
             for n in index.get("notes", [])]
    notes.sort(key=lambda n: (n["section"] or "", n["id"]))
    return {"workshop": workshop, "built": index.get("built"), "sections": index.get("sections"),
            "count": len(notes), "notes": notes}


async def search_workshop_wiki(args, ctx):
    workshop = _wiki_workshop(args)
    query = _str(args, "query", required=True, max_len=200)
    lang = _enum(args, "lang", ["en", "hr"], "en")
    hits = await _wiki_call(_wiki_store(workshop).search, ctx.user, query, lang,
                            _int(args, "limit", 15, 1, 40))
    return {"workshop": workshop, "lang": lang, "query": query, "count": len(hits), "results": hits}


async def read_workshop_wiki_note(args, ctx):
    workshop = _wiki_workshop(args)
    note_id = _str(args, "note_id", required=True, max_len=300)
    lang = _enum(args, "lang", ["en", "hr"], "en")
    note = await _wiki_call(_wiki_store(workshop).note, ctx.user, note_id)
    if note is None:
        raise ToolError(f"No note '{note_id}' in {workshop} (or not visible to this account).")
    md = note["md"].get(lang) or note["md"].get("hr" if lang == "en" else "en") or ""
    return {
        "workshop": workshop, "id": note["id"], "title": note["title"], "section": note["section"],
        "lang": lang, "en_status": note.get("en_status"), "tags": note.get("tags", []),
        "updated": note.get("updated"), "links_out": note.get("out", []), "links_in": note.get("in", []),
        "markdown": md,
    }


# --------------------------------------------------------------------------- #
# Catalogue                                                                    #
# --------------------------------------------------------------------------- #

_RANK_PROP = {"type": "string", "enum": TAXON_RANKS}
_WORKSHOP_PROP = {"type": "string", "enum": list(WORKSHOPS), "default": WORKSHOPS[0],
                  "description": "2026Workshop (November 2026) or 2026OsijekWorkshop (Osijek, December 2026)"}
_LANG_PROP = {"type": "string", "enum": ["en", "hr"], "default": "en"}


def _workshop_only(ctx: McpContext) -> bool:
    return ctx.can_see_workshop


TOOLS: List[Tool] = [
    Tool("search_literature", "Search the literature",
         "Hybrid (vector + keyword) search over the text of the papers in the AdvanDEB library — "
         "Dynamic Energy Budget theory, bioenergetics, growth, reproduction, ageing, toxicology. "
         "Returns passages with title, year, DOI, section and a chunk_id. Start here for most "
         "scientific questions; quote and cite the passages you use.",
         _schema({"query": {"type": "string", "description": "Natural-language question or topic"},
                  "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 25}},
                 ["query"]),
         search_literature),
    Tool("get_passage", "Read a passage in context",
         "Fetch one passage (by chunk_id from search_literature) together with up to two neighbouring "
         "passages on each side, plus the document reference.",
         _schema({"chunk_id": {"type": "string"},
                  "window": {"type": "integer", "default": 1, "minimum": 0, "maximum": 2,
                             "description": "Neighbouring chunks on each side"}},
                 ["chunk_id"]),
         get_passage),
    Tool("search_documents", "Search documents",
         "Find papers in the curated library by words in the title, DOI or journal, optionally by "
         "publication year. Returns bibliographic records with document_id.",
         _schema({"query": {"type": "string", "description": "Words from the title, a DOI, or a journal"},
                  "year_from": {"type": "integer"}, "year_to": {"type": "integer"},
                  "limit": {"type": "integer", "default": 15, "minimum": 1, "maximum": 50},
                  "offset": {"type": "integer", "default": 0, "minimum": 0}}),
         search_documents),
    Tool("get_document", "Get a document",
         "Bibliographic metadata, abstract, retraction flag, taxa studied, in-library citation counts "
         "and the highest-confidence extracted facts of one document (by document_id).",
         _schema({"document_id": {"type": "string"},
                  "fact_limit": {"type": "integer", "default": 15, "minimum": 0, "maximum": 50}},
                 ["document_id"]),
         get_document),
    Tool("search_extracted_facts", "Search extracted facts",
         "Literal substring search over the facts machine-extracted from individual papers "
         "(e.g. parameter values, observations). Each fact carries its source document.",
         _schema({"query": {"type": "string", "description": "Text the fact must contain"},
                  "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 50}},
                 ["query"]),
         search_extracted_facts),
    Tool("search_stylized_facts", "Search stylized facts",
         "Search the curated catalogue of DEB stylized facts — consensus statements and quantitative "
         "regularities (sf_number, statement, category).",
         _schema({"query": {"type": "string"},
                  "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 25}},
                 ["query"]),
         search_stylized_facts),
    Tool("list_stylized_facts", "List stylized facts",
         "Page through the stylized-fact catalogue, optionally by category slug or a word in the statement.",
         _schema({"category": {"type": "string"}, "search": {"type": "string"},
                  "limit": {"type": "integer", "default": 25, "minimum": 1, "maximum": 100},
                  "offset": {"type": "integer", "default": 0, "minimum": 0}}),
         list_stylized_facts),
    Tool("get_stylized_fact", "Get a stylized fact with its evidence",
         "One stylized fact by number (SF12 → 12): statement, category, counts of supporting and "
         "opposing extracted facts, the strongest examples of each with their source papers, and the "
         "aggregated expert verdict where enough experts have judged it.",
         _schema({"sf_number": {"type": "integer"},
                  "evidence_limit": {"type": "integer", "default": 8, "minimum": 0, "maximum": 25}},
                 ["sf_number"]),
         get_stylized_fact),
    Tool("get_claim_consensus", "Check a claim against the evidence",
         "For a precise scientific claim, find the closest stylized facts and list the extracted facts "
         "that support or oppose them, with sources, retraction and citation signals.",
         _schema({"claim": {"type": "string"}}, ["claim"]),
         get_claim_consensus),
    Tool("knowledge_base_overview", "Knowledge base overview",
         "Size and shape of the knowledge graph (documents, facts, stylized facts, taxa, edge counts, "
         "best-connected stylized facts) and evidence statistics per stylized-fact category.",
         _schema({}),
         knowledge_base_overview),
    Tool("explore_graph_node", "Explore a graph node",
         "Find a stylized fact, taxon or document by name/keyword and show its immediate connections: "
         "supporting/opposing facts, taxa studied, citations.",
         _schema({"query": {"type": "string"},
                  "node_type": {"type": "string", "enum": ["stylized_fact", "taxon", "document", "auto"],
                                "default": "auto"},
                  "depth": {"type": "integer", "default": 1, "minimum": 1, "maximum": 2}},
                 ["query"]),
         explore_graph_node),
    Tool("find_taxa_connections", "Taxa studied for a topic",
         "Which taxa (species, genera, …) are connected to a DEB concept or topic through the papers "
         "that study them. Slow for broad concepts (up to a minute); prefer a specific term.",
         _schema({"concept": {"type": "string"}, "rank": {**_RANK_PROP, "default": "species"},
                  "limit": {"type": "integer", "default": 15, "minimum": 1, "maximum": 30}},
                 ["concept"]),
         find_taxa_connections),
    Tool("taxon_subtree_stats", "Coverage within a taxonomic group",
         "For a genus, family, order… list the descendants at a rank that the library covers, with the "
         "number of documents studying each.",
         _schema({"group_name": {"type": "string", "description": "Scientific name, e.g. 'Gadus', 'Scombridae'"},
                  "rank": {"type": "string", "enum": TAXON_RANKS[:-1], "default": "species"},
                  "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 50}},
                 ["group_name"]),
         taxon_subtree_stats),
    Tool("sf_taxon_coverage", "Taxa behind a stylized fact",
         "For a stylized fact (matched by words of its statement), the taxa its supporting evidence "
         "comes from — is the claim backed across species or by one?",
         _schema({"query": {"type": "string"}, "rank": {**_RANK_PROP, "default": "any"},
                  "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 50}},
                 ["query"]),
         sf_taxon_coverage),
    Tool("rank_stylized_facts", "Rank stylized facts by evidence",
         "Stylized facts ranked by support count, opposition count, net support or support ratio, "
         "optionally within one category.",
         _schema({"category": {"type": "string"},
                  "sort_by": {"type": "string", "enum": ["support_count", "oppose_count", "net_support",
                                                         "support_ratio"], "default": "support_count"},
                  "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 20}}),
         rank_stylized_facts),
    Tool("find_contested_facts", "Contested stylized facts",
         "Stylized facts with the highest share of opposing evidence, with sample opposing facts.",
         _schema({"min_total": {"type": "integer", "default": 8, "minimum": 1},
                  "min_opposition_ratio": {"type": "number", "default": 0.1, "minimum": 0, "maximum": 1},
                  "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 20}}),
         find_contested_facts),
    Tool("citation_influence", "Most cited documents in the library",
         "Documents ranked by how many other library documents cite them.",
         _schema({"min_citations": {"type": "integer", "default": 1, "minimum": 0},
                  "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 25}}),
         citation_influence),
    Tool("find_related_sources", "Find related sources",
         "Library documents nearest by embedding similarity to a topic, a document title, or a "
         "stylized fact ('SF 12'), with topic clusters. Similarity means closeness of topic, not support.",
         _schema({"query": {"type": "string"},
                  "limit": {"type": "integer", "default": 8, "minimum": 1, "maximum": 20}},
                 ["query"]),
         find_related_sources),
    Tool("find_coverage_gaps", "Find weakly covered topics",
         "Stylized facts no library document comes close to (by calibrated embedding similarity), for a "
         "topic, a category, or overall. A lead for missing literature, not a verified absence.",
         _schema({"topic": {"type": "string"}, "category": {"type": "string"},
                  "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 25}}),
         find_coverage_gaps),
    Tool("search_platform_docs", "Search AdvanDEB documentation",
         "AdvanDEB's own documentation: what the platform is, how its features, roles and data work. "
         "Not scientific literature.",
         _schema({"query": {"type": "string"},
                  "limit": {"type": "integer", "default": 4, "minimum": 1, "maximum": 10}},
                 ["query"]),
         search_platform_docs),
    Tool("list_workshop_wiki_notes", "List workshop wiki notes",
         "Every note of an AdvanDEB workshop wiki that this account may read (titles, sections, tags).",
         _schema({"workshop": _WORKSHOP_PROP}),
         list_workshop_wiki_notes, _workshop_only),
    Tool("search_workshop_wiki", "Search a workshop wiki",
         "Full-text search of an AdvanDEB workshop wiki (the cleaned, bilingual notes of the workshop).",
         _schema({"query": {"type": "string"}, "workshop": _WORKSHOP_PROP, "lang": _LANG_PROP,
                  "limit": {"type": "integer", "default": 15, "minimum": 1, "maximum": 40}},
                 ["query"]),
         search_workshop_wiki, _workshop_only),
    Tool("read_workshop_wiki_note", "Read a workshop wiki note",
         "The full Markdown of one workshop wiki note (by id from list/search), in English or Croatian.",
         _schema({"note_id": {"type": "string"}, "workshop": _WORKSHOP_PROP, "lang": _LANG_PROP},
                 ["note_id"]),
         read_workshop_wiki_note, _workshop_only),
]

TOOLS_BY_NAME: Dict[str, Tool] = {t.name: t for t in TOOLS}


def visible_tools(ctx: McpContext) -> List[Tool]:
    return [t for t in TOOLS if t.visible(ctx)]


def get_tool(name: str, ctx: McpContext) -> Optional[Tool]:
    tool = TOOLS_BY_NAME.get(name)
    return tool if tool is not None and tool.visible(ctx) else None
