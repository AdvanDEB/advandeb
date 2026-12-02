"""
Read side of the knowledge-base similarity layer.

The numbers are computed offline by knowledge-builder/scripts/build_similarity_index.py
(``build``) and written to ArangoDB by its ``persist`` step:

    similarity_runs       one record per persisted run; the newest is "current"
    similar_to            edges element -> element with ``score`` (cosine) and ``rank``
    clusters              one vertex per cluster, with a keyword label and a title
    in_cluster            edges element -> cluster
    similarity_coverage   one row per stylized fact and one per category

This service only reads. It answers from those collections, and takes titles
and statements from the knowledge base itself (``documents``,
``stylized_facts``, ``facts``) so that what a reader sees is the current
record, not a copy frozen at build time.

Two database handles, because the similarity collections may live in another
database than the corpus (``SIMILARITY_ARANGO_DB_NAME``; a scratch database
while a run is being reviewed). In the default configuration both are the
knowledge base.

"Not built" is an ordinary answer, not an error: every method returns
``{"built": False, "message": ...}`` when the collections or a run record are
missing, so the page and the chat tool can say so instead of failing.

What the numbers mean, and do not mean
--------------------------------------
* ``score`` is the cosine of sentence-embedding vectors (the run's ``model``).
  It measures closeness of topic and wording, not agreement or evidence.
* A document's vector is built from its title, abstract and the mean of its
  passages. ``similar_to`` scores between a stylized fact and a document use
  that vector.
* The coverage table instead counts, per stylized fact, the library documents
  whose *best single passage* reaches ``doc_threshold``. That threshold was
  calibrated on a small judged query set (F1-optimal; precision and recall
  both below one third there), so "no document above the threshold" is a
  lead for a curator, not a verified gap in the literature.
* The stylized-fact catalogue contains off-topic statements, and curated
  ``sf_support`` edges agree only weakly with embedding coverage.

All methods are synchronous; call them through ``run_in_executor``.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

logger = logging.getLogger(__name__)

RUNS = "similarity_runs"
EDGES = "similar_to"
CLUSTERS = "clusters"
MEMBERSHIP = "in_cluster"
COVERAGE = "similarity_coverage"
REQUIRED_COLLECTIONS = (RUNS, EDGES, CLUSTERS, MEMBERSHIP)

LEVELS = ("document", "stylized_fact")
LEVEL_COLLECTIONS = {"document": "documents", "stylized_fact": "stylized_facts", "fact": "facts"}

#: Hard ceilings, whatever a caller asks for.
MAX_RELATED = 50
MAX_PAGE = 200
MAX_QUERY_CHARS = 500

NOT_BUILT_MESSAGE = (
    "The similarity index has not been built for this knowledge base yet, so related sources, "
    "clusters and coverage gaps are not available."
)

COVERAGE_DEFINITION = (
    "A stylized fact is listed as weakly covered when at most the given number of library documents "
    "have a passage whose embedding cosine to the statement reaches the calibrated threshold. "
    "It means no library document is close enough by that measure; it is not a verified absence of literature."
)

DEFAULT_CAVEATS = (
    "Similarity is the cosine of sentence-embedding vectors; it measures closeness of wording and topic, "
    "not agreement, evidence or correctness.",
    "The coverage threshold was calibrated on a small set of judged queries. A stylized fact with no document "
    "above it has no library document close enough by that measure; this is not a verified absence of literature.",
    "The stylized-fact catalogue contains some off-topic statements; those appear as uncovered because the "
    "library is not about them.",
    "Curated sf_support edges and embedding coverage agree only weakly; a fact can have support edges and no "
    "document above the threshold, and the reverse.",
)

_CACHE_SECONDS = 60.0
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_SF_REF_RE = re.compile(r"^\s*(?:sf|stylized\s+fact)?\s*#?\s*(\d{1,6})\s*$", re.IGNORECASE)
_WORD_RE = re.compile(r"[a-z0-9]{3,}")

EmbedFn = Callable[[Sequence[str]], Any]


def _clean(value: Any) -> Any:
    return _HTML_TAG_RE.sub("", value) if isinstance(value, str) else value


def _clamp(value: Any, low: int, high: int, default: int) -> int:
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return default


def not_built(message: str = NOT_BUILT_MESSAGE, **extra: Any) -> Dict[str, Any]:
    return {"built": False, "message": message, **extra}


class KBSimilarityService:
    """Related sources, clusters and coverage gaps from the persisted similarity run."""

    def __init__(self, sim_db, kb_db=None, *, run_dir: Optional[str] = None,
                 embed_fn: Optional[EmbedFn] = None, cache_seconds: float = _CACHE_SECONDS):
        self.sim_db = sim_db                    # ArangoDatabase wrapper holding the similarity collections
        self.kb_db = kb_db if kb_db is not None else sim_db   # the corpus: titles and statements
        self.run_dir = Path(run_dir).expanduser() if run_dir else None
        self._embed_fn = embed_fn
        self._cache_seconds = cache_seconds
        self._lock = threading.Lock()
        self._run: Optional[Dict[str, Any]] = None
        self._run_checked = 0.0
        self._elements: Dict[str, Dict[str, Any]] = {}     # "<run>|<level>" -> {"at": t, "rows": {...}}
        self._index = None                                  # SimilarityIndex over run_dir, opened lazily
        self._index_run: Optional[str] = None

    # ------------------------------------------------------------------ run

    def _has_collections(self, names: Sequence[str]) -> bool:
        try:
            return all(self.sim_db.db.has_collection(name) for name in names)
        except Exception as exc:
            # A configured database that does not exist is "not built", not an
            # outage. Anything else (the server is down) is the caller's to see.
            if getattr(exc, "error_code", None) == 1228 or getattr(exc, "http_code", None) == 404:
                return False
            raise

    def current_run(self, refresh: bool = False) -> Optional[Dict[str, Any]]:
        """The newest persisted run, or None when nothing has been persisted."""
        now = time.monotonic()
        with self._lock:
            if not refresh and self._run_checked and now - self._run_checked < self._cache_seconds:
                return self._run
        run = None
        if self._has_collections(REQUIRED_COLLECTIONS):
            rows = self.sim_db.aql(
                f"FOR r IN {RUNS} SORT r.created_at DESC, r._key DESC LIMIT 1 RETURN r", {})
            run = rows[0] if rows else None
        with self._lock:
            self._run, self._run_checked = run, now
        return run

    def _run_public(self, run: Dict[str, Any]) -> Dict[str, Any]:
        counts = run.get("counts") or {}
        return {
            "run_id": run.get("run_id"),
            "created_at": run.get("created_at"),
            "persisted_at": run.get("persisted_at"),
            "model": run.get("model"),
            "metric": run.get("metric") or "cosine",
            "neighbours_stored": run.get("k"),
            "counts": {k: counts.get(k) for k in ("document", "chunk", "stylized_fact", "fact")
                       if counts.get(k) is not None},
            "doc_threshold": run.get("doc_threshold"),
            "fact_threshold": run.get("fact_threshold"),
            "coverage": run.get("coverage"),
            "levels": run.get("levels") or list(LEVELS),
        }

    def status(self) -> Dict[str, Any]:
        run = self.current_run()
        if run is None:
            return not_built()
        return {
            "built": True,
            "run": self._run_public(run),
            "caveats": list(run.get("caveats") or DEFAULT_CAVEATS),
            "coverage_available": self._has_collections((COVERAGE,)),
            "free_text_search": self._vectors_available(run),
        }

    # ------------------------------------------------------------ elements

    def _fetch_meta(self, level: str, keys: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        """Current title/statement of elements, from the knowledge base."""
        keys = [k for k in dict.fromkeys(keys) if k]
        if not keys:
            return {}
        if level == "document":
            ret = ("{id: d._key, title: d.title, year: d.year, doi: d.doi, journal: d.journal, "
                   "authors: d.authors, source_type: d.source_type, status: d.processing_status}")
        elif level == "stylized_fact":
            ret = "{id: d._key, sf_number: d.sf_number, statement: d.statement, category: d.category}"
        elif level == "fact":
            ret = "{id: d._key, text: d.content, document_id: d.document_id}"
        else:
            raise ValueError(f"unknown level {level!r}")
        rows = self.kb_db.aql(
            f"FOR k IN @keys LET d = DOCUMENT(@col, k) FILTER d != null RETURN {ret}",
            {"keys": keys, "col": LEVEL_COLLECTIONS[level]})
        out: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            if "title" in r:
                r["title"] = _clean(r["title"])
                authors = r.get("authors")
                r["authors"] = [str(a) for a in authors[:6]] if isinstance(authors, list) else []
            out[r["id"]] = r
        return out

    def _level_elements(self, run: Dict[str, Any], level: str) -> Dict[str, Dict[str, Any]]:
        """Every clustered element of a level: id -> metadata + cluster. Cached per run."""
        key = f"{run['run_id']}|{level}"
        now = time.monotonic()
        with self._lock:
            hit = self._elements.get(key)
            if hit and now - hit["at"] < max(self._cache_seconds, 300.0):
                return hit["rows"]
        membership = self.sim_db.aql(
            f"FOR m IN {MEMBERSHIP} FILTER m.run_id == @run AND m.level == @level "
            "RETURN [PARSE_IDENTIFIER(m._from).key, PARSE_IDENTIFIER(m._to).key]",
            {"run": run["run_id"], "level": level})
        cluster_no = {c["_key"]: c for c in self._cluster_rows(run, level)}
        meta = self._fetch_meta(level, [m[0] for m in membership])
        rows: Dict[str, Dict[str, Any]] = {}
        for eid, ckey in membership:
            m = meta.get(eid)
            if m is None or m.get("status") == "excluded":
                continue            # removed from the corpus since the run: not offered
            c = cluster_no.get(ckey) or {}
            m.pop("status", None)
            rows[eid] = {**m, "cluster": c.get("cluster"), "cluster_title": c.get("title")}
        with self._lock:
            self._elements = {k: v for k, v in self._elements.items() if k.startswith(f"{run['run_id']}|")}
            self._elements[key] = {"at": now, "rows": rows}
        return rows

    def _cluster_rows(self, run: Dict[str, Any], level: str) -> List[Dict[str, Any]]:
        return self.sim_db.aql(
            f"FOR c IN {CLUSTERS} FILTER c.run_id == @run AND c.level == @level SORT c.cluster RETURN c",
            {"run": run["run_id"], "level": level})

    @staticmethod
    def _text_of(row: Dict[str, Any]) -> str:
        return str(row.get("title") or row.get("statement") or row.get("text") or "")

    # ------------------------------------------------------------ clusters

    def clusters(self, level: str = "document") -> Dict[str, Any]:
        run = self.current_run()
        if run is None:
            return not_built(items=[], total=0)
        if level not in LEVELS:
            raise ValueError(f"level must be one of {LEVELS}")
        items = []
        cluster_rows = self._cluster_rows(run, level)
        for c in cluster_rows:
            ids, titles = c.get("central_members") or [], c.get("central_titles") or []
            item = {
                "level": level, "cluster": c.get("cluster"),
                "title": c.get("title") or f"Cluster {c.get('cluster')}",
                "label": c.get("label") or [], "size": c.get("size"),
                "cohesion": c.get("cohesion"), "nearest_cluster": c.get("nearest_cluster"),
                "nearest_centroid_sim": c.get("nearest_centroid_sim"),
                "external_edge_share": c.get("external_edge_share"),
                "central_members": [{"id": i, "title": _clean(titles[n]) if n < len(titles) else None}
                                    for n, i in enumerate(ids)],
            }
            for f in ("n_sf_with_a_document_here", "n_sf_best_document_here", "sf_document_pairs_above_threshold"):
                if c.get(f) is not None:
                    item[f] = c[f]
            items.append(item)
        return {"built": True, "run_id": run["run_id"], "level": level, "items": items, "total": len(items),
                "method": cluster_rows[0].get("method") if cluster_rows else None,
                "note": "Clusters are communities of the nearest-neighbour graph; titles are the most "
                        "distinctive terms of each cluster, chosen automatically."}

    def cluster_members(self, level: str, cluster: int, *, search: str = "", skip: int = 0,
                        limit: int = 50) -> Optional[Dict[str, Any]]:
        """Members of one cluster, by title. None when the cluster does not exist."""
        run = self.current_run()
        if run is None:
            return not_built(items=[], total=0)
        if level not in LEVELS:
            raise ValueError(f"level must be one of {LEVELS}")
        if not any(c.get("cluster") == cluster for c in self._cluster_rows(run, level)):
            return None
        rows = [r for r in self._level_elements(run, level).values() if r.get("cluster") == cluster]
        return self._page(run, level, rows, search, skip, limit, extra={"cluster": cluster})

    def elements(self, level: str = "document", *, search: str = "", skip: int = 0,
                 limit: int = 50) -> Dict[str, Any]:
        """Elements that have neighbours in the index (what "related" can be asked for)."""
        run = self.current_run()
        if run is None:
            return not_built(items=[], total=0)
        if level not in LEVELS:
            raise ValueError(f"level must be one of {LEVELS}")
        return self._page(run, level, list(self._level_elements(run, level).values()), search, skip, limit)

    def _page(self, run, level, rows, search, skip, limit, extra=None) -> Dict[str, Any]:
        needle = (search or "").strip().lower()[:MAX_QUERY_CHARS]
        if needle:
            rows = [r for r in rows if needle in self._text_of(r).lower()]
        if level == "stylized_fact":
            rows.sort(key=lambda r: (r.get("sf_number") is None, r.get("sf_number") or 0, r["id"]))
        else:
            rows.sort(key=lambda r: (self._text_of(r).lower(), r["id"]))
        skip, limit = max(0, int(skip)), _clamp(limit, 1, MAX_PAGE, 50)
        return {"built": True, "run_id": run["run_id"], "level": level, **(extra or {}),
                "items": rows[skip:skip + limit], "total": len(rows), "skip": skip, "limit": limit}

    # ------------------------------------------------------------- related

    def _neighbours(self, run: Dict[str, Any], src_level: str, element_id: str, dst_level: str,
                    limit: int) -> List[Dict[str, Any]]:
        level = src_level if src_level == dst_level else f"{src_level}>{dst_level}"
        edges = self.sim_db.aql(
            f"FOR e IN {EDGES} FILTER e._from == @src AND e.run_id == @run AND e.level == @level "
            "SORT e.rank LIMIT @limit RETURN {id: PARSE_IDENTIFIER(e._to).key, score: e.score, rank: e.rank}",
            {"src": f"{LEVEL_COLLECTIONS[src_level]}/{element_id}", "run": run["run_id"],
             "level": level, "limit": limit})
        return self._describe(run, dst_level, edges)

    def _describe(self, run: Dict[str, Any], level: str, hits: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Attach current metadata (and cluster) to ``{id, score, rank}`` rows; drop vanished elements."""
        known = self._level_elements(run, level) if level in LEVELS else {}
        missing = [h["id"] for h in hits if h["id"] not in known]
        fetched = self._fetch_meta(level, missing) if missing else {}
        out = []
        for h in hits:
            meta = known.get(h["id"]) or fetched.get(h["id"])
            if meta is None or meta.get("status") == "excluded":
                continue
            row = {**meta, "score": round(float(h["score"]), 4), "rank": h["rank"]}
            row.pop("status", None)
            out.append(row)
        if level == "fact":
            titles = self._fetch_meta("document", [r.get("document_id") for r in out])
            for r in out:
                r["document_title"] = (titles.get(r.get("document_id")) or {}).get("title")
        return out

    def related_documents(self, doc_id: str, limit: int = 10) -> Optional[Dict[str, Any]]:
        """Nearest library documents of a document. None when the document is not in the index."""
        run = self.current_run()
        if run is None:
            return not_built(items=[], total=0)
        limit = _clamp(limit, 1, MAX_RELATED, 10)
        document = self._level_elements(run, "document").get(doc_id)
        if document is None:
            return None
        items = self._neighbours(run, "document", doc_id, "document", limit)
        for it in items:
            it["same_cluster"] = it.get("cluster") is not None and it.get("cluster") == document.get("cluster")
        facts = self._neighbours(run, "document", doc_id, "stylized_fact", min(limit, 10))
        return {
            "built": True, "run_id": run["run_id"], "document": document,
            "items": items, "total": len(items), "stylized_facts": facts,
            "neighbours_stored": run.get("k"), "metric": run.get("metric") or "cosine", "model": run.get("model"),
            "score_note": "Cosine between document vectors (title, abstract and the mean of the document's "
                          "passages). It ranks closeness of topic; it is not a measure of agreement.",
        }

    def resolve_stylized_fact(self, run: Dict[str, Any], ref: str) -> Optional[Dict[str, Any]]:
        """A stylized fact by key, or by number ("12", "SF12", "sf #12")."""
        elements = self._level_elements(run, "stylized_fact")
        ref = str(ref).strip()
        if ref in elements:
            return elements[ref]
        m = _SF_REF_RE.match(ref)
        if m:
            number = int(m.group(1))
            return next((e for e in elements.values() if e.get("sf_number") == number), None)
        return None

    def coverage_row(self, run: Dict[str, Any], sf_id: str) -> Optional[Dict[str, Any]]:
        if not self._has_collections((COVERAGE,)):
            return None
        rows = self.sim_db.aql(
            f"FOR c IN {COVERAGE} FILTER c.run_id == @run AND c.level == 'stylized_fact' AND c.sf_id == @sf "
            f"LIMIT 1 RETURN {_COVERAGE_RETURN}", {"run": run["run_id"], "sf": sf_id})
        return rows[0] if rows else None

    def related_for_stylized_fact(self, ref: str, limit: int = 10) -> Optional[Dict[str, Any]]:
        """Nearest documents, extracted facts and stylized facts of a stylized fact."""
        run = self.current_run()
        if run is None:
            return not_built(items=[], total=0)
        limit = _clamp(limit, 1, MAX_RELATED, 10)
        sf = self.resolve_stylized_fact(run, ref)
        if sf is None:
            return None
        documents = self._neighbours(run, "stylized_fact", sf["id"], "document", limit)
        facts = self._neighbours(run, "stylized_fact", sf["id"], "fact", limit)
        threshold = run.get("fact_threshold")
        for f in facts:
            f["above_threshold"] = threshold is not None and f["score"] >= threshold
        return {
            "built": True, "run_id": run["run_id"], "stylized_fact": sf,
            "items": documents, "total": len(documents),
            "facts": facts, "similar_stylized_facts": self._neighbours(run, "stylized_fact", sf["id"],
                                                                      "stylized_fact", min(limit, 10)),
            "coverage": self.coverage_row(run, sf["id"]),
            "doc_threshold": run.get("doc_threshold"), "fact_threshold": threshold,
            "neighbours_stored": run.get("k"), "metric": run.get("metric") or "cosine", "model": run.get("model"),
            "score_note": "Document scores are the cosine between the statement and the document's vector. "
                          "The coverage count uses each document's best-matching passage instead, so a "
                          "document can score below the threshold here and still be counted there.",
        }

    # ----------------------------------------------------- free-text search

    def _vectors_available(self, run: Dict[str, Any]) -> bool:
        """Whether the vectors of *this* run are on disk for free-text queries."""
        if self.run_dir is None:
            return False
        try:
            import json

            manifest = json.loads((self.run_dir / "manifest.json").read_text())
        except (OSError, ValueError):
            return False
        return manifest.get("run_id") == run.get("run_id")

    def _similarity_index(self, run: Dict[str, Any]):
        with self._lock:
            if self._index is not None and self._index_run == run["run_id"]:
                return self._index
        from advandeb_kb.services.similarity_service import SimilarityIndex

        index = SimilarityIndex(self.run_dir)
        with self._lock:
            self._index, self._index_run = index, run["run_id"]
        return index

    def _embed(self, run: Dict[str, Any], text: str):
        if self._embed_fn is None:
            self._embed_fn = _cpu_embedder(run.get("model"))
        return self._embed_fn([text])

    def search(self, query: str, level: str = "document", limit: int = 10) -> Dict[str, Any]:
        """Elements nearest to a free-text query. ``available: False`` when vectors are not on disk."""
        run = self.current_run()
        if run is None:
            return not_built(items=[], total=0)
        if level not in LEVELS:
            raise ValueError(f"level must be one of {LEVELS}")
        query = (query or "").strip()[:MAX_QUERY_CHARS]
        base = {"built": True, "run_id": run["run_id"], "level": level, "query": query}
        if not query:
            return {**base, "available": True, "items": [], "total": 0}
        if not self._vectors_available(run):
            return {**base, "available": False, "items": [], "total": 0,
                    "message": "Free-text similarity search is not enabled on this server "
                               "(the vectors of the current run are not on disk)."}
        limit = _clamp(limit, 1, MAX_RELATED, 10)
        import numpy as np

        index = self._similarity_index(run)
        vector = np.asarray(self._embed(run, query))[0]
        hits = index.search_vector(vector, level, limit)
        items = self._describe(run, level, [{"id": h["id"], "score": h["score"], "rank": h["rank"]} for h in hits])
        return {**base, "available": True, "items": items, "total": len(items),
                "metric": run.get("metric") or "cosine", "model": run.get("model")}

    # ------------------------------------------------------------- coverage

    def coverage_gaps(self, *, max_docs: int = 0, category: str = "", search: str = "",
                      skip: int = 0, limit: int = 50) -> Dict[str, Any]:
        """Stylized facts with at most ``max_docs`` library documents above the threshold, weakest first."""
        run = self.current_run()
        if run is None:
            return not_built(items=[], total=0)
        if not self._has_collections((COVERAGE,)):
            return not_built("The coverage table has not been persisted for the current similarity run.",
                             items=[], total=0)
        skip, limit = max(0, int(skip)), _clamp(limit, 1, MAX_PAGE, 50)
        filters = ["c.run_id == @run", "c.level == 'stylized_fact'", "c.n_docs <= @max_docs"]
        bind: Dict[str, Any] = {"run": run["run_id"], "max_docs": max(0, int(max_docs))}
        if category:
            filters.append("c.category == @category")
            bind["category"] = category[:200]
        needle = (search or "").strip().lower()[:MAX_QUERY_CHARS]
        if needle:
            filters.append("CONTAINS(LOWER(c.statement), @needle)")
            bind["needle"] = needle
        where = " AND ".join(filters)
        items = self.sim_db.aql(
            f"FOR c IN {COVERAGE} FILTER {where} SORT c.weakness_rank LIMIT @skip, @limit "
            f"RETURN {_COVERAGE_RETURN}", {**bind, "skip": skip, "limit": limit})
        total = self.sim_db.aql(
            f"RETURN LENGTH(FOR c IN {COVERAGE} FILTER {where} RETURN 1)", bind)
        for it in items:
            it["best_doc_title"] = _clean(it.get("best_doc_title"))
        return {
            "built": True, "run_id": run["run_id"], "items": items, "total": total[0] if total else 0,
            "skip": skip, "limit": limit, "max_docs": bind["max_docs"],
            "doc_threshold": run.get("doc_threshold"), "fact_threshold": run.get("fact_threshold"),
            "summary": run.get("coverage"), "definition": COVERAGE_DEFINITION,
            "caveats": list(run.get("caveats") or DEFAULT_CAVEATS),
        }

    def coverage_categories(self) -> Dict[str, Any]:
        """Coverage per stylized-fact category, the least covered first."""
        run = self.current_run()
        if run is None:
            return not_built(items=[], total=0)
        if not self._has_collections((COVERAGE,)):
            return not_built("The coverage table has not been persisted for the current similarity run.",
                             items=[], total=0)
        items = self.sim_db.aql(
            f"FOR c IN {COVERAGE} FILTER c.run_id == @run AND c.level == 'category' "
            "SORT c.share_sf_without_docs DESC, c.category "
            "RETURN {category: c.category, n_sf: c.n_sf, share_sf_without_docs: c.share_sf_without_docs, "
            "mean_n_docs: c.mean_n_docs, median_n_docs: c.median_n_docs, "
            "median_n_similar_facts: c.median_n_similar_facts, "
            "share_sf_without_similar_facts: c.share_sf_without_similar_facts, "
            "total_support: c.total_support, share_sf_without_support: c.share_sf_without_support, "
            "mean_best_doc_sim: c.mean_best_doc_sim}", {"run": run["run_id"]})
        return {"built": True, "run_id": run["run_id"], "items": items, "total": len(items),
                "doc_threshold": run.get("doc_threshold"), "fact_threshold": run.get("fact_threshold"),
                "definition": COVERAGE_DEFINITION}

    # ------------------------------------------------------ chat tool level

    def find_related_sources(self, query: str, limit: int = 8) -> Dict[str, Any]:
        """
        Related library documents for whatever the caller has: a stylized-fact
        number ("SF 12"), a document id or title, or a free-text topic.
        """
        run = self.current_run()
        if run is None:
            return not_built(items=[])
        query = (query or "").strip()[:MAX_QUERY_CHARS]
        limit = _clamp(limit, 1, 20, 8)
        if not query:
            return {"built": True, "mode": "none", "items": [], "message": "No query given."}

        if _SF_REF_RE.match(query) and re.search(r"sf|fact|#", query, re.IGNORECASE):
            result = self.related_for_stylized_fact(query, limit)
            if result is not None:
                return {**result, "mode": "stylized_fact"}

        documents = self._level_elements(run, "document")
        anchor = documents.get(query)
        if anchor is None:
            needle = query.lower()
            titled = [d for d in documents.values() if needle == self._text_of(d).lower()]
            if not titled and len(needle) >= 12:
                titled = [d for d in documents.values() if needle in self._text_of(d).lower()]
            anchor = titled[0] if len(titled) == 1 else None
        if anchor is not None:
            result = self.related_documents(anchor["id"], limit)
            if result is not None:
                return {**result, "mode": "document"}

        found = self.search(query, "document", limit)
        if found.get("available"):
            return {**found, "mode": "text",
                    "score_note": "Cosine between the query and each document's vector; closeness of topic only."}

        # No vectors on disk: fall back to the documents whose titles share most words with the query.
        words = set(_WORD_RE.findall(query.lower()))
        scored = []
        for d in documents.values():
            overlap = len(words & set(_WORD_RE.findall(self._text_of(d).lower())))
            if overlap:
                scored.append((-overlap, self._text_of(d).lower(), d))
        scored.sort(key=lambda t: t[:2])
        return {"built": True, "run_id": run["run_id"], "mode": "title_words", "query": query,
                "items": [{**d, "matched_words": -n} for n, _, d in scored[:limit]],
                "message": "Free-text similarity search is not enabled on this server; these documents share "
                           "title words with the query. Ask for one of them by title to get its nearest sources."}

    def weakly_covered(self, topic: str = "", category: str = "", limit: int = 10) -> Dict[str, Any]:
        """
        Coverage of the stylized facts nearest to a topic (or of a category, or
        overall when neither is given), with the numbers behind each row.
        """
        run = self.current_run()
        if run is None:
            return not_built(items=[])
        limit = _clamp(limit, 1, 25, 10)
        topic = (topic or "").strip()[:MAX_QUERY_CHARS]
        if not topic:
            gaps = self.coverage_gaps(max_docs=0, category=category, limit=limit)
            return {**gaps, "mode": "weakest"}
        if not self._has_collections((COVERAGE,)):
            return not_built("The coverage table has not been persisted for the current similarity run.", items=[])

        found = self.search(topic, "stylized_fact", 30)
        if found.get("available"):
            order = {h["id"]: h for h in found["items"]}
            mode = "text"
        else:
            words = set(_WORD_RE.findall(topic.lower()))
            order = {}
            for e in self._level_elements(run, "stylized_fact").values():
                overlap = len(words & set(_WORD_RE.findall(self._text_of(e).lower())))
                if overlap:
                    order[e["id"]] = {"matched_words": overlap}
            best = sorted(order, key=lambda k: (-order[k]["matched_words"], k))[:30]
            order = {k: order[k] for k in best}
            mode = "statement_words"
        rows = self.sim_db.aql(
            f"FOR c IN {COVERAGE} FILTER c.run_id == @run AND c.level == 'stylized_fact' AND c.sf_id IN @ids "
            f"RETURN {_COVERAGE_RETURN}", {"run": run["run_id"], "ids": list(order)}) if order else []
        if category:
            rows = [r for r in rows if r.get("category") == category]
        for r in rows:
            r.update({k: v for k, v in order[r["sf_id"]].items() if k in ("score", "matched_words")})
            r["topic_similarity"] = r.pop("score", None)
        position = {k: i for i, k in enumerate(order)}
        rows.sort(key=lambda r: position[r["sf_id"]])
        weak = [r for r in rows if not r.get("n_docs")]
        return {
            "built": True, "run_id": run["run_id"], "mode": mode, "topic": topic,
            "considered": len(rows), "without_document": len(weak),
            "items": weak[:limit], "covered_examples": [r for r in rows if r.get("n_docs")][:3],
            "doc_threshold": run.get("doc_threshold"), "fact_threshold": run.get("fact_threshold"),
            "definition": COVERAGE_DEFINITION,
        }


_COVERAGE_RETURN = (
    "{sf_id: c.sf_id, sf_number: c.sf_number, category: c.category, statement: c.statement, "
    "n_docs: c.n_docs, best_doc_sim: c.best_doc_sim, best_doc_id: c.best_doc_id, "
    "best_doc_title: c.best_doc_title, top_docs_mean_sim: c.top_docs_mean_sim, "
    "n_similar_facts: c.n_similar_facts, n_fact_docs: c.n_fact_docs, n_support: c.n_support, "
    "n_oppose: c.n_oppose, weakness_rank: c.weakness_rank}"
)


def _cpu_embedder(model_name: Optional[str]) -> EmbedFn:
    """
    The run's embedding model, on the CPU. One short query at a time does not
    need a GPU, and the GPUs of this host belong to the language models.
    """
    import numpy as np
    from sentence_transformers import SentenceTransformer

    from advandeb_kb.config.settings import settings as kb_settings

    model = SentenceTransformer(model_name or kb_settings.EMBEDDING_MODEL, device="cpu")
    lock = threading.Lock()

    def embed(texts: Sequence[str]):
        with lock:
            out = model.encode(list(texts), convert_to_numpy=True, normalize_embeddings=True,
                               show_progress_bar=False)
        return np.asarray(out, dtype=np.float32)

    return embed


# --------------------------------------------------------------------------
# The process-wide instance
# --------------------------------------------------------------------------

_service: Optional[KBSimilarityService] = None
_service_lock = threading.Lock()


def get_similarity_service() -> KBSimilarityService:
    """
    The service over the configured databases.

    ``SIMILARITY_ARANGO_DB_NAME`` empty (the default) means the similarity
    collections sit in the knowledge base itself. Naming another database
    never creates it: a missing database reads as "not built".
    """
    global _service
    from app.core.config import settings
    from app.core.database import get_arango_db

    kb_db = get_arango_db()
    with _service_lock:
        if _service is None or _service.kb_db is not kb_db:      # the handle was replaced (reconnect, tests)
            sim_name = (settings.SIMILARITY_ARANGO_DB_NAME or "").strip()
            sim_db = kb_db
            if sim_name and sim_name != settings.ARANGO_DB_NAME:
                sim_db = _ReadOnlyArango(settings.ARANGO_URL, sim_name, settings.ARANGO_USERNAME,
                                         settings.ARANGO_PASSWORD)
            _service = KBSimilarityService(sim_db, kb_db, run_dir=settings.SIMILARITY_RUN_DIR or None)
        return _service


def reset_similarity_service() -> None:
    """Forget the instance (tests, and after the configuration changes)."""
    global _service
    with _service_lock:
        _service = None


class _ReadOnlyArango:
    """
    The two calls this service makes, on a database that is not the knowledge
    base. Unlike ArangoDatabase.connect() it never creates the database.
    """

    def __init__(self, url: str, db_name: str, username: str, password: str):
        from arango import ArangoClient

        self.db_name = db_name
        self.db = ArangoClient(hosts=url).db(db_name, username=username, password=password)

    def aql(self, query: str, bind_vars: Optional[dict] = None) -> list:
        return list(self.db.aql.execute(query, bind_vars=bind_vars or {}))
