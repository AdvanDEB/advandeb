"""
Hierarchical (multi-level) retrieval: cluster > document > section > chunk.

Two things live here:

``HierarchyIndex``
    The four levels of the full-text library as arrays in one run directory
    (written by ``scripts/build_hierarchical_index.py``), and the top-down
    router over them. Pure numpy: no database, no model. Vectors of every
    level are unit vectors of the same sentence-transformers model, so a
    query vector can be compared with a cluster centroid, a document, a
    section and a chunk alike.

``HierarchicalRetrievalService``
    Wraps ``HybridRetrievalService`` (the flat vector + BM25 search) and fuses
    its result with the hierarchy. Modes:

    ``hier_rrf``       RRF over three ranked lists: vector, BM25, and the
                       top-down route (cluster > document > section > chunk).
    ``section_boost``  the flat fused candidates, re-scored with the rank of
                       their section and of their document for the query.
    ``doc_first``      rank documents first (flat evidence + document vector +
                       best section), then give each document one passage.
    ``topdown``        the hierarchy alone (falls back to flat when empty).
    ``flat``           the wrapped service, results annotated with sections.

    ``diversify=True`` (any mode) orders the ranked candidates one passage per
    document per round (``one_per_document``). It uses no hierarchy; it is here
    because "which papers" questions are answered by distinct papers, and the
    flat top 10 holds 2.8 repeats of a paper on average.

    The hierarchy covers only the full-text library (``documents`` with a
    section index). Everything else in the vector store — the OpenAlex
    abstracts, any lineage without a ``documents`` row — is reached by the
    flat arms only, and when the hierarchy returns nothing (``domain_filter ==
    "reproduction"``, no index, empty route) the result is the flat result.

    Every hit carries, in ``metadata``, the section it sits in
    (``section_key``, ``section_title``, ``section_kind``) and its document
    (``document_title``, ``document_year``), plus ``citation`` — "paper ›
    section" — so an answer can cite at that granularity.

Section vectors. A section's vector is the L2-normalised mean of its chunks'
vectors (``section.npy``). The chunk vectors are the ones the vector store
serves, so the level costs no model call to build and stays consistent with
the chunk level by construction. The build also writes
``section__heading.npy`` (embedding of "document title. parent heading.
heading") and ``section__combined.npy`` (0.8 mean + 0.2 heading); they are
ablations — headings such as "Introduction" or "2.1" say nothing about
content, so the heading is never the default.

Scoring of the top-down route. Each level narrows the next: the best
``n_clusters`` clusters by centroid similarity, the best ``n_docs`` documents
in them, the best ``n_sections`` sections of those documents, then the chunks
of those sections. A chunk's score is the unweighted mean of its own cosine
similarity, its section's and its document's, so the upper levels both prune
and re-rank. Reference lists and acknowledgements are excluded at the section
level (``exclude_kinds``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

import numpy as np

from advandeb_kb.services.hybrid_retrieval_service import (
    HybridRetrievalService,
    RetrievalResult,
    _executor,
    normalize_domain,
)

logger = logging.getLogger(__name__)

MODES = ("hier_rrf", "section_boost", "doc_first", "topdown", "flat")
DEFAULT_MODE = "section_boost"
SECTION_VECTOR_CHOICES = ("chunk_mean", "combined", "heading")
EXCLUDED_KINDS = ("references", "acknowledgements")
HEADING_WEIGHT = 0.2
INDEX_FORMAT = 1


@dataclass(frozen=True)
class RouteParams:
    """How wide each level of the top-down route is. Fixed a priori, not tuned."""

    n_clusters: int = 3        # of the document clusters (7 in the current run)
    n_docs: int = 50
    n_sections: int = 150
    exclude_kinds: tuple = EXCLUDED_KINDS


@dataclass
class RoutedChunk:
    """One chunk reached through the hierarchy, with the score of every level."""

    chunk_id: str
    row: int
    score: float
    chunk_sim: float
    section_row: int
    section_sim: float
    doc_row: int
    doc_sim: float
    cluster: int


def _unit(v: Sequence[float]) -> np.ndarray:
    q = np.asarray(v, dtype=np.float32).reshape(-1)
    n = float(np.linalg.norm(q))
    return q / n if n > 0 else q


def _top(scores: np.ndarray, k: int) -> np.ndarray:
    """Indices of the k largest scores, best first, ties by index (deterministic)."""
    n = scores.shape[0]
    if k <= 0 or n == 0:
        return np.zeros(0, dtype=np.int64)
    if k >= n:
        idx = np.arange(n)
    else:
        # everything >= the k-th value, so ties at the cut are resolved by index
        kth = np.partition(scores, n - k)[n - k]
        idx = np.nonzero(scores >= kth)[0]
    order = np.lexsort((idx, -scores[idx]))
    return idx[order][:k]


def _csr(groups: Sequence[Sequence[int]]) -> tuple[np.ndarray, np.ndarray]:
    offsets = np.zeros(len(groups) + 1, dtype=np.int64)
    for i, g in enumerate(groups):
        offsets[i + 1] = offsets[i] + len(g)
    flat = np.fromiter((x for g in groups for x in g), dtype=np.int32, count=int(offsets[-1]))
    return offsets, flat


def one_per_document(ranked: Sequence[Any], top_k: int) -> list:
    """
    Reorder ranked results so that each round takes one passage per document:
    the best passage of every document in rank order, then the second best of
    each, and so on. Results without a ``document_id`` are their own document.
    """
    by_doc: dict[str, list] = {}
    for r in ranked:
        by_doc.setdefault(str((r.metadata or {}).get("document_id") or "") or f"chunk:{r.chunk_id}", []).append(r)
    out: list = []
    depth = 0
    while len(out) < top_k:
        added = False
        for passages in by_doc.values():
            if depth < len(passages):
                out.append(passages[depth])
                added = True
                if len(out) >= top_k:
                    break
        if not added:
            break
        depth += 1
    return out


# ---------------------------------------------------------------------------
# The index
# ---------------------------------------------------------------------------

class HierarchyIndex:
    """
    Cluster, document, section and chunk vectors of the library, and the maps
    between the levels. Rows are positions in the arrays; ids are Arango keys
    (``documents._key``, ``<doc>_sec_<n>``, ``<doc>_chunk_<n>``).
    """

    def __init__(
        self,
        *,
        chunk_ids: list[str],
        chunk_vectors: np.ndarray,
        chunk_section: np.ndarray,
        sections: list[dict],
        section_vectors: np.ndarray,
        documents: list[dict],
        doc_vectors: np.ndarray,
        doc_cluster: np.ndarray,
        cluster_vectors: np.ndarray,
        clusters: Optional[list[dict]] = None,
        manifest: Optional[dict] = None,
    ):
        self.chunk_ids = list(chunk_ids)
        self.chunk_vectors = chunk_vectors
        self.chunk_section = np.asarray(chunk_section, dtype=np.int32)
        self.sections = sections
        self.section_vectors = np.asarray(section_vectors, dtype=np.float32)
        self.documents = documents
        self.doc_vectors = np.asarray(doc_vectors, dtype=np.float32)
        self.doc_cluster = np.asarray(doc_cluster, dtype=np.int32)
        self.cluster_vectors = np.asarray(cluster_vectors, dtype=np.float32)
        self.clusters = clusters or [{"cluster": i} for i in range(len(self.cluster_vectors))]
        self.manifest = manifest or {}

        if len(self.chunk_ids) != self.chunk_vectors.shape[0] or len(self.chunk_ids) != len(self.chunk_section):
            raise ValueError("chunk ids, vectors and section map differ in length")
        if len(self.sections) != self.section_vectors.shape[0]:
            raise ValueError("sections and section vectors differ in length")
        if len(self.documents) != self.doc_vectors.shape[0] or len(self.documents) != len(self.doc_cluster):
            raise ValueError("documents, vectors and cluster map differ in length")

        self._chunk_row = {cid: i for i, cid in enumerate(self.chunk_ids)}
        self._section_row = {s["section_key"]: i for i, s in enumerate(self.sections)}
        self._doc_row = {d["id"]: i for i, d in enumerate(self.documents)}
        self.section_doc = np.fromiter(
            (self._doc_row[s["document_key"]] for s in self.sections), dtype=np.int32, count=len(self.sections))
        self.section_kind = [s.get("kind") or "other" for s in self.sections]

        by_section: list[list[int]] = [[] for _ in self.sections]
        for row, srow in enumerate(self.chunk_section):
            if srow >= 0:
                by_section[int(srow)].append(row)
        self._sec_chunk_off, self._sec_chunk_rows = _csr(by_section)
        by_doc: list[list[int]] = [[] for _ in self.documents]
        for srow, drow in enumerate(self.section_doc):
            by_doc[int(drow)].append(srow)
        self._doc_sec_off, self._doc_sec_rows = _csr(by_doc)

    # -- sizes ---------------------------------------------------------------

    @property
    def dim(self) -> int:
        return int(self.chunk_vectors.shape[1]) if self.chunk_vectors.ndim == 2 else 0

    def counts(self) -> dict:
        return {"clusters": int(self.cluster_vectors.shape[0]), "documents": len(self.documents),
                "sections": len(self.sections), "chunks": len(self.chunk_ids)}

    def __len__(self) -> int:
        return len(self.chunk_ids)

    # -- lookups -------------------------------------------------------------

    def chunk_row(self, chunk_id: str) -> Optional[int]:
        return self._chunk_row.get(chunk_id)

    def section_row(self, section_key: str) -> Optional[int]:
        return self._section_row.get(section_key)

    def doc_row(self, document_id: str) -> Optional[int]:
        return self._doc_row.get(document_id)

    def chunks_of_section(self, section_row: int) -> np.ndarray:
        return self._sec_chunk_rows[self._sec_chunk_off[section_row]:self._sec_chunk_off[section_row + 1]]

    def sections_of_doc(self, doc_row: int) -> np.ndarray:
        return self._doc_sec_rows[self._doc_sec_off[doc_row]:self._doc_sec_off[doc_row + 1]]

    def chunks_of_doc(self, doc_row: int) -> np.ndarray:
        parts = [self.chunks_of_section(int(s)) for s in self.sections_of_doc(doc_row)]
        return np.concatenate(parts) if parts else np.zeros(0, dtype=np.int32)

    def section_of_chunk(self, chunk_id: str) -> Optional[dict]:
        row = self._chunk_row.get(chunk_id)
        if row is None or self.chunk_section[row] < 0:
            return None
        return self.sections[int(self.chunk_section[row])]

    def describe_chunk(self, chunk_id: str) -> Optional[dict]:
        """Section and document of a library chunk, as flat metadata fields; None if unknown."""
        section = self.section_of_chunk(chunk_id)
        if section is None:
            return None
        doc = self.documents[self._doc_row[section["document_key"]]]
        out = {
            "section_key": section["section_key"],
            "section_title": section.get("title") or "",
            "section_kind": section.get("kind") or "other",
            "section_index": section.get("section_index"),
            "document_title": doc.get("title") or "",
            "cluster": int(self.doc_cluster[self._doc_row[doc["id"]]]),
        }
        if section.get("parent_title"):
            out["section_parent_title"] = section["parent_title"]
        if doc.get("year") is not None:
            out["document_year"] = doc["year"]
        out["citation"] = citation(doc, section)
        return out

    # -- per-level similarity --------------------------------------------------

    def cluster_scores(self, qvec: Sequence[float]) -> np.ndarray:
        return self.cluster_vectors @ _unit(qvec)

    def doc_scores(self, qvec: Sequence[float]) -> np.ndarray:
        return self.doc_vectors @ _unit(qvec)

    def section_scores(self, qvec: Sequence[float]) -> np.ndarray:
        return self.section_vectors @ _unit(qvec)

    def _chunk_sims(self, rows: np.ndarray, q: np.ndarray) -> np.ndarray:
        # fancy indexing needs sorted rows on a memory-mapped array to stay cheap
        order = np.argsort(rows, kind="stable")
        sims = np.empty(len(rows), dtype=np.float32)
        sims[order] = np.asarray(self.chunk_vectors[rows[order]]) @ q
        return sims

    # -- the route -------------------------------------------------------------

    def route(self, qvec: Sequence[float], top_k: int = 20, params: Optional[RouteParams] = None) -> list[RoutedChunk]:
        """cluster > document > section > chunk; best ``top_k`` chunks reached."""
        p = params or RouteParams()
        q = _unit(qvec)
        if not len(self.chunk_ids) or not len(self.documents):
            return []

        n_clusters = self.cluster_vectors.shape[0]
        if n_clusters and 0 < p.n_clusters < n_clusters:
            keep = _top(self.cluster_vectors @ q, p.n_clusters)
            doc_pool = np.nonzero(np.isin(self.doc_cluster, keep))[0]
        else:
            doc_pool = np.arange(len(self.documents))
        if not len(doc_pool):
            return []
        doc_sims = self.doc_vectors[doc_pool] @ q
        doc_rows = doc_pool[_top(doc_sims, p.n_docs)]
        doc_sim_of = {int(r): float(self.doc_vectors[r] @ q) for r in doc_rows}

        sec_rows = np.concatenate([self.sections_of_doc(int(r)) for r in doc_rows]) if len(doc_rows) else np.zeros(0, dtype=np.int32)
        if p.exclude_kinds:
            sec_rows = np.asarray([s for s in sec_rows if self.section_kind[int(s)] not in p.exclude_kinds], dtype=np.int64)
        # sections without chunks cannot yield a passage
        sec_rows = np.asarray([s for s in sec_rows
                               if self._sec_chunk_off[int(s) + 1] > self._sec_chunk_off[int(s)]], dtype=np.int64)
        if not len(sec_rows):
            return []
        sec_sims = self.section_vectors[sec_rows] @ q
        pick = _top(sec_sims, p.n_sections)
        sec_rows, sec_sims = sec_rows[pick], sec_sims[pick]

        chunk_rows = np.concatenate([self.chunks_of_section(int(s)) for s in sec_rows]).astype(np.int64)
        sec_of = np.concatenate([np.full(len(self.chunks_of_section(int(s))), i) for i, s in enumerate(sec_rows)])
        chunk_sims = self._chunk_sims(chunk_rows, q)
        s_sim = sec_sims[sec_of]
        d_sim = np.asarray([doc_sim_of[int(self.section_doc[int(sec_rows[i])])] for i in sec_of], dtype=np.float32)
        score = (chunk_sims + s_sim + d_sim) / 3.0
        out = []
        for j in _top(score, top_k):
            srow = int(sec_rows[sec_of[j]])
            drow = int(self.section_doc[srow])
            out.append(RoutedChunk(
                chunk_id=self.chunk_ids[int(chunk_rows[j])], row=int(chunk_rows[j]), score=float(score[j]),
                chunk_sim=float(chunk_sims[j]), section_row=srow, section_sim=float(s_sim[j]),
                doc_row=drow, doc_sim=float(d_sim[j]), cluster=int(self.doc_cluster[drow]),
            ))
        return out

    def search_scope(self, qvec: Sequence[float], *, document_id: Optional[str] = None,
                     section_key: Optional[str] = None, top_k: int = 10) -> list[RoutedChunk]:
        """Best chunks inside one section or one document (exact cosine)."""
        q = _unit(qvec)
        if section_key is not None:
            srow = self._section_row.get(section_key)
            if srow is None:
                raise KeyError(f"no section {section_key!r} in the hierarchy index")
            rows = self.chunks_of_section(srow).astype(np.int64)
        elif document_id is not None:
            drow = self._doc_row.get(document_id)
            if drow is None:
                raise KeyError(f"no document {document_id!r} in the hierarchy index")
            rows = self.chunks_of_doc(drow).astype(np.int64)
        else:
            raise ValueError("search_scope needs document_id or section_key")
        if not len(rows):
            return []
        sims = self._chunk_sims(rows, q)
        out = []
        for j in _top(sims, top_k):
            row = int(rows[j])
            srow = int(self.chunk_section[row])
            drow = int(self.section_doc[srow])
            out.append(RoutedChunk(
                chunk_id=self.chunk_ids[row], row=row, score=float(sims[j]), chunk_sim=float(sims[j]),
                section_row=srow, section_sim=float(self.section_vectors[srow] @ q),
                doc_row=drow, doc_sim=float(self.doc_vectors[drow] @ q), cluster=int(self.doc_cluster[drow]),
            ))
        return out

    def outline(self, document_id: str) -> list[dict]:
        """The sections of a document, in order: what ``search_within`` can be pointed at."""
        drow = self._doc_row.get(document_id)
        if drow is None:
            raise KeyError(f"no document {document_id!r} in the hierarchy index")
        return [
            {"section_key": s["section_key"], "section_index": s.get("section_index"), "title": s.get("title") or "",
             "kind": s.get("kind") or "other", "level": s.get("level"), "n_chunks": int(s.get("n_chunks") or 0)}
            for s in (self.sections[int(r)] for r in self.sections_of_doc(drow))
        ]

    # -- files -----------------------------------------------------------------

    def save(self, directory: Path, extra_manifest: Optional[dict] = None) -> dict:
        """Write the index. ``chunk.npy`` is written only if not already there (it may be a link)."""
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        if not (directory / "chunk.npy").exists():
            np.save(directory / "chunk.npy", np.asarray(self.chunk_vectors, dtype=np.float32))
        (directory / "chunk_ids.json").write_text(json.dumps(self.chunk_ids))
        np.save(directory / "chunk_section.npy", self.chunk_section)
        np.save(directory / "section.npy", self.section_vectors)
        np.save(directory / "document.npy", self.doc_vectors)
        np.save(directory / "doc_cluster.npy", self.doc_cluster)
        np.save(directory / "cluster.npy", self.cluster_vectors)
        with (directory / "sections.jsonl").open("w", encoding="utf-8") as fh:
            for row, s in enumerate(self.sections):
                fh.write(json.dumps({"row": row, **s}, ensure_ascii=False) + "\n")
        with (directory / "documents.jsonl").open("w", encoding="utf-8") as fh:
            for row, d in enumerate(self.documents):
                fh.write(json.dumps({"row": row, **d, "cluster": int(self.doc_cluster[row])}, ensure_ascii=False) + "\n")
        (directory / "clusters.json").write_text(json.dumps(self.clusters, indent=1, ensure_ascii=False) + "\n")
        manifest = {"format": INDEX_FORMAT, "dim": self.dim, "counts": self.counts(),
                    **(extra_manifest or {})}
        (directory / "manifest.json").write_text(json.dumps(manifest, indent=1, ensure_ascii=False) + "\n")
        self.manifest = manifest
        return manifest

    @classmethod
    def load(cls, directory: Path, section_vectors: str = "chunk_mean", mmap: bool = True) -> "HierarchyIndex":
        directory = Path(directory)
        manifest_path = directory / "manifest.json"
        if not manifest_path.is_file():
            raise FileNotFoundError(f"{directory} is not a hierarchy index (no manifest.json)")
        manifest = json.loads(manifest_path.read_text())
        if manifest.get("format") != INDEX_FORMAT:
            raise ValueError(f"{directory}: index format {manifest.get('format')!r}, expected {INDEX_FORMAT}")
        if section_vectors not in SECTION_VECTOR_CHOICES:
            raise ValueError(f"section_vectors must be one of {SECTION_VECTOR_CHOICES}")
        sec_file = "section.npy" if section_vectors == "chunk_mean" else f"section__{section_vectors}.npy"

        def rows(name: str) -> list[dict]:
            out = []
            with (directory / name).open(encoding="utf-8") as fh:
                for line in fh:
                    row = json.loads(line)
                    row.pop("row", None)
                    out.append(row)
            return out

        documents = rows("documents.jsonl")
        for d in documents:
            d.pop("cluster", None)
        return cls(
            chunk_ids=json.loads((directory / "chunk_ids.json").read_text()),
            chunk_vectors=np.load(directory / "chunk.npy", mmap_mode="r" if mmap else None),
            chunk_section=np.load(directory / "chunk_section.npy"),
            sections=rows("sections.jsonl"),
            section_vectors=np.load(directory / sec_file),
            documents=documents,
            doc_vectors=np.load(directory / "document.npy"),
            doc_cluster=np.load(directory / "doc_cluster.npy"),
            cluster_vectors=np.load(directory / "cluster.npy"),
            clusters=json.loads((directory / "clusters.json").read_text()),
            manifest=manifest,
        )


def citation(doc: dict, section: dict) -> str:
    """"Title (year) › Parent heading › Heading" — how an answer names where a passage is."""
    head = (doc.get("title") or doc.get("source_path") or doc.get("id") or "").strip()
    if doc.get("year"):
        head = f"{head} ({doc['year']})"
    parts = [head]
    if section.get("parent_title"):
        parts.append(str(section["parent_title"]).strip())
    title = (section.get("title") or "").strip() or (section.get("kind") or "section")
    if section.get("part") and section.get("n_parts"):
        title = f"{title} [{section['part']}/{section['n_parts']}]"
    parts.append(title)
    return " › ".join(p for p in parts if p)


# ---------------------------------------------------------------------------
# Building the index from a section run and a similarity run (no model needed
# except for the optional heading vectors)
# ---------------------------------------------------------------------------

def heading_text(doc: dict, section: dict) -> str:
    """Text embedded for the heading ablation: "document title. parent heading. heading"."""
    return ". ".join(str(p).strip() for p in (doc.get("title"), section.get("parent_title"), section.get("title")) if p)


def build_hierarchy(
    *,
    chunk_ids: Sequence[str],
    chunk_vectors: np.ndarray,
    section_rows: Iterable[dict],
    doc_ids: Sequence[str],
    doc_vectors: np.ndarray,
    doc_meta: Sequence[dict],
    doc_cluster_of: dict,
    clusters: Optional[list[dict]] = None,
) -> tuple[HierarchyIndex, dict]:
    """
    Assemble the index.

    ``section_rows`` are the lines of ``sections.jsonl`` of a section run
    (``section_key``, ``document_key``, ``title``, ``kind``, ..., ``chunk_ids``).
    A section's vector is the normalised mean of its chunks' vectors; sections
    without chunks keep a zero vector (never routed to) so that section keys
    stay complete for citation and persistence. Documents missing from either
    input are left out and counted in the returned report.
    """
    from advandeb_kb.services.similarity_service import cluster_centroids, l2_normalize

    chunk_ids = list(chunk_ids)
    chunk_row = {cid: i for i, cid in enumerate(chunk_ids)}
    doc_row_in = {d: i for i, d in enumerate(doc_ids)}
    dim = int(chunk_vectors.shape[1])

    by_doc: dict[str, list[dict]] = {}
    for s in section_rows:
        by_doc.setdefault(s["document_key"], []).append(s)
    docs_without_vector = sorted(set(by_doc) - set(doc_row_in))
    docs_without_sections = sorted(set(doc_row_in) - set(by_doc))
    kept_docs = [d for d in doc_ids if d in by_doc]
    unclustered = [d for d in kept_docs if doc_cluster_of.get(d, -1) < 0]

    documents = []
    for d in kept_docs:
        meta = dict(doc_meta[doc_row_in[d]])
        documents.append({"id": d, **{k: meta.get(k) for k in ("title", "year", "doi", "source_path") if meta.get(k) is not None}})
    dvecs = np.asarray(doc_vectors, dtype=np.float32)[[doc_row_in[d] for d in kept_docs]] if kept_docs else np.zeros((0, dim), np.float32)
    dcluster = np.asarray([int(doc_cluster_of.get(d, -1)) for d in kept_docs], dtype=np.int32)

    sections: list[dict] = []
    chunk_section = np.full(len(chunk_ids), -1, dtype=np.int32)
    unknown_chunks = 0
    doubly_assigned = 0
    for d in kept_docs:
        for s in sorted(by_doc[d], key=lambda r: r["section_index"]):
            srow = len(sections)
            n = 0
            for cid in s.get("chunk_ids") or []:
                row = chunk_row.get(cid)
                if row is None:
                    unknown_chunks += 1
                    continue
                if chunk_section[row] >= 0:
                    doubly_assigned += 1
                    continue
                chunk_section[row] = srow
                n += 1
            sections.append({**{k: v for k, v in s.items() if k != "chunk_ids"}, "n_chunks": n})

    svecs = np.zeros((len(sections), dim), dtype=np.float32)
    assigned = np.nonzero(chunk_section >= 0)[0]
    if len(assigned):
        np.add.at(svecs, chunk_section[assigned], np.asarray(chunk_vectors[assigned], dtype=np.float32))
        svecs = l2_normalize(svecs)
    empty_sections = int(sum(1 for s in sections if s["n_chunks"] == 0))

    cvecs = cluster_centroids(dvecs, dcluster) if len(dvecs) and (dcluster >= 0).any() else np.zeros((0, dim), np.float32)
    index = HierarchyIndex(
        chunk_ids=chunk_ids, chunk_vectors=chunk_vectors, chunk_section=chunk_section,
        sections=sections, section_vectors=svecs, documents=documents, doc_vectors=dvecs,
        doc_cluster=dcluster, cluster_vectors=cvecs, clusters=clusters,
    )
    report = {
        "documents_without_document_vector": docs_without_vector,
        "documents_without_sections": docs_without_sections,
        "documents_without_cluster": unclustered,
        "sections_without_chunks": empty_sections,
        "chunks_in_index": len(chunk_ids),
        "chunks_assigned_to_a_section": int(len(assigned)),
        "chunks_without_section": int(len(chunk_ids) - len(assigned)),
        "section_chunk_ids_not_in_chunk_vectors": unknown_chunks,
        "chunks_listed_in_two_sections": doubly_assigned,
    }
    return index, report


def combine_heading(section_vectors: np.ndarray, heading_vectors: np.ndarray, weight: float = HEADING_WEIGHT) -> np.ndarray:
    """(1 - weight) * chunk mean + weight * heading, re-normalised; zero rows stay zero."""
    from advandeb_kb.services.similarity_service import l2_normalize

    has = np.linalg.norm(section_vectors, axis=1, keepdims=True) > 0
    return l2_normalize(((1.0 - weight) * section_vectors + weight * heading_vectors) * has)


# ---------------------------------------------------------------------------
# ArangoDB shape of the hierarchy (built here, written only by the script)
# ---------------------------------------------------------------------------

def section_arango_documents(sections: Sequence[dict], chunk_ids_of: dict, segmentation_of: Optional[dict] = None,
                             segmenter_version: Optional[str] = None) -> tuple[list[dict], list[dict], list[dict]]:
    """
    (``sections``, ``section_of``, ``chunk_in_section``) documents for the
    section rows of ONE OR MORE documents, validated by the models of
    ``advandeb_kb.models.section`` — the same shape
    ``section_index_service.section_documents`` produces.
    """
    from advandeb_kb.models.section import (
        SECTIONS_COLLECTION, ChunkInSectionEdge, SectionOfEdge, SectionRecord,
    )
    from advandeb_kb.services.section_index_service import SEGMENTER_VERSION

    version = segmenter_version or SEGMENTER_VERSION
    vertices, section_edges, chunk_edges = [], [], []
    for s in sections:
        key, doc = s["section_key"], s["document_key"]
        members = list(chunk_ids_of.get(key, []))
        seg = (segmentation_of or {}).get(doc)
        vertices.append(SectionRecord(
            key=key, document_id=doc, section_index=s["section_index"], title=s.get("title") or "",
            kind=s.get("kind") or "other", level=s.get("level") or 1, char_start=s["char_start"],
            char_end=s["char_end"], method=s["method"], number=s.get("number"),
            parent_title=s.get("parent_title"), part=s.get("part"), n_parts=s.get("n_parts"),
            num_chunks=len(members), segmentation=seg if seg in ("headings", "fallback") else None,
            segmenter_version=version,
        ).to_arango())
        section_edges.append(SectionOfEdge(
            key=key, from_id=f"{SECTIONS_COLLECTION}/{key}", to_id=f"documents/{doc}",
            section_index=s["section_index"],
        ).to_arango())
        for position, cid in enumerate(members):
            chunk_edges.append(ChunkInSectionEdge(
                key=cid, from_id=f"chunks/{cid}", to_id=f"{SECTIONS_COLLECTION}/{key}",
                document_id=doc, position=position,
            ).to_arango())
    return vertices, section_edges, chunk_edges


# ---------------------------------------------------------------------------
# The service
# ---------------------------------------------------------------------------

@dataclass
class _Timing:
    flat_ms: float = 0.0
    hierarchy_ms: float = 0.0
    fetch_ms: float = 0.0
    extra: dict = field(default_factory=dict)


class HierarchicalRetrievalService:
    """
    Hybrid retrieval with the document hierarchy.

    Args:
        flat:   the HybridRetrievalService to wrap (its vector and BM25 arms,
                its passage-level fusion and its reranker are reused as is).
        index:  a HierarchyIndex, or None — then every call is the flat call.
        mode:   one of MODES (default ``section_boost``).
        diversify: one passage per document per round (see ``one_per_document``).
        params: RouteParams of the top-down route.
        arango_db: where the text of chunks that only the hierarchy found is
                read from (``chunks`` by key). Defaults to ``flat.arango_db``;
                the vector store is the fallback.
    """

    def __init__(
        self,
        flat: HybridRetrievalService,
        index: Optional[HierarchyIndex] = None,
        mode: str = DEFAULT_MODE,
        params: Optional[RouteParams] = None,
        arango_db=None,
        diversify: bool = False,
    ):
        if mode not in MODES:
            raise ValueError(f"unknown hierarchical mode {mode!r}; use one of {', '.join(MODES)}")
        self.flat = flat
        self.index = index
        self.mode = mode
        self.diversify = diversify
        self.params = params or RouteParams()
        self.arango_db = arango_db if arango_db is not None else getattr(flat, "arango_db", None)
        self.last_timing = _Timing()

    @property
    def rrf_k(self) -> int:
        return self.flat.rrf_k

    # -- public API ------------------------------------------------------------

    async def retrieve(
        self,
        query: str,
        top_k: int = 20,
        domain_filter: Optional[str] = None,
        use_reranking: bool = False,
        rerank_top_k: int = 10,
        mode: Optional[str] = None,
        diversify: Optional[bool] = None,
    ) -> list[RetrievalResult]:
        """Same contract as ``HybridRetrievalService.retrieve``, plus section metadata on every library hit."""
        mode = mode or self.mode
        if mode not in MODES:
            raise ValueError(f"unknown hierarchical mode {mode!r}; use one of {', '.join(MODES)}")
        diversify = self.diversify if diversify is None else diversify
        domain = normalize_domain(domain_filter)
        # The hierarchy holds the full-text library only: nothing to add to a
        # search restricted to the abstracts.
        no_hierarchy = self.index is None or not len(self.index) or mode == "flat" or domain == "reproduction"
        if no_hierarchy and not diversify:
            results = await self.flat.retrieve(query, top_k=top_k, domain_filter=domain)
            results = self.annotate(results)
        else:
            # Cached like the flat result, under a key that names the fusion.
            cache_domain = f"{domain or ''}|hier:{'flat' if no_hierarchy else mode}:{int(diversify)}"
            results = self.flat._cache_get(query, top_k, cache_domain)
            if results is None:
                t0 = time.perf_counter()
                qvec = await self.flat._embed(query)
                vector_hits = await self.flat._vector_hits(qvec, top_k * 2, domain)
                keyword_hits = await self.flat._keyword_search(query, limit=top_k * 2, domain=domain)
                self.last_timing = _Timing(flat_ms=1000 * (time.perf_counter() - t0))
                loop = asyncio.get_running_loop()
                results = await loop.run_in_executor(
                    _executor, lambda: self.fuse(qvec, vector_hits, keyword_hits, top_k,
                                                 "flat" if no_hierarchy else mode, diversify))
                self.flat._cache_set(query, top_k, cache_domain, results)
        if use_reranking and results:
            results = await self.flat._rerank_with_llm(query, results, top_n=rerank_top_k)
        return results

    async def search_within(
        self,
        query: str,
        document_id: Optional[str] = None,
        section_key: Optional[str] = None,
        top_k: int = 10,
    ) -> list[RetrievalResult]:
        """
        The passages of one document, or of one section, that best match the
        query (exact cosine over that scope). Raises KeyError for a document
        or section the hierarchy does not hold, ValueError without a scope.
        """
        if self.index is None:
            raise RuntimeError("no hierarchy index is loaded")
        if not document_id and not section_key:
            raise ValueError("search_within needs document_id or section_key")
        qvec = await self.flat._embed(query)
        loop = asyncio.get_running_loop()

        def run() -> list[RetrievalResult]:
            routed = self.index.search_scope(qvec, document_id=document_id or None,
                                             section_key=section_key or None, top_k=top_k)
            return self._results_from_routed(routed)

        return await loop.run_in_executor(_executor, run)

    def outline(self, document_id: str) -> list[dict]:
        if self.index is None:
            raise RuntimeError("no hierarchy index is loaded")
        return self.index.outline(document_id)

    async def retrieve_as_dicts(self, query: str, **kwargs) -> list[dict]:
        return [r.to_dict() for r in await self.retrieve(query, **kwargs)]

    # Pass-throughs, so the service can stand in for the flat one.
    async def vector_search(self, query: str, top_k: int = 10, domain_filter: Optional[str] = None) -> list[RetrievalResult]:
        return self.annotate(await self.flat.vector_search(query, top_k=top_k, domain_filter=domain_filter))

    async def retrieve_for_document(self, document_id: str, top_k: int = 20) -> list[RetrievalResult]:
        return self.annotate(await self.flat.retrieve_for_document(document_id, top_k=top_k))

    # -- annotation --------------------------------------------------------------

    def annotate(self, results: list[RetrievalResult]) -> list[RetrievalResult]:
        """Add section/document fields to the metadata of every hit the hierarchy knows."""
        if self.index is None:
            return results
        for r in results:
            info = self.index.describe_chunk(r.chunk_id)
            if info:
                r.metadata = {**(r.metadata or {}), **info}
        return results

    # -- fusion (synchronous; also what the evaluation calls) ----------------------

    def fuse(self, qvec: Sequence[float], vector_hits: list[dict], keyword_hits: list[dict],
             top_k: int, mode: Optional[str] = None, diversify: Optional[bool] = None) -> list[RetrievalResult]:
        """
        Fuse given flat hits with the hierarchy. With no index, or when the
        hierarchy contributes nothing, this is exactly the flat fusion.
        """
        mode = mode or self.mode
        diversify = self.diversify if diversify is None else diversify
        flat = self.flat
        flat_fused = flat._reciprocal_rank_fusion(vector_hits, keyword_hits)
        pool = max(top_k, len(flat_fused)) if diversify else top_k   # diversifying needs the whole candidate list
        t0 = time.perf_counter()
        if self.index is None or not len(self.index) or mode == "flat":
            ranked = flat._build_results(flat_fused, vector_hits, keyword_hits, pool)
        elif mode == "section_boost":
            ranked = self._section_boost(qvec, flat_fused, vector_hits, keyword_hits, pool)
        elif mode == "doc_first":
            ranked = self._doc_first(qvec, flat_fused, vector_hits, keyword_hits, top_k)
        else:
            routed = self.index.route(qvec, top_k=top_k * 2, params=self.params)
            self.last_timing.extra["route_ms"] = 1000 * (time.perf_counter() - t0)
            if not routed:
                ranked = flat._build_results(flat_fused, vector_hits, keyword_hits, pool)
            else:
                t1 = time.perf_counter()
                hier_hits = self._hits_from_routed(routed)
                self.last_timing.fetch_ms = 1000 * (time.perf_counter() - t1)
                if mode == "topdown":
                    ranked = self._fuse_lists([hier_hits], max(pool, len(hier_hits)) if diversify else top_k,
                                              labels=("hier",))
                else:
                    ranked = self._fuse_lists([vector_hits, keyword_hits, hier_hits],
                                              pool + len(hier_hits) if diversify else top_k,
                                              labels=("vector", "keyword", "hier"))
        results = one_per_document(ranked, top_k) if diversify else ranked[:top_k]
        self.last_timing.hierarchy_ms = 1000 * (time.perf_counter() - t0)
        return self.annotate(results)

    def _fuse_lists(self, lists: list[list[dict]], top_k: int, labels: Sequence[str]) -> list[RetrievalResult]:
        """Passage-level RRF over any number of ranked hit lists (same rules as the flat fusion)."""
        flat = self.flat
        k = flat.rrf_k
        scores: dict[str, float] = {}
        first: dict[str, dict] = {}
        ranks: dict[str, dict] = {}
        for label, hits in zip(labels, lists):
            for rank, item in enumerate(flat._dedupe(hits)):
                key = flat._passage_key(item)
                first.setdefault(key, item)
                scores[key] = scores.get(key, 0.0) + 1.0 / (k + rank + 1)
                ranks.setdefault(key, {})[label] = rank
        results = []
        for key, score in sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[:top_k]:
            hit = first[key]
            meta = dict(hit.get("metadata") or {})
            if "hier" in ranks[key]:
                meta["hier_rank"] = ranks[key]["hier"]
            results.append(RetrievalResult(
                chunk_id=hit["id"], text=hit.get("text", ""), metadata=meta,
                vector_rank=ranks[key].get("vector"), keyword_rank=ranks[key].get("keyword"), rrf_score=score,
            ))
        return results

    def _section_boost(self, qvec, flat_fused: dict, vector_hits, keyword_hits, top_k: int) -> list[RetrievalResult]:
        """
        Flat candidates, plus the reciprocal rank of each one's section among
        all sections and of its document among all documents (for the query).
        A candidate outside the hierarchy keeps its flat score.
        """
        index, k = self.index, self.flat.rrf_k
        candidates = self.flat._build_results(flat_fused, vector_hits, keyword_hits, len(flat_fused))
        sec_sims = index.section_scores(qvec)
        doc_sims = index.doc_scores(qvec)
        rescored = []
        for pos, r in enumerate(candidates):
            row = index.chunk_row(r.chunk_id)
            score = r.rrf_score
            if row is not None and index.chunk_section[row] >= 0:
                srow = int(index.chunk_section[row])
                drow = int(index.section_doc[srow])
                # rank = number of sections (documents) scoring strictly higher
                sec_rank = int(np.count_nonzero(sec_sims > sec_sims[srow]))
                doc_rank = int(np.count_nonzero(doc_sims > doc_sims[drow]))
                score += 1.0 / (k + sec_rank + 1) + 1.0 / (k + doc_rank + 1)
                r.metadata = {**r.metadata, "section_rank": sec_rank, "document_rank": doc_rank}
            r.rrf_score = score
            rescored.append((-score, pos, r))
        rescored.sort(key=lambda t: (t[0], t[1]))
        return [r for _, _, r in rescored[:top_k]]

    def _doc_first(self, qvec, flat_fused: dict, vector_hits, keyword_hits, top_k: int) -> list[RetrievalResult]:
        """
        Rank documents, then passages. A document's score is the RRF of three
        document rankings — best flat passage, document vector, best section —
        and each document then contributes its best passage (its best flat
        candidate, else the best chunk of its best section), one per document
        per round.
        """
        index, k = self.index, self.flat.rrf_k
        p = self.params
        candidates = self.flat._build_results(flat_fused, vector_hits, keyword_hits, len(flat_fused))

        def doc_of(r: RetrievalResult) -> str:
            return str((r.metadata or {}).get("document_id") or "") or f"chunk:{r.chunk_id}"

        by_doc: dict[str, list[RetrievalResult]] = {}
        for r in candidates:
            by_doc.setdefault(doc_of(r), []).append(r)
        scores: dict[str, float] = {}
        for rank, d in enumerate(by_doc):               # insertion order = flat rank of the best passage
            scores[d] = scores.get(d, 0.0) + 1.0 / (k + rank + 1)

        doc_sims = index.doc_scores(qvec)
        for rank, drow in enumerate(_top(doc_sims, p.n_docs)):
            d = index.documents[int(drow)]["id"]
            scores[d] = scores.get(d, 0.0) + 1.0 / (k + rank + 1)

        sec_sims = index.section_scores(qvec).copy()
        usable = np.asarray([
            kind not in p.exclude_kinds and index._sec_chunk_off[i + 1] > index._sec_chunk_off[i]
            for i, kind in enumerate(index.section_kind)
        ], dtype=bool)
        sec_sims[~usable] = -np.inf
        best_section: dict[str, int] = {}
        for srow in _top(sec_sims, p.n_sections):
            if not np.isfinite(sec_sims[srow]):
                break
            d = index.documents[int(index.section_doc[int(srow)])]["id"]
            best_section.setdefault(d, int(srow))
        for rank, d in enumerate(best_section):
            if rank >= p.n_docs:
                break
            scores[d] = scores.get(d, 0.0) + 1.0 / (k + rank + 1)

        ordered = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        q = _unit(qvec)
        # Documents the flat arms did not return need a passage from the hierarchy.
        need: list[RoutedChunk] = []
        for d, _ in ordered[:top_k]:
            if d in by_doc:
                continue
            drow = index.doc_row(d)
            if drow is None:
                continue
            srow = best_section.get(d)
            if srow is None:
                secs = [int(s) for s in index.sections_of_doc(drow) if usable[int(s)]]
                if not secs:
                    continue
                srow = max(secs, key=lambda s: float(sec_sims[s]))
            rows = index.chunks_of_section(srow).astype(np.int64)
            sims = index._chunk_sims(rows, q)
            j = int(_top(sims, 1)[0])
            need.append(RoutedChunk(
                chunk_id=index.chunk_ids[int(rows[j])], row=int(rows[j]), score=float(sims[j]),
                chunk_sim=float(sims[j]), section_row=srow, section_sim=float(sec_sims[srow]),
                doc_row=drow, doc_sim=float(doc_sims[drow]), cluster=int(index.doc_cluster[drow]),
            ))
        t1 = time.perf_counter()
        for r in self._results_from_routed(need, annotate=False):
            by_doc.setdefault(doc_of(r), []).append(r)
        self.last_timing.fetch_ms = 1000 * (time.perf_counter() - t1)

        out: list[RetrievalResult] = []
        depth = 0
        while len(out) < top_k:
            added = False
            for d, score in ordered:
                passages = by_doc.get(d) or []
                if depth < len(passages):
                    r = passages[depth]
                    r.metadata = {**(r.metadata or {}), "document_score": round(score, 6)}
                    out.append(r)
                    added = True
                    if len(out) >= top_k:
                        break
            if not added:
                break
            depth += 1
        return out

    # -- chunk text for hits only the hierarchy found --------------------------------

    def _hits_from_routed(self, routed: list[RoutedChunk]) -> list[dict]:
        """Routed chunks as hit dicts (id, text, metadata) in route order; chunks whose text cannot be read are dropped."""
        if not routed:
            return []
        fetched = self._fetch_chunks([r.chunk_id for r in routed])
        hits = []
        for r in routed:
            got = fetched.get(r.chunk_id)
            if not got or not got.get("text"):
                continue
            meta = dict(got.get("metadata") or {})
            meta.setdefault("document_id", self.index.documents[r.doc_row]["id"])
            meta.update({
                "hier_score": round(r.score, 6), "chunk_similarity": round(r.chunk_sim, 6),
                "section_similarity": round(r.section_sim, 6), "document_similarity": round(r.doc_sim, 6),
            })
            hits.append({"id": r.chunk_id, "text": got["text"], "metadata": meta})
        return hits

    def _results_from_routed(self, routed: list[RoutedChunk], annotate: bool = True) -> list[RetrievalResult]:
        results = [
            RetrievalResult(chunk_id=h["id"], text=h["text"], metadata=h["metadata"],
                            rrf_score=h["metadata"].get("hier_score", 0.0))
            for h in self._hits_from_routed(routed)
        ]
        return self.annotate(results) if annotate else results

    def _fetch_chunks(self, chunk_ids: list[str]) -> dict[str, dict]:
        """chunk id -> {text, metadata}: Arango ``chunks`` by key, the vector store for what is missing."""
        out: dict[str, dict] = {}
        if self.arango_db is not None and chunk_ids:
            try:
                raw = getattr(self.arango_db, "db", self.arango_db)
                cursor = raw.aql.execute(
                    "FOR k IN @keys LET c = DOCUMENT('chunks', k) FILTER c != null "
                    "RETURN {id: c._key, text: c.text, metadata: {document_id: c.document_id, "
                    "chunk_index: c.chunk_index, char_start: c.char_start, char_end: c.char_end, "
                    "general_domain: c.general_domain, source_path: c.source_path}}",
                    bind_vars={"keys": chunk_ids},
                )
                for row in cursor:
                    row["metadata"] = {k: v for k, v in row["metadata"].items() if v is not None}
                    out[row["id"]] = row
            except Exception as exc:
                logger.warning("hierarchy: could not read chunk text from ArangoDB: %s", exc)
        missing = [c for c in chunk_ids if c not in out]
        if missing:
            try:
                raw = self.flat.chromadb_svc.collection.get(ids=missing, include=["documents", "metadatas"])
                for cid, text, meta in zip(raw["ids"], raw["documents"], raw["metadatas"]):
                    out[cid] = {"id": cid, "text": text, "metadata": dict(meta or {})}
            except Exception as exc:
                logger.warning("hierarchy: could not read chunk text from the vector store: %s", exc)
        return out


def load_index_from_settings() -> Optional[HierarchyIndex]:
    """
    The index named by ``settings.RETRIEVAL_HIERARCHY_DIR`` when
    ``settings.RETRIEVAL_HIERARCHICAL`` is on; None otherwise or when it
    cannot be loaded (logged — retrieval then stays flat).
    """
    from advandeb_kb.config.settings import settings

    if not getattr(settings, "RETRIEVAL_HIERARCHICAL", False):
        return None
    directory = getattr(settings, "RETRIEVAL_HIERARCHY_DIR", "") or ""
    if not directory:
        logger.warning("RETRIEVAL_HIERARCHICAL is on but RETRIEVAL_HIERARCHY_DIR is empty; retrieval stays flat")
        return None
    try:
        index = HierarchyIndex.load(Path(directory).expanduser())
        model = index.manifest.get("model")
        if model and model != settings.EMBEDDING_MODEL:
            raise ValueError(f"index was built with {model!r}, queries are embedded with {settings.EMBEDDING_MODEL!r}")
    except Exception as exc:
        logger.warning("could not load the hierarchy index from %s (%s); retrieval stays flat", directory, exc)
        return None
    logger.info("hierarchy index loaded from %s: %s", directory, index.counts())
    return index
