"""
The Model Context Protocol, as AdvanDEB speaks it.

A stateless server over Streamable HTTP: every JSON-RPC request arrives as a
POST to ``/api/mcp`` and is answered in the response body as
``application/json``. There are no sessions, no server-initiated messages and
no SSE stream, which the specification allows and which suits a read-only
server behind a proxy and a tunnel. It is written here rather than taken from
the ``mcp`` package because that package needs newer pydantic, anyio and
starlette than the production environment runs.

This module knows nothing of HTTP or authentication: app/api/routes/mcp.py
authenticates the request, builds an :class:`McpContext` and hands the
decoded body to :func:`handle_payload`.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any, Dict, List, Optional, Tuple, Union

from app.core.config import settings
from app.mcp.tools import McpContext, ToolError, get_tool, visible_tools

logger = logging.getLogger(__name__)

SUPPORTED_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
LATEST_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]

SERVER_NAME = "advandeb"
SERVER_TITLE = "AdvanDEB"
SERVER_VERSION = "1.0.0"

MAX_RESULT_CHARS = 60_000

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

INSTRUCTIONS = """\
AdvanDEB is a curated knowledge base for Dynamic Energy Budget (DEB) theory and \
bioenergetics: a library of scientific papers split into passages, facts machine-extracted \
from them, a catalogue of curated "stylized facts" (consensus regularities, numbered SF1, SF2, …) \
linked to the extracted facts that support or oppose them, and an NCBI/GBIF taxonomy linked to \
the papers that study each taxon.

How to use it well:
- For a scientific question, start with search_literature (passages) and search_stylized_facts; \
read more around a passage with get_passage; look a paper up with get_document.
- To weigh a claim, use get_claim_consensus or get_stylized_fact, and check which organisms the \
evidence comes from with sf_taxon_coverage.
- For "what does the library hold" questions use knowledge_base_overview, search_documents, \
taxon_subtree_stats, find_related_sources and find_coverage_gaps.
- Cite what you use: title, year and DOI (doi_url) of the source document. Prefer quoting passages \
over paraphrasing extracted facts, which are machine-extracted and can be imprecise.
- Support/oppose counts measure how much of the library speaks to a statement, not proof; \
embedding similarity measures closeness of topic, not agreement; "weakly covered" is a lead, \
not a verified absence of literature. Say so when it matters.
- Everything here is read-only. If a tool says a service is unavailable, try another route \
rather than retrying the same call many times.\
"""


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def _error(id_: Any, code: int, message: str, data: Any = None) -> Dict[str, Any]:
    err: Dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": id_, "error": err}


def _result(id_: Any, result: Dict[str, Any]) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": id_, "result": result}


def negotiate_version(requested: Any) -> str:
    return requested if requested in SUPPORTED_PROTOCOL_VERSIONS else LATEST_PROTOCOL_VERSION


def to_text(value: Any) -> str:
    if isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + "\n…[result truncated; narrow the query or lower the limit]"
    return text


# --------------------------------------------------------------------------- #
# Resources                                                                    #
# --------------------------------------------------------------------------- #

GUIDE_URI = "advandeb://guide"
OVERVIEW_URI = "advandeb://overview"

_RESOURCES = [
    {"uri": GUIDE_URI, "name": "guide", "title": "How to use the AdvanDEB knowledge base",
     "description": "What the knowledge base holds, what each tool is for, and how to cite it.",
     "mimeType": "text/markdown"},
    {"uri": OVERVIEW_URI, "name": "overview", "title": "Knowledge base overview",
     "description": "Live counts of documents, facts, stylized facts, taxa and edges, per category.",
     "mimeType": "application/json"},
]

_TEMPLATES = [
    {"uriTemplate": "advandeb://document/{document_id}", "name": "document",
     "title": "Library document", "mimeType": "application/json",
     "description": "Metadata, abstract, taxa and top extracted facts of one document."},
    {"uriTemplate": "advandeb://stylized-fact/{sf_number}", "name": "stylized-fact",
     "title": "Stylized fact", "mimeType": "application/json",
     "description": "A stylized fact with its supporting and opposing evidence."},
    {"uriTemplate": "advandeb://passage/{chunk_id}", "name": "passage",
     "title": "Passage", "mimeType": "application/json",
     "description": "A passage with its neighbours and document reference."},
]


def _guide_markdown(ctx: McpContext) -> str:
    lines = ["# AdvanDEB knowledge base", "", INSTRUCTIONS, "", "## Tools", ""]
    for tool in visible_tools(ctx):
        lines.append(f"- **{tool.name}** — {tool.description}")
    lines += ["", f"Web app: {settings.public_base_url}"]
    return "\n".join(lines)


async def _read_resource(uri: str, ctx: McpContext) -> Dict[str, Any]:
    from app.mcp import tools as t

    async def via(tool_name: str, args: Dict[str, Any]) -> str:
        tool = get_tool(tool_name, ctx)
        try:
            return to_text(await tool.handler(args, ctx))
        except ToolError as exc:
            raise RpcError(INVALID_PARAMS, str(exc), {"uri": uri})

    if uri == GUIDE_URI:
        return {"uri": uri, "mimeType": "text/markdown", "text": _guide_markdown(ctx)}
    if uri == OVERVIEW_URI:
        return {"uri": uri, "mimeType": "application/json",
                "text": to_text(await t.knowledge_base_overview({}, ctx))}
    for prefix, tool_name, key in (
        ("advandeb://document/", "get_document", "document_id"),
        ("advandeb://stylized-fact/", "get_stylized_fact", "sf_number"),
        ("advandeb://passage/", "get_passage", "chunk_id"),
    ):
        if uri.startswith(prefix) and len(uri) > len(prefix):
            return {"uri": uri, "mimeType": "application/json",
                    "text": await via(tool_name, {key: uri[len(prefix):]})}
    raise RpcError(-32002, "Resource not found", {"uri": uri})


# --------------------------------------------------------------------------- #
# Prompts                                                                      #
# --------------------------------------------------------------------------- #

_PROMPTS = {
    "evidence_review": {
        "title": "Review the evidence for a claim",
        "description": "Weigh a DEB/bioenergetics claim against the AdvanDEB library, with citations.",
        "arguments": [{"name": "claim", "description": "The claim to assess", "required": True}],
        "template": (
            "Assess this claim against the AdvanDEB knowledge base: \"{claim}\"\n\n"
            "1. Use get_claim_consensus and search_stylized_facts to find the closest stylized facts "
            "and their supporting/opposing evidence; open the most relevant with get_stylized_fact.\n"
            "2. Use search_literature to find passages that bear on the claim directly, and get_passage "
            "where you need more context.\n"
            "3. Use sf_taxon_coverage to see which organisms the evidence comes from.\n"
            "Then give a verdict (supported / mixed / contradicted / not enough evidence), the main "
            "evidence on each side with quoted passages, the taxonomic breadth, and caveats. Cite every "
            "source as title (year), DOI link."),
    },
    "literature_overview": {
        "title": "Overview of a topic in the library",
        "description": "What the AdvanDEB library holds on a topic: key papers, stylized facts, organisms, gaps.",
        "arguments": [{"name": "topic", "description": "The topic", "required": True}],
        "template": (
            "Give an overview of what the AdvanDEB library holds on: \"{topic}\".\n\n"
            "Use search_literature and search_documents for the key papers, search_stylized_facts for the "
            "relevant regularities, find_taxa_connections for the organisms studied, find_related_sources "
            "for neighbouring work and find_coverage_gaps for weakly covered aspects. Structure the answer "
            "as: main findings (with citations), stylized facts involved, organisms, open questions and "
            "gaps. Cite every source as title (year), DOI link."),
    },
    "species_evidence": {
        "title": "Evidence for a taxon",
        "description": "What the library knows about one species or group, optionally on one topic.",
        "arguments": [
            {"name": "taxon", "description": "Scientific or common name", "required": True},
            {"name": "topic", "description": "Optional topic, e.g. growth, reproduction, temperature",
             "required": False},
        ],
        "template": (
            "Summarise what the AdvanDEB library knows about {taxon}{topic_clause}.\n\n"
            "Use explore_graph_node (node_type taxon) and taxon_subtree_stats to see which papers study it, "
            "then search_literature and get_document for the content, and search_extracted_facts for "
            "reported parameter values. Cite every source as title (year), DOI link, and say clearly "
            "where the library has little or nothing."),
    },
}


def _prompt_list() -> List[Dict[str, Any]]:
    return [{"name": name, "title": p["title"], "description": p["description"],
             "arguments": p["arguments"]} for name, p in _PROMPTS.items()]


def _get_prompt(name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    prompt = _PROMPTS.get(name)
    if prompt is None:
        raise RpcError(INVALID_PARAMS, f"Unknown prompt: {name}")
    args = {k: str(v)[:1000] for k, v in (arguments or {}).items() if v is not None}
    for a in prompt["arguments"]:
        if a["required"] and not args.get(a["name"]):
            raise RpcError(INVALID_PARAMS, f"Missing required argument: {a['name']}")
    topic = args.get("topic")
    text = prompt["template"].format(
        claim=args.get("claim", ""), topic=topic or "", taxon=args.get("taxon", ""),
        topic_clause=f", with respect to {topic}" if topic else "")
    return {"description": prompt["description"],
            "messages": [{"role": "user", "content": {"type": "text", "text": text}}]}


# --------------------------------------------------------------------------- #
# Dispatch                                                                     #
# --------------------------------------------------------------------------- #

async def _call_tool(params: Dict[str, Any], ctx: McpContext) -> Dict[str, Any]:
    name = params.get("name")
    if not isinstance(name, str):
        raise RpcError(INVALID_PARAMS, "tools/call needs a tool name")
    tool = get_tool(name, ctx)
    if tool is None:
        raise RpcError(INVALID_PARAMS, f"Unknown tool: {name}")
    args = params.get("arguments") or {}
    if not isinstance(args, dict):
        raise RpcError(INVALID_PARAMS, "arguments must be an object")

    started = time.monotonic()
    error: Optional[str] = None
    try:
        value = await tool.handler(args, ctx)
        result = {"content": [{"type": "text", "text": to_text(value)}], "isError": False}
    except ToolError as exc:
        error = str(exc)
        result = {"content": [{"type": "text", "text": error}], "isError": True}
    except Exception as exc:  # a tool must never take the request down with it
        logger.exception("mcp tool %s failed", name)
        error = f"{type(exc).__name__}"
        result = {"content": [{"type": "text", "text":
                               f"{name} failed on the server ({type(exc).__name__}). "
                               "Try different arguments or another tool."}],
                  "isError": True}
    logger.info("mcp call user=%s token=%s tool=%s ms=%d error=%s",
                ctx.user.get("id"), ctx.token.get("token_hint"), name,
                int((time.monotonic() - started) * 1000), error)
    return result


async def handle_message(msg: Any, ctx: McpContext) -> Optional[Dict[str, Any]]:
    """One JSON-RPC message → its response, or None for a notification."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return _error(msg.get("id") if isinstance(msg, dict) else None,
                      INVALID_REQUEST, "Not a JSON-RPC 2.0 message")
    method = msg.get("method")
    id_ = msg.get("id")
    is_notification = "id" not in msg

    if method is None:
        # A response from the client (we never send requests): accept and ignore.
        return None
    if is_notification:
        return None
    if not isinstance(method, str):
        return _error(id_, INVALID_REQUEST, "method must be a string")
    params = msg.get("params") or {}
    if not isinstance(params, dict):
        return _error(id_, INVALID_PARAMS, "params must be an object")

    try:
        if method == "initialize":
            return _result(id_, {
                "protocolVersion": negotiate_version(params.get("protocolVersion")),
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"listChanged": False, "subscribe": False},
                    "prompts": {"listChanged": False},
                },
                "serverInfo": {
                    "name": SERVER_NAME, "title": SERVER_TITLE, "version": SERVER_VERSION,
                    "websiteUrl": settings.public_base_url,
                },
                "instructions": INSTRUCTIONS,
            })
        if method == "ping":
            return _result(id_, {})
        if method == "tools/list":
            return _result(id_, {"tools": [t.definition() for t in visible_tools(ctx)]})
        if method == "tools/call":
            return _result(id_, await _call_tool(params, ctx))
        if method == "resources/list":
            return _result(id_, {"resources": _RESOURCES})
        if method == "resources/templates/list":
            return _result(id_, {"resourceTemplates": _TEMPLATES})
        if method == "resources/read":
            uri = params.get("uri")
            if not isinstance(uri, str):
                raise RpcError(INVALID_PARAMS, "resources/read needs a uri")
            return _result(id_, {"contents": [await _read_resource(uri, ctx)]})
        if method == "prompts/list":
            return _result(id_, {"prompts": _prompt_list()})
        if method == "prompts/get":
            return _result(id_, _get_prompt(str(params.get("name") or ""), params.get("arguments") or {}))
        if method == "logging/setLevel":
            return _result(id_, {})
        if method == "completion/complete":
            return _result(id_, {"completion": {"values": [], "hasMore": False}})
        return _error(id_, METHOD_NOT_FOUND, f"Method not found: {method}")
    except RpcError as exc:
        return _error(id_, exc.code, exc.message, exc.data)
    except Exception:
        logger.exception("mcp method %s failed", method)
        return _error(id_, INTERNAL_ERROR, "Internal error")


async def handle_payload(
    payload: Union[Dict[str, Any], List[Any]], ctx: McpContext,
) -> Tuple[int, Optional[Union[Dict[str, Any], List[Dict[str, Any]]]]]:
    """A decoded POST body → (HTTP status, JSON body or None for 202)."""
    if isinstance(payload, list):
        if not payload:
            return 400, _error(None, INVALID_REQUEST, "Empty batch")
        responses = [r for r in [await handle_message(m, ctx) for m in payload] if r is not None]
        return (200, responses) if responses else (202, None)
    response = await handle_message(payload, ctx)
    return (200, response) if response is not None else (202, None)


def counts_against_rate_limit(payload: Any) -> int:
    """How many calls in a body do real work (tool calls and resource reads)."""
    msgs = payload if isinstance(payload, list) else [payload]
    return sum(1 for m in msgs if isinstance(m, dict)
               and m.get("method") in ("tools/call", "resources/read"))
