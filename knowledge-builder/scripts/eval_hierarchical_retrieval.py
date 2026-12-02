#!/usr/bin/env python3
"""
Offline evaluation of hierarchical retrieval against flat hybrid retrieval.

Same query set, relevance, metrics and paired bootstrap as
``eval_retrieval.py`` (whose helpers this imports); see eval/README.md. Every
configuration is computed per query from the SAME vector and BM25 hits, so the
differences are differences of fusion only.

Configurations
--------------
    flat (vec+bm25)       the baseline: HybridRetrievalService fusion
                          ("after (vec+bm25)" of eval_retrieval.py)
    flat, 1/doc           CONTROL, no hierarchy: the flat fused candidates,
                          one passage per document per round (the service's
                          ``diversify``). Paper-level recall rewards paper
                          diversity; this isolates that effect from what the
                          hierarchy adds.
    topdown               the hierarchy alone: cluster > document > section > chunk
    hier-rrf              RRF of vector, BM25 and the top-down list
    section-boost         flat candidates + reciprocal rank of their section and document
    doc-first             documents ranked first (flat + document vector + best
                          section), one passage per document per round
  with --post-hoc (added after the first run was read; exploratory):
    section-boost, 1/doc  section-boost, then one passage per document per round
    hier-rrf, 1/doc       hier-rrf, then one passage per document per round
  with --ablations:
    topdown/hier-rrf, all clusters      no pruning at the cluster level
    topdown/hier-rrf, heading sections  section vector = 0.8 chunk mean + 0.2 heading

Parameters of the route (RouteParams: 3 clusters, 50 documents, 150 sections)
and the RRF constant (60, the flat service's) were fixed before the first run
and are not tuned on this query set.

Section-level measure (--analysis-dir)
--------------------------------------
The judged passages (700-character snippets) are located by their text in
``documents.content`` of the library document with the same PDF file name; the
section holding the passage's midpoint is a "judged section". Reported per
configuration, over queries with at least one located judged section:

    sec_recall@k  share of the query's judged sections among the sections of the top-k chunks
    sec_mrr       1 / rank of the first chunk that lies in a judged section
    top_sec       the top chunk lies in a judged section (0/1)

Caveats: the judged passages come from a pooled retrieval over a differently
chunked corpus, so a judged section is one KNOWN to hold evidence — other
sections of the same paper may hold it too and count as misses here.

Reads only: a COPY of the vector store, production ArangoDB (read-only), the
index files. Writes only --out.

Usage:
    cd ~/dev/advandeb && set -a && . app/backend/.env && set +a
    PY=~/miniforge3/envs/advandeb/bin/python
    $PY knowledge-builder/scripts/eval_hierarchical_retrieval.py \\
        --chroma-dir ~/agent-work/c-migration/chroma-after --arango-db advandeb_kb \\
        --index-dir ~/agent-work/kb-hier/<run> --ablations --out report.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import eval_retrieval as base  # noqa: E402

BASELINE = "flat (vec+bm25)"
CONTROL = "flat, 1/doc"
SEC_KS = (5, 10, 20)
PROBE = 120          # characters (whitespace removed) of a snippet probe
PAIR_METRICS = ("recall@5", "recall@10", "recall@20", "mrr")


# ---------------------------------------------------------------------------
# Section-level ground truth
# ---------------------------------------------------------------------------

def squash(text: str) -> tuple[str, list[int]]:
    """Text without whitespace, lower-cased, and the original offset of every kept character."""
    chars, offsets = [], []
    for i, ch in enumerate(text):
        if not ch.isspace():
            chars.append(ch.lower())
            offsets.append(i)
    return "".join(chars), offsets


def locate_snippet(content_squashed: str, offsets: list[int], snippet: str) -> Optional[tuple[int, int]]:
    """
    (start, end) offsets in the original content of a judged snippet, or None.

    The whole snippet is tried first, then three probes (start, middle, end)
    — the snippet was cut from another extraction of the same PDF, so a
    hyphenation or ligature difference anywhere would defeat the full match.
    A probe that occurs more than once is ambiguous and is not used.
    """
    needle = "".join(snippet.split()).lower()
    if len(needle) < 40 or not content_squashed:
        return None
    pos = content_squashed.find(needle)
    if pos >= 0:
        return offsets[pos], offsets[min(pos + len(needle), len(offsets)) - 1] + 1
    n = len(needle)
    for start in (0, max(0, n // 2 - PROBE // 2), max(0, n - PROBE)):
        probe = needle[start:start + PROBE]
        pos = content_squashed.find(probe)
        if pos < 0 or content_squashed.find(probe, pos + 1) >= 0:
            continue
        lo = max(0, pos - start)
        hi = min(len(offsets), lo + n)
        return offsets[lo], offsets[hi - 1] + 1
    return None


def judged_snippets(analysis_dir: Path) -> dict[str, list[dict]]:
    """qid -> full-text snippets both judges labelled supports/contradicts (same rule as build-queries)."""
    out: dict[str, list[dict]] = {}
    for f in sorted(analysis_dir.glob("*.json")):
        d = json.loads(f.read_text())
        seen: set = set()
        rows = []
        for scope in ("deb", "combined"):
            claude = d["judges"]["claude"]["scopes"].get(scope, {}).get("snippets", [])
            gpt = {base._snippet_key(s): s.get("label")
                   for s in d["judges"]["gptoss"]["scopes"].get(scope, {}).get("snippets", [])}
            for s in claude:
                if (s.get("corpus") or scope) == "reproduction":
                    continue
                if s.get("label") in base.RELEVANT_LABELS and gpt.get(base._snippet_key(s)) in base.RELEVANT_LABELS:
                    key = base._snippet_key(s)
                    if key not in seen and s.get("text"):
                        seen.add(key)
                        rows.append({"paper": base.file_key(s.get("title") or ""), "text": s["text"]})
        if rows:
            out[d["sf_id"]] = rows
    return out


def judged_sections(analysis_dir: Path, index, docs_db, doc_paths: dict[str, str]) -> tuple[dict[str, set], dict]:
    """qid -> section keys holding a judged passage, and how many passages could be located."""
    snippets = judged_snippets(analysis_dir)
    docs_of_paper: dict[str, list[str]] = {}
    for key, path in doc_paths.items():
        if index.doc_row(key) is not None:
            docs_of_paper.setdefault(base.file_key(path), []).append(key)
    wanted = sorted({k for rows in snippets.values() for r in rows for k in docs_of_paper.get(r["paper"], [])})
    squashed: dict[str, tuple[str, list[int]]] = {}
    for i in range(0, len(wanted), 20):
        for row in docs_db.aql.execute(
                "FOR k IN @keys LET d = DOCUMENT('documents', k) FILTER d != null RETURN [d._key, d.content]",
                bind_vars={"keys": wanted[i:i + 20]}):
            squashed[row[0]] = squash(row[1] or "")

    stats = {"snippets": 0, "paper_not_in_index": 0, "located": 0, "not_located": 0, "located_full_match": 0}
    out: dict[str, set] = {}
    for qid, rows in snippets.items():
        keys: set = set()
        for r in rows:
            stats["snippets"] += 1
            doc_keys = docs_of_paper.get(r["paper"], [])
            if not doc_keys:
                stats["paper_not_in_index"] += 1
                continue
            found = False
            for dk in doc_keys:
                text, offsets = squashed.get(dk, ("", []))
                span = locate_snippet(text, offsets, r["text"])
                if span is None:
                    continue
                found = True
                stats["located_full_match"] += "".join(r["text"].split()).lower() in text
                mid = (span[0] + span[1]) // 2
                for srow in index.sections_of_doc(index.doc_row(dk)):
                    s = index.sections[int(srow)]
                    if s["char_start"] <= mid < s["char_end"]:
                        keys.add(s["section_key"])
                        break
            stats["located" if found else "not_located"] += 1
        if keys:
            out[qid] = keys
    stats["queries_with_judged_sections"] = len(out)
    stats["judged_sections"] = sum(len(v) for v in out.values())
    return out, stats


def score_sections(section_keys: list[Optional[str]], judged: set) -> dict:
    out = {}
    for k in SEC_KS:
        out[f"sec_recall@{k}"] = len({s for s in section_keys[:k] if s in judged}) / len(judged)
    out["sec_mrr"] = next((1.0 / (i + 1) for i, s in enumerate(section_keys[:20]) if s in judged), 0.0)
    out["top_sec"] = float(bool(section_keys) and section_keys[0] in judged)
    return out


# ---------------------------------------------------------------------------
# Diagnosis: how well does each level, alone, find the relevant papers?
# ---------------------------------------------------------------------------

ROUTER_NS = (10, 20, 50, 100)


def router_ranks(index, qvec, relevant_docs: list[list[int]], n_clusters: int) -> dict:
    """
    For one query: per level, the share of its relevant papers among the top-N
    documents when documents are ranked by that level alone — the document
    vector, the best section, the best chunk (exact, library only) — and the
    share whose cluster is among the ``n_clusters`` best. ``relevant_docs``
    holds, per relevant paper, the document rows of that paper.
    """
    import numpy as np

    q = np.asarray(qvec, dtype=np.float32)
    q = q / max(float(np.linalg.norm(q)), 1e-12)
    n_docs = len(index.documents)
    doc = index.doc_vectors @ q
    sec = index.section_vectors @ q
    best_sec = np.full(n_docs, -np.inf, dtype=np.float32)
    np.maximum.at(best_sec, index.section_doc, sec)
    chunk = np.asarray(index.chunk_vectors) @ q
    has = index.chunk_section >= 0
    best_chunk = np.full(n_docs, -np.inf, dtype=np.float32)
    np.maximum.at(best_chunk, index.section_doc[index.chunk_section[has]], chunk[has])
    out = {}
    for name, scores in (("document vector", doc), ("best section", best_sec), ("best chunk", best_chunk)):
        rank = np.empty(n_docs, dtype=np.int64)
        rank[np.argsort(-scores, kind="stable")] = np.arange(n_docs)
        best = [min(int(rank[r]) for r in rows) for rows in relevant_docs]
        for n in ROUTER_NS:
            out[f"{name}@{n}"] = sum(b < n for b in best) / len(best)
    top_clusters = set(np.argsort(-(index.cluster_vectors @ q), kind="stable")[:n_clusters].tolist())
    out[f"in top {n_clusters} clusters"] = sum(
        any(int(index.doc_cluster[r]) in top_clusters for r in rows) for rows in relevant_docs) / len(relevant_docs)
    return out


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------

def summarize(per_query: list[dict], keys: list[str]) -> dict:
    return {k: statistics.fmean(q.get(k, 0) for q in per_query) for k in keys} | {"n": len(per_query)}


async def _run(args) -> dict:
    from advandeb_kb.config.settings import settings
    from advandeb_kb.services.chromadb_service import ChromaDBService
    from advandeb_kb.services.embedding_service import EmbeddingService
    from advandeb_kb.services.hierarchical_retrieval_service import (
        HierarchicalRetrievalService, HierarchyIndex, RouteParams, one_per_document,
    )
    from advandeb_kb.services.hybrid_retrieval_service import HybridRetrievalService

    qset = json.loads(Path(args.queries).read_text())["queries"]
    if args.limit:
        qset = qset[: args.limit]
    if Path(args.chroma_dir).resolve() == Path(settings.CHROMA_PERSIST_DIR).resolve():
        raise SystemExit("refusing to open the live ChromaDB store; pass a copy via --chroma-dir")

    chunks_db = base.arango_db(args.arango_db)
    docs_db = base.arango_db(args.docs_db)
    doc_paths = base.load_doc_paths(docs_db)
    all_relevant = {p for q in qset for v in q["relevant"].values() for p in v}
    present = base.corpus_papers(chunks_db, doc_paths, all_relevant)

    index_dir = Path(args.index_dir).expanduser()
    t = time.perf_counter()
    index = HierarchyIndex.load(index_dir)
    load_seconds = time.perf_counter() - t
    flat = HybridRetrievalService(
        embedding_svc=EmbeddingService(), chromadb_svc=ChromaDBService(persist_dir=args.chroma_dir),
        arango_db=chunks_db, keyword_backend="arango",
    )
    params = RouteParams()
    services = {
        "topdown": (HierarchicalRetrievalService(flat, index, params=params), "topdown"),
        "hier-rrf": (HierarchicalRetrievalService(flat, index, params=params), "hier_rrf"),
        "section-boost": (HierarchicalRetrievalService(flat, index, params=params), "section_boost"),
        "doc-first": (HierarchicalRetrievalService(flat, index, params=params), "doc_first"),
    }
    if args.post_hoc:
        # Added AFTER the first run was read (2026-12-02): the two changes that
        # each helped on their own measure, combined. Exploratory.
        services |= {
            "section-boost, 1/doc": (HierarchicalRetrievalService(flat, index, params=params, diversify=True), "section_boost"),
            "hier-rrf, 1/doc": (HierarchicalRetrievalService(flat, index, params=params, diversify=True), "hier_rrf"),
        }
    if args.ablations:
        all_clusters = replace(params, n_clusters=0)
        heading = HierarchyIndex.load(index_dir, section_vectors="combined")
        services |= {
            "topdown, all clusters": (HierarchicalRetrievalService(flat, index, params=all_clusters), "topdown"),
            "hier-rrf, all clusters": (HierarchicalRetrievalService(flat, index, params=all_clusters), "hier_rrf"),
            "topdown, heading sec.": (HierarchicalRetrievalService(flat, heading, params=params), "topdown"),
            "hier-rrf, heading sec.": (HierarchicalRetrievalService(flat, heading, params=params), "hier_rrf"),
        }
    configs = [BASELINE, CONTROL, *services]
    docs_of_paper: dict[str, list[int]] = {}
    for key, path in doc_paths.items():
        if index.doc_row(key) is not None:
            docs_of_paper.setdefault(base.file_key(path), []).append(index.doc_row(key))
    router: list[dict] = []

    judged, judged_stats = ({}, {})
    if args.analysis_dir and Path(args.analysis_dir).is_dir():
        judged, judged_stats = judged_sections(Path(args.analysis_dir), index, docs_db, doc_paths)

    per_cfg = {c: [] for c in configs}
    per_deb = {c: [] for c in configs}
    per_sec = {c: [] for c in configs}
    latency: dict[str, list] = {"embed": [], "vector": [], "bm25": [], "flat fusion": []} | {c: [] for c in services}
    in_index = {c: [] for c in configs}
    skipped = []
    top_k = args.top_k

    for qi, q in enumerate(qset):
        relevant = {p for v in q["relevant"].values() for p in v} & present
        if not relevant:
            skipped.append(q["qid"])
            continue
        t = time.perf_counter(); qvec = await flat._embed(q["query"]); latency["embed"].append(time.perf_counter() - t)
        t = time.perf_counter(); vec = flat._vector_hits_sync(qvec, top_k * 2, None); latency["vector"].append(time.perf_counter() - t)
        t = time.perf_counter(); bm25 = flat._arango_bm25_search(q["query"], top_k * 2, None); latency["bm25"].append(time.perf_counter() - t)

        t = time.perf_counter()
        fused = flat._reciprocal_rank_fusion(vec, bm25)
        rankings = {BASELINE: flat._build_results(fused, vec, bm25, top_k)}
        latency["flat fusion"].append(time.perf_counter() - t)
        rankings[CONTROL] = one_per_document(flat._build_results(fused, vec, bm25, len(fused)), top_k)
        for name, (svc, mode) in services.items():
            t = time.perf_counter()
            rankings[name] = svc.fuse(qvec, vec, bm25, top_k, mode)
            latency[name].append(time.perf_counter() - t)

        rel_deb = set(q["relevant"]["deb"]) & present
        rel_rows = [docs_of_paper[p] for p in sorted(rel_deb) if p in docs_of_paper]
        if rel_rows:
            router.append(router_ranks(index, qvec, rel_rows, params.n_clusters)
                          | {"qid": q["qid"], "papers": len(rel_rows), "papers_not_in_index": len(rel_deb) - len(rel_rows)})
        for cfg, res in rankings.items():
            keys = [base.paper_key(r.metadata, doc_paths) for r in res]
            texts = [r.text for r in res]
            per_cfg[cfg].append(base.score_ranking(keys, relevant, texts) | {"qid": q["qid"]})
            if rel_deb:
                per_deb[cfg].append(base.score_ranking(keys, rel_deb, texts) | {"qid": q["qid"], "returned": len(res)})
            sections = [(index.section_of_chunk(r.chunk_id) or {}).get("section_key") for r in res]
            in_index[cfg].append(sum(s is not None for s in sections) / max(1, len(res)))
            if q["qid"] in judged:
                per_sec[cfg].append(score_sections(sections, judged[q["qid"]]) | {"qid": q["qid"]})
        if args.verbose:
            print(f"[{qi + 1}/{len(qset)}] {q['qid']}: " + "  ".join(
                f"{c.split()[0]} r10={per_cfg[c][-1]['recall@10']:.2f}" for c in configs), flush=True)

    # End to end through the public API (embed + vector + BM25 + fusion), uncached.
    end_to_end: dict[str, list] = {}
    e2e_services = {"flat (HybridRetrievalService.retrieve)": flat} | {
        name: services[name][0] for name in ("section-boost", "section-boost, 1/doc", "hier-rrf") if name in services}
    for q in qset:
        for name, svc in e2e_services.items():
            mode = {} if svc is flat else {"mode": services[name][1]}
            t = time.perf_counter()
            await svc.retrieve(q["query"], top_k=top_k, **mode)
            end_to_end.setdefault(name, []).append(time.perf_counter() - t)

    rank_keys = [f"recall@{k}" for k in base.KS] + ["mrr", "dup@10", "duptext@10"]
    sec_keys = [f"sec_recall@{k}" for k in SEC_KS] + ["sec_mrr", "top_sec"]
    pairs = [(BASELINE, c) for c in configs if c != BASELINE] + [
        (CONTROL, c) for c in ("doc-first", "hier-rrf", "section-boost, 1/doc", "hier-rrf, 1/doc") if c in services]
    router_keys = [k for k in (router[0] if router else {}) if k not in ("qid", "papers", "papers_not_in_index")]
    return {
        "queries": len(qset),
        "scored": len(qset) - len(skipped),
        "skipped_no_relevant_in_corpus": skipped,
        "top_k": top_k,
        "index": {"dir": str(index_dir), "manifest": {k: v for k, v in index.manifest.items() if k != "bytes"},
                  "load_seconds": round(load_seconds, 2)},
        "route_params": {"n_clusters": params.n_clusters, "n_docs": params.n_docs, "n_sections": params.n_sections,
                         "exclude_kinds": list(params.exclude_kinds), "rrf_k": flat.rrf_k},
        "deb": {c: summarize(v, rank_keys) for c, v in per_deb.items()},
        "overall": {c: summarize(v, rank_keys) for c, v in per_cfg.items()},
        "paired_deb": {f"{b} vs {a}": {m: base.paired_diff(per_deb[a], per_deb[b], m) for m in PAIR_METRICS}
                       for a, b in pairs},
        "paired_overall": {f"{b} vs {a}": {m: base.paired_diff(per_cfg[a], per_cfg[b], m) for m in PAIR_METRICS}
                           for a, b in pairs[: len(configs) - 1]},
        "section_level": {
            "ground_truth": judged_stats,
            "summary": {c: summarize(v, sec_keys) for c, v in per_sec.items() if v},
            "paired": {f"{b} vs {a}": {m: base.paired_diff(per_sec[a], per_sec[b], m) for m in ("sec_recall@10", "sec_recall@20", "sec_mrr", "top_sec")}
                       for a, b in pairs[: len(configs) - 1] if per_sec[a]},
        },
        "router_recall": {
            "what": "share of a query's relevant deb papers among the top-N documents ranked by one level alone "
                    "(mean over queries); library documents only",
            "queries": len(router),
            "relevant_papers_not_in_index": sum(r["papers_not_in_index"] for r in router),
            "mean": {k: round(statistics.fmean(r[k] for r in router), 3) for k in router_keys},
        },
        "share_of_top_k_in_hierarchy": {c: round(statistics.fmean(v), 3) for c, v in in_index.items() if v},
        "latency_ms_median": {k: round(1000 * statistics.median(v), 1) for k, v in latency.items() if v},
        "latency_ms_p95": {k: round(1000 * sorted(v)[int(0.95 * (len(v) - 1))], 1) for k, v in latency.items() if v},
        "end_to_end_ms_median": {k: round(1000 * statistics.median(v), 1) for k, v in end_to_end.items()},
        "end_to_end_ms_p95": {k: round(1000 * sorted(v)[int(0.95 * (len(v) - 1))], 1) for k, v in end_to_end.items()},
        "per_query_deb": per_deb,
        "per_query_sections": per_sec,
    }


def fmt_pair(d: dict) -> str:
    return f"{d['mean']:+.3f} [{d['ci95'][0]:+.3f}, {d['ci95'][1]:+.3f}] {d['wins']}/{d['losses']}"


def print_report(report: dict) -> None:
    print(f"\nqueries scored: {report['scored']}/{report['queries']}; index {report['index']['manifest'].get('run_id')} "
          f"{report['index']['manifest'].get('counts')}; route {report['route_params']}")
    base.print_table(report["deb"], "Relevant papers of domain deb (the measure)")
    base.print_table(report["overall"], "All relevant papers (deb + reproduction)")
    print("\nPaired differences on the deb slice (mean, 95% bootstrap CI, queries won/lost):")
    for pair, metrics in report["paired_deb"].items():
        print(f"  {pair}:\n    " + "; ".join(f"{m} {fmt_pair(d)}" for m, d in metrics.items()))
    sec = report["section_level"]
    if sec["summary"]:
        print(f"\nSection level — ground truth: {sec['ground_truth']}")
        header = f"{'config':<26}" + "".join(f"{h:>14}" for h in ("sec_recall@5", "sec_recall@10", "sec_recall@20", "sec_mrr", "top_sec", "n"))
        print(header + "\n" + "-" * len(header))
        for name, s in sec["summary"].items():
            print(f"{name:<26}" + "".join(f"{s[k]:>14.3f}" for k in ("sec_recall@5", "sec_recall@10", "sec_recall@20", "sec_mrr", "top_sec")) + f"{s['n']:>14d}")
        for pair, metrics in sec["paired"].items():
            print(f"  {pair}: " + "; ".join(f"{m} {fmt_pair(d)}" for m, d in metrics.items()))
    rr = report["router_recall"]
    print(f"\nRouter recall ({rr['queries']} queries; {rr['what']}):")
    for k, v in rr["mean"].items():
        print(f"  {k:<24}{v:.3f}")
    print(f"\nshare of the top-{report['top_k']} that lies in the hierarchy: {report['share_of_top_k_in_hierarchy']}")
    print(f"median latency (ms): {report['latency_ms_median']}")
    print(f"p95 latency (ms):    {report['latency_ms_p95']}")
    print(f"end to end, median (ms): {report['end_to_end_ms_median']}")
    print(f"end to end, p95 (ms):    {report['end_to_end_ms_p95']}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--queries", default=str(base.DEFAULT_QUERIES))
    ap.add_argument("--chroma-dir", required=True, help="a COPY of data/chromadb")
    ap.add_argument("--arango-db", required=True, help="database holding chunks + the BM25 view (read only)")
    ap.add_argument("--docs-db", default="advandeb_kb", help="database holding documents (read only)")
    ap.add_argument("--index-dir", required=True, help="a build of scripts/build_hierarchical_index.py")
    ap.add_argument("--analysis-dir", default=str(base.DEFAULT_ANALYSIS),
                    help="judged evidence, for the section-level measure ('' to skip)")
    ap.add_argument("--ablations", action="store_true", help="also: no cluster pruning; heading-combined section vectors")
    ap.add_argument("--post-hoc", action="store_true",
                    help="also the configurations added after the first run was read (section-boost / hier-rrf with 1/doc)")
    ap.add_argument("--top-k", type=int, default=20)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--out")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    report = asyncio.run(_run(args))
    print_report(report)
    if args.out:
        Path(args.out).write_text(json.dumps(report, indent=1) + "\n")
        print(f"report written to {args.out}")


if __name__ == "__main__":
    main()
