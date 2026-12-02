"""Hierarchical retrieval: the index, the top-down route, the fusion modes, the
ArangoDB shape and the write guards. No database, no model, no vector store.

The toy library has two clusters on orthogonal axes:

    cluster 0 (axis 0): docA  = [abstract(a0, a1), methods(a2), references(a3)]
                        docB  = [results(b0), discussion(b1)]
    cluster 1 (axis 1): docC  = [intro(c0, c1), empty section]
                        docD  = [other(d0)]
"""

import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import numpy as np
import pytest

from advandeb_kb.services import hierarchical_retrieval_service as hrs
from advandeb_kb.services.hierarchical_retrieval_service import (
    HierarchicalRetrievalService,
    HierarchyIndex,
    RouteParams,
    build_hierarchy,
    citation,
    one_per_document,
    section_arango_documents,
)
from advandeb_kb.services.hybrid_retrieval_service import HybridRetrievalService, RetrievalResult

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def unit(*v):
    a = np.asarray(v, dtype=np.float32)
    return a / np.linalg.norm(a)


CHUNKS = {
    # id: (vector, text)
    "docA_chunk_0": (unit(1.0, 0.0, 0.2, 0.0), "reserve dynamics abstract one"),
    "docA_chunk_1": (unit(1.0, 0.0, 0.1, 0.0), "reserve dynamics abstract two"),
    "docA_chunk_2": (unit(0.9, 0.0, 0.0, 0.5), "methods of docA"),
    "docA_chunk_3": (unit(1.0, 0.0, 0.5, 0.0), "Kooijman 2010 Cambridge 1-500 references"),
    "docB_chunk_0": (unit(0.8, 0.1, 0.6, 0.0), "results of docB"),
    "docB_chunk_1": (unit(0.7, 0.0, 0.0, 0.7), "discussion of docB"),
    "docC_chunk_0": (unit(0.0, 1.0, 0.1, 0.0), "intro of docC one"),
    "docC_chunk_1": (unit(0.1, 1.0, 0.0, 0.0), "intro of docC two"),
    "docD_chunk_0": (unit(0.0, 0.9, 0.0, 0.4), "docD body"),
}


def sec(doc, n, title, kind, chunk_ids, **extra):
    return {"section_key": f"{doc}_sec_{n}", "document_key": doc, "section_index": n, "title": title,
            "kind": kind, "level": 1, "char_start": n * 100, "char_end": n * 100 + 100, "method": "heading",
            "number": None, "parent_title": None, "part": None, "n_parts": None, "chunk_ids": chunk_ids, **extra}


SECTIONS = [
    sec("docA", 0, "Abstract", "abstract", ["docA_chunk_0", "docA_chunk_1"]),
    sec("docA", 1, "Model fitting", "methods", ["docA_chunk_2"], parent_title="Methods", level=2),
    sec("docA", 2, "References", "references", ["docA_chunk_3"]),
    sec("docB", 0, "Results", "results", ["docB_chunk_0"]),
    sec("docB", 1, "Discussion", "discussion", ["docB_chunk_1"]),
    sec("docC", 0, "Introduction", "introduction", ["docC_chunk_0", "docC_chunk_1"]),
    sec("docC", 1, "Stray heading", "other", []),
    sec("docD", 0, "Body", "other", ["docD_chunk_0"]),
]
DOCS = ["docA", "docB", "docC", "docD"]
DOC_META = [{"title": "Paper A", "year": 2001, "source_path": "x/a.pdf"}, {"title": "Paper B", "year": 2002},
            {"title": "Paper C"}, {"title": "Paper D", "year": 2004}]
CLUSTER_OF = {"docA": 0, "docB": 0, "docC": 1, "docD": 1}


def toy_index():
    ids = list(CHUNKS)
    vectors = np.vstack([CHUNKS[c][0] for c in ids])
    doc_vectors = np.vstack([
        hrs._unit(np.mean([CHUNKS[c][0] for c in ids if c.startswith(d)], axis=0)) for d in DOCS])
    index, report = build_hierarchy(
        chunk_ids=ids, chunk_vectors=vectors, section_rows=SECTIONS, doc_ids=DOCS,
        doc_vectors=doc_vectors, doc_meta=DOC_META, doc_cluster_of=CLUSTER_OF,
        clusters=[{"cluster": 0, "size": 2, "label": ["reserve"]}, {"cluster": 1, "size": 2, "label": ["other"]}],
    )
    return index, report


# ---------------------------------------------------------------------------
# Building
# ---------------------------------------------------------------------------

def test_build_section_vectors_are_normalised_chunk_means():
    index, report = toy_index()
    assert index.counts() == {"clusters": 2, "documents": 4, "sections": 8, "chunks": 9}
    row = index.section_row("docA_sec_0")
    expected = hrs._unit(CHUNKS["docA_chunk_0"][0] + CHUNKS["docA_chunk_1"][0])
    assert np.allclose(index.section_vectors[row], expected, atol=1e-6)
    assert np.allclose(np.linalg.norm(index.section_vectors[row]), 1.0, atol=1e-6)
    assert report["chunks_assigned_to_a_section"] == 9 and report["chunks_without_section"] == 0


def test_build_keeps_empty_sections_with_a_zero_vector_and_counts_them():
    index, report = toy_index()
    row = index.section_row("docC_sec_1")
    assert not index.section_vectors[row].any()
    assert report["sections_without_chunks"] == 1
    assert len(index.chunks_of_section(row)) == 0


def test_build_reports_what_does_not_line_up():
    ids = list(CHUNKS)
    vectors = np.vstack([CHUNKS[c][0] for c in ids])
    rows = SECTIONS + [sec("docZ", 0, "Orphan", "other", ["docZ_chunk_0"]),
                       sec("docD", 1, "Twice", "other", ["docD_chunk_0", "missing_chunk"])]
    index, report = build_hierarchy(
        chunk_ids=ids, chunk_vectors=vectors, section_rows=rows, doc_ids=DOCS + ["docE"],
        doc_vectors=np.vstack([unit(1, 0, 0, 0)] * 5), doc_meta=DOC_META + [{}], doc_cluster_of=CLUSTER_OF,
    )
    assert report["documents_without_document_vector"] == ["docZ"]
    assert report["documents_without_sections"] == ["docE"]
    assert report["section_chunk_ids_not_in_chunk_vectors"] == 1
    assert report["chunks_listed_in_two_sections"] == 1
    assert index.doc_row("docZ") is None and index.doc_row("docE") is None


def test_cluster_centroids_follow_the_documents():
    index, _ = toy_index()
    assert index.cluster_vectors.shape == (2, 4)
    assert index.cluster_vectors[0][0] > 0.8 and index.cluster_vectors[1][1] > 0.8


def test_save_and_load_round_trip(tmp_path):
    index, _ = toy_index()
    index.save(tmp_path, {"run_id": "toy", "model": "m"})
    loaded = HierarchyIndex.load(tmp_path)
    assert loaded.counts() == index.counts()
    assert loaded.manifest["run_id"] == "toy"
    assert loaded.chunk_ids == index.chunk_ids
    assert np.array_equal(loaded.chunk_section, index.chunk_section)
    assert np.allclose(loaded.section_vectors, index.section_vectors)
    q = unit(1, 0, 0.2, 0)
    assert [r.chunk_id for r in loaded.route(q, 5)] == [r.chunk_id for r in index.route(q, 5)]
    assert "cluster" not in loaded.documents[0]            # the cluster lives in doc_cluster.npy
    assert json.loads((tmp_path / "documents.jsonl").read_text().splitlines()[2])["cluster"] == 1


def test_load_rejects_what_is_not_an_index(tmp_path):
    with pytest.raises(FileNotFoundError):
        HierarchyIndex.load(tmp_path)
    index, _ = toy_index()
    index.save(tmp_path)
    with pytest.raises(ValueError):
        HierarchyIndex.load(tmp_path, section_vectors="nonsense")
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    (tmp_path / "manifest.json").write_text(json.dumps({**manifest, "format": 99}))
    with pytest.raises(ValueError):
        HierarchyIndex.load(tmp_path)


def test_load_alternative_section_vectors(tmp_path):
    index, _ = toy_index()
    index.save(tmp_path)
    heading = np.vstack([unit(0, 0, 0, 1)] * len(index.sections))
    combined = hrs.combine_heading(index.section_vectors, heading)
    np.save(tmp_path / "section__combined.npy", combined)
    loaded = HierarchyIndex.load(tmp_path, section_vectors="combined")
    row = loaded.section_row("docA_sec_0")
    assert loaded.section_vectors[row][3] > index.section_vectors[row][3]
    assert not combined[index.section_row("docC_sec_1")].any()      # empty sections stay unroutable


def test_mismatched_inputs_are_refused():
    index, _ = toy_index()
    with pytest.raises(ValueError):
        HierarchyIndex(
            chunk_ids=index.chunk_ids[:-1], chunk_vectors=index.chunk_vectors, chunk_section=index.chunk_section,
            sections=index.sections, section_vectors=index.section_vectors, documents=index.documents,
            doc_vectors=index.doc_vectors, doc_cluster=index.doc_cluster, cluster_vectors=index.cluster_vectors)


# ---------------------------------------------------------------------------
# The route
# ---------------------------------------------------------------------------

def test_route_goes_down_the_right_branch():
    index, _ = toy_index()
    routed = index.route(unit(1, 0, 0.2, 0), top_k=3, params=RouteParams(n_clusters=1, n_docs=1, n_sections=1))
    assert [r.chunk_id for r in routed] == ["docA_chunk_0", "docA_chunk_1"]
    top = routed[0]
    assert top.cluster == 0 and index.documents[top.doc_row]["id"] == "docA"
    assert index.sections[top.section_row]["section_key"] == "docA_sec_0"
    assert top.score == pytest.approx((top.chunk_sim + top.section_sim + top.doc_sim) / 3)


def test_cluster_pruning_hides_the_other_cluster_and_zero_disables_it():
    index, _ = toy_index()
    q = unit(0.6, 0.6, 0, 0)
    pruned = {r.cluster for r in index.route(q, 20, RouteParams(n_clusters=1))}
    assert len(pruned) == 1
    everything = {r.cluster for r in index.route(q, 20, RouteParams(n_clusters=0))}
    assert everything == {0, 1}


def test_route_skips_reference_sections_unless_asked():
    index, _ = toy_index()
    q = CHUNKS["docA_chunk_3"][0]                           # the reference chunk itself
    default = [r.chunk_id for r in index.route(q, 20)]
    assert "docA_chunk_3" not in default
    with_refs = [r.chunk_id for r in index.route(q, 20, RouteParams(exclude_kinds=()))]
    assert "docA_chunk_3" in with_refs


def test_route_is_deterministic_and_bounded():
    index, _ = toy_index()
    q = unit(0.5, 0.5, 0.5, 0.5)
    a = [(r.chunk_id, r.score) for r in index.route(q, 4)]
    assert a == [(r.chunk_id, r.score) for r in index.route(q, 4)]
    assert len(a) == 4
    assert [s for _, s in a] == sorted((s for _, s in a), reverse=True)


def test_top_resolves_ties_by_index():
    scores = np.asarray([0.5, 0.9, 0.5, 0.5, 0.1], dtype=np.float32)
    assert hrs._top(scores, 2).tolist() == [1, 0]
    assert hrs._top(scores, 10).tolist() == [1, 0, 2, 3, 4]
    assert hrs._top(scores, 0).tolist() == []


def test_empty_index_routes_nowhere():
    empty = HierarchyIndex(
        chunk_ids=[], chunk_vectors=np.zeros((0, 4), np.float32), chunk_section=np.zeros(0, np.int32),
        sections=[], section_vectors=np.zeros((0, 4), np.float32), documents=[],
        doc_vectors=np.zeros((0, 4), np.float32), doc_cluster=np.zeros(0, np.int32),
        cluster_vectors=np.zeros((0, 4), np.float32))
    assert empty.route(unit(1, 0, 0, 0)) == []
    assert len(empty) == 0


def test_search_scope_section_and_document():
    index, _ = toy_index()
    q = unit(0.7, 0, 0, 0.7)
    in_doc = [r.chunk_id for r in index.search_scope(q, document_id="docA", top_k=10)]
    assert set(in_doc) == {"docA_chunk_0", "docA_chunk_1", "docA_chunk_2", "docA_chunk_3"}
    assert in_doc[0] == "docA_chunk_2"
    in_sec = [r.chunk_id for r in index.search_scope(q, section_key="docA_sec_0", top_k=10)]
    assert set(in_sec) == {"docA_chunk_0", "docA_chunk_1"}
    assert index.search_scope(q, section_key="docC_sec_1") == []
    with pytest.raises(KeyError):
        index.search_scope(q, document_id="nope")
    with pytest.raises(KeyError):
        index.search_scope(q, section_key="nope")
    with pytest.raises(ValueError):
        index.search_scope(q)


def test_describe_chunk_and_citation():
    index, _ = toy_index()
    info = index.describe_chunk("docA_chunk_2")
    assert info["section_key"] == "docA_sec_1" and info["section_kind"] == "methods"
    assert info["document_title"] == "Paper A" and info["document_year"] == 2001 and info["cluster"] == 0
    assert info["citation"] == "Paper A (2001) › Methods › Model fitting"
    assert index.describe_chunk("W123_chunk_0") is None
    assert citation({"id": "d"}, {"title": "", "kind": "other", "part": 2, "n_parts": 3}) == "d › other [2/3]"


def test_outline_lists_sections_in_order():
    index, _ = toy_index()
    outline = index.outline("docA")
    assert [s["section_key"] for s in outline] == ["docA_sec_0", "docA_sec_1", "docA_sec_2"]
    assert outline[0]["n_chunks"] == 2 and outline[2]["kind"] == "references"
    with pytest.raises(KeyError):
        index.outline("nope")


# ---------------------------------------------------------------------------
# The service
# ---------------------------------------------------------------------------

class FakeEmbedding:
    dimension = 4

    def __init__(self, vec):
        self.vec = vec

    def embed_query(self, query):
        return [float(x) for x in self.vec]


class FakeCollection:
    def __init__(self, texts):
        self.texts = texts
        self.asked = []

    def get(self, ids, include=None):
        self.asked.append(list(ids))
        found = [i for i in ids if i in self.texts]
        return {"ids": found, "documents": [self.texts[i] for i in found],
                "metadatas": [{"document_id": i.split("_chunk_")[0]} for i in found]}


class FakeChroma:
    def __init__(self, hits, texts=None):
        self.hits = hits
        self.collection = FakeCollection(texts or {})

    def search(self, query_embedding, n_results=10, where=None):
        return self.hits[:n_results]


class FakeAQL:
    def __init__(self, chunk_rows, keyword_rows):
        self.chunk_rows, self.keyword_rows = chunk_rows, keyword_rows
        self.queries = []

    def execute(self, query, bind_vars=None):
        self.queries.append((query, bind_vars))
        if "DOCUMENT('chunks'" in query:
            return [dict(self.chunk_rows[k], metadata=dict(self.chunk_rows[k]["metadata"]))
                    for k in bind_vars["keys"] if k in self.chunk_rows]
        return [dict(r, metadata=dict(r["metadata"])) for r in self.keyword_rows]


class FakeArango:
    def __init__(self, chunk_rows=None, keyword_rows=()):
        self.aql = FakeAQL(chunk_rows or {}, list(keyword_rows))

    def views(self):
        return [{"name": "chunks_text_search"}]


def hit(cid, text=None, **meta):
    return {"id": cid, "text": text or CHUNKS.get(cid, (None, f"text of {cid}"))[1],
            "metadata": {"document_id": cid.split("_chunk_")[0], **meta}, "distance": 0.1}


def arango_chunks():
    return {cid: {"id": cid, "text": text, "metadata": {"document_id": cid.split("_chunk_")[0], "source_path": "p.pdf"}}
            for cid, (_, text) in CHUNKS.items()}


def make_service(vector_ids, keyword_ids=(), q=None, mode="hier_rrf", index="toy", arango_text=True, **kwargs):
    q = q if q is not None else unit(1, 0, 0.2, 0)
    arango = FakeArango(arango_chunks() if arango_text else {}, [hit(c) for c in keyword_ids])
    flat = HybridRetrievalService(
        FakeEmbedding(q), FakeChroma([hit(c) for c in vector_ids], {c: t for c, (_, t) in CHUNKS.items()}),
        arango_db=arango, keyword_backend="arango", ollama_url="http://ollama.invalid")
    idx = toy_index()[0] if index == "toy" else index
    return HierarchicalRetrievalService(flat, idx, mode=mode, **kwargs), flat, arango


def ids(results):
    return [r.chunk_id for r in results]


def test_unknown_mode_is_refused():
    with pytest.raises(ValueError):
        make_service([], mode="sideways")
    svc, _, _ = make_service(["docA_chunk_0"])
    with pytest.raises(ValueError):
        asyncio.run(svc.retrieve("q", mode="sideways"))


def test_without_an_index_the_result_is_the_flat_result():
    svc, flat, _ = make_service(["docC_chunk_0", "docA_chunk_0"], ["docA_chunk_0"], index=None)
    got = asyncio.run(svc.retrieve("q", top_k=5))
    want = asyncio.run(flat.retrieve("q", top_k=5))
    assert ids(got) == ids(want) == ["docA_chunk_0", "docC_chunk_0"]
    assert "section_key" not in got[0].metadata


def test_flat_mode_only_annotates():
    svc, flat, _ = make_service(["docC_chunk_0", "docA_chunk_0"], ["docA_chunk_0"], mode="flat")
    got = asyncio.run(svc.retrieve("q", top_k=5))
    assert ids(got) == ids(asyncio.run(flat.retrieve("q", top_k=5)))
    assert got[0].metadata["section_title"] == "Abstract"
    assert got[0].metadata["citation"] == "Paper A (2001) › Abstract"


def test_reproduction_filter_never_touches_the_hierarchy():
    rep = {"id": "W1_chunk_0", "text": "an abstract", "metadata": {"document_id": "W1", "general_domain": "reproduction"}}
    svc, flat, _ = make_service([], mode="topdown")
    flat.chromadb_svc.hits = [rep, hit("docA_chunk_0")]
    got = asyncio.run(svc.retrieve("q", top_k=5, domain_filter="reproduction"))
    assert ids(got) == ["W1_chunk_0"]
    assert "section_key" not in got[0].metadata


def test_hier_rrf_adds_what_only_the_hierarchy_found_and_reads_its_text():
    # flat finds only docC (wrong cluster for this query) and a non-library abstract
    svc, _, arango = make_service(["W9_chunk_0", "docC_chunk_0"], ["docC_chunk_0"])
    got = asyncio.run(svc.retrieve("q", top_k=6))
    assert "docA_chunk_0" in ids(got) and "W9_chunk_0" in ids(got)
    a0 = next(r for r in got if r.chunk_id == "docA_chunk_0")
    assert a0.text == "reserve dynamics abstract one"
    assert a0.vector_rank is None and a0.keyword_rank is None and a0.metadata["hier_rank"] == 0
    assert a0.metadata["section_title"] == "Abstract" and a0.metadata["document_title"] == "Paper A"
    assert any("DOCUMENT('chunks'" in q for q, _ in arango.aql.queries)
    outside = next(r for r in got if r.chunk_id == "W9_chunk_0")
    assert "section_key" not in outside.metadata           # not in the hierarchy: flat only


def test_hier_rrf_rewards_agreement_between_flat_and_hierarchy():
    # docA_chunk_1 is last in the flat list but the hierarchy ranks it high: it overtakes docD
    svc, _, _ = make_service(["docD_chunk_0", "docA_chunk_1"], [])
    got = asyncio.run(svc.retrieve("q", top_k=3))
    assert ids(got).index("docA_chunk_1") < ids(got).index("docD_chunk_0")
    both = next(r for r in got if r.chunk_id == "docA_chunk_1")
    assert both.vector_rank == 1 and "hier_rank" in both.metadata


def test_hierarchy_text_falls_back_to_the_vector_store():
    svc, flat, _ = make_service(["docC_chunk_0"], arango_text=False)
    got = asyncio.run(svc.retrieve("q", top_k=6))
    assert next(r for r in got if r.chunk_id == "docA_chunk_0").text == "reserve dynamics abstract one"
    assert flat.chromadb_svc.collection.asked


def test_chunks_without_readable_text_are_dropped_not_returned_empty():
    svc, flat, _ = make_service(["docC_chunk_0"], arango_text=False)
    flat.chromadb_svc.collection.texts = {}
    got = asyncio.run(svc.retrieve("q", top_k=6, mode="hier_rrf"))
    assert ids(got) == ["docC_chunk_0"]


def test_topdown_mode_is_the_hierarchy_alone_and_falls_back_to_flat():
    svc, _, _ = make_service(["docC_chunk_0"], mode="topdown")
    got = asyncio.run(svc.retrieve("q", top_k=2))
    assert ids(got) == ["docA_chunk_0", "docA_chunk_1"]
    empty_route = RouteParams(exclude_kinds=tuple({s["kind"] for s in SECTIONS}))
    svc, _, _ = make_service(["docC_chunk_0"], mode="topdown", params=empty_route)
    assert ids(asyncio.run(svc.retrieve("q", top_k=2))) == ["docC_chunk_0"]


def test_section_boost_reorders_flat_candidates_by_section_and_document():
    # flat order: docD (off-topic section/document), then docA abstract (best section)
    svc, flat, _ = make_service(["docD_chunk_0", "docA_chunk_0", "W9_chunk_0"], [], mode="section_boost")
    got = asyncio.run(svc.retrieve("q", top_k=3))
    assert ids(got)[0] == "docA_chunk_0"
    assert got[0].metadata["section_rank"] == 0 and got[0].metadata["document_rank"] == 0
    assert set(ids(got)) == {"docD_chunk_0", "docA_chunk_0", "W9_chunk_0"}      # candidates only, none dropped
    w9 = next(r for r in got if r.chunk_id == "W9_chunk_0")
    assert w9.rrf_score == pytest.approx(1.0 / (flat.rrf_k + 3))                # outside the hierarchy: flat score


def test_doc_first_gives_each_document_one_passage_per_round():
    svc, _, _ = make_service(["docA_chunk_0", "docA_chunk_1", "docA_chunk_2", "docB_chunk_0"], [], mode="doc_first")
    got = asyncio.run(svc.retrieve("q", top_k=4))
    docs = [r.metadata["document_id"] for r in got]
    assert len(set(docs[:3])) == 3                          # three different documents first
    assert docs[0] == "docA"
    assert all("document_score" in r.metadata for r in got)


def test_doc_first_takes_a_missing_documents_passage_from_the_hierarchy():
    svc, _, _ = make_service(["docC_chunk_0"], [], mode="doc_first")
    got = asyncio.run(svc.retrieve("q", top_k=3))
    from_hierarchy = [r for r in got if r.metadata["document_id"] == "docA"]
    assert from_hierarchy and from_hierarchy[0].chunk_id == "docA_chunk_0"
    assert from_hierarchy[0].text


def test_one_per_document():
    def r(cid, doc):
        return RetrievalResult(cid, "t", {"document_id": doc} if doc else {})
    ranked = [r("a1", "A"), r("a2", "A"), r("b1", "B"), r("x", None), r("a3", "A"), r("b2", "B")]
    assert ids(one_per_document(ranked, 6)) == ["a1", "b1", "x", "a2", "b2", "a3"]
    assert ids(one_per_document(ranked, 2)) == ["a1", "b1"]
    assert one_per_document([], 5) == []


def test_diversify_applies_to_any_mode_including_flat_without_an_index():
    vector = ["docA_chunk_0", "docA_chunk_1", "docA_chunk_2", "docB_chunk_0", "docC_chunk_0"]
    svc, _, _ = make_service(vector, [], mode="section_boost", diversify=True)
    got = asyncio.run(svc.retrieve("q", top_k=3))
    assert len({r.metadata["document_id"] for r in got}) == 3
    svc, flat, _ = make_service(vector, [], index=None, diversify=True)
    got = asyncio.run(svc.retrieve("q", top_k=3))
    assert ids(got) == ["docA_chunk_0", "docB_chunk_0", "docC_chunk_0"]
    assert ids(asyncio.run(svc.retrieve("q", top_k=3, diversify=False))) == vector[:3]


def test_fuse_does_not_mutate_the_hits_it_was_given():
    svc, flat, _ = make_service([], mode="section_boost")
    vec = [hit("docD_chunk_0"), hit("docA_chunk_0")]
    before = json.dumps(vec, sort_keys=True)
    for mode in hrs.MODES:
        svc.fuse(unit(1, 0, 0.15, 0), vec, [], 5, mode)
    assert json.dumps(vec, sort_keys=True) == before


def test_results_are_cached_per_mode():
    from advandeb_kb.services.cache_service import CacheService

    svc, flat, _ = make_service(["docD_chunk_0", "docA_chunk_0"], [], mode="section_boost")
    flat._cache = CacheService(redis_url=None)
    first = asyncio.run(svc.retrieve("q", top_k=2))
    flat.chromadb_svc.hits = []                             # a second search would now find nothing
    again = asyncio.run(svc.retrieve("q", top_k=2))
    assert ids(again) == ids(first) and again[0].metadata["section_title"] == "Abstract"
    other_mode = asyncio.run(svc.retrieve("q", top_k=2, mode="hier_rrf"))
    assert other_mode[0].vector_rank is None               # not served from the other mode's entry


def test_search_within_and_outline():
    svc, _, _ = make_service([], q=unit(0.7, 0, 0, 0.7))
    got = asyncio.run(svc.search_within("q", document_id="docA", top_k=2))
    assert len(got) == 2 and ids(got)[0] == "docA_chunk_2"
    assert got[0].text == "methods of docA" and got[0].metadata["section_key"] == "docA_sec_1"
    in_section = asyncio.run(svc.search_within("q", section_key="docB_sec_1"))
    assert ids(in_section) == ["docB_chunk_1"]
    with pytest.raises(ValueError):
        asyncio.run(svc.search_within("q"))
    with pytest.raises(KeyError):
        asyncio.run(svc.search_within("q", document_id="nope"))
    assert [s["title"] for s in svc.outline("docB")] == ["Results", "Discussion"]
    no_index, _, _ = make_service([], index=None)
    with pytest.raises(RuntimeError):
        asyncio.run(no_index.search_within("q", document_id="docA"))


# ---------------------------------------------------------------------------
# Settings switch (default OFF)
# ---------------------------------------------------------------------------

def test_hierarchical_retrieval_is_off_by_default(monkeypatch):
    import inspect

    from advandeb_kb.config import settings as settings_module
    from advandeb_kb.config.settings import settings

    source = inspect.getsource(settings_module)
    assert 'getenv_bool("RETRIEVAL_HIERARCHICAL", False)' in source
    monkeypatch.setattr(settings, "RETRIEVAL_HIERARCHICAL", False, raising=False)
    assert hrs.load_index_from_settings() is None


def test_load_index_from_settings(monkeypatch, tmp_path):
    from advandeb_kb.config.settings import settings

    monkeypatch.setattr(settings, "RETRIEVAL_HIERARCHICAL", True, raising=False)
    monkeypatch.setattr(settings, "RETRIEVAL_HIERARCHY_DIR", "", raising=False)
    assert hrs.load_index_from_settings() is None           # on, but no directory: stays flat
    monkeypatch.setattr(settings, "RETRIEVAL_HIERARCHY_DIR", str(tmp_path / "missing"), raising=False)
    assert hrs.load_index_from_settings() is None           # unreadable: stays flat
    index, _ = toy_index()
    index.save(tmp_path, {"model": "some-other-model"})
    monkeypatch.setattr(settings, "RETRIEVAL_HIERARCHY_DIR", str(tmp_path), raising=False)
    assert hrs.load_index_from_settings() is None           # built with another embedding model
    index.save(tmp_path, {"model": settings.EMBEDDING_MODEL})
    assert hrs.load_index_from_settings().counts()["chunks"] == 9


# ---------------------------------------------------------------------------
# RetrievalAgent hook
# ---------------------------------------------------------------------------

def make_agent(hier):
    from advandeb_kb.agents.retrieval_agent import RetrievalAgent

    agent = RetrievalAgent(port=18999)
    agent._hier_svc = hier
    agent._retrieval_svc = hier.flat if hier else make_service(["docA_chunk_0"], index=None)[1]
    agent.register_tools()
    return agent


def test_agent_offers_the_scoped_tools_only_with_a_hierarchy():
    flat_agent = make_agent(None)
    assert {"search_within", "document_outline"}.isdisjoint(flat_agent.server._tools)
    assert "hybrid_search" in flat_agent.server._tools
    out = asyncio.run(flat_agent._hybrid_search("q", top_k=3))
    assert "hierarchical" not in out and out["count"] == 1
    assert asyncio.run(flat_agent._search_within("q", document_id="docA"))["error"]

    svc, _, _ = make_service(["docD_chunk_0", "docA_chunk_0"], mode="section_boost")
    agent = make_agent(svc)
    assert {"search_within", "document_outline", "hybrid_search", "semantic_search"} <= set(agent.server._tools)
    out = asyncio.run(agent._hybrid_search("q", top_k=2))
    assert out["hierarchical"] == "section_boost"
    assert out["chunks"][0]["chunk_id"] == "docA_chunk_0"
    assert out["chunks"][0]["metadata"]["citation"] == "Paper A (2001) › Abstract"


def test_agent_scoped_tools_answer_and_report_errors_as_data():
    svc, _, _ = make_service([], q=unit(0.7, 0, 0, 0.7))
    agent = make_agent(svc)
    out = asyncio.run(agent._search_within("q", document_id="docA", top_k=1))
    assert out["count"] == 1 and out["chunks"][0]["chunk_id"] == "docA_chunk_2"
    assert asyncio.run(agent._search_within("q", section_key="docB_sec_1"))["chunks"][0]["chunk_id"] == "docB_chunk_1"
    assert "no document" in asyncio.run(agent._search_within("q", document_id="nope"))["error"]
    assert "needs document_id or section_key" in asyncio.run(agent._search_within("q"))["error"]
    outline = asyncio.run(agent._document_outline("docB"))
    assert outline["count"] == 2 and outline["sections"][0]["title"] == "Results"
    assert asyncio.run(agent._document_outline("nope"))["error"]


# ---------------------------------------------------------------------------
# ArangoDB shape and the write guards of the build script
# ---------------------------------------------------------------------------

def test_section_arango_documents_shape():
    rows = [{k: v for k, v in s.items() if k != "chunk_ids"} for s in SECTIONS[:3]]
    chunk_ids_of = {s["section_key"]: s["chunk_ids"] for s in SECTIONS[:3]}
    vertices, section_edges, chunk_edges = section_arango_documents(rows, chunk_ids_of, {"docA": "headings"})
    assert [v["_key"] for v in vertices] == ["docA_sec_0", "docA_sec_1", "docA_sec_2"]
    assert vertices[0]["num_chunks"] == 2 and vertices[0]["segmentation"] == "headings"
    assert vertices[1]["parent_title"] == "Methods" and vertices[1]["level"] == 2
    assert section_edges[0] == {"_key": "docA_sec_0", "_from": "sections/docA_sec_0", "_to": "documents/docA",
                                "section_index": 0}
    assert [e["_key"] for e in chunk_edges] == ["docA_chunk_0", "docA_chunk_1", "docA_chunk_2", "docA_chunk_3"]
    assert chunk_edges[1] == {"_key": "docA_chunk_1", "_from": "chunks/docA_chunk_1", "_to": "sections/docA_sec_0",
                              "document_id": "docA", "position": 1}


class FakeImportCollection:
    def __init__(self):
        self.docs = {}
        self.indexes = []

    def import_bulk(self, docs, on_duplicate=None, halt_on_error=None):
        for d in docs:
            self.docs[d["_key"]] = d

    def add_index(self, spec):
        self.indexes.append(spec)


class FakeWriteDB:
    def __init__(self):
        self.collections = {}
        self.removed = []

        class AQL:
            def execute(_self, query, bind_vars=None):
                self.removed.append(bind_vars)
                return []
        self.aql = AQL()

    def has_collection(self, name):
        return name in self.collections

    def create_collection(self, name, edge=False):
        self.collections[name] = FakeImportCollection()

    def collection(self, name):
        return self.collections[name]


def write_run(tmp_path):
    index, _ = toy_index()
    index.save(tmp_path, {"run_id": "toy-run", "model": "m", "inputs": {"cluster_method": "louvain", "cluster_params": {}}})
    with (tmp_path / "section_chunks.jsonl").open("w") as fh:
        for s in SECTIONS:
            fh.write(json.dumps({"section_key": s["section_key"], "chunk_ids": s["chunk_ids"]}) + "\n")
    (tmp_path / "segmentation.json").write_text(json.dumps({d: "headings" for d in DOCS}))
    return tmp_path


def test_is_scratch():
    build = load_script("build_hierarchical_index")
    assert build.is_scratch("advandeb_kb_hier_scratch")
    assert not build.is_scratch("advandeb_kb")
    assert not build.is_scratch("advandeb_kb_v2")


def test_persist_is_a_dry_run_without_apply(tmp_path, capsys):
    build = load_script("build_hierarchical_index")
    db = FakeWriteDB()
    args = build.build_parser().parse_args(["persist", "--run-dir", str(write_run(tmp_path)), "--db", "x_scratch"])
    assert build.cmd_persist(args, db=db) == 0
    assert db.collections == {}
    assert "Dry run" in capsys.readouterr().out


def test_persist_refuses_production_without_the_flag_and_without_a_backup(tmp_path, capsys, monkeypatch):
    build = load_script("build_hierarchical_index")
    db = FakeWriteDB()
    run = str(write_run(tmp_path / "run"))
    args = build.build_parser().parse_args(["persist", "--run-dir", run, "--db", "advandeb_kb", "--apply"])
    assert build.cmd_persist(args, db=db) == 2
    assert db.collections == {}
    assert "production" in capsys.readouterr().out.lower()

    from advandeb_kb.backup_guard import NoRecentBackupError
    monkeypatch.setenv("ADVANDEB_BACKUP_DIR", str(tmp_path / "no-backups"))
    args = build.build_parser().parse_args(
        ["persist", "--run-dir", run, "--db", "advandeb_kb", "--apply", "--production"])
    with pytest.raises(NoRecentBackupError):
        build.cmd_persist(args, db=db)
    assert db.collections == {}


def test_persist_writes_sections_edges_and_cluster_membership_to_scratch(tmp_path):
    build = load_script("build_hierarchical_index")
    db = FakeWriteDB()
    args = build.build_parser().parse_args(
        ["persist", "--run-dir", str(write_run(tmp_path)), "--db", "x_scratch", "--apply"])
    assert build.cmd_persist(args, db=db) == 0
    assert len(db.collection("sections").docs) == 8
    assert len(db.collection("section_of").docs) == 8
    assert len(db.collection("chunk_in_section").docs) == 9
    assert len(db.collection("clusters").docs) == 2
    membership = db.collection("in_cluster").docs
    assert len(membership) == 4
    edge = next(e for e in membership.values() if e["_from"] == "documents/docC")
    assert edge["_to"].startswith("clusters/toy-run__document__1") and edge["run_id"] == "toy-run"
    assert db.collection("hierarchy_runs").docs["toy-run"]["counts"]["sections"] == 8
    assert db.collection("chunk_in_section").docs["docA_chunk_1"]["_to"] == "sections/docA_sec_0"


def test_persist_keys_clusters_by_the_similarity_run_they_come_from(tmp_path):
    build = load_script("build_hierarchical_index")
    run = write_run(tmp_path)
    manifest = json.loads((run / "manifest.json").read_text())
    manifest["inputs"]["similarity_run_id"] = "sim-run-7"
    (run / "manifest.json").write_text(json.dumps(manifest))
    payload = build.persist_payload(run)
    assert {c["run_id"] for c in payload["clusters"]} == {"sim-run-7"}
    assert all(e["_to"].startswith("clusters/sim-run-7__document__") for e in payload["membership"])
    assert payload["run"]["run_id"] == "toy-run" and payload["run"]["cluster_run_id"] == "sim-run-7"


def test_build_refuses_vectors_that_are_not_unit_length():
    build = load_script("build_hierarchical_index")
    build.require_unit("ok", np.vstack([unit(1, 2, 3, 4)] * 3))
    with pytest.raises(SystemExit):
        build.require_unit("zeros", np.zeros((3, 4), dtype=np.float32))


# ---------------------------------------------------------------------------
# Evaluation helpers
# ---------------------------------------------------------------------------

def test_locate_snippet_ignores_whitespace_and_survives_a_local_difference():
    ev = load_script("eval_hierarchical_retrieval")
    content = ("Title\n\nIntroduction\nReserve density decreases during starvation, as the "
               "mobilisation flux continues while assimilation has stopped; this is why "
               "the weight-specific respiration declines slowly in fasting animals.\n\nMethods\n" + "filler " * 80)
    squashed, offsets = ev.squash(content)
    snippet = ("Reserve density decreases  during starvation, as the mobilisation flux continues while "
               "assimilation has stopped; this is why the weight-specific respiration declines slowly")
    start, end = ev.locate_snippet(squashed, offsets, snippet)
    assert content[start:].startswith("Reserve density") and content[:end].endswith("slowly")
    damaged = snippet.replace("Reserve density", "Re-serve density")  # the other extraction hyphenated a word
    start2, _ = ev.locate_snippet(squashed, offsets, damaged)
    assert abs(start2 - start) <= 2
    assert ev.locate_snippet(squashed, offsets, "nothing like this occurs anywhere in the document text at all") is None
    assert ev.locate_snippet(squashed, offsets, "short") is None


def test_locate_snippet_does_not_use_an_ambiguous_probe():
    ev = load_script("eval_hierarchical_retrieval")
    repeated = "the same sentence about energy budgets appears here again and again. " * 6
    squashed, offsets = ev.squash(repeated)
    different_start = "XXXX" + "".join(repeated.split())[:300]
    assert ev.locate_snippet(squashed, offsets, different_start) is None


def test_score_sections():
    ev = load_script("eval_hierarchical_retrieval")
    judged = {"s1", "s2"}
    got = ev.score_sections([None, "s9", "s1", "s1", None, "s2"], judged)
    assert got["sec_recall@5"] == 0.5 and got["sec_recall@10"] == 1.0
    assert got["sec_mrr"] == pytest.approx(1 / 3) and got["top_sec"] == 0.0
    assert ev.score_sections(["s2"], judged)["top_sec"] == 1.0
    assert ev.score_sections([], judged)["sec_mrr"] == 0.0


def test_router_ranks():
    ev = load_script("eval_hierarchical_retrieval")
    index, _ = toy_index()
    out = ev.router_ranks(index, unit(1, 0, 0.15, 0), [[index.doc_row("docA")], [index.doc_row("docD")]], n_clusters=1)
    assert out["in top 1 clusters"] == 0.5
    assert out["document vector@10"] == 1.0 and out["best chunk@10"] == 1.0
