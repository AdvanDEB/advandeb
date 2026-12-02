"""
Similarity layer of the knowledge base: distances between KB elements.

An *element* is anything that can be given one vector: a document, a section,
a stylized fact, a fact, a chunk. Every vector is an L2-normalised float32 row
of the same embedding model (``settings.EMBEDDING_MODEL``, the model the chunk
vectors in the vector store use), so cosine similarity is a dot product and
elements of different levels are comparable with each other.

What is in here
---------------
* ``Element`` / ``ElementSet`` / ``build_element_set`` / ``pool_by_ids``
    vectors for a level, from text, from a list of chunk vectors, or both;
    saved as ``<name>.npy`` + ``<name>.elements.jsonl``.
* ``topk_neighbors`` / ``neighbor_table`` / ``NeighborTable``
    exact cosine top-k, within a level or across two, in row batches: the
    88k x 88k fact case never holds more than one block of the score matrix.
* ``group_max_similarity`` / ``count_above``
    "best chunk of each document" and "how many elements above a threshold".
* ``cluster_louvain`` / ``cluster_hdbscan`` / ``cluster_agglomerative``,
  ``cluster_quality``, ``partition_agreement``, ``central_members``,
  ``ctfidf_labels``, ``cluster_isolation``
* ``linked_vs_random`` / ``link_recall_at_k``
    is the similarity higher where an independent signal (citation) says so?
* ``calibrate_threshold`` / ``coverage_rows`` / ``aggregate_coverage`` /
  ``threshold_sensitivity``
    coverage of stylized facts by the library.
* ``SimilarityIndex`` / ``related_documents``
    read side over a finished run directory.
* ``similar_to_edges`` / ``cluster_vertices`` / ``cluster_membership_edges``
    the ArangoDB shape of neighbours and clusters (see
    ``scripts/build_similarity_index.py persist``; nothing here writes).

Nothing in this module opens a database or the vector store. The build script
reads text from ArangoDB and embeds it itself.

Plugging in a new level (sections)
----------------------------------
A section is "a char range and the ordered chunk ids of one document". Given
the chunk ``ElementSet`` of a run::

    chunks = index.elements("chunk")
    sections = pool_by_ids(chunks, {section_id: [chunk ids...]}, level="section",
                           meta={section_id: {"document_id": ..., "char_start": ...}})
    table = neighbor_table(sections, sections, k=20, exclude_self=True)
    to_sf = neighbor_table(sections, index.elements("stylized_fact"), k=10)

or, from text: ``build_element_set("section", [Element(id, "section", text=...)], embedder)``.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import json
import math
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

import numpy as np

# --------------------------------------------------------------------------
# Defaults. Each one is either measured on the live corpus (see the delivery
# report of the run that introduced this module) or a resource bound.
# --------------------------------------------------------------------------

#: Neighbours kept per element in the stored tables.
DEFAULT_K = 20
#: Rows of the query side scored per block.
DEFAULT_BATCH_ROWS = 2048
#: Upper bound on the cells of one score block (rows x corpus size); 64M
#: float32 cells = 256 MB. The row batch shrinks to respect it.
MAX_BLOCK_CELLS = 64_000_000
#: Texts shorter than this carry no usable meaning ("k is 0.1 / dt.").
MIN_TEXT_CHARS = 20
#: Weight of the title+abstract vector in the combined document vector.
DOC_COMBINE_WEIGHT = 0.5
#: Neighbours used to build the kNN graph that is clustered.
CLUSTER_K = 15
#: Louvain resolution (1.0 = plain modularity).
CLUSTER_RESOLUTION = 1.0
#: Seeds of the two runs whose agreement is reported as stability.
CLUSTER_SEEDS = (0, 1)
#: Members listed as "most central" per cluster.
CENTRAL_MEMBERS = 5
#: Terms in a cluster's keyword label.
LABEL_TERMS = 6

#: Collection that holds each level in ArangoDB (storage proposal).
LEVEL_COLLECTIONS = {
    "document": "documents",
    "stylized_fact": "stylized_facts",
    "fact": "facts",
    "chunk": "chunks",
    "section": "sections",
}

EmbedFn = Callable[[Sequence[str]], np.ndarray]


# --------------------------------------------------------------------------
# Vectors
# --------------------------------------------------------------------------

def l2_normalize(x: np.ndarray, eps: float = 1e-12) -> np.ndarray:
    """Rows scaled to unit length, float32. All-zero rows stay zero."""
    arr = np.asarray(x, dtype=np.float32)
    single = arr.ndim == 1
    if single:
        arr = arr[None, :]
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    out = (arr / np.maximum(norms, eps)).astype(np.float32)
    return out[0] if single else out


def mean_pool(vectors: np.ndarray) -> np.ndarray:
    """One unit vector for a list of (chunk) vectors: the normalised mean."""
    arr = np.asarray(vectors, dtype=np.float32)
    if arr.ndim != 2 or arr.shape[0] == 0:
        raise ValueError("mean_pool needs a non-empty (m, d) array")
    return l2_normalize(arr.mean(axis=0))


def pool_groups(vectors: np.ndarray, group_index: np.ndarray, n_groups: int) -> Tuple[np.ndarray, np.ndarray]:
    """
    Normalised mean of ``vectors`` per group.

    Returns ``(pooled, counts)``; a group without rows gets a zero vector and
    count 0 (the caller decides what an empty element means).
    """
    vectors = np.asarray(vectors, dtype=np.float32)
    group_index = np.asarray(group_index, dtype=np.int64)
    if len(vectors) != len(group_index):
        raise ValueError("one group index per vector is required")
    sums = np.zeros((n_groups, vectors.shape[1]), dtype=np.float64)
    np.add.at(sums, group_index, vectors)
    counts = np.bincount(group_index, minlength=n_groups)
    return l2_normalize(sums), counts


def combine_vectors(a: np.ndarray, b: np.ndarray, weight_a: float = DOC_COMBINE_WEIGHT) -> np.ndarray:
    """
    Normalised weighted sum of two unit-vector sets, row by row.

    A zero row on one side (the element has no such vector) leaves the other
    side unchanged, so an element needs only one of the two.
    """
    a = np.asarray(a, dtype=np.float32)
    b = np.asarray(b, dtype=np.float32)
    if a.shape != b.shape:
        raise ValueError("combine_vectors needs two arrays of the same shape")
    return l2_normalize(weight_a * a + (1.0 - weight_a) * b)


@dataclass
class Element:
    """
    One thing to place in the similarity space.

    Give ``text`` (embedded by the model), ``chunk_vectors`` (an (m, d) array,
    mean-pooled), or both (combined with ``DOC_COMBINE_WEIGHT`` on the text).
    """

    id: str
    type: str
    text: Optional[str] = None
    chunk_vectors: Optional[np.ndarray] = None
    meta: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ElementSet:
    """The vectors of one level, with the id table that names the rows."""

    level: str
    ids: List[str]
    vectors: np.ndarray
    meta: List[Dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.vectors = np.ascontiguousarray(self.vectors, dtype=np.float32)
        if self.vectors.ndim != 2 or self.vectors.shape[0] != len(self.ids):
            raise ValueError(f"{self.level}: {len(self.ids)} ids for vectors of shape {self.vectors.shape}")
        if not self.meta:
            self.meta = [{} for _ in self.ids]
        if len(self.meta) != len(self.ids):
            raise ValueError(f"{self.level}: one meta row per id is required")
        self._index = {eid: i for i, eid in enumerate(self.ids)}
        if len(self._index) != len(self.ids):
            raise ValueError(f"{self.level}: duplicate element ids")

    def __len__(self) -> int:
        return len(self.ids)

    @property
    def dim(self) -> int:
        return int(self.vectors.shape[1])

    def index_of(self, element_id: str) -> int:
        try:
            return self._index[element_id]
        except KeyError:
            raise KeyError(f"no {self.level} element with id {element_id!r}") from None

    def __contains__(self, element_id: str) -> bool:
        return element_id in self._index

    def vector(self, element_id: str) -> np.ndarray:
        return self.vectors[self.index_of(element_id)]

    def subset(self, rows: Sequence[int], level: Optional[str] = None) -> "ElementSet":
        rows = list(rows)
        return ElementSet(level or self.level, [self.ids[i] for i in rows],
                          self.vectors[rows], [self.meta[i] for i in rows])

    # -- artifact round trip ------------------------------------------------

    def save(self, directory: Path, name: Optional[str] = None) -> Dict[str, Any]:
        """Write ``<name>.npy`` and ``<name>.elements.jsonl``; return their description."""
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        name = name or self.level
        npy = directory / f"{name}.npy"
        table = directory / f"{name}.elements.jsonl"
        np.save(npy, self.vectors)
        with table.open("w", encoding="utf-8") as fh:
            for row, (eid, meta) in enumerate(zip(self.ids, self.meta)):
                fh.write(json.dumps({"row": row, "id": eid, "level": self.level, **meta},
                                    ensure_ascii=False, default=str) + "\n")
        return {
            "name": name, "level": self.level, "count": len(self), "dim": self.dim,
            "vectors": npy.name, "elements": table.name,
            "bytes": npy.stat().st_size + table.stat().st_size,
        }

    @classmethod
    def load(cls, directory: Path, name: str, mmap: bool = False) -> "ElementSet":
        directory = Path(directory)
        vectors = np.load(directory / f"{name}.npy", mmap_mode="r" if mmap else None)
        ids: List[str] = []
        meta: List[Dict[str, Any]] = []
        level = name
        with (directory / f"{name}.elements.jsonl").open(encoding="utf-8") as fh:
            for line in fh:
                row = json.loads(line)
                row.pop("row", None)
                ids.append(row.pop("id"))
                level = row.pop("level", level)
                meta.append(row)
        return cls(level, ids, np.asarray(vectors), meta)


def build_element_set(
    level: str,
    elements: Iterable[Element],
    embed_fn: Optional[EmbedFn] = None,
    text_weight: float = DOC_COMBINE_WEIGHT,
) -> ElementSet:
    """
    Vectors for a list of elements of one level.

    Texts are embedded in one call to ``embed_fn`` (any callable returning an
    (n, d) array; ``Embedder`` wraps the project's EmbeddingService). Elements
    that carry chunk vectors are mean-pooled; with both, the two unit vectors
    are combined. An element with neither is an error: the caller filters what
    cannot be embedded and records why.
    """
    elements = list(elements)
    with_text = [i for i, e in enumerate(elements) if e.text and e.text.strip()]
    text_vecs: Dict[int, np.ndarray] = {}
    if with_text:
        if embed_fn is None:
            raise ValueError("elements carry text but no embed_fn was given")
        embedded = l2_normalize(np.asarray(embed_fn([elements[i].text for i in with_text])))
        if embedded.shape[0] != len(with_text):
            raise ValueError("embed_fn returned a different number of vectors than texts")
        text_vecs = {i: embedded[j] for j, i in enumerate(with_text)}

    rows: List[np.ndarray] = []
    for i, e in enumerate(elements):
        if e.type != level:
            raise ValueError(f"element {e.id!r} has type {e.type!r}, expected {level!r}")
        pooled = mean_pool(e.chunk_vectors) if e.chunk_vectors is not None and len(e.chunk_vectors) else None
        tvec = text_vecs.get(i)
        if tvec is not None and pooled is not None:
            rows.append(l2_normalize(text_weight * tvec + (1.0 - text_weight) * pooled))
        elif tvec is not None:
            rows.append(tvec)
        elif pooled is not None:
            rows.append(pooled)
        else:
            raise ValueError(f"element {e.id!r} has neither text nor chunk vectors")
    dim = rows[0].shape[0] if rows else 0
    vectors = np.vstack(rows) if rows else np.zeros((0, dim), dtype=np.float32)
    return ElementSet(level, [e.id for e in elements], vectors, [dict(e.meta) for e in elements])


def pool_by_ids(
    chunks: ElementSet,
    groups: Mapping[str, Sequence[str]],
    level: str,
    meta: Optional[Mapping[str, Dict[str, Any]]] = None,
) -> ElementSet:
    """
    An element set whose vectors are means of already-embedded chunk vectors.

    ``groups`` maps a new element id to the chunk ids it consists of (a
    section's ordered chunk ids, a document's chunks). No model is needed.
    Unknown chunk ids are an error; an element with no chunks is an error.
    """
    ids = list(groups)
    out = np.zeros((len(ids), chunks.dim), dtype=np.float32)
    metas: List[Dict[str, Any]] = []
    for row, eid in enumerate(ids):
        members = [chunks.index_of(cid) for cid in groups[eid]]
        if not members:
            raise ValueError(f"{level} element {eid!r} has no chunks")
        out[row] = mean_pool(chunks.vectors[members])
        m = dict((meta or {}).get(eid, {}))
        m.setdefault("n_chunks", len(members))
        metas.append(m)
    return ElementSet(level, ids, out, metas)


_YEAR = re.compile(r"\b(?:19|20)\d{2}[a-z]?\b")
_PAGES = re.compile(r"\b\d{1,5}\s?[-–]\s?\d{1,5}\b")


def is_reference_like(text: str, min_years: int = 4, min_page_ranges: int = 2) -> bool:
    """
    Does a chunk look like a slice of a reference list?

    A cheap heuristic (publication years plus page ranges in one ~600-char
    chunk), used only to measure how much a document vector built from *all*
    chunks owes to its bibliography when it is checked against citations.
    """
    if not text:
        return False
    return len(_YEAR.findall(text)) >= min_years and len(_PAGES.findall(text)) >= min_page_ranges


class Embedder:
    """
    Text -> unit float32 vectors, through the project's EmbeddingService.

    The service owns model choice and loading; this only asks the loaded model
    for numpy output in batches (``EmbeddingService.embed_batch`` returns
    Python float lists, which is 2.4 GB of objects for the library's chunks).
    """

    def __init__(self, model_name: Optional[str] = None, device: Optional[str] = None,
                 batch_size: int = 256, service: Any = None):
        if service is None:
            from advandeb_kb.services.embedding_service import EmbeddingService

            service = EmbeddingService(model_name)
        self.service = service
        self.device = device
        self.batch_size = batch_size
        self.texts_embedded = 0
        self.seconds = 0.0

    @property
    def model_name(self) -> str:
        return self.service.model_name

    def __call__(self, texts: Sequence[str]) -> np.ndarray:
        import time

        self.service._load()
        model = self.service._model
        started = time.time()
        out = model.encode(
            list(texts), batch_size=self.batch_size, show_progress_bar=False,
            convert_to_numpy=True, normalize_embeddings=True, device=self.device,
        )
        self.seconds += time.time() - started
        self.texts_embedded += len(texts)
        return np.asarray(out, dtype=np.float32)


def pick_gpu(min_free_mib: int = 2000) -> Optional[int]:
    """Index of the GPU with the most free memory, or None (no GPU / too little)."""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,memory.free", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=20, check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    best: Optional[Tuple[int, int]] = None
    for line in out.strip().splitlines():
        try:
            idx, free = (int(p.strip()) for p in line.split(","))
        except ValueError:
            continue
        if best is None or free > best[1]:
            best = (idx, free)
    if best is None or best[1] < min_free_mib:
        return None
    return best[0]


# --------------------------------------------------------------------------
# Exact top-k cosine neighbours
# --------------------------------------------------------------------------

def _rows_per_block(n_corpus: int, batch_rows: int) -> int:
    return max(1, min(batch_rows, MAX_BLOCK_CELLS // max(1, n_corpus)))


def topk_neighbors(
    queries: np.ndarray,
    corpus: np.ndarray,
    k: int = DEFAULT_K,
    *,
    exclude_self: bool = False,
    batch_rows: int = DEFAULT_BATCH_ROWS,
    device: Optional[str] = None,
) -> Tuple[np.ndarray, np.ndarray]:
    """
    Exact top-``k`` rows of ``corpus`` for every row of ``queries`` by dot
    product (cosine, for unit vectors).

    Returns ``(indices, scores)`` of shape (n_queries, k), best first, ties by
    lower index. With ``exclude_self`` the two sides must be the same set and
    row i never lists i (an identical *other* row still does). If the corpus
    has fewer than k candidates the tail is padded with index -1 / score NaN.

    Only ``batch_rows`` query rows are scored at a time, so memory is
    O(batch_rows x len(corpus)) whatever the number of queries. ``device``
    (e.g. "cuda") does the same blocks in torch.
    """
    Q = np.ascontiguousarray(queries, dtype=np.float32)
    X = np.ascontiguousarray(corpus, dtype=np.float32)
    nq, n = Q.shape[0], X.shape[0]
    if exclude_self and nq != n:
        raise ValueError("exclude_self needs queries and corpus to be the same set")
    if k < 1:
        raise ValueError("k must be >= 1")
    indices = np.full((nq, k), -1, dtype=np.int32)
    scores = np.full((nq, k), np.nan, dtype=np.float32)
    k_eff = min(k, n - (1 if exclude_self else 0))
    if nq == 0 or k_eff <= 0:
        return indices, scores
    step = _rows_per_block(n, batch_rows)

    if device and device != "cpu":
        import torch

        Xt = torch.from_numpy(X).to(device)
        for s in range(0, nq, step):
            e = min(nq, s + step)
            S = torch.from_numpy(Q[s:e]).to(device) @ Xt.T
            if exclude_self:
                ar = torch.arange(e - s, device=device)
                S[ar, ar + s] = float("-inf")
            vals, idx = torch.topk(S, k_eff, dim=1, largest=True, sorted=True)
            indices[s:e, :k_eff] = idx.cpu().numpy().astype(np.int32)
            scores[s:e, :k_eff] = vals.cpu().numpy()
        del Xt
        return indices, scores

    for s in range(0, nq, step):
        e = min(nq, s + step)
        S = Q[s:e] @ X.T
        if exclude_self:
            ar = np.arange(e - s)
            S[ar, ar + s] = -np.inf
        if k_eff < n:
            part = np.argpartition(-S, k_eff - 1, axis=1)[:, :k_eff]
        else:
            part = np.tile(np.arange(n), (e - s, 1))
        ps = np.take_along_axis(S, part, axis=1)
        order = np.lexsort((part, -ps), axis=1)
        indices[s:e, :k_eff] = np.take_along_axis(part, order, axis=1)
        scores[s:e, :k_eff] = np.take_along_axis(ps, order, axis=1)
    return indices, scores


@dataclass
class NeighborTable:
    """Top-k neighbours of every element of ``src`` among the elements of ``dst``."""

    src_level: str
    dst_level: str
    src_ids: List[str]
    dst_ids: List[str]
    indices: np.ndarray
    scores: np.ndarray

    @property
    def name(self) -> str:
        return f"{self.src_level}__{self.dst_level}"

    @property
    def k(self) -> int:
        return int(self.indices.shape[1])

    def rows(self) -> Iterator[Tuple[str, str, float, int]]:
        """(id, neighbour id, score, rank) with rank starting at 1."""
        for i, sid in enumerate(self.src_ids):
            for r in range(self.indices.shape[1]):
                j = int(self.indices[i, r])
                if j < 0:
                    break
                yield sid, self.dst_ids[j], float(self.scores[i, r]), r + 1

    def neighbors_of(self, element_id: str, k: Optional[int] = None) -> List[Tuple[str, float, int]]:
        i = self._src_index[element_id]
        out = []
        for r in range(min(k or self.k, self.k)):
            j = int(self.indices[i, r])
            if j < 0:
                break
            out.append((self.dst_ids[j], float(self.scores[i, r]), r + 1))
        return out

    def __post_init__(self) -> None:
        self._src_index = {sid: i for i, sid in enumerate(self.src_ids)}

    def save(self, directory: Path, csv_too: bool = True) -> Dict[str, Any]:
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        npz = directory / f"{self.name}.npz"
        np.savez_compressed(
            npz, indices=self.indices, scores=self.scores,
            src_ids=np.asarray(self.src_ids, dtype=str), dst_ids=np.asarray(self.dst_ids, dtype=str),
            levels=np.asarray([self.src_level, self.dst_level], dtype=str),
        )
        info = {"name": self.name, "src": self.src_level, "dst": self.dst_level,
                "rows": len(self.src_ids), "k": self.k, "npz": npz.name, "bytes": npz.stat().st_size}
        if csv_too:
            path = directory / f"{self.name}.csv.gz"
            with gzip.open(path, "wt", encoding="utf-8", newline="") as fh:
                w = csv.writer(fh)
                w.writerow(["id", "neighbour_id", "score", "rank"])
                for sid, did, score, rank in self.rows():
                    w.writerow([sid, did, f"{score:.6f}", rank])
            info["csv"] = path.name
            info["bytes"] += path.stat().st_size
        return info

    @classmethod
    def load(cls, directory: Path, name: str) -> "NeighborTable":
        with np.load(Path(directory) / f"{name}.npz") as z:
            src_level, dst_level = (str(v) for v in z["levels"])
            return cls(src_level, dst_level, [str(v) for v in z["src_ids"]], [str(v) for v in z["dst_ids"]],
                       z["indices"], z["scores"])


def neighbor_table(
    src: ElementSet,
    dst: ElementSet,
    k: int = DEFAULT_K,
    *,
    exclude_self: Optional[bool] = None,
    batch_rows: int = DEFAULT_BATCH_ROWS,
    device: Optional[str] = None,
) -> NeighborTable:
    """Top-k of ``dst`` for every element of ``src``. Self is excluded when both are the same set."""
    if exclude_self is None:
        exclude_self = src is dst
    idx, sc = topk_neighbors(src.vectors, dst.vectors, k, exclude_self=exclude_self,
                             batch_rows=batch_rows, device=device)
    return NeighborTable(src.level, dst.level, list(src.ids), list(dst.ids), idx, sc)


def group_max_similarity(
    queries: np.ndarray,
    corpus: np.ndarray,
    group_index: np.ndarray,
    n_groups: int,
    *,
    batch_rows: int = 256,
    fill: float = -1.0,
) -> np.ndarray:
    """
    For every query, the best score inside each group of corpus rows.

    ``group_index[j]`` is the group (document) of corpus row j (chunk). The
    result is (n_queries, n_groups): "how close does the closest chunk of each
    document come to this stylized fact". Groups without rows get ``fill``.
    """
    Q = np.ascontiguousarray(queries, dtype=np.float32)
    X = np.asarray(corpus, dtype=np.float32)
    group_index = np.asarray(group_index, dtype=np.int64)
    if len(group_index) != len(X):
        raise ValueError("one group index per corpus row is required")
    out = np.full((Q.shape[0], n_groups), fill, dtype=np.float32)
    if len(X) == 0 or Q.shape[0] == 0:
        return out
    order = np.argsort(group_index, kind="stable")
    Xs = np.ascontiguousarray(X[order])
    present, starts = np.unique(group_index[order], return_index=True)
    step = _rows_per_block(len(Xs), batch_rows)
    for s in range(0, Q.shape[0], step):
        e = min(Q.shape[0], s + step)
        S = Q[s:e] @ Xs.T
        out[s:e, present] = np.maximum.reduceat(S, starts, axis=1)
    return out


def count_above(
    queries: np.ndarray,
    corpus: np.ndarray,
    thresholds: Sequence[float],
    *,
    batch_rows: int = 256,
) -> np.ndarray:
    """(n_queries, n_thresholds) counts of corpus rows with score >= threshold."""
    Q = np.ascontiguousarray(queries, dtype=np.float32)
    X = np.ascontiguousarray(corpus, dtype=np.float32)
    out = np.zeros((Q.shape[0], len(thresholds)), dtype=np.int64)
    if len(X) == 0:
        return out
    step = _rows_per_block(len(X), batch_rows)
    for s in range(0, Q.shape[0], step):
        e = min(Q.shape[0], s + step)
        S = Q[s:e] @ X.T
        for t, thr in enumerate(thresholds):
            out[s:e, t] = (S >= thr).sum(axis=1)
    return out


def tail_counts(queries: np.ndarray, corpus: np.ndarray, grid: Sequence[float], *, batch_rows: int = 256) -> np.ndarray:
    """
    Over *all* query-corpus pairs, how many score >= each value of the
    ascending ``grid``. One histogram per block; no matrix is kept.
    """
    Q = np.ascontiguousarray(queries, dtype=np.float32)
    X = np.ascontiguousarray(corpus, dtype=np.float32)
    grid = np.asarray(grid, dtype=np.float64)
    below = np.zeros(len(grid), dtype=np.int64)  # pairs scoring < grid[i]
    total = 0
    step = _rows_per_block(max(1, len(X)), batch_rows)
    for s in range(0, Q.shape[0], step):
        block = np.sort((Q[s:s + step] @ X.T).ravel())
        below += np.searchsorted(block, grid.astype(np.float32), side="left")
        total += block.size
    return total - below


def pair_scores(vectors_a: np.ndarray, rows_a: np.ndarray, vectors_b: np.ndarray, rows_b: np.ndarray) -> np.ndarray:
    """Cosine of listed pairs (a[rows_a[i]], b[rows_b[i]]), without a matrix."""
    out = np.empty(len(rows_a), dtype=np.float32)
    for s in range(0, len(rows_a), 65536):
        e = s + 65536
        out[s:e] = np.einsum("ij,ij->i", vectors_a[rows_a[s:e]], vectors_b[rows_b[s:e]])
    return out


# --------------------------------------------------------------------------
# Clustering
# --------------------------------------------------------------------------

def knn_graph(indices: np.ndarray, scores: np.ndarray, *, k: Optional[int] = None,
              mutual: bool = False, min_score: float = 0.0):
    """
    Undirected weighted graph over the rows of a within-level neighbour table.

    An edge i-j exists if j is among i's first ``k`` neighbours or the reverse
    (``mutual``: and the reverse); its weight is the cosine. Every row is a
    node, so an element without edges ends up as a singleton cluster.
    """
    import networkx as nx

    n = indices.shape[0]
    kk = indices.shape[1] if k is None else min(k, indices.shape[1])
    G = nx.Graph()
    G.add_nodes_from(range(n))
    neigh = [set(int(j) for j in indices[i, :kk] if j >= 0) for i in range(n)] if mutual else None
    for i in range(n):
        for r in range(kk):
            j = int(indices[i, r])
            if j < 0 or j == i:
                continue
            w = float(scores[i, r])
            if not (w >= min_score):
                continue
            if mutual and i not in neigh[j]:
                continue
            if G.has_edge(i, j):
                if w > G[i][j]["weight"]:
                    G[i][j]["weight"] = w
            else:
                G.add_edge(i, j, weight=w)
    return G


def relabel_by_size(labels: Sequence[int]) -> np.ndarray:
    """Cluster ids renumbered 0..n-1 from largest to smallest; noise (-1) kept."""
    labels = np.asarray(labels, dtype=np.int64)
    out = np.full(labels.shape, -1, dtype=np.int64)
    members: Dict[int, List[int]] = {}
    for i, lab in enumerate(labels):
        if lab >= 0:
            members.setdefault(int(lab), []).append(i)
    ordered = sorted(members.values(), key=lambda m: (-len(m), m[0]))
    for new, rows in enumerate(ordered):
        out[rows] = new
    return out


def cluster_louvain(indices: np.ndarray, scores: np.ndarray, *, k: int = CLUSTER_K,
                    resolution: float = CLUSTER_RESOLUTION, seed: int = 0,
                    mutual: bool = False, min_score: float = 0.0) -> Tuple[np.ndarray, float]:
    """Louvain communities of the kNN graph. Returns (labels by size, modularity)."""
    import networkx as nx

    G = knn_graph(indices, scores, k=k, mutual=mutual, min_score=min_score)
    communities = nx.community.louvain_communities(G, weight="weight", resolution=resolution, seed=seed)
    labels = np.full(indices.shape[0], -1, dtype=np.int64)
    for c, nodes in enumerate(communities):
        labels[list(nodes)] = c
    modularity = nx.community.modularity(G, communities, weight="weight") if G.number_of_edges() else 0.0
    return relabel_by_size(labels), float(modularity)


def cluster_hdbscan(vectors: np.ndarray, *, min_cluster_size: int = 8, min_samples: Optional[int] = None) -> np.ndarray:
    """HDBSCAN on unit vectors (euclidean on unit vectors orders pairs like cosine). -1 = noise."""
    from sklearn.cluster import HDBSCAN

    labels = HDBSCAN(min_cluster_size=min_cluster_size, min_samples=min_samples,
                     metric="euclidean", copy=True).fit_predict(np.asarray(vectors, dtype=np.float64))
    return relabel_by_size(labels)


def cluster_agglomerative(vectors: np.ndarray, *, n_clusters: int) -> np.ndarray:
    """Average-linkage agglomerative clustering on cosine distance."""
    from sklearn.cluster import AgglomerativeClustering

    labels = AgglomerativeClustering(n_clusters=n_clusters, metric="cosine", linkage="average").fit_predict(vectors)
    return relabel_by_size(labels)


def cluster_sizes(labels: Sequence[int]) -> List[int]:
    labels = np.asarray(labels)
    return sorted((int(c) for c in np.bincount(labels[labels >= 0])), reverse=True) if (labels >= 0).any() else []


def cluster_quality(vectors: np.ndarray, labels: Sequence[int], modularity: Optional[float] = None) -> Dict[str, Any]:
    """Count, size distribution, noise and singleton share, cosine silhouette."""
    labels = np.asarray(labels)
    sizes = cluster_sizes(labels)
    n = len(labels)
    kept = labels >= 0
    out: Dict[str, Any] = {
        "n_elements": int(n),
        "n_clusters": len(sizes),
        "noise_share": float((~kept).mean()) if n else 0.0,
        "singleton_clusters": int(sum(1 for s in sizes if s == 1)),
        "singleton_share": float(sum(1 for s in sizes if s == 1) / n) if n else 0.0,
        "size_max": sizes[0] if sizes else 0,
        "size_median": float(np.median(sizes)) if sizes else 0.0,
        "size_min": sizes[-1] if sizes else 0,
        "sizes": sizes,
        "modularity": modularity,
        "silhouette_cosine": None,
    }
    multi = [c for c, s in enumerate(np.bincount(labels[kept])) if s > 0] if kept.any() else []
    if len(multi) >= 2 and kept.sum() > len(multi):
        from sklearn.metrics import silhouette_score

        out["silhouette_cosine"] = float(silhouette_score(np.asarray(vectors)[kept], labels[kept], metric="cosine"))
    return out


def partition_agreement(a: Sequence[int], b: Sequence[int]) -> Dict[str, float]:
    """Adjusted Rand index and adjusted mutual information of two labelings."""
    from sklearn.metrics import adjusted_mutual_info_score, adjusted_rand_score

    return {"ari": float(adjusted_rand_score(a, b)), "ami": float(adjusted_mutual_info_score(a, b))}


def cluster_centroids(vectors: np.ndarray, labels: Sequence[int]) -> np.ndarray:
    labels = np.asarray(labels)
    n_clusters = int(labels.max()) + 1 if (labels >= 0).any() else 0
    kept = labels >= 0
    cents, _ = pool_groups(np.asarray(vectors)[kept], labels[kept], n_clusters)
    return cents


def central_members(vectors: np.ndarray, labels: Sequence[int], top_n: int = CENTRAL_MEMBERS) -> Dict[int, List[Tuple[int, float]]]:
    """Per cluster, the rows closest to the cluster centroid: [(row, cosine to centroid)]."""
    labels = np.asarray(labels)
    cents = cluster_centroids(vectors, labels)
    out: Dict[int, List[Tuple[int, float]]] = {}
    for c in range(len(cents)):
        rows = np.flatnonzero(labels == c)
        sims = np.asarray(vectors)[rows] @ cents[c]
        order = np.lexsort((rows, -sims))[:top_n]
        out[c] = [(int(rows[i]), float(sims[i])) for i in order]
    return out


def cluster_isolation(vectors: np.ndarray, labels: Sequence[int], indices: Optional[np.ndarray] = None,
                      k: Optional[int] = None) -> Dict[int, Dict[str, Any]]:
    """
    How far each cluster stands from the rest.

    ``cohesion``: mean cosine of members to their centroid;
    ``nearest_cluster`` / ``nearest_centroid_sim``: the closest other centroid
    (low = isolated); ``external_edge_share``: share of the members' kNN edges
    that leave the cluster (needs the neighbour ``indices``).
    """
    labels = np.asarray(labels)
    cents = cluster_centroids(vectors, labels)
    out: Dict[int, Dict[str, Any]] = {}
    cc = cents @ cents.T if len(cents) else np.zeros((0, 0))
    for c in range(len(cents)):
        rows = np.flatnonzero(labels == c)
        row: Dict[str, Any] = {"size": int(len(rows)),
                               "cohesion": float((np.asarray(vectors)[rows] @ cents[c]).mean())}
        if len(cents) > 1:
            others = cc[c].copy()
            others[c] = -np.inf
            row["nearest_cluster"] = int(np.argmax(others))
            row["nearest_centroid_sim"] = float(others.max())
        else:
            row["nearest_cluster"] = None
            row["nearest_centroid_sim"] = None
        if indices is not None:
            nb = indices[rows][:, : (k or indices.shape[1])]
            valid = nb >= 0
            ext = (labels[np.where(valid, nb, 0)] != c) & valid
            row["external_edge_share"] = float(ext.sum() / max(1, valid.sum()))
        out[c] = row
    return out


_TOKEN = r"(?u)\b[a-zA-Z][a-zA-Z\-]{2,}\b"


def ctfidf_labels(texts: Sequence[str], labels: Sequence[int], top_n: int = LABEL_TERMS,
                  ngram_range: Tuple[int, int] = (1, 2), extra_stop_words: Iterable[str] = ()) -> Dict[int, List[str]]:
    """
    Keyword label per cluster by a class-based TF-IDF (no LLM).

    All texts of a cluster form one class document. A term scores
    p(term | class) * log(p(term | class) / p(term)): its frequency in the
    class, weighted by how much more frequent it is there than in the whole
    corpus. The usual c-TF-IDF weight log(1 + A / f) barely separates terms
    when there are few, large classes that all use the same vocabulary
    ("energy", "model", "growth" led every label of this library); the lift
    does. Terms no more frequent in the class than overall are never used. A
    term whose words are all already in the label is skipped.
    """
    from sklearn.feature_extraction.text import ENGLISH_STOP_WORDS, CountVectorizer

    labels = np.asarray(labels)
    clusters = sorted(int(c) for c in set(labels.tolist()) if c >= 0)
    if not clusters:
        return {}
    class_docs = [" ".join(texts[i] or "" for i in np.flatnonzero(labels == c)) for c in clusters]
    stop = sorted(set(ENGLISH_STOP_WORDS) | {w.lower() for w in extra_stop_words})
    vec = CountVectorizer(stop_words=stop, ngram_range=ngram_range, token_pattern=_TOKEN, max_features=200_000)
    try:
        X = vec.fit_transform(class_docs).astype(np.float64)
    except ValueError:  # empty vocabulary
        return {c: [] for c in clusters}
    terms = vec.get_feature_names_out()
    class_len = np.asarray(X.sum(axis=1)).ravel()
    freq = np.asarray(X.sum(axis=0)).ravel()
    overall = freq / max(freq.sum(), 1.0)
    out: Dict[int, List[str]] = {}
    for row, c in enumerate(clusters):
        tf = np.asarray(X[row].todense()).ravel() / max(class_len[row], 1.0)
        with np.errstate(divide="ignore", invalid="ignore"):
            lift = np.where(tf > 0, np.log(tf / np.maximum(overall, 1e-12)), 0.0)
        score = tf * np.maximum(lift, 0.0)
        chosen: List[str] = []
        seen_words: set = set()
        for j in np.lexsort((np.arange(len(score)), -score)):
            if score[j] <= 0 or len(chosen) >= top_n:
                break
            words = terms[j].split()
            if all(w in seen_words for w in words):
                continue
            if len(words) == 1 and any(words[0] in t.split() for t in chosen):
                continue
            chosen.append(str(terms[j]))
            seen_words.update(words)
        out[c] = chosen
    return out


# --------------------------------------------------------------------------
# Is the similarity meaningful? (independent link signal)
# --------------------------------------------------------------------------

def auc_pos_vs_neg(pos: np.ndarray, neg: np.ndarray) -> float:
    """P(a positive pair scores above a negative pair), ties counted half."""
    from scipy.stats import rankdata

    pos, neg = np.asarray(pos, dtype=np.float64), np.asarray(neg, dtype=np.float64)
    if len(pos) == 0 or len(neg) == 0:
        return float("nan")
    ranks = rankdata(np.concatenate([pos, neg]))
    return float((ranks[: len(pos)].sum() - len(pos) * (len(pos) + 1) / 2.0) / (len(pos) * len(neg)))


def linked_vs_random(vectors: np.ndarray, links: Sequence[Tuple[int, int]], *, n_random: int = 200_000,
                     seed: int = 0) -> Dict[str, Any]:
    """
    Cosine of linked pairs (rows i, j) against random pairs of the same set.

    Random pairs are drawn uniformly among non-identical, non-linked pairs.
    """
    vectors = np.asarray(vectors, dtype=np.float32)
    n = len(vectors)
    linked = sorted({(min(i, j), max(i, j)) for i, j in links if i != j})
    if not linked or n < 3:
        return {"n_linked_pairs": len(linked), "supported": False}
    la = np.asarray([p[0] for p in linked])
    lb = np.asarray([p[1] for p in linked])
    pos = pair_scores(vectors, la, vectors, lb)
    rng = np.random.default_rng(seed)
    ra = rng.integers(0, n, size=n_random)
    rb = rng.integers(0, n, size=n_random)
    link_set = set(linked)
    keep = np.asarray([a != b and (min(a, b), max(a, b)) not in link_set for a, b in zip(ra.tolist(), rb.tolist())])
    neg = pair_scores(vectors, ra[keep], vectors, rb[keep])
    pooled_sd = math.sqrt((pos.var() + neg.var()) / 2.0) or float("nan")
    return {
        "supported": True,
        "n_linked_pairs": int(len(pos)),
        "n_random_pairs": int(len(neg)),
        "linked_mean": float(pos.mean()), "linked_median": float(np.median(pos)),
        "random_mean": float(neg.mean()), "random_median": float(np.median(neg)),
        "difference_of_means": float(pos.mean() - neg.mean()),
        "cohens_d": float((pos.mean() - neg.mean()) / pooled_sd),
        "auc": auc_pos_vs_neg(pos, neg),
    }


def link_recall_at_k(indices: np.ndarray, links: Mapping[int, Iterable[int]],
                     ks: Sequence[int] = (5, 10, 20)) -> Dict[str, Any]:
    """
    How many of an element's linked elements are among its top-k neighbours.

    ``links[i]`` is the set of rows linked to row i (undirected: cited or
    citing). Reports, per k: micro recall (links found / links), macro recall
    (mean over elements with links), precision, and the precision a random
    neighbour list would have (mean links per element / (n - 1)).
    """
    n = indices.shape[0]
    links = {int(i): {int(j) for j in js if int(j) != int(i)} for i, js in links.items()}
    links = {i: js for i, js in links.items() if js}
    total = sum(len(js) for js in links.values())
    out: Dict[str, Any] = {"n_elements_with_links": len(links), "n_links_directed": total, "per_k": {}}
    if not links:
        return out
    chance = (total / len(links)) / max(1, n - 1)
    for k in ks:
        kk = min(k, indices.shape[1])
        found, macro = 0, []
        for i, js in links.items():
            hit = len(js.intersection(int(j) for j in indices[i, :kk] if j >= 0))
            found += hit
            macro.append(hit / len(js))
        out["per_k"][str(k)] = {
            "micro_recall": found / total,
            "macro_recall": float(np.mean(macro)),
            "precision": found / (len(links) * kk),
            "chance_precision": chance,
            "lift_over_chance": (found / (len(links) * kk)) / chance if chance else None,
        }
    return out


def neighbor_overlap(a: np.ndarray, b: np.ndarray, k: int = 10) -> float:
    """Mean Jaccard overlap of two neighbour lists (first k) for the same rows."""
    kk = min(k, a.shape[1], b.shape[1])
    vals = []
    for i in range(a.shape[0]):
        sa = {int(x) for x in a[i, :kk] if x >= 0}
        sb = {int(x) for x in b[i, :kk] if x >= 0}
        if sa or sb:
            vals.append(len(sa & sb) / len(sa | sb))
    return float(np.mean(vals)) if vals else float("nan")


# --------------------------------------------------------------------------
# Coverage of stylized facts by the library
# --------------------------------------------------------------------------

def calibrate_from_counts(grid: Sequence[float], tp: np.ndarray, fp: np.ndarray, n_pos: int, n_neg: int) -> Dict[str, Any]:
    """
    Threshold choice from counts at or above each grid value.

    ``tp[i]`` / ``fp[i]``: judged-related / other pairs scoring >= grid[i].
    Returns the F1-optimal and Youden-J-optimal thresholds, the threshold at
    which one false pair per ``1 / target`` negatives passes, and a coarse
    curve. With unjudged related pairs among the negatives (pooled labels)
    precision is a lower bound.
    """
    grid = np.asarray(grid, dtype=np.float64)
    tp = np.asarray(tp, dtype=np.float64)
    fp = np.asarray(fp, dtype=np.float64)
    recall = tp / max(1, n_pos)
    fpr = fp / max(1, n_neg)
    precision = np.where(tp + fp > 0, tp / np.maximum(tp + fp, 1), 0.0)
    f1 = np.where(precision + recall > 0, 2 * precision * recall / np.maximum(precision + recall, 1e-12), 0.0)
    youden = recall - fpr

    def at(i: int) -> Dict[str, float]:
        return {"threshold": round(float(grid[i]), 4), "precision": float(precision[i]), "recall": float(recall[i]),
                "false_positive_rate": float(fpr[i]), "f1": float(f1[i]), "youden_j": float(youden[i]),
                "pairs_above": int(tp[i] + fp[i])}

    coarse = [at(int(np.argmin(np.abs(grid - t)))) for t in np.arange(0.2, 0.8001, 0.05)]
    return {
        "supported": bool(n_pos > 0 and n_neg > 0), "n_pos": int(n_pos), "n_neg": int(n_neg),
        "f1_optimal": at(int(np.argmax(f1))),
        "youden_optimal": at(int(np.argmax(youden))),
        "curve": coarse,
    }


THRESHOLD_GRID = np.round(np.arange(0.05, 0.9501, 0.005), 4)


def calibrate_threshold(pos: np.ndarray, neg: np.ndarray, *, grid: Optional[Sequence[float]] = None) -> Dict[str, Any]:
    """
    Where to cut a similarity so that it separates judged-related pairs
    (``pos``) from the rest (``neg``): see ``calibrate_from_counts``; adds the
    AUC and the quantiles of both score distributions.
    """
    pos = np.sort(np.asarray(pos, dtype=np.float64))
    neg = np.sort(np.asarray(neg, dtype=np.float64))
    if len(pos) == 0 or len(neg) == 0:
        return {"supported": False, "n_pos": int(len(pos)), "n_neg": int(len(neg))}
    grid = np.asarray(grid if grid is not None else THRESHOLD_GRID)
    tp = len(pos) - np.searchsorted(pos, grid, side="left")
    fp = len(neg) - np.searchsorted(neg, grid, side="left")
    out = calibrate_from_counts(grid, tp, fp, len(pos), len(neg))
    sample_neg = neg if len(neg) <= 2_000_000 else neg[:: len(neg) // 2_000_000]
    out.update({
        "auc": auc_pos_vs_neg(pos, sample_neg),
        "pos_mean": float(pos.mean()), "neg_mean": float(neg.mean()),
        "pos_quantiles": {q: float(np.quantile(pos, float(q))) for q in ("0.1", "0.25", "0.5", "0.75")},
        "neg_quantiles": {q: float(np.quantile(neg, float(q))) for q in ("0.5", "0.9", "0.99", "0.999")},
    })
    return out


COVERAGE_KEY_FIELDS = ("n_docs", "n_similar_facts", "n_support", "best_doc_sim")
#: Documents averaged for the threshold-free coverage indicator ``top_docs_mean_sim``.
TOP_DOCS_MEAN = 10


def coverage_rows(
    sf_ids: Sequence[str],
    sf_meta: Sequence[Mapping[str, Any]],
    doc_max: np.ndarray,
    doc_ids: Sequence[str],
    doc_threshold: float,
    *,
    n_similar_facts: Optional[Sequence[int]] = None,
    n_fact_docs: Optional[Sequence[int]] = None,
    n_support: Optional[Sequence[int]] = None,
    n_oppose: Optional[Sequence[int]] = None,
) -> List[Dict[str, Any]]:
    """
    One coverage row per stylized fact, ranked weakest first.

    ``doc_max[i, j]`` is the best chunk-or-document cosine of library document
    j to stylized fact i. ``n_docs`` counts documents at or above
    ``doc_threshold``; ``top_docs_mean_sim`` is the mean of the ``TOP_DOCS_MEAN``
    best documents and needs no threshold. Rank 1 is the weakest: fewest documents, then fewest
    similar facts, then fewest ``sf_support`` edges, then lowest best score.
    """
    doc_max = np.asarray(doc_max)
    n = len(sf_ids)

    def col(values: Optional[Sequence[int]]) -> List[int]:
        return [0] * n if values is None else [int(v) for v in values]

    sim_facts, fact_docs, support, oppose = col(n_similar_facts), col(n_fact_docs), col(n_support), col(n_oppose)
    n_docs = (doc_max >= doc_threshold).sum(axis=1) if doc_max.size else np.zeros(n, dtype=int)
    best = doc_max.argmax(axis=1) if doc_max.size else np.zeros(n, dtype=int)
    top = min(TOP_DOCS_MEAN, doc_max.shape[1]) if doc_max.size else 0
    top_mean = (np.sort(doc_max, axis=1)[:, -top:].mean(axis=1) if top else np.full(n, np.nan))
    rows: List[Dict[str, Any]] = []
    for i, sid in enumerate(sf_ids):
        rows.append({
            "sf_id": sid,
            **{k: sf_meta[i].get(k) for k in ("sf_number", "category", "statement") if k in sf_meta[i]},
            "n_docs": int(n_docs[i]),
            "best_doc_sim": float(doc_max[i, best[i]]) if doc_max.size else float("nan"),
            "best_doc_id": doc_ids[int(best[i])] if doc_max.size else None,
            "top_docs_mean_sim": float(top_mean[i]),
            "n_similar_facts": sim_facts[i],
            "n_fact_docs": fact_docs[i],
            "n_support": support[i],
            "n_oppose": oppose[i],
        })
    order = sorted(range(n), key=lambda i: tuple(rows[i][f] for f in COVERAGE_KEY_FIELDS) + (rows[i]["sf_id"],))
    for rank, i in enumerate(order, start=1):
        rows[i]["weakness_rank"] = rank
    return [rows[i] for i in order]


def aggregate_coverage(rows: Sequence[Mapping[str, Any]], key: str = "category") -> List[Dict[str, Any]]:
    """Coverage per group of stylized facts (category), weakest group first."""
    groups: Dict[Any, List[Mapping[str, Any]]] = {}
    for r in rows:
        groups.setdefault(r.get(key), []).append(r)
    out = []
    for g, rs in groups.items():
        nd = np.asarray([r["n_docs"] for r in rs], dtype=float)
        nf = np.asarray([r["n_similar_facts"] for r in rs], dtype=float)
        ns = np.asarray([r["n_support"] for r in rs], dtype=float)
        out.append({
            key: g, "n_sf": len(rs),
            "mean_n_docs": float(nd.mean()), "median_n_docs": float(np.median(nd)),
            "share_sf_without_docs": float((nd == 0).mean()),
            "mean_n_similar_facts": float(nf.mean()), "median_n_similar_facts": float(np.median(nf)),
            "share_sf_without_similar_facts": float((nf == 0).mean()),
            "total_support": int(ns.sum()), "share_sf_without_support": float((ns == 0).mean()),
            "mean_best_doc_sim": float(np.mean([r["best_doc_sim"] for r in rs])),
        })
    out.sort(key=lambda r: (r["median_n_docs"], r["mean_n_docs"], str(r[key])))
    return out


def threshold_sensitivity(doc_max: np.ndarray, thresholds: Sequence[float], reference: float,
                          *, bottom_n: Sequence[int] = (50, 300), groups: Optional[Sequence[Any]] = None) -> List[Dict[str, Any]]:
    """
    How much the weakest-first ranking moves when the threshold does.

    Per threshold: Spearman correlation of the per-SF document counts with
    those at ``reference`` and with the threshold-free ``top_docs_mean_sim``;
    overlap of the N weakest SFs for each N of ``bottom_n`` (ordered by count,
    then best score - so while more than N SFs have no document at all, the N
    weakest are simply the N lowest best scores, whatever the threshold);
    share of SFs with no document; and, with ``groups`` (the category of each
    SF), the Spearman correlation of the group means.
    """
    from scipy.stats import spearmanr

    doc_max = np.asarray(doc_max)
    best = doc_max.max(axis=1)
    top = min(TOP_DOCS_MEAN, doc_max.shape[1])
    top_mean = np.sort(doc_max, axis=1)[:, -top:].mean(axis=1)

    def counts(t: float) -> np.ndarray:
        return (doc_max >= t).sum(axis=1)

    def bottom(c: np.ndarray, n: int) -> set:
        return set(np.lexsort((best, c))[:n].tolist())

    def rho(a, b) -> float:
        return float(spearmanr(a, b).correlation) if np.std(a) > 0 and np.std(b) > 0 else float("nan")

    def group_means(c: np.ndarray) -> List[float]:
        labels = sorted({str(g) for g in groups})
        arr = np.asarray([str(g) for g in groups])
        return [float(c[arr == lab].mean()) for lab in labels]

    ref = counts(reference)
    out = []
    for t in thresholds:
        c = counts(t)
        row: Dict[str, Any] = {
            "threshold": round(float(t), 4),
            "spearman_vs_reference": rho(ref, c),
            "spearman_vs_top_docs_mean_sim": rho(top_mean, c),
            "share_sf_without_docs": float((c == 0).mean()),
            "median_n_docs": float(np.median(c)),
            "mean_n_docs": float(c.mean()),
        }
        for n in bottom_n:
            n_eff = max(1, min(n, len(ref)))
            row[f"bottom_{n}_overlap"] = len(bottom(ref, n_eff) & bottom(c, n_eff)) / n_eff
        if groups is not None:
            row["category_spearman_vs_reference"] = rho(group_means(ref), group_means(c))
        out.append(row)
    return out


# --------------------------------------------------------------------------
# Read side over a finished run
# --------------------------------------------------------------------------

class SimilarityIndex:
    """
    The artifacts of one build, opened lazily.

    ``related("document", doc_id, k)`` answers from the stored neighbour table
    when it holds k rows, otherwise by an exact scan of the stored vectors.
    ``related(..., target_level="stylized_fact")`` crosses levels.
    """

    def __init__(self, run_dir: Path):
        self.run_dir = Path(run_dir)
        if not (self.run_dir / "manifest.json").is_file():
            raise FileNotFoundError(f"{self.run_dir} is not a similarity run (no manifest.json)")
        self.manifest = json.loads((self.run_dir / "manifest.json").read_text())
        self._sets: Dict[str, ElementSet] = {}
        self._tables: Dict[str, Optional[NeighborTable]] = {}
        self._clusters: Dict[str, Dict[str, int]] = {}

    def elements(self, level: str) -> ElementSet:
        if level not in self._sets:
            self._sets[level] = ElementSet.load(self.run_dir / "vectors", level, mmap=(level == "chunk"))
        return self._sets[level]

    def neighbors(self, src_level: str, dst_level: str) -> Optional[NeighborTable]:
        name = f"{src_level}__{dst_level}"
        if name not in self._tables:
            path = self.run_dir / "neighbors" / f"{name}.npz"
            self._tables[name] = NeighborTable.load(path.parent, name) if path.is_file() else None
        return self._tables[name]

    def cluster_of(self, level: str, element_id: str) -> Optional[int]:
        if level not in self._clusters:
            path = self.run_dir / "clusters" / f"{level}.assignments.csv"
            table: Dict[str, int] = {}
            if path.is_file():
                with path.open(encoding="utf-8", newline="") as fh:
                    table = {r["id"]: int(r["cluster"]) for r in csv.DictReader(fh)}
            self._clusters[level] = table
        return self._clusters[level].get(element_id)

    def _describe(self, level: str, element_id: str, score: float, rank: int) -> Dict[str, Any]:
        es = self.elements(level)
        meta = es.meta[es.index_of(element_id)]
        row: Dict[str, Any] = {"id": element_id, "level": level, "score": round(float(score), 6), "rank": rank}
        for key in ("title", "year", "doi", "statement", "category", "sf_number", "text", "document_id"):
            if meta.get(key) is not None:
                row[key] = meta[key]
        cluster = self.cluster_of(level, element_id)
        if cluster is not None:
            row["cluster"] = cluster
        return row

    def related(self, level: str, element_id: str, k: int = 10, target_level: Optional[str] = None) -> List[Dict[str, Any]]:
        target = target_level or level
        table = self.neighbors(level, target)
        if table is not None and k <= table.k and element_id in table._src_index:
            hits = table.neighbors_of(element_id, k)
        else:
            src, dst = self.elements(level), self.elements(target)
            hits = self._scan(src.vector(element_id), dst, k,
                              skip=src.index_of(element_id) if target == level else None)
        return [self._describe(target, did, score, rank) for did, score, rank in hits]

    @staticmethod
    def _scan(vector: np.ndarray, dst: ElementSet, k: int, skip: Optional[int] = None) -> List[Tuple[str, float, int]]:
        sims = dst.vectors @ np.asarray(vector, dtype=np.float32)
        if skip is not None:
            sims = sims.copy()
            sims[skip] = -np.inf
        kk = min(k, len(sims) - (1 if skip is not None else 0))
        if kk <= 0:
            return []
        top = np.argpartition(-sims, kk - 1)[:kk]
        top = top[np.lexsort((top, -sims[top]))]
        return [(dst.ids[int(j)], float(sims[j]), r + 1) for r, j in enumerate(top)]

    def search_vector(self, vector: np.ndarray, level: str, k: int = 10) -> List[Dict[str, Any]]:
        """Nearest elements of ``level`` to any unit vector of the same model (a query, a section)."""
        hits = self._scan(l2_normalize(np.asarray(vector)), self.elements(level), k)
        return [self._describe(level, did, score, rank) for did, score, rank in hits]

    def search_text(self, text: str, level: str, k: int = 10, embed_fn: Optional[EmbedFn] = None) -> List[Dict[str, Any]]:
        embed_fn = embed_fn or Embedder(self.manifest.get("model"))
        return self.search_vector(np.asarray(embed_fn([text]))[0], level, k)

    def related_documents(self, doc_id: str, k: int = 10) -> List[Dict[str, Any]]:
        return self.related("document", doc_id, k)


def related_documents(doc_id: str, k: int = 10, run_dir: Optional[Path] = None,
                      index: Optional[SimilarityIndex] = None) -> List[Dict[str, Any]]:
    """
    The ``k`` library documents closest to ``doc_id``: id, score, rank, title,
    year, doi, cluster. Reads the artifacts of a run; no database, no model.
    """
    if index is None:
        if run_dir is None:
            raise ValueError("related_documents needs run_dir or index")
        index = SimilarityIndex(run_dir)
    return index.related_documents(doc_id, k)


# --------------------------------------------------------------------------
# ArangoDB shape of the results (built here, written only by the script)
# --------------------------------------------------------------------------

def _edge_key(*parts: str) -> str:
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:32]


def similar_to_edges(table: NeighborTable, *, model: str, run_id: str, k: Optional[int] = None,
                     min_score: Optional[float] = None,
                     collections: Mapping[str, str] = LEVEL_COLLECTIONS) -> Iterator[Dict[str, Any]]:
    """
    ``similar_to`` edge documents for one neighbour table.

    One directed edge per (element, neighbour) with ``level`` ("document" for
    a within-level table, "stylized_fact>document" across), ``score``, ``rank``,
    ``model`` and ``run_id``. The key is a hash of run, level and both ends, so
    writing a run twice replaces its own edges and nothing else.
    """
    src_col, dst_col = collections[table.src_level], collections[table.dst_level]
    level = table.src_level if table.src_level == table.dst_level else f"{table.src_level}>{table.dst_level}"
    for sid, did, score, rank in table.rows():
        if k is not None and rank > k:
            continue
        if min_score is not None and score < min_score:
            continue
        yield {
            "_key": _edge_key(run_id, level, sid, did),
            "_from": f"{src_col}/{sid}", "_to": f"{dst_col}/{did}",
            "level": level, "score": round(score, 6), "rank": rank,
            "metric": "cosine", "model": model, "run_id": run_id,
        }


def safe_key(value: str) -> str:
    """A string made safe as an ArangoDB document key."""
    return re.sub(r"[^A-Za-z0-9_\-]", "-", value)[:200]


def cluster_key(run_id: str, level: str, cluster: int) -> str:
    return safe_key(f"{run_id}__{level}__{cluster}")


#: Particles of author names ("van der Meer") that surface as keywords in
#: clusters dominated by a few authors; they say nothing about the topic.
TITLE_SKIP_TERMS = frozenset({"van", "der", "den", "de", "von", "la", "le", "di"})


def cluster_title(terms: Sequence[str], cluster: int, max_terms: int = 4) -> str:
    """
    A readable name for a cluster, built from its keyword label and nothing
    else: the first ``max_terms`` terms that are not contained in another
    one ("life" is dropped next to "life history") and are not name particles,
    comma-separated, first letter capitalised. Deterministic; a cluster without
    usable terms is "Cluster N".
    """
    ordered = [str(t).strip() for t in terms if str(t).strip() and str(t).strip().lower() not in TITLE_SKIP_TERMS]
    kept: List[str] = []
    for i, term in enumerate(ordered):
        words = set(term.split())
        if any(j != i and term != other and words < set(other.split()) for j, other in enumerate(ordered)):
            continue
        if term not in kept:
            kept.append(term)
        if len(kept) == max_terms:
            break
    if not kept:
        return f"Cluster {cluster}"
    text = ", ".join(kept)
    return text[0].upper() + text[1:]


def cluster_vertices(level: str, summaries: Sequence[Mapping[str, Any]], *, model: str, run_id: str,
                     method: str, params: Mapping[str, Any],
                     extra: Optional[Mapping[int, Mapping[str, Any]]] = None) -> Iterator[Dict[str, Any]]:
    """
    ``clusters`` vertex documents: one per cluster of one level of one run.

    ``label`` is the keyword list of the build, ``title`` the readable name
    derived from it (cluster_title). ``central_titles`` carries the text of the
    most central members so a reader needs no join to see what a cluster is
    about. ``extra`` adds per-cluster fields (the coverage numbers of a
    document cluster).
    """
    for s in summaries:
        number = int(s["cluster"])
        central = list(s.get("central_members") or [])
        doc = {
            "_key": cluster_key(run_id, level, number),
            "level": level, "cluster": number, "size": int(s["size"]),
            "label": list(s.get("label") or []),
            "title": cluster_title(s.get("label") or [], number),
            "central_members": [m["id"] for m in central],
            "central_titles": [str(m.get("title") or m.get("statement") or m.get("text") or "")[:300]
                               for m in central],
            "cohesion": s.get("cohesion"), "nearest_centroid_sim": s.get("nearest_centroid_sim"),
            "nearest_cluster": s.get("nearest_cluster"), "external_edge_share": s.get("external_edge_share"),
            "method": method, "params": dict(params), "model": model, "run_id": run_id,
        }
        if extra and number in extra:
            doc.update(extra[number])
        yield doc


COVERAGE_INT_FIELDS = ("sf_number", "n_docs", "n_similar_facts", "n_fact_docs", "n_support", "n_oppose",
                       "weakness_rank")
COVERAGE_FLOAT_FIELDS = ("best_doc_sim", "top_docs_mean_sim")


def _number(value: Any, kind) -> Any:
    if value is None or value == "":
        return None
    try:
        out = kind(float(value)) if kind is int else float(value)
    except (TypeError, ValueError):
        return None
    return None if isinstance(out, float) and out != out else out


def coverage_documents(sf_rows: Sequence[Mapping[str, Any]], category_rows: Sequence[Mapping[str, Any]], *,
                       run_id: str, model: str, doc_threshold: Optional[float],
                       fact_threshold: Optional[float]) -> Iterator[Dict[str, Any]]:
    """
    ``similarity_coverage`` documents: the coverage table of a run.

    ``level == "stylized_fact"``: one per stylized fact (rows of
    coverage_rows, as written to coverage/stylized_facts.csv), with the
    thresholds its counts were taken at. ``level == "category"``: one per
    category (aggregate_coverage). Values read back from CSV are typed here.
    """
    for r in sf_rows:
        doc: Dict[str, Any] = {
            "_key": _edge_key(run_id, "coverage", "stylized_fact", str(r["sf_id"])),
            "level": "stylized_fact", "sf_id": str(r["sf_id"]),
            "category": r.get("category") or None, "statement": r.get("statement") or "",
            "best_doc_id": r.get("best_doc_id") or None, "best_doc_title": r.get("best_doc_title") or None,
            "doc_threshold": doc_threshold, "fact_threshold": fact_threshold,
            "model": model, "run_id": run_id,
        }
        for f in COVERAGE_INT_FIELDS:
            doc[f] = _number(r.get(f), int)
        for f in COVERAGE_FLOAT_FIELDS:
            doc[f] = _number(r.get(f), float)
        yield doc
    for r in category_rows:
        doc = {"_key": _edge_key(run_id, "coverage", "category", str(r.get("category"))),
               "level": "category", "category": r.get("category") or None,
               "doc_threshold": doc_threshold, "fact_threshold": fact_threshold,
               "model": model, "run_id": run_id}
        for f, v in r.items():
            if f == "category":
                continue
            doc[f] = _number(v, int) if f in ("n_sf", "total_support") else _number(v, float)
        yield doc


def cluster_membership_edges(level: str, assignments: Mapping[str, int], *, run_id: str,
                             collections: Mapping[str, str] = LEVEL_COLLECTIONS) -> Iterator[Dict[str, Any]]:
    """``in_cluster`` edges: element -> its cluster vertex."""
    col = collections[level]
    for eid, cluster in assignments.items():
        if cluster < 0:
            continue
        yield {
            "_key": _edge_key(run_id, level, eid),
            "_from": f"{col}/{eid}", "_to": f"clusters/{cluster_key(run_id, level, int(cluster))}",
            "level": level, "run_id": run_id,
        }
