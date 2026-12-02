"""
Chat tools over the similarity layer: related sources and coverage gaps.

Two tools the agentic chat loop (app/services/byok_chat_service.py) can call:

    find_related_sources   library documents nearest to a topic, a document
                           (by title or id) or a stylized fact ("SF 12")
    find_coverage_gaps     stylized facts on a topic (or in a category, or
                           overall) that no library document comes close to

They are offered to the model only while a similarity run is persisted
(``available_similarity_tools``), and executing one never raises: a missing
index, a missing database or a failed query all come back as a result the
model can read and relay ("not built"), so a chat turn cannot fail on them.

The results are pointers at document level, not passages, so they are not
registered as citable evidence; the rendered text tells the model to fetch
passages with search_knowledge_base before citing a document.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List

from app.services.kb_similarity_service import NOT_BUILT_MESSAGE, get_similarity_service

logger = logging.getLogger(__name__)

SIMILARITY_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "find_related_sources",
        "description": (
            "Find library documents related to a topic, to a specific document, or to a stylized fact, "
            "ranked by embedding similarity. Use it for 'find related sources / similar papers / what else "
            "is there on X' questions. Give a free-text topic, a document title, or a stylized-fact "
            "reference such as 'SF 12'. Returns titles with similarity scores and topic clusters — "
            "document-level pointers, not passages: similarity means closeness of topic, not support."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "A topic in plain words, a document title, or 'SF <number>'",
                },
                "limit": {
                    "type": "integer",
                    "description": "Number of related documents to return (default 8, max 20)",
                    "default": 8,
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "find_coverage_gaps",
        "description": (
            "Find weakly covered topics: stylized facts for which no library document reaches the "
            "calibrated similarity threshold. Use it for 'what is weakly covered / missing / "
            "under-represented about X' questions. Give a topic to look at the stylized facts nearest to "
            "it, or a category, or neither for the weakest overall. Each row comes with the numbers behind "
            "it. 'Weakly covered' means no close library document by embedding similarity, not a verified "
            "absence of literature — say so when you report it."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "topic": {
                    "type": "string",
                    "description": "Topic in plain words; leave empty for the weakest stylized facts overall",
                },
                "category": {
                    "type": "string",
                    "description": "Optional stylized-fact category slug to restrict to",
                },
                "limit": {
                    "type": "integer",
                    "description": "Number of stylized facts to return (default 10, max 25)",
                    "default": 10,
                },
            },
        },
    },
]

SIMILARITY_TOOL_NAMES = frozenset(t["name"] for t in SIMILARITY_TOOLS)


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


async def available_similarity_tools() -> List[Dict[str, Any]]:
    """The tool definitions while a similarity run is persisted, else nothing."""
    try:
        service = get_similarity_service()
        run = await asyncio.get_running_loop().run_in_executor(None, service.current_run)
    except Exception:
        logger.debug("similarity tools unavailable", exc_info=True)
        return []
    return list(SIMILARITY_TOOLS) if run is not None else []


async def execute_similarity_tool(tool_name: str, tool_input: Dict[str, Any]) -> Dict[str, Any]:
    """Run one of the tools. Never raises; an unusable index is a readable result."""
    tool_input = tool_input or {}
    try:
        service = get_similarity_service()
        loop = asyncio.get_running_loop()
        if tool_name == "find_related_sources":
            return await loop.run_in_executor(
                None, service.find_related_sources,
                str(tool_input.get("query") or ""), _int(tool_input.get("limit"), 8))
        if tool_name == "find_coverage_gaps":
            return await loop.run_in_executor(
                None, service.weakly_covered,
                str(tool_input.get("topic") or ""), str(tool_input.get("category") or ""),
                _int(tool_input.get("limit"), 10))
    except Exception as exc:
        logger.warning("similarity tool %s failed: %s", tool_name, exc)
        return {"built": False, "unavailable": True,
                "message": "The similarity index could not be read just now, so this lookup is unavailable."}
    return {"error": f"Unknown tool: {tool_name}"}


def _doc_line(d: Dict[str, Any]) -> str:
    authors = d.get("authors") or []
    who = ", ".join(authors[:2]) + (" et al." if len(authors) > 2 else "")
    ref = " ".join(x for x in (who, f"({d['year']})" if d.get("year") else "") if x)
    bits = [f"\"{str(d.get('title') or 'untitled')[:160]}\""]
    if ref:
        bits.append(ref)
    if d.get("score") is not None:
        bits.append(f"similarity {d['score']:.2f}")
    elif d.get("matched_words"):
        bits.append(f"{d['matched_words']} shared title word(s)")
    if d.get("cluster_title"):
        bits.append(f"cluster: {d['cluster_title']}")
    return "  - " + " — ".join(bits)


def _gap_line(r: Dict[str, Any]) -> str:
    best, near = r.get("best_doc_sim"), r.get("topic_similarity")
    parts = [
        f"closeness to the topic: {near:.2f}" if isinstance(near, (int, float)) else None,
        f"documents above threshold: {r.get('n_docs', 0)}",
        f"best document similarity: {best:.2f}" if isinstance(best, (int, float)) else None,
        f"similar extracted facts: {r.get('n_similar_facts', 0)}",
        f"sf_support edges: {r.get('n_support', 0)}",
    ]
    head = f"  - SF{r.get('sf_number', '?')} [{r.get('category') or '?'}] {str(r.get('statement') or '')[:220]}"
    line = head + "\n      " + "; ".join(p for p in parts if p)
    if r.get("best_doc_title"):
        line += f"\n      closest document: \"{str(r['best_doc_title'])[:140]}\""
    return line


def similarity_tool_result_to_text(tool_name: str, result: Dict[str, Any]) -> str:
    """Render a tool result for the model."""
    if result.get("error"):
        return str(result["error"])
    if not result.get("built", True):
        return str(result.get("message") or NOT_BUILT_MESSAGE)

    if tool_name == "find_related_sources":
        mode = result.get("mode")
        items = result.get("items") or []
        if mode == "stylized_fact":
            sf = result.get("stylized_fact") or {}
            lines = [f"Documents nearest to stylized fact SF{sf.get('sf_number', '?')}: "
                     f"\"{str(sf.get('statement') or '')[:240]}\""]
        elif mode == "document":
            lines = [f"Documents nearest to \"{str((result.get('document') or {}).get('title') or '')[:200]}\":"]
        elif mode == "title_words":
            lines = [str(result.get("message") or "")]
        else:
            lines = [f"Library documents nearest to \"{result.get('query', '')}\":"]
        if not items:
            lines.append("  (none found)")
        lines.extend(_doc_line(d) for d in items)
        if mode == "stylized_fact":
            cov = result.get("coverage") or {}
            if cov:
                lines.append(
                    f"Coverage of this stylized fact: {cov.get('n_docs', 0)} library document(s) with a passage "
                    f"at or above the similarity threshold {result.get('doc_threshold')}; "
                    f"{cov.get('n_similar_facts', 0)} similar extracted fact(s).")
            facts = [f for f in (result.get("facts") or []) if f.get("above_threshold")][:3]
            if facts:
                lines.append("Closest extracted facts:")
                lines.extend(f"  - {str(f.get('text') or '')[:200]} (similarity {f['score']:.2f}; "
                             f"from \"{str(f.get('document_title') or '?')[:100]}\")" for f in facts)
        if mode == "text" and items and max(d.get("score") or 0 for d in items) < 0.4:
            lines.append("Note: even the closest document is a weak match (similarity below 0.40); "
                         "the library may hold little on this topic.")
        lines.append("Similarity is an embedding cosine: closeness of topic and wording, not agreement. These are "
                     "document-level pointers; use search_knowledge_base to retrieve passages before citing one.")
        return "\n".join(lines)

    if tool_name == "find_coverage_gaps":
        items = result.get("items") or []
        threshold = result.get("doc_threshold")
        if result.get("mode") == "weakest":
            summary = result.get("summary") or {}
            lines = [f"Weakest-covered stylized facts (no library document at or above similarity {threshold}); "
                     f"{result.get('total', len(items))} such facts"
                     + (f" of {summary['stylized_facts']} in the catalogue." if summary.get("stylized_facts") else ".")]
        else:
            lines = [f"Of the {result.get('considered', 0)} stylized facts nearest to \"{result.get('topic', '')}\", "
                     f"{result.get('without_document', 0)} have no library document at or above similarity "
                     f"{threshold}."]
            if result.get("mode") == "statement_words":
                lines.append("(Matched by shared words in the statement; free-text similarity is not enabled.)")
        if not items:
            lines.append("  (no weakly covered stylized facts found for this request)")
        lines.extend(_gap_line(r) for r in items)
        covered = result.get("covered_examples") or []
        if covered:
            lines.append("For contrast, nearby stylized facts that are covered:")
            lines.extend(f"  - SF{r.get('sf_number', '?')} {str(r.get('statement') or '')[:160]} "
                         f"({r.get('n_docs', 0)} document(s) above threshold)" for r in covered)
        lines.append("Caveat: 'weakly covered' means no library document is close enough by embedding similarity "
                     "(a threshold calibrated on a small judged set). It is a lead, not a verified absence of "
                     "literature; some catalogue statements are off-topic for this library.")
        return "\n".join(lines)

    return str(result)[:1000]
