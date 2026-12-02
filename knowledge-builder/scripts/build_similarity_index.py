#!/usr/bin/env python3
"""
Build, query and (optionally) persist the similarity layer of the knowledge base.

    build     read text from ArangoDB (read-only), embed it, and write vectors,
              neighbour lists, clusters, the citation sanity check and the
              stylized-fact coverage tables into a run directory
    related   related_documents(doc_id, k) over a run directory
    persist   the ArangoDB shape of a run: ``similar_to`` edges, ``clusters``
              vertices (keyword label, readable title, central members),
              ``in_cluster`` edges, the ``similarity_coverage`` table (one row
              per stylized fact and per category) and one ``similarity_runs``
              record. Dry run by default; see below. This is what the app
              reads (app/backend/app/services/kb_similarity_service.py).

What ``build`` reads, and what it leaves alone
----------------------------------------------
* Library documents: ``documents`` with ``general_domain == null`` (the
  curated full-text library; every OpenAlex abstract carries
  ``"reproduction"``) and ``processing_status != "excluded"``. The equality
  uses the index on ``general_domain``.
* Their chunks: only the document's own lineage, i.e. chunks whose key is
  ``<document_id>_chunk_<chunk_index>``. The same PDFs also exist as a
  ``doc_<hash>`` lineage with its own document ids, and some documents carry
  chunks of *other* ingested files under their id (key prefix differs from the
  document id); both would count text twice or attach foreign text, and are
  skipped. The number skipped is in the report.
* ``stylized_facts`` (statement), ``facts`` (content) of documents that are not
  excluded, ``sf_support``, ``citations``.
* It never opens the ChromaDB store: every vector is computed here, with
  ``settings.EMBEDDING_MODEL`` through EmbeddingService.
* It writes nothing to any database. All output goes to ``--out``.

``persist`` writes to ArangoDB only with ``--apply``; a database not marked as
scratch additionally needs ``--production`` and a successful backup of that
database from the last 26 hours (advandeb_kb.backup_guard), the same rule as
setup_chunks_search_view.py and repair_corpus.py.

Usage:
    python build_similarity_index.py build --out ~/agent-work/kb-similarity/<run id>
    python build_similarity_index.py related --run-dir <run dir> --doc-id <key> -k 10
    python build_similarity_index.py persist --run-dir <run dir>                       # dry run
    python build_similarity_index.py persist --run-dir <run dir> --db advandeb_kb_scratch --apply
    python build_similarity_index.py persist --run-dir <run dir> --production --apply  # production
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import subprocess
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

SCRATCH_MARKERS = ("scratch", "_test", "test_", "sandbox", "tmp")

# -- build parameters (CLI flags override; every value lands in the manifest) --

#: Document vector used for neighbours and clusters: "combined" is the
#: normalised sum of the title+abstract vector and the mean chunk vector.
DOC_VECTOR = "combined"
DOC_VECTOR_CHOICES = ("title_abstract", "chunk_mean", "chunk_mean_noref", "combined", "combined_noref")
#: Characters of full text standing in for a missing abstract.
ABSTRACT_FALLBACK_CHARS = 1500
#: Facts shorter than this are formula fragments and section titles.
MIN_FACT_CHARS = 20
#: Neighbours stored per element.
NEIGHBOR_K = 20
#: Two documents sharing at least this many referenced works are "coupled".
COUPLING_MIN_SHARED = 5
#: Thresholds around the chosen one for the sensitivity table.
SENSITIVITY_OFFSETS = (-0.10, -0.05, -0.025, 0.0, 0.025, 0.05, 0.10)
#: Weakest stylized facts compared across thresholds.
SENSITIVITY_BOTTOM_N = (50, 300)
#: Used only when the eval query file is missing and no threshold is given.
FALLBACK_DOC_THRESHOLD = 0.70
FALLBACK_FACT_THRESHOLD = 0.57
#: Louvain alternatives reported next to the default.
CLUSTER_K_ALTERNATIVES = (10, 25)
CLUSTER_RESOLUTION_ALTERNATIVES = (0.7, 1.5)
HDBSCAN_MIN_CLUSTER_SIZE = 8
#: Words that every cluster of this library uses; kept out of keyword labels.
LABEL_STOP_WORDS = ("et", "al", "using", "used", "use", "based", "study", "studies", "results", "paper",
                    "fig", "figure", "table", "doi", "http", "https", "www", "org", "elsevier", "rights",
                    "reserved", "published", "article", "journal", "abstract", "introduction", "pdf")


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def is_scratch(db_name: str) -> bool:
    name = db_name.strip().lower()
    return name != "advandeb_kb" and any(m in name for m in SCRATCH_MARKERS)


def connect(db_name: Optional[str] = None):
    from arango import ArangoClient

    from advandeb_kb.config.settings import settings

    client = ArangoClient(hosts=settings.ARANGO_URL, request_timeout=3600)
    return client.db(db_name or settings.ARANGO_DB_NAME, username=settings.ARANGO_USERNAME,
                     password=settings.ARANGO_PASSWORD)


def git_commit() -> Optional[str]:
    try:
        root = Path(__file__).resolve().parent
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, timeout=20)
        dirty = subprocess.run(["git", "status", "--porcelain", "--", "knowledge-builder"], cwd=root.parents[1],
                               capture_output=True, text=True, timeout=20)
        if head.returncode != 0:
            return None
        return head.stdout.strip() + ("+dirty" if dirty.stdout.strip() else "")
    except (OSError, subprocess.SubprocessError):
        return None


def select_device(requested: str) -> str:
    """Resolve --device before torch is imported; pins the process to one GPU."""
    from advandeb_kb.services.similarity_service import pick_gpu

    if requested == "cpu":
        os.environ["CUDA_VISIBLE_DEVICES"] = ""
        return "cpu"
    if requested == "auto":
        gpu = pick_gpu()
        if gpu is None:
            os.environ["CUDA_VISIBLE_DEVICES"] = ""
            return "cpu"
        os.environ["CUDA_VISIBLE_DEVICES"] = str(gpu)
        return f"cuda (GPU {gpu})"
    if requested.startswith("cuda:"):
        os.environ["CUDA_VISIBLE_DEVICES"] = requested.split(":", 1)[1]
        return f"cuda (GPU {requested.split(':', 1)[1]})"
    return requested


# --------------------------------------------------------------------------
# Read-only fetchers
# --------------------------------------------------------------------------

def aql(db, query: str, **bind) -> List[Any]:
    return list(db.aql.execute(query, bind_vars=bind, batch_size=5000, stream=True))


def fetch_library_documents(db) -> List[Dict[str, Any]]:
    return aql(db, """
        FOR d IN documents
          FILTER d.general_domain == null AND d.processing_status != "excluded"
          RETURN {key: d._key, title: d.title, abstract: d.abstract, year: d.year, doi: d.doi,
                  source_path: d.source_path, num_chunks: d.num_chunks,
                  content_head: LEFT(d.content, @head), content_chars: LENGTH(d.content),
                  referenced_works: d.referenced_works}
    """, head=ABSTRACT_FALLBACK_CHARS)


def fetch_library_chunks(db, doc_keys: Sequence[str], lineage: str = "own") -> Tuple[List[Dict[str, Any]], int]:
    """
    Chunks of the given documents, and the number skipped as foreign-keyed.

    ``lineage="own"`` keeps a chunk only if its key is
    ``<document_id>_chunk_<chunk_index>``; ``"any"`` keeps every chunk whose
    ``document_id`` is the document (for a chunk-key scheme that differs).
    Reads go through the ``document_id`` index, 100 documents per query.
    """
    rows: List[Dict[str, Any]] = []
    foreign = 0
    for s in range(0, len(doc_keys), 100):
        batch = aql(db, """
            FOR c IN chunks
              FILTER c.document_id IN @keys
              LET own = @any OR c._key == CONCAT(c.document_id, "_chunk_", c.chunk_index)
              RETURN own ? {id: c._key, document_id: c.document_id, chunk_index: c.chunk_index,
                            char_start: c.char_start, char_end: c.char_end, text: c.text} : null
        """, keys=list(doc_keys[s:s + 100]), any=(lineage == "any"))
        foreign += sum(1 for r in batch if r is None)
        rows.extend(r for r in batch if r is not None)
    rows.sort(key=lambda r: (r["document_id"], r["chunk_index"]))
    return rows, foreign


def fetch_stylized_facts(db) -> List[Dict[str, Any]]:
    return aql(db, """
        FOR s IN stylized_facts
          SORT s.sf_number, s._key
          RETURN {key: s._key, statement: s.statement, category: s.category, sf_number: s.sf_number, status: s.status}
    """)


def fetch_facts(db) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Facts of documents that exist and are not excluded; and what was left out, by reason."""
    rows = aql(db, """
        FOR f IN facts
          LET d = DOCUMENT("documents", f.document_id)
          RETURN {key: f._key, content: f.content, document_id: f.document_id, general_domain: f.general_domain,
                  doc_missing: d == null, doc_status: d.processing_status, doc_domain: d.general_domain}
    """)
    dropped: Counter = Counter()
    kept = []
    for r in rows:
        if r["doc_missing"]:
            dropped["parent document missing"] += 1
        elif r["doc_status"] == "excluded":
            dropped["parent document excluded by the domain gate"] += 1
        elif not r["content"] or len(r["content"].strip()) < MIN_FACT_CHARS:
            dropped[f"content shorter than {MIN_FACT_CHARS} characters"] += 1
        else:
            kept.append(r)
    kept.sort(key=lambda r: r["key"])
    return kept, dict(dropped)


def fetch_sf_support(db) -> List[Dict[str, Any]]:
    return aql(db, """
        FOR e IN sf_support
          RETURN {fact: PARSE_IDENTIFIER(e._from).key, sf: PARSE_IDENTIFIER(e._to).key,
                  relation: e.relation_type, status: e.status, created_by: e.created_by}
    """)


def fetch_library_citations(db, doc_keys: Sequence[str]) -> List[Tuple[str, str]]:
    ids = [f"documents/{k}" for k in doc_keys]
    rows = aql(db, """
        FOR e IN citations
          FILTER e._from IN @ids AND e._to IN @ids
          RETURN [PARSE_IDENTIFIER(e._from).key, PARSE_IDENTIFIER(e._to).key]
    """, ids=ids)
    return [(a, b) for a, b in rows if a != b]


def document_text(doc: Dict[str, Any]) -> Tuple[Optional[str], str]:
    """Text for the title+abstract vector, and where it came from."""
    title = (doc.get("title") or "").strip()
    if title.lower().endswith(".pdf"):  # a file name, not a title
        title = ""
    abstract = (doc.get("abstract") or "").strip()
    head = (doc.get("content_head") or "").strip()
    if abstract:
        return (f"{title}. {abstract}" if title else abstract), ("title+abstract" if title else "abstract")
    if head:
        return (f"{title}. {head}" if title else head), ("title+content_head" if title else "content_head")
    if title:
        return title, "title"
    return None, "none"


# --------------------------------------------------------------------------
# build
# --------------------------------------------------------------------------

def write_csv(path: Path, rows: Sequence[Dict[str, Any]], fields: Optional[Sequence[str]] = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = list(fields or (rows[0].keys() if rows else []))
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v)
                        for k, v in r.items()})


def dir_bytes(path: Path) -> int:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def score_summary(scores) -> Dict[str, float]:
    import numpy as np

    s = np.asarray(scores, dtype=np.float64)
    s = s[~np.isnan(s)]
    if not len(s):
        return {}
    q = np.quantile(s, [0.05, 0.25, 0.5, 0.75, 0.95])
    return {"n": int(len(s)), "mean": float(s.mean()), "min": float(s.min()), "p05": float(q[0]), "p25": float(q[1]),
            "median": float(q[2]), "p75": float(q[3]), "p95": float(q[4]), "max": float(s.max())}


def table_summary(table) -> Dict[str, Any]:
    return {"rows": len(table.src_ids), "k": table.k,
            "rank1": score_summary(table.scores[:, 0]),
            f"rank{min(10, table.k)}": score_summary(table.scores[:, min(10, table.k) - 1]),
            "all": score_summary(table.scores)}


def cluster_level(es, table, texts: Sequence[str], out_dir: Path, *, k: int, resolution: float,
                  seeds: Sequence[int], name_key: str, external: Optional[Sequence[Any]] = None) -> Dict[str, Any]:
    """Cluster one level, write assignments and summaries, return the quality report."""
    import numpy as np

    from advandeb_kb.services import similarity_service as sim

    labels, modularity = sim.cluster_louvain(table.indices, table.scores, k=k, resolution=resolution, seed=seeds[0])
    report: Dict[str, Any] = {
        "method": "louvain on the kNN graph",
        "params": {"k": k, "resolution": resolution, "seed": seeds[0], "mutual": False},
        "quality": sim.cluster_quality(es.vectors, labels, modularity),
        "stability": {}, "alternatives": {},
    }
    for seed in seeds[1:]:
        other, mod = sim.cluster_louvain(table.indices, table.scores, k=k, resolution=resolution, seed=seed)
        report["stability"][f"seed_{seeds[0]}_vs_{seed}"] = {
            **sim.partition_agreement(labels, other), "n_clusters_other": int(other.max()) + 1, "modularity_other": mod}
    for alt_k in CLUSTER_K_ALTERNATIVES:
        if alt_k <= table.k:
            other, mod = sim.cluster_louvain(table.indices, table.scores, k=alt_k, resolution=resolution, seed=seeds[0])
            q = sim.cluster_quality(es.vectors, other, mod)
            report["alternatives"][f"louvain_k{alt_k}"] = {
                "n_clusters": q["n_clusters"], "modularity": mod, "silhouette_cosine": q["silhouette_cosine"],
                "size_max": q["size_max"], "singleton_share": q["singleton_share"],
                "agreement_with_default": sim.partition_agreement(labels, other)}
    for alt_r in CLUSTER_RESOLUTION_ALTERNATIVES:
        other, mod = sim.cluster_louvain(table.indices, table.scores, k=k, resolution=alt_r, seed=seeds[0])
        q = sim.cluster_quality(es.vectors, other, mod)
        report["alternatives"][f"louvain_resolution{alt_r}"] = {
            "n_clusters": q["n_clusters"], "modularity_at_resolution_1": mod,
            "silhouette_cosine": q["silhouette_cosine"], "size_max": q["size_max"],
            "singleton_share": q["singleton_share"],
            "agreement_with_default": sim.partition_agreement(labels, other)}
    hdb = sim.cluster_hdbscan(es.vectors, min_cluster_size=HDBSCAN_MIN_CLUSTER_SIZE)
    q = sim.cluster_quality(es.vectors, hdb)
    report["alternatives"][f"hdbscan_min{HDBSCAN_MIN_CLUSTER_SIZE}"] = {
        "n_clusters": q["n_clusters"], "noise_share": q["noise_share"], "silhouette_cosine_excluding_noise":
        q["silhouette_cosine"], "size_max": q["size_max"],
        "agreement_with_default_on_non_noise": sim.partition_agreement(labels[hdb >= 0], hdb[hdb >= 0])
        if (hdb >= 0).sum() > 1 else None}
    n_clusters = report["quality"]["n_clusters"]
    if 2 <= n_clusters < len(es):
        agg = sim.cluster_agglomerative(es.vectors, n_clusters=n_clusters)
        q = sim.cluster_quality(es.vectors, agg)
        report["alternatives"][f"agglomerative_average_n{n_clusters}"] = {
            "n_clusters": q["n_clusters"], "silhouette_cosine": q["silhouette_cosine"], "size_max": q["size_max"],
            "singleton_share": q["singleton_share"],
            "agreement_with_default": sim.partition_agreement(labels, agg)}
    if external is not None:
        report["agreement_with_external_grouping"] = sim.partition_agreement(labels, [str(x) for x in external])

    keywords = sim.ctfidf_labels(texts, labels, extra_stop_words=LABEL_STOP_WORDS)
    central = sim.central_members(es.vectors, labels)
    isolation = sim.cluster_isolation(es.vectors, labels, table.indices, k=k)
    summaries = []
    for c in range(n_clusters):
        summaries.append({
            "cluster": c, **isolation[c], "label": keywords.get(c, []),
            "central_members": [{"id": es.ids[r], "centroid_sim": round(s, 4),
                                 name_key: (es.meta[r].get(name_key) or "")[:160]} for r, s in central[c]],
        })
    out_dir.mkdir(parents=True, exist_ok=True)
    write_csv(out_dir / f"{es.level}.assignments.csv",
              [{"id": eid, "cluster": int(lab), "cluster_size": summaries[int(lab)]["size"],
                name_key: (es.meta[i].get(name_key) or "")[:200]} for i, (eid, lab) in enumerate(zip(es.ids, labels))])
    (out_dir / f"{es.level}.clusters.json").write_text(json.dumps(
        {"level": es.level, "method": report["method"], "params": report["params"], "clusters": summaries},
        indent=1, ensure_ascii=False))
    report["clusters"] = summaries
    report["_labels"] = labels
    return report


def cmd_build(args) -> int:
    device_note = select_device(args.device)
    import numpy as np

    from advandeb_kb.config.settings import settings
    from advandeb_kb.services import similarity_service as sim

    run_dir = Path(args.out).expanduser().resolve()
    repo_root = Path(__file__).resolve().parents[2]
    if repo_root in run_dir.parents or run_dir == repo_root:
        print(f"Refusing: --out {run_dir} is inside the repository {repo_root}.")
        return 2
    run_dir.mkdir(parents=True, exist_ok=True)
    vec_dir, nb_dir = run_dir / "vectors", run_dir / "neighbors"
    run_id = args.run_id or run_dir.name
    started = time.time()
    timings: Dict[str, float] = {}
    torch_device = None if device_note == "cpu" else "cuda"
    log(f"run {run_id} -> {run_dir}; device {device_note}; model {settings.EMBEDDING_MODEL}")

    # ---- 1. read ---------------------------------------------------------
    t = time.time()
    db = connect(args.db)
    docs = fetch_library_documents(db)
    docs.sort(key=lambda d: d["key"])
    doc_keys = [d["key"] for d in docs]
    sfs = fetch_stylized_facts(db)
    facts, facts_dropped = fetch_facts(db)
    support = fetch_sf_support(db)
    citations = fetch_library_citations(db, doc_keys)
    log(f"read: {len(docs)} library documents, {len(sfs)} stylized facts, {len(facts)} facts "
        f"(dropped {facts_dropped}), {len(support)} sf_support edges, {len(citations)} library citations")
    reuse = args.reuse_vectors and (vec_dir / "chunk.npy").is_file()
    foreign_chunks = None
    if reuse:
        chunk_set = sim.ElementSet.load(vec_dir, "chunk")
        log(f"reusing {len(chunk_set)} chunk vectors from {vec_dir}")
    else:
        chunk_rows, foreign_chunks = fetch_library_chunks(db, doc_keys, args.chunk_lineage)
        log(f"read: {len(chunk_rows)} chunks, lineage {args.chunk_lineage!r} ({foreign_chunks} foreign-keyed chunks skipped)")
        if not chunk_rows:
            print("No chunks matched. If the chunk key scheme changed, re-run with --chunk-lineage any.")
            return 2
    timings["read_seconds"] = time.time() - t

    # ---- 2. embed --------------------------------------------------------
    t = time.time()
    embedder = sim.Embedder(settings.EMBEDDING_MODEL, device=torch_device, batch_size=args.embed_batch)
    throughput: Dict[str, Any] = {}

    def embed(name: str, texts: Sequence[str]):
        t0, before = time.time(), embedder.seconds
        out = embedder(texts)
        secs = embedder.seconds - before
        throughput[name] = {"texts": len(texts), "seconds": round(secs, 2),
                            "texts_per_second": round(len(texts) / secs, 1) if secs else None,
                            "characters": int(sum(len(x) for x in texts))}
        log(f"embedded {len(texts)} {name} in {time.time() - t0:.1f}s")
        return out

    if not reuse:
        vectors = embed("chunk", [r["text"] or "" for r in chunk_rows])
        chunk_set = sim.ElementSet("chunk", [r["id"] for r in chunk_rows], vectors, [
            {"document_id": r["document_id"], "chunk_index": r["chunk_index"], "char_start": r["char_start"],
             "char_end": r["char_end"], "reference_like": sim.is_reference_like(r["text"] or "")}
            for r in chunk_rows])
        del chunk_rows, vectors

    doc_texts = [document_text(d) for d in docs]
    ta_rows = [i for i, (text, _) in enumerate(doc_texts) if text]
    ta_vecs = embed("document title+abstract", [doc_texts[i][0] for i in ta_rows])
    sf_set = sim.ElementSet("stylized_fact", [s["key"] for s in sfs], embed("stylized_fact", [s["statement"] for s in sfs]),
                            [{"sf_number": s["sf_number"], "category": s["category"], "statement": s["statement"]} for s in sfs])
    lib_keys = set(doc_keys)
    fact_set = sim.ElementSet("fact", [f["key"] for f in facts], embed("fact", [f["content"] for f in facts]), [
        {"document_id": f["document_id"], "general_domain": f["general_domain"],
         "library": f["document_id"] in lib_keys, "text": f["content"][:300]} for f in facts])
    timings["embed_seconds"] = time.time() - t
    total_texts = sum(v["texts"] for v in throughput.values())
    total_secs = sum(v["seconds"] for v in throughput.values())
    throughput["total"] = {"texts": total_texts, "seconds": round(total_secs, 2),
                           "texts_per_second": round(total_texts / total_secs, 1) if total_secs else None}

    # ---- 3. document vectors --------------------------------------------
    t = time.time()
    doc_row = {k: i for i, k in enumerate(doc_keys)}
    chunk_doc = np.asarray([doc_row[m["document_id"]] for m in chunk_set.meta], dtype=np.int64)
    ref_like = np.asarray([bool(m.get("reference_like")) for m in chunk_set.meta])
    n_docs_all = len(docs)
    d = chunk_set.dim
    TA = np.zeros((n_docs_all, d), dtype=np.float32)
    TA[ta_rows] = ta_vecs
    CM, n_chunks = sim.pool_groups(chunk_set.vectors, chunk_doc, n_docs_all)
    CMN, n_body = sim.pool_groups(chunk_set.vectors[~ref_like], chunk_doc[~ref_like], n_docs_all)
    CMN[n_body == 0] = CM[n_body == 0]  # nothing but references detected: keep all chunks
    has_ta = np.linalg.norm(TA, axis=1) > 0
    has_chunks = n_chunks > 0
    variants = {
        "title_abstract": np.where(has_ta[:, None], TA, CM),
        "chunk_mean": np.where(has_chunks[:, None], CM, TA),
        "chunk_mean_noref": np.where(has_chunks[:, None], CMN, TA),
        "combined": sim.combine_vectors(TA, CM, args.doc_weight),
        "combined_noref": sim.combine_vectors(TA, CMN, args.doc_weight),
    }
    eligible = np.flatnonzero(has_ta | has_chunks)
    skipped_docs = [{"id": docs[i]["key"], "title": docs[i]["title"], "reason": "no abstract, no full text, no chunks"}
                    for i in range(n_docs_all) if not (has_ta[i] or has_chunks[i])]
    doc_meta = []
    for i in eligible:
        dd = docs[i]
        doc_meta.append({"title": dd["title"], "year": dd["year"], "doi": dd["doi"], "source_path": dd["source_path"],
                         "n_chunks": int(n_chunks[i]), "text_source": doc_texts[i][1],
                         "has_title_abstract_vector": bool(has_ta[i]), "has_chunk_vector": bool(has_chunks[i])})
    elig_keys = [doc_keys[i] for i in eligible]
    elig_row = {k: r for r, k in enumerate(elig_keys)}
    doc_sets = {name: sim.ElementSet("document", elig_keys, mat[eligible], doc_meta) for name, mat in variants.items()}
    doc_set = doc_sets[args.doc_vector]

    # Which document vector? Judged on documents that have both kinds, against
    # citations and bibliographic coupling.
    both = np.flatnonzero((has_ta & has_chunks)[eligible])
    both_pos = {int(r): j for j, r in enumerate(both)}
    cite_pairs_all = [(elig_row[a], elig_row[b]) for a, b in citations if a in elig_row and b in elig_row]
    cite_pairs_both = [(both_pos[a], both_pos[b]) for a, b in cite_pairs_all if a in both_pos and b in both_pos]

    def undirected(pairs: Iterable[Tuple[int, int]]) -> Dict[int, set]:
        out: Dict[int, set] = defaultdict(set)
        for a, b in pairs:
            out[a].add(b)
            out[b].add(a)
        return out

    # bibliographic coupling from referenced_works (OpenAlex ids)
    from scipy import sparse

    work_index: Dict[str, int] = {}
    ri, ci = [], []
    for r, key in enumerate(elig_keys):
        for w in set(docs[doc_row[key]].get("referenced_works") or []):
            ri.append(r)
            ci.append(work_index.setdefault(w, len(work_index)))
    incidence = sparse.csr_matrix((np.ones(len(ri), dtype=np.int32), (ri, ci)), shape=(len(elig_keys), max(1, len(work_index))))
    shared = sparse.triu(incidence @ incidence.T, k=1).tocoo()
    strong = shared.data >= COUPLING_MIN_SHARED
    coupled_pairs_all = list(zip(shared.row[strong].tolist(), shared.col[strong].tolist()))
    coupled_pairs_both = [(both_pos[a], both_pos[b]) for a, b in coupled_pairs_all if a in both_pos and b in both_pos]
    docs_with_refs = int((np.asarray(incidence.sum(axis=1)).ravel() > 0).sum())

    choice: Dict[str, Any] = {"judged_on_documents_with_both_vectors": int(len(both)),
                              "citation_pairs": len({(min(a, b), max(a, b)) for a, b in cite_pairs_both}),
                              "coupled_pairs": len(coupled_pairs_both), "variants": {}, "neighbour_overlap_at_10": {}}
    variant_nb = {}
    for name, es in doc_sets.items():
        V = es.vectors[both]
        idx, _ = sim.topk_neighbors(V, V, NEIGHBOR_K, exclude_self=True)
        variant_nb[name] = idx
        rec = sim.link_recall_at_k(idx, undirected(cite_pairs_both), ks=(5, 10, 20))
        lvr = sim.linked_vs_random(V, cite_pairs_both, seed=args.seed)
        cpl = sim.linked_vs_random(V, coupled_pairs_both, seed=args.seed)
        choice["variants"][name] = {
            "citation_recall_at_5": rec["per_k"]["5"]["micro_recall"],
            "citation_recall_at_10": rec["per_k"]["10"]["micro_recall"],
            "citation_recall_at_20": rec["per_k"]["20"]["micro_recall"],
            "citation_precision_at_10": rec["per_k"]["10"]["precision"],
            "citation_auc": lvr.get("auc"), "cited_mean": lvr.get("linked_mean"), "random_mean": lvr.get("random_mean"),
            "coupling_auc": cpl.get("auc"), "coupled_mean": cpl.get("linked_mean"),
        }
    names = list(doc_sets)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            choice["neighbour_overlap_at_10"][f"{a} vs {b}"] = sim.neighbor_overlap(variant_nb[a], variant_nb[b], 10)
    choice["used"] = args.doc_vector
    choice["reference_like_chunk_share"] = float(ref_like.mean())
    timings["document_vectors_seconds"] = time.time() - t
    log(f"document vectors: {len(elig_keys)} documents ({len(skipped_docs)} skipped); using {args.doc_vector}")

    # ---- 4. save vectors --------------------------------------------------
    artifacts: Dict[str, Any] = {"vectors": [], "neighbors": []}
    if not reuse:
        artifacts["vectors"].append(chunk_set.save(vec_dir, "chunk"))
    else:
        artifacts["vectors"].append({"name": "chunk", "level": "chunk", "count": len(chunk_set), "dim": chunk_set.dim,
                                     "reused": True})
    artifacts["vectors"].append(doc_set.save(vec_dir, "document"))
    artifacts["vectors"].append(doc_sets["title_abstract"].save(vec_dir, "document__title_abstract"))
    artifacts["vectors"].append(doc_sets["chunk_mean"].save(vec_dir, "document__chunk_mean"))
    artifacts["vectors"].append(sf_set.save(vec_dir, "stylized_fact"))
    artifacts["vectors"].append(fact_set.save(vec_dir, "fact"))
    (run_dir / "skipped_documents.json").write_text(json.dumps(skipped_docs, indent=1, ensure_ascii=False))

    # ---- 5. neighbours ----------------------------------------------------
    t = time.time()
    tables = {}
    nb_report: Dict[str, Any] = {}
    for src, dst in ((doc_set, doc_set), (sf_set, sf_set), (fact_set, fact_set),
                     (sf_set, doc_set), (sf_set, fact_set), (doc_set, sf_set)):
        t0 = time.time()
        table = sim.neighbor_table(src, dst, NEIGHBOR_K if args.k is None else args.k,
                                   batch_rows=args.batch_rows, device=torch_device)
        tables[table.name] = table
        artifacts["neighbors"].append(table.save(nb_dir))
        nb_report[table.name] = {**table_summary(table), "seconds": round(time.time() - t0, 2)}
        log(f"neighbours {table.name}: {len(src)} x {len(dst)} in {time.time() - t0:.1f}s")
    timings["neighbors_seconds"] = time.time() - t

    # ---- 6. clusters ------------------------------------------------------
    t = time.time()
    label_texts = [doc_texts[doc_row[k]][0] or "" for k in elig_keys]
    doc_clusters = cluster_level(doc_set, tables["document__document"], label_texts, run_dir / "clusters",
                                 k=args.cluster_k, resolution=args.cluster_resolution, seeds=args.cluster_seeds,
                                 name_key="title")
    sf_clusters = cluster_level(sf_set, tables["stylized_fact__stylized_fact"], [s["statement"] for s in sfs],
                                run_dir / "clusters", k=args.cluster_k, resolution=args.cluster_resolution,
                                seeds=args.cluster_seeds, name_key="statement",
                                external=[s["category"] for s in sfs])
    doc_labels = doc_clusters.pop("_labels")
    sf_clusters.pop("_labels")
    timings["cluster_seconds"] = time.time() - t
    log(f"clusters: {doc_clusters['quality']['n_clusters']} document, {sf_clusters['quality']['n_clusters']} stylized-fact")

    # ---- 7. sanity check: citations --------------------------------------
    t = time.time()
    dd_idx = tables["document__document"].indices
    und = undirected(cite_pairs_all)
    same_cluster = [doc_labels[a] == doc_labels[b] for a, b in cite_pairs_all]
    sizes = np.bincount(doc_labels)
    chance_same = float((sizes * (sizes - 1)).sum() / (len(doc_labels) * (len(doc_labels) - 1)))
    sanity = {
        "link_source": "citations edges between two library documents (built from documents.references DOIs)",
        "documents": len(elig_keys),
        "documents_with_a_library_citation": len(und),
        "cited_vs_random": sim.linked_vs_random(doc_set.vectors, cite_pairs_all, seed=args.seed),
        "recall_of_cited_or_citing_documents": sim.link_recall_at_k(dd_idx, und, ks=(5, 10, 20)),
        "citation_pairs_in_same_cluster": {"share": float(np.mean(same_cluster)) if same_cluster else None,
                                           "share_expected_for_random_pairs": chance_same},
        "bibliographic_coupling": {
            "source": f"documents.referenced_works; coupled = at least {COUPLING_MIN_SHARED} shared works",
            "documents_with_referenced_works": docs_with_refs,
            "coupled_vs_random": sim.linked_vs_random(doc_set.vectors, coupled_pairs_all, seed=args.seed),
        },
    }
    timings["sanity_seconds"] = time.time() - t

    # ---- 8. coverage of stylized facts -----------------------------------
    t = time.time()
    chunk_elig = np.asarray([elig_row.get(m["document_id"], -1) for m in chunk_set.meta], dtype=np.int64)
    ta_set = doc_sets["title_abstract"]
    has_ta_elig = has_ta[eligible]

    def doc_max_for(query_vectors) -> np.ndarray:
        """Best chunk-or-document cosine of every eligible library document to each query."""
        out = sim.group_max_similarity(query_vectors, chunk_set.vectors[chunk_elig >= 0], chunk_elig[chunk_elig >= 0],
                                       len(elig_keys))
        ta_sim = query_vectors @ ta_set.vectors.T
        ta_sim[:, ~has_ta_elig] = -1.0
        return np.maximum(out, ta_sim)

    sf_doc_max = doc_max_for(sf_set.vectors)
    cov_dir = run_dir / "coverage"
    cov_dir.mkdir(exist_ok=True)
    np.save(cov_dir / "sf_doc_max_sim.npy", sf_doc_max)

    # calibration A: dual-judged (statement, paper) pairs of the retrieval eval set
    calibration: Dict[str, Any] = {}
    eval_path = Path(args.eval_queries)
    if eval_path.is_file():
        queries = json.loads(eval_path.read_text())["queries"]
        base_row: Dict[str, int] = {}
        for r, key in enumerate(elig_keys):
            sp = docs[doc_row[key]].get("source_path") or ""
            if sp:
                base_row.setdefault(os.path.basename(sp).lower(), r)
        q_vecs = embed("eval queries", [q["query"] for q in queries])
        q_max = doc_max_for(q_vecs)
        pos_mask = np.zeros(q_max.shape, dtype=bool)
        unmapped = 0
        for qi, q in enumerate(queries):
            for rel in q["relevant"].get("deb", []):
                r = base_row.get(rel.split("file:", 1)[-1].lower())
                if r is None:
                    unmapped += 1
                else:
                    pos_mask[qi, r] = True
        cal = sim.calibrate_threshold(q_max[pos_mask], q_max[~pos_mask])
        cal.update({"source": str(eval_path.name), "queries": len(queries),
                    "judged_relevant_pairs_mapped": int(pos_mask.sum()), "judged_relevant_pairs_unmapped": unmapped,
                    "labels": "paper judged supporting/contradicting by two LLM judges; pooled, so unjudged "
                              "relevant papers sit among the negatives"})
        calibration["eval_queries_document_level"] = cal

    # calibration B: sf_support edges, at document level and at fact level
    sf_row = {k: i for i, k in enumerate(sf_set.ids)}
    fact_row = {k: i for i, k in enumerate(fact_set.ids)}
    n_support = np.zeros(len(sf_set), dtype=np.int64)
    n_oppose = np.zeros(len(sf_set), dtype=np.int64)
    edge_sf, edge_fact = [], []
    sup_doc = np.zeros(sf_doc_max.shape, dtype=bool)
    for e in support:
        si = sf_row.get(e["sf"])
        if si is None:
            continue
        if e["relation"] == "opposes":
            n_oppose[si] += 1
        else:
            n_support[si] += 1
        fi = fact_row.get(e["fact"])
        if fi is not None:
            edge_sf.append(si)
            edge_fact.append(fi)
            r = elig_row.get(fact_set.meta[fi]["document_id"])
            if r is not None:
                sup_doc[si, r] = True
    with_support = np.flatnonzero(sup_doc.any(axis=1))
    if len(with_support):
        cal = sim.calibrate_threshold(sf_doc_max[with_support][sup_doc[with_support]],
                                      sf_doc_max[with_support][~sup_doc[with_support]])
        cal.update({"source": "sf_support", "stylized_facts": int(len(with_support)),
                    "labels": "a fact of the document has an agent-suggested sf_support edge to the stylized fact "
                              "(keyword-overlap candidates, LLM-classified; not human-verified)"})
        calibration["sf_support_document_level"] = cal

    lib_fact_rows = np.asarray([i for i, m in enumerate(fact_set.meta) if m["library"]], dtype=np.int64)
    fact_cal: Dict[str, Any] = {"supported": False}
    if edge_sf:
        edge_scores = sim.pair_scores(sf_set.vectors, np.asarray(edge_sf), fact_set.vectors, np.asarray(edge_fact))
        grid = sim.THRESHOLD_GRID
        sf_used = np.unique(edge_sf)
        totals = sim.count_above(sf_set.vectors[sf_used], fact_set.vectors[lib_fact_rows], grid).sum(axis=0)
        srt = np.sort(edge_scores)
        tp = len(srt) - np.searchsorted(srt, grid, side="left")
        n_all = len(sf_used) * len(lib_fact_rows)
        fact_cal = sim.calibrate_from_counts(grid, tp, totals - tp, len(srt), n_all - len(srt))
        fact_cal.update({"source": "sf_support", "edge_score": score_summary(edge_scores),
                         "labels": "fact has an agent-suggested sf_support edge to the stylized fact; negatives are "
                                   "all other pairs of those stylized facts with library facts"})
    calibration["sf_support_fact_level"] = fact_cal

    # Document threshold: the F1-optimal cut on the dual-judged pairs. Fact
    # threshold: sf_support cannot calibrate it (see the report: its edges
    # barely follow the similarity), so it is the score that the same share of
    # all stylized-fact x fact pairs exceeds as judged-unrelated
    # (statement, paper) pairs exceed the document threshold.
    doc_cal = calibration.get("eval_queries_document_level", {})
    grid = sim.THRESHOLD_GRID
    if args.doc_threshold is not None:
        doc_threshold, doc_rule = args.doc_threshold, "given on the command line"
    elif doc_cal.get("supported"):
        doc_threshold, doc_rule = float(doc_cal["f1_optimal"]["threshold"]), "F1-optimal on the dual-judged eval pairs"
    else:
        doc_threshold, doc_rule = FALLBACK_DOC_THRESHOLD, "fallback constant (no eval query file)"
    all_tail = sim.tail_counts(sf_set.vectors, fact_set.vectors, grid)
    n_pairs = len(sf_set) * len(fact_set)
    fact_tail = {"pairs": int(n_pairs), "share_at_or_above": {
        f"{t:.2f}": float(all_tail[int(np.argmin(np.abs(grid - t)))] / n_pairs) for t in np.arange(0.3, 0.8001, 0.05)}}
    if args.fact_threshold is not None:
        fact_threshold, fact_rule = args.fact_threshold, "given on the command line"
    elif doc_cal.get("supported"):
        gi = int(np.argmin(np.abs(grid - doc_threshold)))
        target = float(doc_cal["f1_optimal"]["false_positive_rate"]) if args.doc_threshold is None else None
        if target is None:
            q_sorted = np.sort(q_max[~pos_mask])
            target = float((len(q_sorted) - np.searchsorted(q_sorted, grid[gi], side="left")) / len(q_sorted))
        shares = all_tail / n_pairs
        fact_threshold = float(grid[int(np.argmax(shares <= target))]) if (shares <= target).any() else float(grid[-1])
        fact_rule = (f"lowest cut that at most {target:.5f} of all stylized-fact x fact pairs reach - the "
                     f"false-positive rate of the document threshold on judged-unrelated pairs")
        fact_tail["matched_tail_share"] = target
    else:
        fact_threshold, fact_rule = FALLBACK_FACT_THRESHOLD, "fallback constant (no eval query file)"

    n_sim_facts = sim.count_above(sf_set.vectors, fact_set.vectors, [fact_threshold])[:, 0]
    fact_doc_ids = sorted({m["document_id"] for m in fact_set.meta})
    fd_row = {k: i for i, k in enumerate(fact_doc_ids)}
    fact_doc_max = sim.group_max_similarity(
        sf_set.vectors, fact_set.vectors, np.asarray([fd_row[m["document_id"]] for m in fact_set.meta]), len(fact_doc_ids))
    n_fact_docs = (fact_doc_max >= fact_threshold).sum(axis=1)

    rows = sim.coverage_rows(sf_set.ids, sf_set.meta, sf_doc_max, elig_keys, doc_threshold,
                             n_similar_facts=n_sim_facts, n_fact_docs=n_fact_docs, n_support=n_support, n_oppose=n_oppose)
    title_of = {k: (m.get("title") or "") for k, m in zip(elig_keys, doc_meta)}
    for r in rows:
        r["best_doc_title"] = title_of.get(r["best_doc_id"], "")[:160]
    by_category = sim.aggregate_coverage(rows, "category")
    categories = [m["category"] for m in sf_set.meta]
    sensitivity = sim.threshold_sensitivity(
        sf_doc_max, [doc_threshold + o for o in SENSITIVITY_OFFSETS], doc_threshold,
        bottom_n=SENSITIVITY_BOTTOM_N, groups=categories)
    from scipy.stats import spearmanr

    rank_agreement = {
        "n_docs_vs_top_docs_mean_sim": float(spearmanr([r["n_docs"] for r in rows], [r["top_docs_mean_sim"] for r in rows]).correlation),
        "n_docs_vs_n_similar_facts": float(spearmanr([r["n_docs"] for r in rows], [r["n_similar_facts"] for r in rows]).correlation),
        "n_docs_vs_n_support": float(spearmanr([r["n_docs"] for r in rows], [r["n_support"] for r in rows]).correlation),
        "n_similar_facts_vs_n_support": float(spearmanr([r["n_similar_facts"] for r in rows], [r["n_support"] for r in rows]).correlation),
    }

    # per document cluster: which clusters do stylized facts land in?
    covered = sf_doc_max >= doc_threshold
    home = doc_labels[sf_doc_max.argmax(axis=1)]
    by_cluster = []
    for s in doc_clusters["clusters"]:
        c = s["cluster"]
        members = doc_labels == c
        hits = covered[:, members]
        by_cluster.append({
            "cluster": c, "size": s["size"], "label": s["label"],
            "cohesion": s["cohesion"], "nearest_centroid_sim": s.get("nearest_centroid_sim"),
            "external_edge_share": s.get("external_edge_share"),
            "n_sf_with_a_document_here": int(hits.any(axis=1).sum()),
            "n_sf_best_document_here": int((home == c).sum()),
            "sf_document_pairs_above_threshold": int(hits.sum()),
            "pairs_per_document": float(hits.sum() / max(1, members.sum())),
        })
    write_csv(cov_dir / "stylized_facts.csv", rows)
    write_csv(cov_dir / "by_category.csv", by_category)
    write_csv(cov_dir / "by_document_cluster.csv", by_cluster)
    coverage = {
        "document_threshold": doc_threshold, "fact_threshold": fact_threshold,
        "document_threshold_rule": doc_rule, "fact_threshold_rule": fact_rule,
        "all_sf_fact_pairs": fact_tail,
        "calibration": calibration,
        "sf_doc_max_sim": score_summary(sf_doc_max), "sf_best_doc_sim": score_summary(sf_doc_max.max(axis=1)),
        "n_docs_per_sf": score_summary(covered.sum(axis=1)),
        "n_similar_facts_per_sf": score_summary(n_sim_facts),
        "sf_without_any_document": int((covered.sum(axis=1) == 0).sum()),
        "sf_without_similar_fact": int((n_sim_facts == 0).sum()),
        "sf_without_sf_support": int((n_support == 0).sum()),
        "sf_support_edges_counted": {"supports": int(n_support.sum()), "opposes": int(n_oppose.sum())},
        "weakest_15": rows[:15], "by_category": by_category, "by_document_cluster": by_cluster,
        "sensitivity": sensitivity, "spearman_between_coverage_signals": rank_agreement,
    }
    timings["coverage_seconds"] = time.time() - t

    # ---- 9. examples, manifest, report -----------------------------------
    timings["total_seconds"] = time.time() - started
    manifest = {
        "run_id": run_id, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "model": settings.EMBEDDING_MODEL, "dim": chunk_set.dim, "metric": "cosine (dot product of unit vectors)",
        "git_commit": git_commit(), "database": args.db or settings.ARANGO_DB_NAME, "device": device_note,
        "counts": {"document": len(doc_set), "documents_in_library": len(docs), "documents_skipped": len(skipped_docs),
                   "chunk": len(chunk_set), "chunks_foreign_keyed_skipped": foreign_chunks,
                   "stylized_fact": len(sf_set), "fact": len(fact_set), "facts_dropped": facts_dropped,
                   "facts_of_library_documents": int(len(lib_fact_rows))},
        "parameters": {
            "doc_vector": args.doc_vector, "doc_weight_title_abstract": args.doc_weight,
            "abstract_fallback_chars": ABSTRACT_FALLBACK_CHARS, "min_fact_chars": MIN_FACT_CHARS,
            "neighbor_k": NEIGHBOR_K if args.k is None else args.k, "batch_rows": args.batch_rows,
            "embed_batch": args.embed_batch, "chunk_lineage": args.chunk_lineage, "cluster_k": args.cluster_k,
            "cluster_resolution": args.cluster_resolution, "cluster_seeds": list(args.cluster_seeds),
            "coupling_min_shared": COUPLING_MIN_SHARED, "doc_threshold": doc_threshold,
            "fact_threshold": fact_threshold, "seed": args.seed,
        },
        "versions": {"numpy": np.__version__, "python": sys.version.split()[0]},
        "artifacts": artifacts, "timings": {k: round(v, 2) for k, v in timings.items()},
    }
    (run_dir / "manifest.json").write_text(json.dumps(manifest, indent=1, ensure_ascii=False))

    index = sim.SimilarityIndex(run_dir)
    examples = []
    for c in (0, 1, 2):
        if c < len(doc_clusters["clusters"]) and doc_clusters["clusters"][c]["central_members"]:
            eid = doc_clusters["clusters"][c]["central_members"][0]["id"]
            examples.append({"doc_id": eid, "title": title_of.get(eid), "cluster": c,
                             "related": sim.related_documents(eid, 5, index=index)})
    report = {
        "manifest": {k: manifest[k] for k in ("run_id", "created_at", "model", "git_commit", "counts", "parameters", "timings")},
        "embedding_throughput": throughput,
        "document_vector_choice": choice,
        "neighbour_scores": nb_report,
        "clusters": {"document": doc_clusters, "stylized_fact": sf_clusters},
        "citation_sanity_check": sanity,
        "coverage": coverage,
        "related_documents_examples": examples,
    }
    (run_dir / "report.json").write_text(json.dumps(report, indent=1, ensure_ascii=False, default=float))
    manifest["artifact_bytes"] = {p.name: dir_bytes(p) if p.is_dir() else p.stat().st_size for p in sorted(run_dir.iterdir())}
    manifest["artifact_bytes"]["total"] = dir_bytes(run_dir)
    (run_dir / "manifest.json").write_text(json.dumps(manifest, indent=1, ensure_ascii=False))
    log(f"done in {timings['total_seconds']:.0f}s; {manifest['artifact_bytes']['total'] / 1e6:.0f} MB in {run_dir}")
    return 0


# --------------------------------------------------------------------------
# related
# --------------------------------------------------------------------------

def cmd_related(args) -> int:
    from advandeb_kb.services.similarity_service import SimilarityIndex

    index = SimilarityIndex(Path(args.run_dir).expanduser())
    hits = index.related(args.level, args.doc_id, args.k, target_level=args.target_level)
    print(json.dumps(hits, indent=1, ensure_ascii=False))
    return 0


# --------------------------------------------------------------------------
# persist (storage proposal; dry run unless --apply)
# --------------------------------------------------------------------------

PERSIST_DEFAULT_TABLES = ("document__document", "stylized_fact__stylized_fact", "stylized_fact__document",
                          "document__stylized_fact", "stylized_fact__fact")
EDGE_COLLECTION = "similar_to"
CLUSTER_COLLECTION = "clusters"
MEMBERSHIP_COLLECTION = "in_cluster"
RUNS_COLLECTION = "similarity_runs"
COVERAGE_COLLECTION = "similarity_coverage"
IMPORT_BATCH = 5000

#: Stored with the run, shown wherever the numbers are shown.
RUN_CAVEATS = (
    "Similarity is the cosine of sentence-embedding vectors; it measures closeness of wording and topic, "
    "not agreement, evidence or correctness.",
    "The coverage threshold was calibrated on a small set of judged queries. A stylized fact with no document "
    "above it has no library document close enough by that measure; this is not a verified absence of literature.",
    "The stylized-fact catalogue contains some off-topic statements; those appear as uncovered because the "
    "library is not about them.",
    "Curated sf_support edges and embedding coverage agree only weakly; a fact can have support edges and no "
    "document above the threshold, and the reverse.",
)


def read_csv(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    with path.open(encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def cluster_coverage_extra(run_dir: Path) -> Dict[int, Dict[str, Any]]:
    """Per document cluster: how many stylized facts find their documents there."""
    out: Dict[int, Dict[str, Any]] = {}
    for r in read_csv(run_dir / "coverage" / "by_document_cluster.csv"):
        try:
            out[int(r["cluster"])] = {
                "n_sf_with_a_document_here": int(float(r["n_sf_with_a_document_here"])),
                "n_sf_best_document_here": int(float(r["n_sf_best_document_here"])),
                "sf_document_pairs_above_threshold": int(float(r["sf_document_pairs_above_threshold"])),
            }
        except (KeyError, ValueError):
            continue
    return out


def persist_payload(run_dir: Path, tables: Sequence[str], k: int) -> Dict[str, Any]:
    """Everything a run would put into ArangoDB, as lazily built document streams."""
    from advandeb_kb.services import similarity_service as sim

    index = sim.SimilarityIndex(run_dir)
    manifest = index.manifest
    run_id, model = manifest["run_id"], manifest["model"]

    def edges() -> Iterable[Dict[str, Any]]:
        for name in tables:
            src, dst = name.split("__")
            table = index.neighbors(src, dst)
            if table is None:
                raise SystemExit(f"run has no neighbour table {name}")
            yield from sim.similar_to_edges(table, model=model, run_id=run_id, k=k)

    cluster_docs: List[Dict[str, Any]] = []
    membership: List[Dict[str, Any]] = []
    for path in sorted((run_dir / "clusters").glob("*.clusters.json")):
        data = json.loads(path.read_text())
        level = data["level"]
        cluster_docs.extend(sim.cluster_vertices(
            level, data["clusters"], model=model, run_id=run_id, method=data["method"], params=data["params"],
            extra=cluster_coverage_extra(run_dir) if level == "document" else None))
        with (run_dir / "clusters" / f"{level}.assignments.csv").open(encoding="utf-8", newline="") as fh:
            assignments = {r["id"]: int(r["cluster"]) for r in csv.DictReader(fh)}
        membership.extend(sim.cluster_membership_edges(level, assignments, run_id=run_id))

    parameters = manifest.get("parameters") or {}
    doc_threshold, fact_threshold = parameters.get("doc_threshold"), parameters.get("fact_threshold")
    coverage = list(sim.coverage_documents(
        read_csv(run_dir / "coverage" / "stylized_facts.csv"), read_csv(run_dir / "coverage" / "by_category.csv"),
        run_id=run_id, model=model, doc_threshold=doc_threshold, fact_threshold=fact_threshold))
    sf_cov = [c for c in coverage if c["level"] == "stylized_fact"]
    without = sum(1 for c in sf_cov if not c["n_docs"])
    run_doc = {"_key": sim.safe_key(run_id), "run_id": run_id, "model": model,
               "created_at": manifest["created_at"], "git_commit": manifest.get("git_commit"),
               "counts": manifest["counts"], "parameters": manifest["parameters"], "tables": list(tables), "k": k,
               "metric": "cosine", "doc_threshold": doc_threshold, "fact_threshold": fact_threshold,
               "levels": sorted({c["level"] for c in cluster_docs}),
               "coverage": ({"stylized_facts": len(sf_cov), "without_document_above_threshold": without,
                             "share_without_document": round(without / len(sf_cov), 4)} if sf_cov else None),
               "caveats": list(RUN_CAVEATS)}
    return {"run_id": run_id, "edges": edges, "clusters": cluster_docs, "membership": membership,
            "coverage": coverage, "run": run_doc}


def import_batches(collection, docs: Iterable[Dict[str, Any]]) -> int:
    written, batch = 0, []
    for doc in docs:
        batch.append(doc)
        if len(batch) >= IMPORT_BATCH:
            collection.import_bulk(batch, on_duplicate="replace", halt_on_error=True)
            written += len(batch)
            batch = []
    if batch:
        collection.import_bulk(batch, on_duplicate="replace", halt_on_error=True)
        written += len(batch)
    return written


def add_run_index(collection) -> None:
    """Persistent index on (run_id, level): what every reader filters by."""
    spec = {"type": "persistent", "fields": ["run_id", "level"], "name": "run_level"}
    if hasattr(collection, "add_index"):
        collection.add_index(spec)
    else:  # python-arango < 8
        collection.add_persistent_index(fields=spec["fields"], name=spec["name"])


def cmd_persist(args, db=None) -> int:
    from advandeb_kb.config.settings import settings

    db_name = args.db or settings.ARANGO_DB_NAME
    scratch = is_scratch(db_name)
    print(f"Database: {db_name} ({'scratch' if scratch else 'PRODUCTION'})")
    run_dir = Path(args.run_dir).expanduser()
    payload = persist_payload(run_dir, args.tables, args.k)
    n_edges = sum(1 for _ in payload["edges"]())
    db = db if db is not None else connect(db_name)
    plan = [
        (EDGE_COLLECTION, True, n_edges),
        (CLUSTER_COLLECTION, False, len(payload["clusters"])),
        (MEMBERSHIP_COLLECTION, True, len(payload["membership"])),
        (RUNS_COLLECTION, False, 1),
    ]
    if payload["coverage"]:      # a run built without the coverage step has no table to store
        plan.insert(3, (COVERAGE_COLLECTION, False, len(payload["coverage"])))
    print(f"Run {payload['run_id']} from {run_dir}; tables {', '.join(args.tables)}; k <= {args.k}")
    for name, edge, n in plan:
        state = "exists" if db.has_collection(name) else "missing (would be created)"
        print(f"  {name} ({'edge' if edge else 'vertex'} collection, {state}): {n:,} documents, keyed by run")
    if args.prune_other_runs:
        print("  --prune-other-runs: documents of these collections with another run_id would be removed")
    if not args.apply:
        print("Dry run - nothing was written. Re-run with --apply to write.")
        return 0

    if not scratch:
        if not args.production:
            print("Refusing: this is a production database. Pass --production to confirm.")
            return 2
        try:
            from advandeb_kb.backup_guard import require_recent_backup
        except ImportError:
            print("Refusing: advandeb_kb.backup_guard is not available, so the backup precondition cannot be checked.")
            return 2
        manifest = require_recent_backup(f"arango:{db_name}", max_age_hours=args.backup_max_age_hours)
        print(f"Backup check passed: {manifest['_path']}")

    started = time.time()
    for name, edge, _ in plan:
        if not db.has_collection(name):
            db.create_collection(name, edge=edge)
            print(f"Created {name}")
        if name != RUNS_COLLECTION:
            add_run_index(db.collection(name))
    print(f"{EDGE_COLLECTION}: wrote {import_batches(db.collection(EDGE_COLLECTION), payload['edges']()):,}")
    print(f"{CLUSTER_COLLECTION}: wrote {import_batches(db.collection(CLUSTER_COLLECTION), payload['clusters']):,}")
    print(f"{MEMBERSHIP_COLLECTION}: wrote {import_batches(db.collection(MEMBERSHIP_COLLECTION), payload['membership']):,}")
    if payload["coverage"]:
        print(f"{COVERAGE_COLLECTION}: wrote {import_batches(db.collection(COVERAGE_COLLECTION), payload['coverage']):,}")
    # The run record goes last: readers take the newest record as "the current
    # run", so it must not exist before the data it describes.
    payload["run"]["persisted_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    print(f"{RUNS_COLLECTION}: wrote {import_batches(db.collection(RUNS_COLLECTION), [payload['run']]):,}")
    if args.prune_other_runs:
        for name in (EDGE_COLLECTION, CLUSTER_COLLECTION, MEMBERSHIP_COLLECTION, COVERAGE_COLLECTION):
            if not db.has_collection(name):
                continue
            cursor = db.aql.execute("FOR x IN @@c FILTER x.run_id != @run REMOVE x IN @@c COLLECT WITH COUNT INTO n RETURN n",
                                    bind_vars={"@c": name, "run": payload["run_id"]})
            print(f"{name}: removed {next(iter(cursor), 0):,} documents of other runs")
    print(f"Persisted in {time.time() - started:.1f} s")
    return 0


def build_parser() -> argparse.ArgumentParser:
    from advandeb_kb.services import similarity_service as sim

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)

    b = sub.add_parser("build", help="read ArangoDB (read-only), embed, write a run directory")
    b.add_argument("--out", required=True, help="run directory (outside the repository)")
    b.add_argument("--run-id", default=None, help="default: the run directory's name")
    b.add_argument("--db", default=None, help="ArangoDB database to read (default: settings.ARANGO_DB_NAME)")
    b.add_argument("--device", default="auto", help="auto (GPU with most free memory, else cpu), cpu, or cuda:N")
    b.add_argument("--embed-batch", type=int, default=256)
    b.add_argument("--batch-rows", type=int, default=sim.DEFAULT_BATCH_ROWS, help="query rows scored per block")
    b.add_argument("-k", type=int, default=None, help=f"neighbours stored per element (default {NEIGHBOR_K})")
    b.add_argument("--doc-vector", choices=DOC_VECTOR_CHOICES, default=DOC_VECTOR)
    b.add_argument("--doc-weight", type=float, default=sim.DOC_COMBINE_WEIGHT,
                   help="weight of title+abstract in the combined document vector")
    b.add_argument("--cluster-k", type=int, default=sim.CLUSTER_K)
    b.add_argument("--cluster-resolution", type=float, default=sim.CLUSTER_RESOLUTION)
    b.add_argument("--cluster-seeds", type=int, nargs="+", default=list(sim.CLUSTER_SEEDS))
    b.add_argument("--doc-threshold", type=float, default=None, help="default: calibrated, see report")
    b.add_argument("--fact-threshold", type=float, default=None, help="default: calibrated, see report")
    b.add_argument("--eval-queries", default=str(Path(__file__).resolve().parents[1] / "eval" / "sf_support_queries.json"))
    b.add_argument("--seed", type=int, default=0)
    b.add_argument("--chunk-lineage", choices=("own", "any"), default="own",
                   help="own: only chunks keyed <document_id>_chunk_<i> (default); any: every chunk of the document id")
    b.add_argument("--reuse-vectors", action="store_true", help="reuse vectors/chunk.npy of this run directory")
    b.set_defaults(func=cmd_build)

    r = sub.add_parser("related", help="related elements from a run directory")
    r.add_argument("--run-dir", required=True)
    r.add_argument("--doc-id", required=True, help="element id (a document key by default)")
    r.add_argument("-k", type=int, default=10)
    r.add_argument("--level", default="document")
    r.add_argument("--target-level", default=None)
    r.set_defaults(func=cmd_related)

    p = sub.add_parser("persist", help="write a run's neighbours and clusters to ArangoDB (dry run by default)")
    p.add_argument("--run-dir", required=True)
    p.add_argument("--db", default=None, help="target database (default: settings.ARANGO_DB_NAME)")
    p.add_argument("--tables", nargs="+", default=list(PERSIST_DEFAULT_TABLES),
                   help="neighbour tables to store (fact__fact is 1.7M edges at k=20 and is opt-in)")
    p.add_argument("-k", type=int, default=10, help="neighbours stored per element")
    p.add_argument("--apply", action="store_true", help="write (default: dry run)")
    p.add_argument("--production", action="store_true", help="required for a database not marked as scratch")
    p.add_argument("--backup-max-age-hours", type=float, default=26.0)
    p.add_argument("--prune-other-runs", action="store_true", help="after writing, remove documents of other runs")
    p.set_defaults(func=cmd_persist)
    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
