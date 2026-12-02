"""
The similarity layer as the app serves it: related sources, clusters, coverage gaps.

The data under test is produced the way production data is: a small run
directory is built with the knowledge-builder's own functions and written by
``build_similarity_index.py persist`` — into an in-memory stand-in for
ArangoDB, which then answers the queries the service makes. So a change in the
persisted shape that the service does not follow fails here.

What must hold besides the numbers: "not built" is an answer and never an
error (the API, the chat tools), a document removed from the corpus after the
run is not offered, and the endpoints are for signed-in members only.

No database, no network, no embedding model.
"""
import importlib.util
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from app.services import kb_similarity_service as svc_module
from app.services import similarity_chat_tools as tools
from app.services.kb_similarity_service import NOT_BUILT_MESSAGE, KBSimilarityService

KB_ROOT = Path(__file__).resolve().parents[3] / "knowledge-builder"
SCRIPT = KB_ROOT / "scripts" / "build_similarity_index.py"
RUN_ID = "20260101T0000Z-test"


def _script():
    spec = importlib.util.spec_from_file_location("build_similarity_index_for_app_tests", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------------- #
# A run directory, persisted                                                   #
# --------------------------------------------------------------------------- #

DOCS = [  # id, title, vector
    ("d0", "Mussel growth under <i>starvation</i>", [1.0, 0.05, 0, 0]),
    ("d1", "Mussel energy budgets in the field", [0.98, 0.2, 0, 0]),
    ("d2", "Seston and mussel filtration", [0.95, 0.3, 0, 0]),
    ("d3", "Toxicity of copper to daphnids", [0.05, 1.0, 0, 0]),
    ("d4", "Toxicant effects on reproduction", [0.2, 0.98, 0, 0]),
    ("d5", "Exposure and risk assessment", [0.3, 0.95, 0, 0]),
]
SFS = [  # id, number, category, statement, vector
    ("s0", 1, "growth", "Mussels shrink during prolonged starvation.", [1.0, 0.0, 0, 0]),
    ("s1", 2, "toxicology", "Toxicants reduce reproduction.", [0.0, 1.0, 0, 0]),
    ("s2", 3, "toxicology", "Tire wear particles affect roadside organisms.", [0.0, 0.0, 1.0, 0]),
    ("s3", 4, "growth", "Growth is isomorphic.", [0.0, 0.0, 0.0, 1.0]),
]
FACTS = [
    ("f0", "d0", "Mussels lost structural mass when starved.", [1.0, 0.1, 0, 0]),
    ("f1", "d3", "Copper reduced daphnid reproduction.", [0.1, 1.0, 0, 0]),
    ("f2", "d5", "Unrelated remark.", [0.0, 0.1, 0.1, 1.0]),
]


class _Recorder:
    """What cmd_persist needs of a python-arango database; keeps what was written."""

    class _Collection:
        def __init__(self):
            self.docs = {}

        def import_bulk(self, docs, on_duplicate=None, halt_on_error=None):
            self.docs.update({d["_key"]: d for d in docs})

        def add_index(self, spec):
            pass

    def __init__(self):
        self.collections = {}

    def has_collection(self, name):
        return name in self.collections

    def create_collection(self, name, edge=False):
        self.collections[name] = self._Collection()

    def collection(self, name):
        return self.collections[name]


def build_run(run_dir: Path, run_id: str = RUN_ID, created_at: str = "2026-01-01T00:00:00+00:00"):
    sys.path.insert(0, str(KB_ROOT)) if str(KB_ROOT) not in sys.path else None
    from advandeb_kb.services import similarity_service as sim

    script = _script()
    docs = sim.ElementSet("document", [d[0] for d in DOCS], sim.l2_normalize(np.array([d[2] for d in DOCS], dtype=np.float32)),
                          [{"title": d[1], "year": 2000 + i, "doi": None} for i, d in enumerate(DOCS)])
    sfs = sim.ElementSet("stylized_fact", [s[0] for s in SFS], sim.l2_normalize(np.array([s[4] for s in SFS], dtype=np.float32)),
                         [{"sf_number": s[1], "category": s[2], "statement": s[3]} for s in SFS])
    facts = sim.ElementSet("fact", [f[0] for f in FACTS], sim.l2_normalize(np.array([f[3] for f in FACTS], dtype=np.float32)),
                           [{"document_id": f[1], "text": f[2]} for f in FACTS])
    for es in (docs, sfs, facts):
        es.save(run_dir / "vectors", es.level)
    for src, dst, k in ((docs, docs, 3), (sfs, sfs, 2), (sfs, docs, 3), (docs, sfs, 2), (sfs, facts, 2)):
        sim.neighbor_table(src, dst, k=k).save(run_dir / "neighbors")

    (run_dir / "clusters").mkdir()
    doc_cluster = {"d0": 0, "d1": 0, "d2": 0, "d3": 1, "d4": 1, "d5": 1}
    sf_cluster = {"s0": 0, "s1": 0, "s2": 0, "s3": 0}
    for level, assignment in (("document", doc_cluster), ("stylized_fact", sf_cluster)):
        (run_dir / "clusters" / f"{level}.assignments.csv").write_text(
            "id,cluster\n" + "".join(f"{k},{v}\n" for k, v in assignment.items()))
    (run_dir / "clusters" / "document.clusters.json").write_text(json.dumps({
        "level": "document", "method": "louvain on the kNN graph", "params": {"k": 3},
        "clusters": [
            {"cluster": 0, "size": 3, "label": ["mussel", "van", "mussel growth", "growth", "seston"],
             "cohesion": 0.9, "nearest_cluster": 1, "nearest_centroid_sim": 0.3, "external_edge_share": 0.1,
             "central_members": [{"id": "d1", "centroid_sim": 0.99, "title": DOCS[1][1]}]},
            {"cluster": 1, "size": 3, "label": ["toxicity", "exposure"], "cohesion": 0.9, "nearest_cluster": 0,
             "nearest_centroid_sim": 0.3, "external_edge_share": 0.1,
             "central_members": [{"id": "d4", "centroid_sim": 0.99, "title": DOCS[4][1]}]},
        ]}))
    (run_dir / "clusters" / "stylized_fact.clusters.json").write_text(json.dumps({
        "level": "stylized_fact", "method": "louvain on the kNN graph", "params": {"k": 2},
        "clusters": [{"cluster": 0, "size": 4, "label": [], "cohesion": 0.2, "central_members": []}]}))

    doc_max = sfs.vectors @ docs.vectors.T
    rows = sim.coverage_rows(sfs.ids, sfs.meta, doc_max, docs.ids, 0.7,
                             n_similar_facts=[1, 1, 0, 1], n_fact_docs=[1, 1, 0, 1],
                             n_support=[2, 0, 5, 0], n_oppose=[0, 0, 0, 0])
    title = {d[0]: d[1] for d in DOCS}
    for r in rows:
        r["best_doc_title"] = title[r["best_doc_id"]]
    script.write_csv(run_dir / "coverage" / "stylized_facts.csv", rows)
    script.write_csv(run_dir / "coverage" / "by_category.csv", sim.aggregate_coverage(rows, "category"))
    script.write_csv(run_dir / "coverage" / "by_document_cluster.csv", [
        {"cluster": 0, "n_sf_with_a_document_here": 1, "n_sf_best_document_here": 2,
         "sf_document_pairs_above_threshold": 3}])
    (run_dir / "manifest.json").write_text(json.dumps({
        "run_id": run_id, "model": "test-model", "created_at": created_at,
        "counts": {"document": 6, "chunk": 60, "stylized_fact": 4, "fact": 3},
        "parameters": {"doc_threshold": 0.7, "fact_threshold": 0.5}}))
    return script, docs


def persist(run_dir: Path, recorder=None, tables=None):
    script = _script()
    recorder = recorder or _Recorder()
    args = SimpleNamespace(
        run_dir=str(run_dir), db="advandeb_kb_scratch", k=3, apply=True, production=False,
        backup_max_age_hours=26.0, prune_other_runs=False,
        tables=tables or ["document__document", "stylized_fact__stylized_fact", "stylized_fact__document",
                          "document__stylized_fact", "stylized_fact__fact"])
    assert script.cmd_persist(args, db=recorder) == 0
    return recorder


class FakeArango:
    """Answers the queries KBSimilarityService issues, from plain dictionaries."""

    def __init__(self, collections):
        self.collections = collections          # name -> {key: doc}
        self.db = SimpleNamespace(has_collection=lambda name: name in self.collections)
        self.queries = []

    def _rows(self, name):
        return list(self.collections.get(name, {}).values())

    def aql(self, query, bind_vars=None):
        b = bind_vars or {}
        q = " ".join(query.split())
        self.queries.append(q)
        if "IN similarity_runs" in q:
            rows = sorted(self._rows("similarity_runs"), key=lambda r: (r["created_at"], r["_key"]), reverse=True)
            return rows[:1]
        if "DOCUMENT(@col, k)" in q:
            return self._meta(b["col"], b["keys"])
        if "IN in_cluster" in q:
            return [[m["_from"].split("/", 1)[1], m["_to"].split("/", 1)[1]] for m in self._rows("in_cluster")
                    if m["run_id"] == b["run"] and m["level"] == b["level"]]
        if "IN clusters" in q:
            return sorted((c for c in self._rows("clusters") if c["run_id"] == b["run"] and c["level"] == b["level"]),
                          key=lambda c: c["cluster"])
        if "IN similar_to" in q:
            rows = sorted((e for e in self._rows("similar_to")
                           if e["_from"] == b["src"] and e["run_id"] == b["run"] and e["level"] == b["level"]),
                          key=lambda e: e["rank"])[:b["limit"]]
            return [{"id": e["_to"].split("/", 1)[1], "score": e["score"], "rank": e["rank"]} for e in rows]
        if "IN similarity_coverage" in q:
            return self._coverage(q, b)
        raise AssertionError(f"query the stand-in does not know: {q}")

    def _meta(self, col, keys):
        out = []
        for k in keys:
            d = self.collections.get(col, {}).get(k)
            if d is None:
                continue
            if col == "documents":
                out.append({"id": k, "title": d.get("title"), "year": d.get("year"), "doi": d.get("doi"),
                            "journal": d.get("journal"), "authors": d.get("authors"),
                            "source_type": d.get("source_type"), "status": d.get("processing_status")})
            elif col == "stylized_facts":
                out.append({"id": k, "sf_number": d["sf_number"], "statement": d["statement"], "category": d["category"]})
            else:
                out.append({"id": k, "text": d["content"], "document_id": d["document_id"]})
        return out

    def _coverage(self, q, b):
        rows = [c for c in self._rows("similarity_coverage") if c["run_id"] == b["run"]]
        if "c.level == 'category'" in q:
            rows = [c for c in rows if c["level"] == "category"]
            return sorted(rows, key=lambda c: (-c["share_sf_without_docs"], c["category"]))
        rows = [c for c in rows if c["level"] == "stylized_fact"]
        if "c.sf_id == @sf" in q:
            return [c for c in rows if c["sf_id"] == b["sf"]][:1]
        if "c.sf_id IN @ids" in q:
            return [dict(c) for c in rows if c["sf_id"] in b["ids"]]
        rows = [c for c in rows if c["n_docs"] <= b["max_docs"]]
        if "category" in b:
            rows = [c for c in rows if c["category"] == b["category"]]
        if "needle" in b:
            rows = [c for c in rows if b["needle"] in c["statement"].lower()]
        if q.startswith("RETURN LENGTH("):
            return [len(rows)]
        rows.sort(key=lambda c: c["weakness_rank"])
        return [dict(c) for c in rows[b["skip"]:b["skip"] + b["limit"]]]


def kb_collections(excluded=()):
    return {
        "documents": {d[0]: {"title": d[1], "year": 2000 + i, "doi": f"10.1/{d[0]}", "journal": "J",
                             "authors": ["A. Author", "B. Author", "C. Author"], "source_type": "pdf_local",
                             "processing_status": "excluded" if d[0] in excluded else "completed"}
                      for i, d in enumerate(DOCS)},
        "stylized_facts": {s[0]: {"sf_number": s[1], "category": s[2], "statement": s[3]} for s in SFS},
        "facts": {f[0]: {"document_id": f[1], "content": f[2]} for f in FACTS},
    }


@pytest.fixture
def run_dir(tmp_path):
    build_run(tmp_path)
    return tmp_path


@pytest.fixture
def stores(run_dir):
    recorder = persist(run_dir)
    sim_db = FakeArango({name: col.docs for name, col in recorder.collections.items()})
    return sim_db, FakeArango(kb_collections())


@pytest.fixture
def service(stores):
    return KBSimilarityService(stores[0], stores[1], cache_seconds=0)


# --------------------------------------------------------------------------- #
# Persisted shape                                                              #
# --------------------------------------------------------------------------- #

def test_persist_writes_coverage_titles_and_a_run_record(run_dir):
    recorder = persist(run_dir)
    assert set(recorder.collections) == {"similar_to", "clusters", "in_cluster", "similarity_coverage",
                                         "similarity_runs"}
    clusters = {c["cluster"]: c for c in recorder.collections["clusters"].docs.values() if c["level"] == "document"}
    # "mussel" and "growth" are contained in "mussel growth", "van" is a name particle: none makes the title
    assert clusters[0]["title"] == "Mussel growth, seston"
    assert clusters[0]["central_titles"] == [DOCS[1][1]] and clusters[0]["n_sf_best_document_here"] == 2
    sf_cluster = next(c for c in recorder.collections["clusters"].docs.values() if c["level"] == "stylized_fact")
    assert sf_cluster["title"] == "Cluster 0"
    coverage = list(recorder.collections["similarity_coverage"].docs.values())
    assert sum(c["level"] == "stylized_fact" for c in coverage) == 4
    assert sum(c["level"] == "category" for c in coverage) == 2
    s2 = next(c for c in coverage if c.get("sf_id") == "s2")
    assert s2["n_docs"] == 0 and s2["weakness_rank"] == 1 and isinstance(s2["best_doc_sim"], float)
    assert s2["doc_threshold"] == 0.7 and s2["n_support"] == 5
    run = recorder.collections["similarity_runs"].docs["20260101T0000Z-test"]
    assert run["coverage"] == {"stylized_facts": 4, "without_document_above_threshold": 2,
                               "share_without_document": 0.5}
    assert run["doc_threshold"] == 0.7 and run["persisted_at"] and len(run["caveats"]) >= 3
    before = {name: dict(col.docs) for name, col in recorder.collections.items()}
    persist(run_dir, recorder)                                           # a second write replaces, adds nothing
    assert {n: len(c.docs) for n, c in recorder.collections.items()} == {n: len(d) for n, d in before.items()}


# --------------------------------------------------------------------------- #
# Not built                                                                    #
# --------------------------------------------------------------------------- #

def test_everything_answers_not_built_without_collections():
    service = KBSimilarityService(FakeArango({}), FakeArango(kb_collections()))
    assert service.status() == {"built": False, "message": NOT_BUILT_MESSAGE}
    for result in (service.clusters("document"), service.cluster_members("document", 0), service.elements(),
                   service.related_documents("d0"), service.related_for_stylized_fact("1"),
                   service.search("mussels"), service.coverage_gaps(), service.coverage_categories(),
                   service.find_related_sources("mussels"), service.weakly_covered("mussels")):
        assert result["built"] is False and result["message"] and result["items"] == []


def test_collections_without_a_run_record_and_a_missing_database_are_not_built(stores):
    sim_db, kb_db = stores
    sim_db.collections["similarity_runs"] = {}
    assert KBSimilarityService(sim_db, kb_db).status()["built"] is False

    class Missing(Exception):
        error_code = 1228                       # ArangoDB: database not found

    def raises(_name):
        raise Missing()

    gone = FakeArango({})
    gone.db = SimpleNamespace(has_collection=raises)
    assert KBSimilarityService(gone, kb_db).status()["built"] is False

    def down(_name):
        raise ConnectionError("refused")

    gone.db = SimpleNamespace(has_collection=down)
    with pytest.raises(ConnectionError):         # an outage is not "not built"
        KBSimilarityService(gone, kb_db).status()


def test_coverage_missing_from_an_older_persist_is_reported_separately(stores):
    sim_db, kb_db = stores
    del sim_db.collections["similarity_coverage"]
    service = KBSimilarityService(sim_db, kb_db)
    assert service.status()["built"] is True and service.status()["coverage_available"] is False
    gaps = service.coverage_gaps()
    assert gaps["built"] is False and "coverage table" in gaps["message"]
    assert service.related_for_stylized_fact("s0")["coverage"] is None      # the rest still works


# --------------------------------------------------------------------------- #
# Built                                                                        #
# --------------------------------------------------------------------------- #

def test_status_reports_the_run_and_its_caveats(service):
    status = service.status()
    assert status["built"] is True and status["free_text_search"] is False
    run = status["run"]
    assert run["run_id"] == RUN_ID and run["model"] == "test-model" and run["metric"] == "cosine"
    assert run["counts"] == {"document": 6, "chunk": 60, "stylized_fact": 4, "fact": 3}
    assert run["doc_threshold"] == 0.7 and run["neighbours_stored"] == 3
    assert run["coverage"]["without_document_above_threshold"] == 2
    assert any("not a verified absence" in c for c in status["caveats"])


def test_the_newest_run_is_the_current_one(tmp_path, stores):
    sim_db, kb_db = stores
    newer = tmp_path / "newer"
    newer.mkdir()
    build_run(newer, run_id="20260201T0000Z-newer", created_at="2026-02-01T00:00:00+00:00")
    recorder = persist(newer)
    for name, col in recorder.collections.items():
        sim_db.collections[name].update(col.docs)
    service = KBSimilarityService(sim_db, kb_db)
    assert service.status()["run"]["run_id"] == "20260201T0000Z-newer"
    assert service.clusters("document")["total"] == 2                    # not both runs' clusters
    assert len(service.related_documents("d0", 10)["items"]) == 3


def test_clusters_and_members(service):
    clusters = service.clusters("document")
    assert clusters["total"] == 2 and clusters["method"] == "louvain on the kNN graph"
    first = clusters["items"][0]
    assert first["title"] == "Mussel growth, seston" and first["size"] == 3
    assert first["central_members"] == [{"id": "d1", "title": DOCS[1][1]}]
    assert first["n_sf_with_a_document_here"] == 1

    members = service.cluster_members("document", 0)
    assert [m["id"] for m in members["items"]] == ["d1", "d0", "d2"]      # by title
    assert members["items"][1]["title"] == "Mussel growth under starvation"   # markup stripped
    assert members["total"] == 3 and "status" not in members["items"][0]
    page = service.cluster_members("document", 0, skip=1, limit=1)
    assert [m["id"] for m in page["items"]] == ["d0"] and page["total"] == 3
    assert [m["id"] for m in service.cluster_members("document", 0, search="SESTON")["items"]] == ["d2"]
    assert service.cluster_members("document", 9) is None
    with pytest.raises(ValueError):
        service.clusters("chunk")

    found = service.elements("document", search="tox")
    assert [e["id"] for e in found["items"]] == ["d4", "d3"] and found["items"][0]["cluster"] == 1
    assert [e["sf_number"] for e in service.elements("stylized_fact")["items"]] == [1, 2, 3, 4]


def test_related_documents(service):
    related = service.related_documents("d0", 10)
    assert [r["id"] for r in related["items"]] == ["d1", "d2", "d5"]
    assert [r["rank"] for r in related["items"]] == [1, 2, 3]
    assert related["items"][0]["score"] > related["items"][1]["score"] > related["items"][2]["score"]
    assert [r["same_cluster"] for r in related["items"]] == [True, True, False]
    assert related["items"][0]["authors"] == ["A. Author", "B. Author", "C. Author"]
    assert related["document"]["cluster_title"] == "Mussel growth, seston"
    assert related["stylized_facts"][0]["sf_number"] == 1
    assert related["neighbours_stored"] == 3 and "not a measure of agreement" in related["score_note"]
    assert len(service.related_documents("d0", 1)["items"]) == 1
    assert service.related_documents("nope") is None


def test_a_document_excluded_after_the_run_is_not_offered(stores):
    sim_db, _ = stores
    service = KBSimilarityService(sim_db, FakeArango(kb_collections(excluded=("d1",))))
    assert [r["id"] for r in service.related_documents("d0", 10)["items"]] == ["d2", "d5"]
    assert service.related_documents("d1") is None
    assert "d1" not in [m["id"] for m in service.cluster_members("document", 0)["items"]]
    assert service.elements("document")["total"] == 5


def test_related_for_a_stylized_fact_by_number_or_key(service):
    by_number = service.related_for_stylized_fact("SF 2")
    assert by_number["stylized_fact"]["id"] == "s1"
    assert service.related_for_stylized_fact("2")["stylized_fact"]["id"] == "s1"
    assert service.related_for_stylized_fact("s1")["stylized_fact"]["id"] == "s1"
    assert [d["id"] for d in by_number["items"]] == ["d3", "d4", "d5"]
    fact = by_number["facts"][0]
    assert fact["id"] == "f1" and fact["above_threshold"] is True
    assert fact["document_title"] == "Toxicity of copper to daphnids"
    assert by_number["facts"][1]["above_threshold"] is False
    assert by_number["coverage"]["n_docs"] == 3 and by_number["doc_threshold"] == 0.7
    assert by_number["similar_stylized_facts"] and "best-matching passage" in by_number["score_note"]
    assert service.related_for_stylized_fact("SF 99") is None


def test_coverage_gaps_and_categories(service):
    gaps = service.coverage_gaps()
    assert [g["sf_id"] for g in gaps["items"]] == ["s2", "s3"] and gaps["total"] == 2
    top = gaps["items"][0]
    assert top["n_docs"] == 0 and top["n_similar_facts"] == 0 and top["n_support"] == 5
    assert top["best_doc_title"] and 0 <= top["best_doc_sim"] < 0.7
    assert gaps["doc_threshold"] == 0.7 and "not a verified absence" in gaps["definition"]
    assert gaps["summary"]["stylized_facts"] == 4

    assert service.coverage_gaps(max_docs=5)["total"] == 4
    assert [g["sf_id"] for g in service.coverage_gaps(category="growth")["items"]] == ["s3"]
    assert [g["sf_id"] for g in service.coverage_gaps(search="TIRE")["items"]] == ["s2"]
    page = service.coverage_gaps(max_docs=5, skip=1, limit=2)
    assert len(page["items"]) == 2 and page["total"] == 4 and page["skip"] == 1

    categories = service.coverage_categories()
    assert {c["category"]: c["n_sf"] for c in categories["items"]} == {"growth": 2, "toxicology": 2}
    assert all(c["share_sf_without_docs"] == 0.5 for c in categories["items"])


def test_free_text_search_needs_the_vectors_of_the_current_run(stores, run_dir, tmp_path):
    sim_db, kb_db = stores
    off = KBSimilarityService(sim_db, kb_db).search("mussels")
    assert off["built"] is True and off["available"] is False and off["items"] == []

    toxic = np.array([[0.0, 1.0, 0.0, 0.0]], dtype=np.float32)
    on = KBSimilarityService(sim_db, kb_db, run_dir=str(run_dir), embed_fn=lambda texts: toxic)
    assert on.status()["free_text_search"] is True
    hits = on.search("toxicants", "document", 2)
    assert hits["available"] is True and [h["id"] for h in hits["items"]] == ["d3", "d4"]
    assert hits["items"][0]["title"] == "Toxicity of copper to daphnids" and hits["items"][0]["score"] > 0.9
    assert [h["sf_number"] for h in on.search("toxicants", "stylized_fact", 1)["items"]] == [2]
    assert on.search("   ")["items"] == []

    other = tmp_path / "other-run"
    other.mkdir()
    (other / "manifest.json").write_text(json.dumps({"run_id": "another"}))
    stale = KBSimilarityService(sim_db, kb_db, run_dir=str(other), embed_fn=lambda texts: toxic)
    assert stale.status()["free_text_search"] is False and stale.search("x")["available"] is False


# --------------------------------------------------------------------------- #
# Chat tools                                                                   #
# --------------------------------------------------------------------------- #

@pytest.fixture
def with_service(monkeypatch):
    def install(service):
        monkeypatch.setattr(tools, "get_similarity_service", lambda: service)
        return service
    return install


def test_find_related_sources_resolves_what_it_is_given(stores, run_dir):
    sim_db, kb_db = stores
    plain = KBSimilarityService(sim_db, kb_db)
    by_sf = plain.find_related_sources("SF 2", 2)
    assert by_sf["mode"] == "stylized_fact" and [d["id"] for d in by_sf["items"]] == ["d3", "d4"]
    by_title = plain.find_related_sources("toxicity of copper to daphnids")
    assert by_title["mode"] == "document" and by_title["document"]["id"] == "d3"
    assert plain.find_related_sources("d3")["mode"] == "document"
    words = plain.find_related_sources("mussel filtration and seston")       # no vectors: title words
    assert words["mode"] == "title_words" and words["items"][0]["id"] == "d2"
    assert words["items"][0]["matched_words"] == 4

    mussel = np.array([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32)
    semantic = KBSimilarityService(sim_db, kb_db, run_dir=str(run_dir), embed_fn=lambda texts: mussel)
    by_text = semantic.find_related_sources("bivalves going hungry", 2)
    assert by_text["mode"] == "text" and [d["id"] for d in by_text["items"]] == ["d0", "d1"]


def test_weakly_covered_about_a_topic(stores, run_dir):
    sim_db, kb_db = stores
    plain = KBSimilarityService(sim_db, kb_db)
    overall = plain.weakly_covered()
    assert overall["mode"] == "weakest" and [g["sf_id"] for g in overall["items"]] == ["s2", "s3"]
    by_words = plain.weakly_covered("tire wear particles and reproduction")
    assert by_words["mode"] == "statement_words"
    assert [g["sf_id"] for g in by_words["items"]] == ["s2"]
    assert by_words["considered"] == 2 and by_words["without_document"] == 1
    assert [g["sf_id"] for g in by_words["covered_examples"]] == ["s1"]

    tire = np.array([[0.0, 0.1, 1.0, 0.0]], dtype=np.float32)
    semantic = KBSimilarityService(sim_db, kb_db, run_dir=str(run_dir), embed_fn=lambda texts: tire)
    by_text = semantic.weakly_covered("road run-off", limit=1)
    assert by_text["mode"] == "text" and by_text["items"][0]["sf_id"] == "s2"
    assert by_text["items"][0]["topic_similarity"] > 0.9 and by_text["without_document"] == 2
    assert semantic.weakly_covered("road run-off", category="growth")["items"][0]["sf_id"] == "s3"


async def test_chat_tools_are_offered_only_when_built_and_never_raise(service, with_service):
    with_service(KBSimilarityService(FakeArango({}), FakeArango({})))
    assert await tools.available_similarity_tools() == []
    result = await tools.execute_similarity_tool("find_related_sources", {"query": "mussels"})
    assert result["built"] is False
    assert tools.similarity_tool_result_to_text("find_related_sources", result) == NOT_BUILT_MESSAGE
    result = await tools.execute_similarity_tool("find_coverage_gaps", {})
    assert tools.similarity_tool_result_to_text("find_coverage_gaps", result) == NOT_BUILT_MESSAGE

    class Broken:
        def current_run(self):
            raise ConnectionError("refused")

        find_related_sources = weakly_covered = lambda self, *a: (_ for _ in ()).throw(ConnectionError("refused"))

    with_service(Broken())
    assert await tools.available_similarity_tools() == []
    result = await tools.execute_similarity_tool("find_related_sources", {"query": "x"})
    assert result["built"] is False and "unavailable" in tools.similarity_tool_result_to_text(
        "find_related_sources", result)
    assert "refused" not in json.dumps(result)                               # no internals to the model

    with_service(service)
    assert [t["name"] for t in await tools.available_similarity_tools()] == [
        "find_related_sources", "find_coverage_gaps"]
    assert (await tools.execute_similarity_tool("nope", {}))["error"]
    bad_limit = await tools.execute_similarity_tool("find_related_sources", {"query": "SF 2", "limit": "many"})
    assert bad_limit["mode"] == "stylized_fact"


async def test_chat_tool_text_carries_scores_numbers_and_the_caveat(service, with_service):
    with_service(service)
    related = await tools.execute_similarity_tool("find_related_sources", {"query": "SF 2", "limit": 2})
    text = tools.similarity_tool_result_to_text("find_related_sources", related)
    assert "SF2" in text and "Toxicity of copper to daphnids" in text and "similarity 1.00" in text
    assert "A. Author, B. Author et al. (2003)" in text and "cluster: Toxicity, exposure" in text
    assert "3 library document(s)" in text and "Copper reduced daphnid reproduction." in text
    assert "not agreement" in text and "search_knowledge_base" in text

    gaps = await tools.execute_similarity_tool("find_coverage_gaps", {"topic": "tire wear particles"})
    text = tools.similarity_tool_result_to_text("find_coverage_gaps", gaps)
    assert "SF3 [toxicology] Tire wear particles" in text
    assert "documents above threshold: 0" in text and "sf_support edges: 5" in text
    assert re.search(r"best document similarity: 0\.\d\d", text)
    assert "not a verified absence" in text

    overall = await tools.execute_similarity_tool("find_coverage_gaps", {})
    text = tools.similarity_tool_result_to_text("find_coverage_gaps", overall)
    assert "2 such facts of 4 in the catalogue" in text


async def test_the_chat_service_dispatches_the_similarity_tools(service, with_service):
    from app.services import byok_chat_service as chat

    with_service(service)
    monkey_names = {t["name"] for t in chat._CHAT_TOOLS + chat._ANALYTICS_TOOLS}
    assert not monkey_names & tools.SIMILARITY_TOOL_NAMES        # offered per turn, not statically
    synth = chat.ByokChatService.__new__(chat.ByokChatService)
    result = await synth._execute_tool("find_related_sources", {"query": "SF 1"}, registry=None)
    assert result["mode"] == "stylized_fact"
    assert "Documents nearest to stylized fact SF1" in synth._tool_result_to_text("find_related_sources", result)


# --------------------------------------------------------------------------- #
# Routes                                                                       #
# --------------------------------------------------------------------------- #

@pytest.fixture
def api(client, personas, auth_header, monkeypatch, service):
    from app.api.routes.kb import similarity as route

    state = {"service": service}
    monkeypatch.setattr(route, "get_similarity_service", lambda: state["service"])

    def get(path, persona="explorator"):
        return client.get(f"/api/kb/similarity{path}",
                          headers=auth_header(personas[persona]) if persona else {})

    get.state = state
    return get


def test_routes_serve_members_only(api):
    assert api("/status", persona=None).status_code == 401
    assert api("/status", persona="external_contributor").status_code == 403
    assert api("/status", persona="suspended").status_code == 401
    for persona in ("explorator", "curator", "admin"):
        assert api("/status", persona=persona).json()["built"] is True


def test_routes_return_the_service_answers(api):
    assert api("/clusters").json()["total"] == 2
    assert api("/clusters?level=stylized_fact").json()["items"][0]["title"] == "Cluster 0"
    assert [m["id"] for m in api("/clusters/document/1/members?limit=2").json()["items"]] == ["d5", "d4"]
    assert api("/elements?search=mussel&limit=1").json()["total"] == 3
    related = api("/documents/d0/related?limit=2").json()
    assert [r["id"] for r in related["items"]] == ["d1", "d2"] and related["document"]["id"] == "d0"
    assert api("/stylized-facts/2/related").json()["stylized_fact"]["id"] == "s1"
    assert api("/search?q=mussels").json()["available"] is False
    gaps = api("/coverage/gaps?category=toxicology").json()
    assert [g["sf_number"] for g in gaps["items"]] == [3] and gaps["total"] == 1
    assert api("/coverage/gaps?max_docs=10&limit=1&skip=3").json()["items"][0]["sf_id"] == "s0"
    assert len(api("/coverage/categories").json()["items"]) == 2


def test_routes_validate_and_distinguish_missing_from_not_built(api):
    assert api("/clusters?level=chunk").status_code == 422
    assert api("/documents/d0/related?limit=0").status_code == 422
    assert api("/documents/d0/related?limit=500").status_code == 422
    assert api("/coverage/gaps?limit=100000").status_code == 422
    assert api("/coverage/gaps?skip=-1").status_code == 422
    assert api("/search?q=" + "x" * 600).status_code == 422
    assert api("/documents/unknown/related").status_code == 404
    assert api("/stylized-facts/999/related").status_code == 404
    assert api("/clusters/document/42/members").status_code == 404

    api.state["service"] = KBSimilarityService(FakeArango({}), FakeArango({}))
    for path in ("/status", "/clusters", "/clusters/document/0/members", "/elements", "/documents/d0/related",
                 "/stylized-facts/1/related", "/search?q=x", "/coverage/gaps", "/coverage/categories"):
        response = api(path)
        assert response.status_code == 200, path
        assert response.json()["built"] is False and response.json()["message"] == NOT_BUILT_MESSAGE


def test_a_store_failure_is_a_503_without_internals(api):
    class Down:
        def status(self):
            raise ConnectionError("http://secret-host:8529 refused")

    api.state["service"] = Down()
    response = api("/status")
    assert response.status_code == 503 and "secret-host" not in response.text


def test_the_configured_service_follows_the_database_handle(fake_mongo, monkeypatch):
    from app.core import database
    from app.core.config import settings

    svc_module.reset_similarity_service()
    monkeypatch.setattr(settings, "SIMILARITY_ARANGO_DB_NAME", "")
    monkeypatch.setattr(settings, "SIMILARITY_RUN_DIR", "")
    first = svc_module.get_similarity_service()
    assert first.sim_db is first.kb_db is database._arango_db and first.run_dir is None
    assert svc_module.get_similarity_service() is first
    monkeypatch.setattr(database, "_arango_db", object())
    assert svc_module.get_similarity_service() is not first                  # a replaced handle is not kept
    svc_module.reset_similarity_service()
