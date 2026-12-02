#!/usr/bin/env python3
"""
Build the section layer of the hierarchical index: document > section > chunk.

For every full-text library document (``documents`` whose ``general_domain``
is not "reproduction") this segments ``documents.content`` into sections
(advandeb_kb.services.section_index_service) and assigns the document's chunks
to them by character offsets.

Dry run by default — it only READS ArangoDB and writes three files to
--out-dir (default ~/agent-work/kb-sections):

    sections.jsonl    one line per section: keys, title, kind, level, method,
                      offsets, chunk ids (no text)
    documents.jsonl   one line per document: how it was segmented, chunk
                      alignment counts
    summary.json      the aggregate numbers
    report.md         the same numbers, readable, plus example documents

Which chunks. Only the library lineage is mapped: chunks whose ``document_id``
is the document's ``_key``. It is the only lineage that resolves to a
``documents`` row; the ``doc_<hash>`` and orphan-ObjectId copies of the same
PDFs are retired by ``repair_corpus.py`` and are not touched here. Reads are
batched and index-backed (``chunks.document_id``): no collection scan.

Chunk offsets. The mapping itself depends only on ``char_start/char_end`` into
``documents.content`` (midpoint rule). Whether the stored offsets can be
trusted is a separate question, answered by --chunk-offsets:

    verify  (default) read each chunk's text and check it against
            content[char_start:char_end]; relocate the chunk by its text when
            it does not match. Needed for the current library chunks, whose
            offsets were written by the old chunker and drift.
    stored  trust the stored offsets and do not read chunk text. Correct once
            ``repair_corpus.py rechunk-library`` has run (the fixed chunker's
            offsets are exact). Re-run this script after any re-chunking: the
            chunk -> section edges are derived data.

Writing (``--apply``) creates the collections ``sections``, ``section_of``
and ``chunk_in_section`` if needed and replaces each document's rows. Any
database whose name does not mark it as scratch is production and additionally
needs --production and a successful ``arango:<db>`` backup from the last 26 h
(advandeb_kb.backup_guard.require_recent_backup).

Usage:
    PY=~/miniforge3/envs/advandeb/bin/python
    $PY knowledge-builder/scripts/build_section_index.py                       # dry run, all documents
    $PY knowledge-builder/scripts/build_section_index.py --limit 50            # dry run, first 50
    $PY knowledge-builder/scripts/build_section_index.py --chunk-offsets stored
    $PY knowledge-builder/scripts/build_section_index.py --arango-db advandeb_kb_scratch --apply
    $PY knowledge-builder/scripts/build_section_index.py --apply --production  # production
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from advandeb_kb.config.settings import settings  # noqa: E402
from advandeb_kb.models.section import SECTION_KINDS, section_key  # noqa: E402
from advandeb_kb.services import section_index_service as sis  # noqa: E402

SCRATCH_MARKERS = ("scratch", "_test", "test_", "sandbox", "tmp")
ABSTRACT_DOMAIN = "reproduction"
DOC_BATCH = 20            # documents (with full text) per read
CHUNK_BATCH = 2000        # chunks per cursor batch
ALIGN_STATUSES = ("exact", "realigned", "anchored", "stored", "unmapped")


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def is_scratch(db_name: str) -> bool:
    name = db_name.strip().lower()
    return name != "advandeb_kb" and any(m in name for m in SCRATCH_MARKERS)


def guard_arango_writes(args) -> None:
    """Refuse production Arango writes without --production and a recent backup."""
    if not args.apply or is_scratch(args.arango_db):
        return
    if not args.production:
        raise SystemExit(f"refusing to write to production database {args.arango_db!r} without --production")
    try:
        from advandeb_kb.backup_guard import require_recent_backup
    except ImportError:
        raise SystemExit("advandeb_kb.backup_guard is not available; cannot check the backup precondition")
    manifest = require_recent_backup(f"arango:{args.arango_db}", max_age_hours=args.backup_max_age_hours)
    log(f"backup check passed for arango:{args.arango_db}: {manifest['_path']}")


def arango(db_name: str):
    from arango import ArangoClient

    client = ArangoClient(hosts=settings.ARANGO_URL, request_timeout=3600)
    return client.db(db_name, username=settings.ARANGO_USERNAME, password=settings.ARANGO_PASSWORD)


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

def library_keys(db, limit: int = 0) -> list[str]:
    """Keys of the full-text library documents, in key order (index on general_domain)."""
    query = "FOR d IN documents FILTER d.general_domain != @abstracts SORT d._key RETURN d._key"
    keys = list(db.aql.execute(query, bind_vars={"abstracts": ABSTRACT_DOMAIN}))
    return keys[:limit] if limit else keys


def iter_documents(db, keys: list[str], with_text: bool = True) -> Iterator[tuple[dict, list[dict]]]:
    """(document, its library-lineage chunks) in batches of DOC_BATCH documents."""
    for i in range(0, len(keys), DOC_BATCH):
        batch = keys[i:i + DOC_BATCH]
        docs = list(db.aql.execute(
            "FOR k IN @keys LET d = DOCUMENT('documents', k) FILTER d != null "
            "RETURN {_key: d._key, title: d.title, content: d.content, source_path: d.source_path, "
            "num_chunks: d.num_chunks}",
            bind_vars={"keys": batch}, batch_size=DOC_BATCH,
        ))
        by_doc: dict[str, list[dict]] = {k: [] for k in batch}
        cursor = db.aql.execute(
            "FOR c IN chunks FILTER c.document_id IN @keys "
            "RETURN {_key: c._key, document_id: c.document_id, chunk_index: c.chunk_index, "
            "char_start: c.char_start, char_end: c.char_end" + (", text: c.text}" if with_text else "}"),
            bind_vars={"keys": batch}, batch_size=CHUNK_BATCH,
        )
        for c in cursor:
            c["chunk_id"] = c["_key"]
            by_doc[c["document_id"]].append(c)
        for d in docs:
            chunks = by_doc.get(d["_key"], [])
            chunks.sort(key=lambda c: (c["chunk_index"] if isinstance(c["chunk_index"], int) else 0, c["_key"]))
            yield d, chunks



# ---------------------------------------------------------------------------
# One document
# ---------------------------------------------------------------------------

def process_document(doc: dict, chunks: list[dict], verify: bool) -> dict:
    """Segment one document and map its chunks. Pure: no database access."""
    key, content = doc["_key"], doc.get("content") or ""
    seg = sis.segment_document(content)
    sis.validate_coverage(content, seg.sections)

    if verify:
        aligned = sis.align_chunks(content, chunks)
    else:
        aligned = [
            sis.AlignedChunk(
                c["chunk_id"], c.get("chunk_index") or 0, c.get("char_start"), c.get("char_end"),
                "stored" if isinstance(c.get("char_start"), int) and isinstance(c.get("char_end"), int)
                and 0 <= c["char_start"] < c["char_end"] <= len(content) else "unmapped",
            )
            for c in chunks
        ]
    assignment = sis.assign_chunks_to_sections(seg.sections, aligned)
    # What trusting the stored offsets would have done, to size the drift.
    by_stored = sis.assign_chunks_to_sections(seg.sections, chunks)
    moved = sum(
        1 for cid, sec in assignment.section_by_chunk.items() if by_stored.section_by_chunk.get(cid, sec) != sec
    )
    unplaceable = sum(1 for cid in assignment.section_by_chunk if cid not in by_stored.section_by_chunk)
    status = Counter(a.status for a in aligned)
    # How far the stored char_start is from where the chunk's text really is.
    drift = [
        abs(a.char_start - c["char_start"]) for a, c in zip(aligned, chunks)
        if a.status in ("realigned", "anchored") and isinstance(c.get("char_start"), int)
    ]
    indexes = [c.get("chunk_index") for c in chunks]
    # Chunks filed under this document whose key was built from another
    # document key: the chunks of a second PDF of the same paper that was
    # merged into this document. Their text need not occur in this content.
    foreign = {c["_key"] for c in chunks if c["_key"] != f"{key}_chunk_{c.get('chunk_index')}"}
    foreign_status = Counter(a.status for a in aligned if a.chunk_id in foreign)
    info = {
        "document_key": key,
        "title": doc.get("title"),
        "source_path": doc.get("source_path"),
        "content_chars": len(content),
        "segmentation": seg.segmentation,
        "fallback_reason": seg.fallback_reason,
        "n_headings": seg.n_headings,
        "n_sections": len(seg.sections),
        "num_chunks_field": doc.get("num_chunks"),
        "n_chunks": len(chunks),
        "n_chunks_mapped": len(assignment.section_by_chunk),
        "n_chunks_unmapped": len(assignment.unmapped),
        "chunk_alignment": {s: status.get(s, 0) for s in ALIGN_STATUSES},
        "chunks_in_other_section_than_stored_offsets": moved,
        "chunks_stored_offsets_cannot_place": unplaceable,
        "max_offset_drift_chars": max(drift) if drift else 0,
        "duplicate_chunk_indexes": len(indexes) - len(set(indexes)),
        "chunk_keys_derive_from_document_key": not foreign,
        "n_foreign_key_chunks": len(foreign),
        "foreign_key_chunk_alignment": {s: foreign_status.get(s, 0) for s in ALIGN_STATUSES},
        # located by stored offsets only, text not found in content: the section is a guess
        "unverified_chunk_ids": [a.chunk_id for a in aligned if a.status == "stored"] if verify else [],
    }
    return {"info": info, "segmentation": seg, "assignment": assignment, "drift": drift}


def section_rows(key: str, result: dict) -> list[dict]:
    rows = []
    for s in result["segmentation"].sections:
        chunk_ids = result["assignment"].chunk_ids_by_section.get(s.section_index, [])
        rows.append({
            "section_key": section_key(key, s.section_index),
            "document_key": key,
            **s.to_dict(),
            "n_chars": s.length,
            "n_chunks": len(chunk_ids),
            "chunk_ids": chunk_ids,
        })
    return rows


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------

def quantiles(values: list) -> Optional[dict]:
    if not values:
        return None
    v = sorted(values)
    pick = lambda q: v[min(len(v) - 1, int(q * len(v)))]  # noqa: E731
    return {"n": len(v), "min": v[0], "p10": pick(0.10), "median": pick(0.50), "p90": pick(0.90),
            "max": v[-1], "mean": round(sum(v) / len(v), 1)}


def summarise(infos: list[dict], sections: list[dict], args, seconds: float, drift: list[int]) -> dict:
    n_docs = len(infos)
    seg = Counter(i["segmentation"] for i in infos)
    align = Counter()
    for i in infos:
        align.update(i["chunk_alignment"])
    foreign_align = Counter()
    for i in infos:
        foreign_align.update(i["foreign_key_chunk_alignment"])
    n_chunks = sum(i["n_chunks"] for i in infos)
    mapped = sum(i["n_chunks_mapped"] for i in infos)
    with_chunks = [i for i in infos if i["n_chunks"]]
    not_exact = [i for i in with_chunks if i["chunk_alignment"]["exact"] != i["n_chunks"]]
    chars_by_method = Counter()
    for s in sections:
        chars_by_method[s["method"]] += s["n_chars"]
    total_chars = sum(chars_by_method.values())
    reasons = Counter()
    for i in infos:
        if i["segmentation"] == sis.SEGMENTATION_FALLBACK:
            r = i["fallback_reason"] or ""
            reasons["no or too few headings" if "headings (<" in r else
                    "too few sections after merging" if "after merging" in r else
                    "over-segmented (median section too short)"] += 1
    headed = [i for i in infos if i["segmentation"] in (sis.SEGMENTATION_HEADINGS, sis.SEGMENTATION_PARTIAL)]
    kinds_by_doc = {}
    for s in sections:
        kinds_by_doc.setdefault(s["document_key"], set()).add(s["kind"])
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "arango_db": args.arango_db,
        "mode": "apply" if args.apply else "dry-run",
        "chunk_offsets": args.chunk_offsets,
        "segmenter_version": sis.SEGMENTER_VERSION,
        "seconds": round(seconds, 1),
        "thresholds": {k: getattr(sis, k) for k in (
            "MIN_HEADINGS", "MIN_SECTIONS", "MIN_HEADING_CHAR_SHARE", "MIN_MEDIAN_SECTION_CHARS",
            "MIN_SECTION_CHARS", "MAX_SECTION_CHARS", "FALLBACK_WINDOW_CHARS", "WINDOW_SNAP_CHARS")},
        "documents": {
            "total": n_docs,
            "by_segmentation": {k: seg.get(k, 0) for k in ("headings", "partial", "fallback", "empty")},
            "share_by_segmentation": {k: round(seg.get(k, 0) / n_docs, 4) if n_docs else 0
                                      for k in ("headings", "partial", "fallback", "empty")},
            "fallback_reasons": dict(reasons),
            "content_chars_total": sum(i["content_chars"] for i in infos),
            "with_content_without_chunks": sum(1 for i in infos if i["content_chars"] and not i["n_chunks"]),
            "num_chunks_field_differs_from_chunks_found": sum(
                1 for i in infos if (i["num_chunks_field"] or 0) != i["n_chunks"]),
            "with_duplicate_chunk_indexes": sum(1 for i in infos if i["duplicate_chunk_indexes"]),
            "with_chunk_keys_not_derived_from_document_key": sum(
                1 for i in infos if not i["chunk_keys_derive_from_document_key"]),
        },
        "sections": {
            "total": len(sections),
            "per_document": quantiles([i["n_sections"] for i in infos if i["n_sections"]]),
            "chars": quantiles([s["n_chars"] for s in sections]),
            "chunks": quantiles([s["n_chunks"] for s in sections]),
            "without_chunks": sum(1 for s in sections if not s["n_chunks"]),
            "by_kind": {k: sum(1 for s in sections if s["kind"] == k) for k in SECTION_KINDS},
            "by_method": dict(Counter(s["method"] for s in sections)),
            "by_level": {str(k): v for k, v in sorted(Counter(s["level"] for s in sections).items())},
            "chars_by_method": dict(chars_by_method),
            "char_share_by_method": {k: round(v / total_chars, 4) for k, v in chars_by_method.items()}
            if total_chars else {},
            "documents_with_kind_among_heading_segmented": {
                "n_documents": len(headed),
                **{k: sum(1 for i in headed if k in kinds_by_doc.get(i["document_key"], ())) for k in SECTION_KINDS},
            },
        },
        "chunks": {
            "total": n_chunks,
            "mapped_to_a_section": mapped,
            "share_mapped": round(mapped / n_chunks, 6) if n_chunks else None,
            "unmapped": n_chunks - mapped,
            "alignment": {s: align.get(s, 0) for s in ALIGN_STATUSES},
            "documents_with_chunks": len(with_chunks),
            "documents_where_every_stored_offset_is_exact": len(with_chunks) - len(not_exact),
            "documents_where_stored_offsets_do_not_line_up": len(not_exact),
            "documents_with_no_exact_chunk": sum(1 for i in with_chunks if not i["chunk_alignment"]["exact"]),
            "chunks_in_other_section_than_stored_offsets_would_give": sum(
                i["chunks_in_other_section_than_stored_offsets"] for i in infos),
            "mapped_chunks_stored_offsets_alone_could_not_place": sum(
                i["chunks_stored_offsets_cannot_place"] for i in infos),
            "relocated_chunks_offset_drift_chars": quantiles(drift),
            "foreign_key_chunks": {
                "documents": sum(1 for i in infos if i["n_foreign_key_chunks"]),
                "chunks": sum(i["n_foreign_key_chunks"] for i in infos),
                "alignment": {s: foreign_align.get(s, 0) for s in ALIGN_STATUSES},
            },
        },
    }


def pick_examples(infos: list[dict], n: int, seed: int) -> list[dict]:
    """A reproducible sample: n-1 documents at random plus the worst 'partial' one."""
    rng = random.Random(seed)
    pool = [i for i in infos if i["n_sections"]]
    sample = rng.sample(pool, min(max(0, n - 1), len(pool)))
    partial = [i for i in pool if i["segmentation"] == sis.SEGMENTATION_PARTIAL and i not in sample]
    if partial:
        sample.append(max(partial, key=lambda i: i["content_chars"]))
    return sample


def write_report(path: Path, summary: dict, examples: list[dict], sections_by_doc: dict) -> None:
    d, s, c = summary["documents"], summary["sections"], summary["chunks"]
    q = lambda x: (f"min {x['min']}, median {x['median']}, p90 {x['p90']}, max {x['max']} (mean {x['mean']})"  # noqa: E731
                   if x else "n/a")
    out = [
        f"# Section index — {summary['mode']} on `{summary['arango_db']}`",
        "",
        f"Generated {summary['generated_at']}, segmenter `{summary['segmenter_version']}`, "
        f"chunk offsets: `{summary['chunk_offsets']}`, {summary['seconds']} s.",
        "",
        "## Documents",
        "",
        f"- library documents read: **{d['total']}** ({d['content_chars_total']:,} characters of content)",
    ]
    for k in ("headings", "partial", "fallback", "empty"):
        out.append(f"- `{k}`: {d['by_segmentation'][k]} ({100 * d['share_by_segmentation'][k]:.1f}%)")
    out += [
        f"- fallback reasons: {d['fallback_reasons']}",
        f"- with content but no chunks: {d['with_content_without_chunks']}",
        f"- `num_chunks` differs from chunks found: {d['num_chunks_field_differs_from_chunks_found']}",
        f"- with duplicate `chunk_index` values: {d['with_duplicate_chunk_indexes']}",
        f"- with chunk keys not derived from the document key: {d['with_chunk_keys_not_derived_from_document_key']}",
        "",
        "## Sections",
        "",
        f"- total: **{s['total']}**",
        f"- per document: {q(s['per_document'])}",
        f"- length in characters: {q(s['chars'])}",
        f"- length in chunks: {q(s['chunks'])}; sections without any chunk: {s['without_chunks']}",
        f"- by method: {s['by_method']}",
        f"- share of characters by method: {s['char_share_by_method']}",
        f"- by level: {s['by_level']}",
        "",
        "| kind | sections | heading-segmented documents with at least one |",
        "|---|---|---|",
    ]
    cov = s["documents_with_kind_among_heading_segmented"]
    for k in SECTION_KINDS:
        out.append(f"| {k} | {s['by_kind'][k]} | {cov[k]} / {cov['n_documents']} |")
    out += [
        "",
        "## Chunks (library lineage: `chunks.document_id == documents._key`)",
        "",
        f"- total: **{c['total']}**; mapped to a section: **{c['mapped_to_a_section']}** "
        f"({100 * (c['share_mapped'] or 0):.3f}%); unmapped: {c['unmapped']}",
        f"- alignment of stored offsets with `documents.content`: {c['alignment']}",
        f"- documents with chunks: {c['documents_with_chunks']}; every stored offset exact: "
        f"{c['documents_where_every_stored_offset_is_exact']}; stored offsets do not line up: "
        f"{c['documents_where_stored_offsets_do_not_line_up']} (no exact chunk at all: "
        f"{c['documents_with_no_exact_chunk']})",
        f"- chunks that land in a different section than their stored offsets would give: "
        f"{c['chunks_in_other_section_than_stored_offsets_would_give']}",
        f"- mapped chunks that the stored offsets alone could not place at all (start beyond the content or "
        f"after the end): {c['mapped_chunks_stored_offsets_alone_could_not_place']}",
        f"- distance between stored `char_start` and the real position, relocated chunks: "
        f"{q(c['relocated_chunks_offset_drift_chars'])}",
        f"- chunks whose key is built from another document key (a merged second PDF of the same paper): "
        f"{c['foreign_key_chunks']}",
        "",
        "## Examples",
        "",
    ]
    for e in examples:
        out.append(f"### {e['title'] or '(no title)'}")
        out.append("")
        out.append(f"`{e['document_key']}` — {e['content_chars']:,} chars, `{e['segmentation']}`, "
                   f"{e['n_headings']} headings, {e['n_sections']} sections"
                   + (f", fallback reason: {e['fallback_reason']}" if e["fallback_reason"] else ""))
        out.append("")
        for row in sections_by_doc[e["document_key"]][:60]:
            number = f"{row['number']} " if row["number"] else ""
            out.append(f"{'  ' * (row['level'] - 1)}- [{row['kind']}/{row['method']}] {number}{row['title']} "
                       f"({row['n_chars']} chars, {row['n_chunks']} chunks)")
        if len(sections_by_doc[e["document_key"]]) > 60:
            out.append(f"- … {len(sections_by_doc[e['document_key']]) - 60} more")
        out.append("")
    path.write_text("\n".join(out) + "\n")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--arango-db", default=settings.ARANGO_DB_NAME)
    ap.add_argument("--out-dir", default=str(Path.home() / "agent-work" / "kb-sections"))
    ap.add_argument("--chunk-offsets", choices=("verify", "stored"), default="verify",
                    help="verify: check stored offsets against chunk text and relocate (default); "
                         "stored: trust them, read no chunk text")
    ap.add_argument("--limit", type=int, default=0, help="only the first N documents by key (0 = all)")
    ap.add_argument("--examples", type=int, default=6, help="example documents in report.md")
    ap.add_argument("--seed", type=int, default=20261202, help="seed for the example sample")
    ap.add_argument("--pause", type=float, default=0.0, help="seconds to sleep between document batches")
    ap.add_argument("--apply", action="store_true", help="write sections and edges (default: dry run)")
    ap.add_argument("--production", action="store_true", help="confirm writes to a production Arango database")
    ap.add_argument("--backup-max-age-hours", type=float, default=26.0)
    args = ap.parse_args()

    guard_arango_writes(args)
    out_dir = Path(args.out_dir).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    db = arango(args.arango_db)

    keys = library_keys(db, args.limit)
    log(f"{len(keys)} library documents in {args.arango_db} ({'APPLY' if args.apply else 'dry run'}, "
        f"chunk offsets: {args.chunk_offsets})")
    if args.apply:
        sis.ensure_section_collections(db)

    started = time.time()
    infos: list[dict] = []
    all_sections: list[dict] = []
    drift: list[int] = []
    sections_by_doc: dict[str, list[dict]] = {}
    written = Counter()
    with (out_dir / "sections.jsonl").open("w") as f_sec, (out_dir / "documents.jsonl").open("w") as f_doc:
        for n, (doc, chunks) in enumerate(iter_documents(db, keys, with_text=args.chunk_offsets == "verify"), 1):
            result = process_document(doc, chunks, verify=args.chunk_offsets == "verify")
            key = doc["_key"]
            rows = section_rows(key, result)
            for row in rows:
                f_sec.write(json.dumps(row, ensure_ascii=False) + "\n")
            f_doc.write(json.dumps(result["info"], ensure_ascii=False) + "\n")
            infos.append(result["info"])
            drift.extend(result["drift"])
            sections_by_doc[key] = rows
            all_sections.extend({k: v for k, v in row.items() if k != "chunk_ids"} for row in rows)
            if args.apply:
                vertices, section_edges, chunk_edges = sis.section_documents(
                    key, result["segmentation"].sections, result["assignment"], result["segmentation"].segmentation)
                written.update(sis.write_section_index(db, key, vertices, section_edges, chunk_edges))
            if n % DOC_BATCH == 0:
                if n % 200 == 0:
                    log(f"  {n}/{len(keys)} documents, {len(all_sections)} sections")
                if args.pause:
                    time.sleep(args.pause)

    summary = summarise(infos, all_sections, args, time.time() - started, drift)
    if args.apply:
        summary["written"] = dict(written)
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=1, ensure_ascii=False) + "\n")
    write_report(out_dir / "report.md", summary, pick_examples(infos, args.examples, args.seed), sections_by_doc)
    log(f"documents: {summary['documents']['by_segmentation']}")
    log(f"sections: {summary['sections']['total']}; chunks mapped: {summary['chunks']['mapped_to_a_section']}"
        f"/{summary['chunks']['total']}; alignment: {summary['chunks']['alignment']}")
    log(f"{'wrote ' + str(dict(written)) if args.apply else 'dry run: nothing written to ArangoDB'}; "
        f"files in {out_dir}")


if __name__ == "__main__":
    main()
