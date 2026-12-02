#!/usr/bin/env python3
"""
Build and persist the hierarchical index: cluster > document > section > chunk.

Inputs are the outputs of two other builds; this script reads no database to
build and embeds nothing except (optionally) section headings:

    --sections-dir     a run of scripts/build_section_index.py
                       (sections.jsonl, documents.jsonl, summary.json)
    --similarity-run   a run of scripts/build_similarity_index.py
                       (vectors/chunk.npy, vectors/document.npy,
                        clusters/document.assignments.csv, ...)

Subcommands
-----------
    build     write the index files to --out (a directory OUTSIDE the repository)
    persist   put the structure into ArangoDB: ``sections``, ``section_of``,
              ``chunk_in_section`` (per document, replacing what is there),
              ``clusters`` and ``in_cluster`` for the document clusters (keyed
              by the similarity run they come from), and one row in
              ``hierarchy_runs``. Dry run unless --apply; a database
              not marked as scratch additionally needs --production and a
              successful ``arango:<db>`` backup from the last 26 h.
    route     print the top-down route of one query (a smoke test)

Files of an index (see HierarchyIndex in
advandeb_kb/services/hierarchical_retrieval_service.py):

    manifest.json             run id, model, counts, inputs, build report
    cluster.npy               centroids of the document clusters
    clusters.json             label terms, size, cohesion per cluster
    document.npy              document vectors (similarity run: title+abstract and chunk mean)
    documents.jsonl           id, title, year, doi, source_path, cluster
    doc_cluster.npy           cluster of each document row
    section.npy               section vectors: normalised mean of the section's chunk vectors
    section__heading.npy      embedding of "document title. parent heading. heading" (ablation)
    section__combined.npy     0.8 * chunk mean + 0.2 * heading (ablation)
    sections.jsonl            key, document, title, kind, level, offsets, n_chunks
    section_chunks.jsonl      section key -> ordered chunk ids (for persist)
    chunk.npy                 chunk vectors (a copy of the similarity run's file)
    chunk_ids.json            chunk id of each row
    chunk_section.npy         section row of each chunk row (-1: none)

Usage:
    cd ~/dev/advandeb && set -a && . app/backend/.env && set +a
    PY=~/miniforge3/envs/advandeb/bin/python
    $PY knowledge-builder/scripts/build_hierarchical_index.py build \\
        --sections-dir ~/agent-work/kb-sections/<run> --similarity-run ~/agent-work/kb-similarity \\
        --out ~/agent-work/kb-hier/<run>
    $PY knowledge-builder/scripts/build_hierarchical_index.py persist --run-dir ~/agent-work/kb-hier/<run> \\
        --db advandeb_kb_hier_scratch --create-database --apply
    $PY knowledge-builder/scripts/build_hierarchical_index.py persist --run-dir ~/agent-work/kb-hier/<run> \\
        --production --apply                                    # production
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

SCRATCH_MARKERS = ("scratch", "_test", "test_", "sandbox", "tmp")
CLUSTER_COLLECTION = "clusters"
MEMBERSHIP_COLLECTION = "in_cluster"
RUNS_COLLECTION = "hierarchy_runs"
IMPORT_BATCH = 5000
DOC_BATCH = 50


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def is_scratch(db_name: str) -> bool:
    name = db_name.strip().lower()
    return name != "advandeb_kb" and any(m in name for m in SCRATCH_MARKERS)


def connect(db_name: str, create: bool = False):
    from arango import ArangoClient

    from advandeb_kb.config.settings import settings

    client = ArangoClient(hosts=settings.ARANGO_URL, request_timeout=3600)
    if create:
        if not is_scratch(db_name):
            raise SystemExit(f"--create-database is only for scratch databases, not {db_name!r}")
        system = client.db("_system", username=settings.ARANGO_USERNAME, password=settings.ARANGO_PASSWORD)
        if not system.has_database(db_name):
            system.create_database(db_name)
            log(f"created database {db_name}")
    return client.db(db_name, username=settings.ARANGO_USERNAME, password=settings.ARANGO_PASSWORD)


def read_jsonl(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def git_commit() -> Optional[str]:
    import subprocess

    try:
        return subprocess.run(["git", "-C", str(Path(__file__).resolve().parent), "rev-parse", "HEAD"],
                              capture_output=True, text=True, check=True, timeout=20).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None


# ---------------------------------------------------------------------------
# build
# ---------------------------------------------------------------------------

def copy_vectors(src: Path, dst: Path) -> str:
    # A copy, not a link: np.save on the similarity run would rewrite a shared inode in place.
    if dst.exists():
        dst.unlink()
    shutil.copy2(src, dst)
    return "copy"


def require_unit(name: str, vectors, sample_every: int = 1) -> None:
    """Abort on vectors that are not unit length (a zero vector scores 0 against everything, silently)."""
    import numpy as np

    norms = np.linalg.norm(np.asarray(vectors[::sample_every], dtype=np.float32), axis=1)
    bad = int(np.count_nonzero(np.abs(norms - 1.0) > 1e-3))
    if bad:
        raise SystemExit(f"{name}: {bad} of {len(norms)} vectors are not unit length "
                         f"(min norm {norms.min():.4f}); refusing to build an index on them")


def embed_texts(texts: list[str], model_name: Optional[str], device: str, batch_size: int):
    """
    Unit vectors for texts, with the model loaded ON the device.

    Not through similarity_service.Embedder: it loads the model on the default
    device and passes ``device=`` to ``encode``; on this host that returned
    all-zero vectors for the first call(s) on cuda:1-3 (seen 2026-12-02).
    The result is checked either way.
    """
    import numpy as np
    from sentence_transformers import SentenceTransformer

    from advandeb_kb.config.settings import settings

    model = SentenceTransformer(model_name or settings.EMBEDDING_MODEL, device=device)
    out = np.asarray(model.encode(texts, batch_size=batch_size, show_progress_bar=False,
                                  convert_to_numpy=True, normalize_embeddings=True), dtype=np.float32)
    require_unit("heading vectors", out)
    return out


def cmd_build(args) -> int:
    import numpy as np

    from advandeb_kb.services import hierarchical_retrieval_service as hrs
    from advandeb_kb.services import similarity_service as sim

    started = time.time()
    sections_dir = Path(args.sections_dir).expanduser()
    sim_dir = Path(args.similarity_run).expanduser()
    out = Path(args.out).expanduser()
    repo = Path(__file__).resolve().parents[2]
    if repo in out.resolve().parents or out.resolve() == repo:
        raise SystemExit("--out must be outside the repository (index files are data, not code)")
    out.mkdir(parents=True, exist_ok=True)

    sim_manifest = json.loads((sim_dir / "manifest.json").read_text())
    sections_summary = json.loads((sections_dir / "summary.json").read_text())
    section_rows = read_jsonl(sections_dir / "sections.jsonl")
    doc_info = {d["document_key"]: d for d in read_jsonl(sections_dir / "documents.jsonl")}
    log(f"{len(section_rows)} sections of {len({s['document_key'] for s in section_rows})} documents "
        f"from {sections_dir}")

    chunk_ids = [json.loads(line)["id"] for line in (sim_dir / "vectors" / "chunk.elements.jsonl").open(encoding="utf-8")]
    how = copy_vectors(sim_dir / "vectors" / "chunk.npy", out / "chunk.npy")
    chunk_vectors = np.load(out / "chunk.npy", mmap_mode="r")
    docs = sim.ElementSet.load(sim_dir / "vectors", "document")
    require_unit("chunk vectors", chunk_vectors)
    require_unit("document vectors", docs.vectors)
    with (sim_dir / "clusters" / "document.assignments.csv").open(encoding="utf-8", newline="") as fh:
        cluster_of = {r["id"]: int(r["cluster"]) for r in csv.DictReader(fh)}
    clusters = json.loads((sim_dir / "clusters" / "document.clusters.json").read_text())
    log(f"similarity run {sim_manifest['run_id']}: {len(chunk_ids)} chunk vectors ({how}), {len(docs)} documents, "
        f"{len(clusters['clusters'])} clusters")

    cluster_rows = list(clusters["clusters"])   # as the similarity run describes them
    index, report = hrs.build_hierarchy(
        chunk_ids=chunk_ids, chunk_vectors=chunk_vectors, section_rows=section_rows,
        doc_ids=docs.ids, doc_vectors=docs.vectors, doc_meta=docs.meta,
        doc_cluster_of=cluster_of, clusters=cluster_rows,
    )
    run_id = args.run_id or out.name
    manifest = index.save(out, {
        "run_id": run_id,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "model": sim_manifest.get("model"),
        "git_commit": git_commit(),
        "section_vector": "L2-normalised mean of member chunk vectors",
        "chunk_vectors": how,
        "inputs": {
            "sections_dir": str(sections_dir),
            "sections_generated_at": sections_summary.get("generated_at"),
            "segmenter_version": sections_summary.get("segmenter_version"),
            "sections_database": sections_summary.get("arango_db"),
            "similarity_run": str(sim_dir),
            "similarity_run_id": sim_manifest.get("run_id"),
            "document_vector": sim_manifest.get("parameters", {}).get("doc_vector"),
            "cluster_method": clusters.get("method"),
            "cluster_params": clusters.get("params"),
        },
        "report": {k: (v if not isinstance(v, list) else {"n": len(v), "ids": v[:50]}) for k, v in report.items()},
    })

    # chunk ids per section and how each document was cut, for `persist`
    chunk_ids_of = {s["section_key"]: s.get("chunk_ids") or [] for s in section_rows}
    with (out / "section_chunks.jsonl").open("w", encoding="utf-8") as fh:
        for s in index.sections:
            fh.write(json.dumps({"section_key": s["section_key"], "chunk_ids": chunk_ids_of[s["section_key"]]}) + "\n")
    (out / "segmentation.json").write_text(json.dumps(
        {d["id"]: doc_info.get(d["id"], {}).get("segmentation") for d in index.documents}) + "\n")

    if not args.no_heading_vectors:
        device = args.device
        if device == "auto":
            gpu = sim.pick_gpu()
            device = f"cuda:{gpu}" if gpu is not None else "cpu"
        doc_of = {d["id"]: d for d in index.documents}
        texts = [hrs.heading_text(doc_of[s["document_key"]], s) or "untitled" for s in index.sections]
        t = time.time()
        heading = embed_texts(texts, sim_manifest.get("model"), device, args.embed_batch)
        np.save(out / "section__heading.npy", heading)
        np.save(out / "section__combined.npy", hrs.combine_heading(index.section_vectors, heading))
        manifest["heading_vectors"] = {"device": device, "seconds": round(time.time() - t, 1),
                                       "weight_in_combined": hrs.HEADING_WEIGHT}
        log(f"heading vectors: {len(texts)} embedded on {device} in {time.time() - t:.1f}s")

    manifest["build_seconds"] = round(time.time() - started, 1)
    manifest["bytes"] = {p.name: p.stat().st_size for p in sorted(out.iterdir()) if p.is_file()}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1, ensure_ascii=False) + "\n")
    log(f"index {run_id}: {manifest['counts']}; report: "
        + json.dumps({k: (len(v) if isinstance(v, list) else v) for k, v in report.items()}))
    log(f"written to {out} in {manifest['build_seconds']}s "
        f"({sum(manifest['bytes'].values()) / 1e6:.0f} MB including chunk.npy)")
    return 0


# ---------------------------------------------------------------------------
# persist
# ---------------------------------------------------------------------------

def persist_payload(run_dir: Path) -> dict:
    """Everything the run would put into ArangoDB."""
    from advandeb_kb.services import hierarchical_retrieval_service as hrs
    from advandeb_kb.services import similarity_service as sim

    manifest = json.loads((run_dir / "manifest.json").read_text())
    run_id, model = manifest["run_id"], manifest.get("model")
    sections = read_jsonl(run_dir / "sections.jsonl")
    chunk_ids_of = {r["section_key"]: r["chunk_ids"] for r in read_jsonl(run_dir / "section_chunks.jsonl")}
    segmentation_of = json.loads((run_dir / "segmentation.json").read_text())
    documents = read_jsonl(run_dir / "documents.jsonl")
    clusters = json.loads((run_dir / "clusters.json").read_text())

    by_doc: dict[str, list[dict]] = {}
    for s in sections:
        by_doc.setdefault(s["document_key"], []).append(s)

    def per_document() -> Iterable[tuple[str, list[dict], list[dict], list[dict]]]:
        for doc_key, rows in by_doc.items():
            yield (doc_key, *hrs.section_arango_documents(
                rows, chunk_ids_of, segmentation_of, manifest.get("inputs", {}).get("segmenter_version")))

    inputs = manifest.get("inputs", {})
    # The clusters belong to the similarity run: keyed by ITS run id, so this
    # and `build_similarity_index.py persist` write the same documents instead
    # of two copies of the same clusters.
    cluster_run = inputs.get("similarity_run_id") or run_id
    cluster_docs = list(sim.cluster_vertices(
        "document", clusters, model=model, run_id=cluster_run,
        method=inputs.get("cluster_method") or "", params=inputs.get("cluster_params") or {}))
    membership = list(sim.cluster_membership_edges(
        "document", {d["id"]: int(d["cluster"]) for d in documents}, run_id=cluster_run))
    run_doc = {"_key": sim.safe_key(run_id), "run_id": run_id, "model": model,
               "created_at": manifest.get("created_at"), "git_commit": manifest.get("git_commit"),
               "counts": manifest.get("counts"), "inputs": inputs, "cluster_run_id": cluster_run,
               "index_dir": str(run_dir)}
    return {
        "run_id": run_id, "per_document": per_document, "n_documents": len(by_doc),
        "n_sections": len(sections), "n_chunk_edges": sum(len(chunk_ids_of.get(s["section_key"], [])) for s in sections),
        "clusters": cluster_docs, "membership": membership, "run": run_doc,
    }


def cmd_persist(args, db=None) -> int:
    from advandeb_kb.config.settings import settings
    from advandeb_kb.models.section import (
        CHUNK_IN_SECTION_COLLECTION, SECTION_OF_COLLECTION, SECTIONS_COLLECTION,
    )
    from advandeb_kb.services import section_index_service as sis

    db_name = args.db or settings.ARANGO_DB_NAME
    scratch = is_scratch(db_name)
    print(f"Database: {db_name} ({'scratch' if scratch else 'PRODUCTION'})")
    run_dir = Path(args.run_dir).expanduser()
    payload = persist_payload(run_dir)
    plan = [
        (SECTIONS_COLLECTION, False, payload["n_sections"]),
        (SECTION_OF_COLLECTION, True, payload["n_sections"]),
        (CHUNK_IN_SECTION_COLLECTION, True, payload["n_chunk_edges"]),
        (CLUSTER_COLLECTION, False, len(payload["clusters"])),
        (MEMBERSHIP_COLLECTION, True, len(payload["membership"])),
        (RUNS_COLLECTION, False, 1),
    ]
    print(f"Run {payload['run_id']} from {run_dir}: {payload['n_documents']} documents")
    for name, edge, n in plan:
        print(f"  {name} ({'edge' if edge else 'vertex'} collection): {n:,} documents")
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
    if args.create_database and not scratch:
        print("Refusing: --create-database is only for scratch databases.")
        return 2

    db = db if db is not None else connect(db_name, create=args.create_database)
    sis.ensure_section_collections(db)
    for name, edge, _ in plan[3:]:
        if not db.has_collection(name):
            db.create_collection(name, edge=edge)
            print(f"Created {name}")
    for name in (CLUSTER_COLLECTION, MEMBERSHIP_COLLECTION):
        db.collection(name).add_index({"type": "persistent", "fields": ["run_id", "level"], "name": "run_level"})

    written = {SECTIONS_COLLECTION: 0, SECTION_OF_COLLECTION: 0, CHUNK_IN_SECTION_COLLECTION: 0}
    started = time.time()
    for n, (doc_key, vertices, section_edges, chunk_edges) in enumerate(payload["per_document"](), 1):
        for name, count in sis.write_section_index(db, doc_key, vertices, section_edges, chunk_edges).items():
            written[name] += count
        if n % 200 == 0:
            log(f"  {n}/{payload['n_documents']} documents")
        if args.pause and n % DOC_BATCH == 0:
            time.sleep(args.pause)
    for name, count in written.items():
        print(f"{name}: wrote {count:,}")
    for name, docs in ((CLUSTER_COLLECTION, payload["clusters"]), (MEMBERSHIP_COLLECTION, payload["membership"]),
                       (RUNS_COLLECTION, [payload["run"]])):
        for i in range(0, len(docs), IMPORT_BATCH):
            db.collection(name).import_bulk(docs[i:i + IMPORT_BATCH], on_duplicate="replace", halt_on_error=True)
        print(f"{name}: wrote {len(docs):,}")
    print(f"done in {time.time() - started:.0f}s")
    return 0


# ---------------------------------------------------------------------------
# route (smoke test)
# ---------------------------------------------------------------------------

def cmd_route(args) -> int:
    from advandeb_kb.services import hierarchical_retrieval_service as hrs
    from advandeb_kb.services.embedding_service import EmbeddingService

    index = hrs.HierarchyIndex.load(Path(args.run_dir).expanduser(), section_vectors=args.section_vectors)
    qvec = EmbeddingService(index.manifest.get("model")).embed_query(args.query)
    t = time.perf_counter()
    routed = index.route(qvec, top_k=args.top_k)
    ms = 1000 * (time.perf_counter() - t)
    sims = index.cluster_scores(qvec)
    print("clusters: " + "  ".join(
        f"{c['cluster']}:{'/'.join(c.get('label', [])[:3])}={sims[i]:.3f}" for i, c in enumerate(index.clusters)))
    for rank, r in enumerate(routed, 1):
        info = index.describe_chunk(r.chunk_id)
        print(f"{rank:>2}. {r.score:.3f} (chunk {r.chunk_sim:.3f}, section {r.section_sim:.3f}, doc {r.doc_sim:.3f}) "
              f"{r.chunk_id}\n      {info['citation'][:160]}")
    print(f"route: {ms:.1f} ms")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)

    b = sub.add_parser("build", help="assemble the index files from a section run and a similarity run")
    b.add_argument("--sections-dir", required=True)
    b.add_argument("--similarity-run", required=True)
    b.add_argument("--out", required=True, help="index directory (outside the repository)")
    b.add_argument("--run-id", default=None, help="default: the directory's name")
    b.add_argument("--no-heading-vectors", action="store_true", help="skip the heading ablation vectors (no model needed)")
    b.add_argument("--device", default="auto", help="for heading vectors: auto, cpu or cuda:N")
    b.add_argument("--embed-batch", type=int, default=256)

    p = sub.add_parser("persist", help="write the structure to ArangoDB (dry run unless --apply)")
    p.add_argument("--run-dir", required=True)
    p.add_argument("--db", default=None, help="default: settings.ARANGO_DB_NAME")
    p.add_argument("--apply", action="store_true", help="write (default: dry run)")
    p.add_argument("--production", action="store_true", help="required for a database not marked as scratch")
    p.add_argument("--create-database", action="store_true", help="create the (scratch) database if missing")
    p.add_argument("--backup-max-age-hours", type=float, default=26.0)
    p.add_argument("--pause", type=float, default=0.0, help="seconds to sleep every 50 documents")

    r = sub.add_parser("route", help="print the top-down route of one query")
    r.add_argument("--run-dir", required=True)
    r.add_argument("--section-vectors", default="chunk_mean")
    r.add_argument("--top-k", type=int, default=10)
    r.add_argument("query")
    return ap


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    return {"build": cmd_build, "persist": cmd_persist, "route": cmd_route}[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
