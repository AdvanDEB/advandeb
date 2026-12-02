"""Similarity layer: vectors, exact top-k, clustering, coverage, artifacts.

Everything runs on small synthetic vectors; no database, no model, no GPU.
"""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from advandeb_kb.services import similarity_service as sim

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "build_similarity_index.py"


def unit(n, d=16, seed=0):
    return sim.l2_normalize(np.random.default_rng(seed).normal(size=(n, d)))


def blobs(per=30, d=12, centers=3, noise=0.05, seed=0):
    rng = np.random.default_rng(seed)
    base = np.eye(d)[:centers]
    X = np.vstack([base[c] + noise * rng.normal(size=(per, d)) for c in range(centers)])
    return sim.l2_normalize(X), np.repeat(np.arange(centers), per)


def brute_topk(Q, X, k, exclude_self=False):
    S = (Q @ X.T).astype(np.float64)
    if exclude_self:
        np.fill_diagonal(S, -np.inf)
    idx = np.argsort(-S, axis=1, kind="stable")[:, :k]
    return idx, np.take_along_axis(S, idx, axis=1)


# -- vectors ----------------------------------------------------------------

def test_l2_normalize_rows_and_zero_rows():
    X = sim.l2_normalize(np.array([[3.0, 4.0], [0.0, 0.0], [1.0, 0.0]]))
    assert X.dtype == np.float32
    assert np.allclose(np.linalg.norm(X, axis=1), [1.0, 0.0, 1.0])
    assert np.allclose(sim.l2_normalize(np.array([0.0, 2.0])), [0.0, 1.0])


def test_pool_groups_is_the_normalised_mean_and_reports_empty_groups():
    V = unit(6, 4)
    pooled, counts = sim.pool_groups(V, np.array([0, 0, 2, 2, 2, 0]), 3)
    assert counts.tolist() == [3, 0, 3]
    assert np.allclose(pooled[0], sim.mean_pool(V[[0, 1, 5]]), atol=1e-6)
    assert np.allclose(pooled[1], 0.0)
    assert np.isclose(np.linalg.norm(pooled[2]), 1.0, atol=1e-6)


def test_combine_vectors_falls_back_to_the_side_that_exists():
    a, b = unit(3, 5, seed=1), unit(3, 5, seed=2)
    a[1] = 0.0
    out = sim.combine_vectors(a, b, 0.5)
    assert np.allclose(np.linalg.norm(out, axis=1), 1.0, atol=1e-6)
    assert np.allclose(out[1], b[1], atol=1e-6)
    assert np.allclose(out[0], sim.l2_normalize(a[0] + b[0]), atol=1e-6)


def test_build_element_set_from_text_chunk_vectors_and_both():
    lookup = {"alpha": [1.0, 0.0, 0.0], "beta": [0.0, 2.0, 0.0]}
    calls = []

    def embed(texts):
        calls.append(list(texts))
        return np.array([lookup[t] for t in texts])

    chunks = np.array([[0.0, 0.0, 1.0], [0.0, 1.0, 0.0]])
    es = sim.build_element_set("section", [
        sim.Element("s1", "section", text="alpha", meta={"document_id": "d1"}),
        sim.Element("s2", "section", chunk_vectors=chunks),
        sim.Element("s3", "section", text="beta", chunk_vectors=chunks[:1]),
    ], embed)
    assert calls == [["alpha", "beta"]]          # one batched call
    assert np.allclose(np.linalg.norm(es.vectors, axis=1), 1.0, atol=1e-6)
    assert np.allclose(es.vector("s1"), [1, 0, 0])
    assert np.allclose(es.vector("s2"), sim.l2_normalize(np.array([0.0, 1.0, 1.0])))
    assert np.allclose(es.vector("s3"), sim.l2_normalize(np.array([0.0, 1.0, 1.0])), atol=1e-6)
    assert es.meta[0] == {"document_id": "d1"}
    with pytest.raises(ValueError, match="neither text nor chunk vectors"):
        sim.build_element_set("section", [sim.Element("x", "section")], embed)
    with pytest.raises(ValueError, match="expected 'section'"):
        sim.build_element_set("section", [sim.Element("x", "document", text="alpha")], embed)


def test_pool_by_ids_builds_a_section_level_from_chunk_vectors():
    chunks = sim.ElementSet("chunk", ["c0", "c1", "c2", "c3"], unit(4, 6))
    sections = sim.pool_by_ids(chunks, {"d1#intro": ["c0", "c1"], "d1#methods": ["c2", "c3", "c1"]}, "section",
                               meta={"d1#intro": {"document_id": "d1"}})
    assert sections.level == "section" and sections.ids == ["d1#intro", "d1#methods"]
    assert np.allclose(sections.vector("d1#intro"), sim.mean_pool(chunks.vectors[[0, 1]]), atol=1e-6)
    assert sections.meta[0] == {"document_id": "d1", "n_chunks": 2}
    assert sections.meta[1]["n_chunks"] == 3
    with pytest.raises(KeyError):
        sim.pool_by_ids(chunks, {"s": ["nope"]}, "section")
    with pytest.raises(ValueError, match="no chunks"):
        sim.pool_by_ids(chunks, {"s": []}, "section")


def test_element_set_rejects_duplicates_and_shape_mismatch():
    with pytest.raises(ValueError, match="duplicate"):
        sim.ElementSet("fact", ["a", "a"], unit(2))
    with pytest.raises(ValueError):
        sim.ElementSet("fact", ["a"], unit(2))


def test_is_reference_like():
    ref = ("Kooijman, S.A.L.M., 2010. Dynamic energy budget theory. J. Sea Res. 56, 85-102. "
           "Nisbet, R.M., 2000. From molecules to ecosystems. J. Anim. Ecol. 69, 913-926. "
           "Sousa, T., 2008. Phil. Trans. 363, 2453-2464. Marques 2018.")
    assert sim.is_reference_like(ref)
    assert not sim.is_reference_like("Growth follows the von Bertalanffy curve at constant food (Kooijman 2010).")
    assert not sim.is_reference_like("")


# -- top-k ------------------------------------------------------------------

@pytest.mark.parametrize("exclude_self", [False, True])
def test_topk_matches_brute_force(exclude_self):
    X = unit(57, 16, seed=3)
    idx, sc = sim.topk_neighbors(X, X, 7, exclude_self=exclude_self)
    bidx, bsc = brute_topk(X, X, 7, exclude_self)
    assert np.array_equal(idx, bidx)
    assert np.allclose(sc, bsc, atol=1e-6)
    assert (np.diff(sc, axis=1) <= 1e-7).all()            # best first
    if exclude_self:
        assert not (idx == np.arange(57)[:, None]).any()
    else:
        assert np.array_equal(idx[:, 0], np.arange(57))   # self is the nearest


def test_topk_across_two_sets_matches_brute_force():
    Q, X = unit(9, 16, seed=4), unit(40, 16, seed=5)
    idx, sc = sim.topk_neighbors(Q, X, 5)
    bidx, bsc = brute_topk(Q, X, 5)
    assert np.array_equal(idx, bidx) and np.allclose(sc, bsc, atol=1e-6)


@pytest.mark.parametrize("batch_rows", [1, 3, 16, 1000])
def test_topk_is_the_same_for_every_batch_size(batch_rows, monkeypatch):
    X = unit(41, 8, seed=6)
    ref_idx, ref_sc = sim.topk_neighbors(X, X, 6, exclude_self=True, batch_rows=41)
    idx, sc = sim.topk_neighbors(X, X, 6, exclude_self=True, batch_rows=batch_rows)
    assert np.array_equal(idx, ref_idx) and np.allclose(sc, ref_sc, atol=1e-6)
    monkeypatch.setattr(sim, "MAX_BLOCK_CELLS", 100)      # forces 2-row blocks
    idx, sc = sim.topk_neighbors(X, X, 6, exclude_self=True)
    assert np.array_equal(idx, ref_idx) and np.allclose(sc, ref_sc, atol=1e-6)


def test_topk_self_exclusion_keeps_identical_other_rows_and_pads_short_lists():
    X = sim.l2_normalize(np.array([[1.0, 0.0], [1.0, 0.0], [0.0, 1.0]]))
    idx, sc = sim.topk_neighbors(X, X, 5, exclude_self=True)
    assert idx[0, 0] == 1 and np.isclose(sc[0, 0], 1.0)   # the duplicate, not itself
    assert idx[1, 0] == 0
    assert (idx[:, 2:] == -1).all() and np.isnan(sc[:, 2:]).all()
    with pytest.raises(ValueError, match="same set"):
        sim.topk_neighbors(X[:2], X, 2, exclude_self=True)


def test_topk_ties_go_to_the_lower_index():
    X = sim.l2_normalize(np.array([[1.0, 0.0], [0.0, 1.0], [0.0, 1.0], [0.0, 1.0]]))
    idx, _ = sim.topk_neighbors(X[:1], X[1:], 3)
    assert idx.tolist() == [[0, 1, 2]]


def test_neighbor_table_rows_and_symmetry_of_scores():
    es = sim.ElementSet("document", [f"d{i}" for i in range(12)], unit(12, 8, seed=7))
    table = sim.neighbor_table(es, es, k=11)              # same set: self excluded
    rows = list(table.rows())
    assert len(rows) == 12 * 11 and all(a != b for a, b, _, _ in rows)
    score = {(a, b): s for a, b, s, _ in rows}
    assert all(np.isclose(s, score[(b, a)], atol=1e-6) for (a, b), s in score.items())
    assert [r for _, _, _, r in rows[:11]] == list(range(1, 12))
    assert table.neighbors_of("d3", 2) == [(b, s, r) for a, b, s, r in rows if a == "d3"][:2]


def test_group_max_and_counts_match_brute_force():
    Q, X = unit(7, 8, seed=8), unit(50, 8, seed=9)
    groups = np.random.default_rng(1).integers(0, 6, size=50)
    groups[groups == 4] = 5                               # group 4 is empty
    out = sim.group_max_similarity(Q, X, groups, 6, batch_rows=3)
    S = Q @ X.T
    for g in range(6):
        expect = S[:, groups == g].max(axis=1) if (groups == g).any() else np.full(7, -1.0)
        assert np.allclose(out[:, g], expect, atol=1e-6)
    counts = sim.count_above(Q, X, [0.0, 0.3], batch_rows=2)
    assert np.array_equal(counts[:, 0], (S >= 0.0).sum(axis=1))
    assert np.array_equal(counts[:, 1], (S >= 0.3).sum(axis=1))
    grid = np.array([-0.5, 0.0, 0.3, 0.9])
    assert sim.tail_counts(Q, X, grid, batch_rows=2).tolist() == [int((S >= np.float32(t)).sum()) for t in grid]


# -- clustering ---------------------------------------------------------------

def test_louvain_recovers_separable_blobs_and_is_stable():
    X, truth = blobs()
    idx, sc = sim.topk_neighbors(X, X, 10, exclude_self=True)
    labels, modularity = sim.cluster_louvain(idx, sc, k=10, seed=0)
    assert sim.partition_agreement(labels, truth)["ari"] == pytest.approx(1.0)
    assert modularity > 0.5
    other, _ = sim.cluster_louvain(idx, sc, k=10, seed=1)
    assert sim.partition_agreement(labels, other)["ari"] == pytest.approx(1.0)
    q = sim.cluster_quality(X, labels, modularity)
    assert q["n_clusters"] == 3 and q["sizes"] == [30, 30, 30]
    assert q["noise_share"] == 0.0 and q["singleton_clusters"] == 0
    assert q["silhouette_cosine"] > 0.8


def test_hdbscan_and_agglomerative_on_blobs():
    X, truth = blobs()
    assert sim.partition_agreement(sim.cluster_agglomerative(X, n_clusters=3), truth)["ari"] == pytest.approx(1.0)
    h = sim.cluster_hdbscan(X, min_cluster_size=5)
    assert sim.partition_agreement(h[h >= 0], truth[h >= 0])["ari"] == pytest.approx(1.0)


def test_relabel_by_size_and_noise():
    assert sim.relabel_by_size([5, 5, 9, -1, 9, 9, 2]).tolist() == [1, 1, 0, -1, 0, 0, 2]
    q = sim.cluster_quality(unit(7, 4), sim.relabel_by_size([5, 5, 9, -1, 9, 9, 2]))
    assert q["n_clusters"] == 3 and q["singleton_clusters"] == 1
    assert q["noise_share"] == pytest.approx(1 / 7)


def test_knn_graph_mutual_and_isolated_nodes():
    idx = np.array([[1], [0], [0]], dtype=np.int32)       # 2 -> 0 is not returned
    sc = np.array([[0.9], [0.9], [0.4]], dtype=np.float32)
    assert sorted(sim.knn_graph(idx, sc).edges()) == [(0, 1), (0, 2)]
    G = sim.knn_graph(idx, sc, mutual=True)
    assert sorted(G.edges()) == [(0, 1)] and G.number_of_nodes() == 3
    assert sorted(sim.knn_graph(idx, sc, min_score=0.5).edges()) == [(0, 1)]


def test_central_members_isolation_and_labels():
    X, truth = blobs(per=10)
    labels = sim.relabel_by_size(truth)
    central = sim.central_members(X, labels, top_n=3)
    cents = sim.cluster_centroids(X, labels)
    for c, members in central.items():
        rows = np.flatnonzero(labels == c)
        best = rows[np.argmax(X[rows] @ cents[c])]
        assert members[0][0] == best and len(members) == 3
        assert members[0][1] >= members[1][1] >= members[2][1]
    idx, _ = sim.topk_neighbors(X, X, 5, exclude_self=True)
    iso = sim.cluster_isolation(X, labels, idx)
    assert all(v["size"] == 10 and v["external_edge_share"] == 0.0 and v["cohesion"] > 0.9 for v in iso.values())
    assert all(v["nearest_centroid_sim"] < 0.2 for v in iso.values())

    texts = (["daphnia toxicity exposure energy model"] * 5 + ["mussel aquaculture growth energy model"] * 5
             + ["scaling metabolic rate energy model"] * 5)
    kw = sim.ctfidf_labels(texts, np.repeat([0, 1, 2], 5), top_n=3, ngram_range=(1, 1))
    assert set(kw[0]) == {"daphnia", "toxicity", "exposure"}
    assert set(kw[1]) == {"mussel", "aquaculture", "growth"}
    assert "energy" not in kw[2] and "model" not in kw[2]   # shared by every cluster


# -- similarity vs an independent link signal ----------------------------------

def test_linked_pairs_are_closer_than_random_and_recall_is_counted():
    X, truth = blobs(per=20)
    links = [(i, j) for i in range(60) for j in range(i + 1, 60) if truth[i] == truth[j]][::7]
    res = sim.linked_vs_random(X, links, n_random=5000, seed=0)
    # a third of the random pairs fall inside one blob without being linked
    assert res["supported"] and res["linked_mean"] > 0.9 and res["random_mean"] < 0.4
    assert res["auc"] > 0.8 and res["cohens_d"] > 1.0
    assert sim.linked_vs_random(X, [], n_random=10)["supported"] is False

    idx = np.array([[1, 2], [0, 3], [3, 0], [2, 1]], dtype=np.int32)
    rec = sim.link_recall_at_k(idx, {0: {1, 3}, 2: {0}}, ks=(1, 2))
    assert rec["n_elements_with_links"] == 2 and rec["n_links_directed"] == 3
    assert rec["per_k"]["1"]["micro_recall"] == pytest.approx(1 / 3)
    assert rec["per_k"]["2"]["micro_recall"] == pytest.approx(2 / 3)
    assert rec["per_k"]["2"]["macro_recall"] == pytest.approx((0.5 + 1.0) / 2)
    assert rec["per_k"]["2"]["precision"] == pytest.approx(2 / 4)
    assert sim.neighbor_overlap(idx, idx[:, ::-1], 2) == 1.0
    assert sim.auc_pos_vs_neg([0.9, 0.8], [0.1, 0.8]) == pytest.approx((2 + 1.5) / 4)


# -- coverage -------------------------------------------------------------------

def test_calibrate_threshold_finds_the_separating_cut():
    cal = sim.calibrate_threshold(np.array([0.7, 0.75, 0.8, 0.9]), np.array([0.1, 0.2, 0.3, 0.4, 0.72]))
    assert cal["supported"] and cal["n_pos"] == 4 and cal["n_neg"] == 5
    best = cal["f1_optimal"]
    assert 0.4 < best["threshold"] <= 0.7 and best["recall"] == 1.0 and best["precision"] == pytest.approx(0.8)
    assert cal["auc"] == pytest.approx(19 / 20)
    assert sim.calibrate_threshold(np.array([]), np.array([0.1]))["supported"] is False


def test_coverage_counts_ranking_and_aggregation():
    doc_max = np.array([
        [0.9, 0.8, 0.2, 0.1],     # sf a: 2 documents
        [0.3, 0.2, 0.1, 0.0],     # sf b: none, low best
        [0.4, 0.1, 0.1, 0.0],     # sf c: none, higher best, but no facts either
        [0.7, 0.1, 0.1, 0.0],     # sf d: 1 document (0.7 >= 0.7 counts)
    ], dtype=np.float32)
    meta = [{"sf_number": i, "category": cat, "statement": s}
            for i, (cat, s) in enumerate([("x", "A"), ("x", "B"), ("y", "C"), ("y", "D")])]
    rows = sim.coverage_rows(["a", "b", "c", "d"], meta, doc_max, ["d0", "d1", "d2", "d3"], 0.7,
                             n_similar_facts=np.array([5, 2, 0, 1]), n_fact_docs=[2, 1, 0, 1],
                             n_support=[3, 0, 0, 0], n_oppose=[1, 0, 0, 0])
    assert [r["sf_id"] for r in rows] == ["c", "b", "d", "a"]         # weakest first
    assert [r["weakness_rank"] for r in rows] == [1, 2, 3, 4]
    by_id = {r["sf_id"]: r for r in rows}
    assert [by_id[k]["n_docs"] for k in "abcd"] == [2, 0, 0, 1]
    assert by_id["a"]["best_doc_id"] == "d0" and by_id["a"]["best_doc_sim"] == pytest.approx(0.9)
    assert by_id["a"]["n_support"] == 3 and by_id["a"]["n_oppose"] == 1 and by_id["a"]["n_similar_facts"] == 5
    assert by_id["b"]["top_docs_mean_sim"] == pytest.approx(0.15)

    agg = {r["category"]: r for r in sim.aggregate_coverage(rows, "category")}
    assert agg["x"]["n_sf"] == 2 and agg["x"]["mean_n_docs"] == 1.0 and agg["x"]["share_sf_without_docs"] == 0.5
    assert agg["y"]["total_support"] == 0 and agg["y"]["share_sf_without_support"] == 1.0
    assert agg["y"]["share_sf_without_similar_facts"] == 0.5

    sens = sim.threshold_sensitivity(doc_max, [0.25, 0.7, 0.95], 0.7, bottom_n=(2,), groups=["x", "x", "y", "y"])
    ref = next(s for s in sens if s["threshold"] == 0.7)
    assert ref["spearman_vs_reference"] == pytest.approx(1.0) and ref["bottom_2_overlap"] == 1.0
    assert ref["share_sf_without_docs"] == 0.5
    assert sens[0]["share_sf_without_docs"] == 0.0 and sens[2]["share_sf_without_docs"] == 1.0


# -- artifacts and the read side -----------------------------------------------

def make_run(tmp_path):
    X, truth = blobs(per=6, d=8)
    docs = sim.ElementSet("document", [f"doc{i}" for i in range(18)], X,
                          [{"title": f"Paper {i}", "year": 2000 + i, "doi": None} for i in range(18)])
    sfs = sim.ElementSet("stylized_fact", ["sf0", "sf1"], sim.l2_normalize(np.eye(8)[:2]),
                         [{"statement": "S0", "category": "c"}, {"statement": "S1", "category": "c"}])
    (tmp_path / "manifest.json").write_text(json.dumps({
        "run_id": "run 1", "model": "test-model", "created_at": "2026-12-02T00:00:00+00:00",
        "counts": {"document": 18}, "parameters": {}}))
    docs.save(tmp_path / "vectors", "document")
    sfs.save(tmp_path / "vectors", "stylized_fact")
    sim.neighbor_table(docs, docs, k=3).save(tmp_path / "neighbors")
    sim.neighbor_table(sfs, docs, k=3).save(tmp_path / "neighbors")
    (tmp_path / "clusters").mkdir()
    lines = ["id,cluster"] + [f"doc{i},{int(truth[i])}" for i in range(18)]
    (tmp_path / "clusters" / "document.assignments.csv").write_text("\n".join(lines) + "\n")
    (tmp_path / "clusters" / "document.clusters.json").write_text(json.dumps({
        "level": "document", "method": "louvain on the kNN graph", "params": {"k": 3},
        "clusters": [{"cluster": c, "size": 6, "label": ["w"], "central_members": [{"id": f"doc{6 * c}"}],
                      "cohesion": 0.9, "nearest_centroid_sim": 0.1} for c in range(3)]}))
    return docs, sfs, truth


def test_artifact_round_trip(tmp_path):
    docs, _, _ = make_run(tmp_path)
    loaded = sim.ElementSet.load(tmp_path / "vectors", "document")
    assert loaded.level == "document" and loaded.ids == docs.ids and loaded.meta == docs.meta
    assert loaded.vectors.dtype == np.float32 and np.array_equal(loaded.vectors, docs.vectors)
    table = sim.neighbor_table(docs, docs, k=3)
    back = sim.NeighborTable.load(tmp_path / "neighbors", "document__document")
    assert back.src_level == back.dst_level == "document" and back.src_ids == docs.ids
    assert np.array_equal(back.indices, table.indices) and np.array_equal(back.scores, table.scores)
    import gzip
    with gzip.open(tmp_path / "neighbors" / "document__document.csv.gz", "rt") as fh:
        lines = fh.read().splitlines()
    assert lines[0] == "id,neighbour_id,score,rank" and len(lines) == 1 + 18 * 3


def test_related_documents_from_table_and_by_scan(tmp_path):
    docs, _, truth = make_run(tmp_path)
    index = sim.SimilarityIndex(tmp_path)
    hits = sim.related_documents("doc0", 3, index=index)
    assert [h["rank"] for h in hits] == [1, 2, 3] and all(h["id"] != "doc0" for h in hits)
    assert all(h["cluster"] == 0 and h["title"].startswith("Paper") for h in hits)
    assert hits[0]["score"] >= hits[1]["score"] >= hits[2]["score"]
    more = sim.related_documents("doc0", 7, run_dir=tmp_path)          # beyond the stored k: exact scan
    assert [h["id"] for h in more[:3]] == [h["id"] for h in hits] and len(more) == 7
    assert {h["id"] for h in more[:5]} == {f"doc{i}" for i in range(1, 6)}
    cross = index.related("stylized_fact", "sf1", 2, target_level="document")
    assert all(truth[int(h["id"][3:])] == 1 for h in cross)
    assert index.search_vector(docs.vector("doc7"), "document", 1)[0]["id"] == "doc7"
    with pytest.raises(KeyError):
        index.related_documents("missing", 3)
    with pytest.raises(FileNotFoundError):
        sim.SimilarityIndex(tmp_path / "nope")


# -- storage shape and the guarded writer ------------------------------------------

def test_similar_to_edges_and_cluster_documents(tmp_path):
    docs, sfs, _ = make_run(tmp_path)
    table = sim.neighbor_table(sfs, docs, k=3)
    edges = list(sim.similar_to_edges(table, model="m", run_id="r1", k=2))
    assert len(edges) == 4 and len({e["_key"] for e in edges}) == 4
    e = edges[0]
    assert e["_from"] == "stylized_facts/sf0" and e["_to"].startswith("documents/doc")
    assert e["level"] == "stylized_fact>document" and e["rank"] == 1 and e["model"] == "m" and e["run_id"] == "r1"
    again = list(sim.similar_to_edges(table, model="m", run_id="r1", k=2))
    assert [x["_key"] for x in again] == [x["_key"] for x in edges]     # idempotent keys
    assert list(sim.similar_to_edges(table, model="m", run_id="r2", k=2))[0]["_key"] != e["_key"]
    within = next(sim.similar_to_edges(sim.neighbor_table(docs, docs, k=1), model="m", run_id="r1"))
    assert within["level"] == "document"
    members = list(sim.cluster_membership_edges("document", {"doc0": 0, "doc1": -1}, run_id="run 1"))
    assert len(members) == 1 and members[0]["_to"] == "clusters/run-1__document__0"


class FakeCollection:
    def __init__(self):
        self.docs, self.indexes = {}, []

    def import_bulk(self, docs, on_duplicate=None, halt_on_error=None):
        assert on_duplicate == "replace"
        self.docs.update({d["_key"]: d for d in docs})

    def add_index(self, spec):
        self.indexes.append(spec)


class FakeDB:
    def __init__(self):
        self.collections, self.created = {}, []

    def has_collection(self, name):
        return name in self.collections

    def create_collection(self, name, edge=False):
        self.created.append((name, edge))
        self.collections[name] = FakeCollection()

    def collection(self, name):
        return self.collections[name]


def load_script():
    spec = importlib.util.spec_from_file_location("build_similarity_index", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def persist_args(run_dir, **over):
    base = dict(run_dir=str(run_dir), db="advandeb_kb_scratch", tables=["document__document", "stylized_fact__document"],
                k=2, apply=False, production=False, backup_max_age_hours=26.0, prune_other_runs=False)
    base.update(over)
    return SimpleNamespace(**base)


def test_persist_is_a_dry_run_by_default(tmp_path, capsys):
    make_run(tmp_path)
    script, db = load_script(), FakeDB()
    assert script.cmd_persist(persist_args(tmp_path), db=db) == 0
    assert db.created == [] and "Dry run" in capsys.readouterr().out


def test_persist_refuses_production_without_flag_and_without_backup(tmp_path, monkeypatch, capsys):
    make_run(tmp_path)
    script, db = load_script(), FakeDB()
    assert script.is_scratch("advandeb_kb_scratch") and not script.is_scratch("advandeb_kb")
    assert script.cmd_persist(persist_args(tmp_path, db="advandeb_kb", apply=True), db=db) == 2
    assert "Pass --production" in capsys.readouterr().out and db.created == []
    from advandeb_kb.backup_guard import NoRecentBackupError
    monkeypatch.setenv("ADVANDEB_BACKUP_DIR", str(tmp_path / "no-backups"))
    with pytest.raises(NoRecentBackupError):
        script.cmd_persist(persist_args(tmp_path, db="advandeb_kb", apply=True, production=True), db=db)
    assert db.created == []


def test_persist_apply_on_scratch_writes_run_keyed_documents(tmp_path):
    make_run(tmp_path)
    script, db = load_script(), FakeDB()
    assert script.cmd_persist(persist_args(tmp_path, apply=True), db=db) == 0
    assert db.created == [("similar_to", True), ("clusters", False), ("in_cluster", True), ("similarity_runs", False)]
    edges = db.collections["similar_to"].docs
    assert len(edges) == 18 * 2 + 2 * 2
    assert {e["level"] for e in edges.values()} == {"document", "stylized_fact>document"}
    assert all(e["run_id"] == "run 1" and e["model"] == "test-model" and e["rank"] <= 2 for e in edges.values())
    assert len(db.collections["clusters"].docs) == 3 and len(db.collections["in_cluster"].docs) == 18
    assert list(db.collections["similarity_runs"].docs) == ["run-1"]
    assert db.collections["similar_to"].indexes[0]["fields"] == ["run_id", "level"]
    script.cmd_persist(persist_args(tmp_path, apply=True), db=db)       # writing twice changes nothing
    assert len(db.collections["similar_to"].docs) == 18 * 2 + 2 * 2


def test_cluster_titles_are_derived_from_the_keyword_label():
    assert sim.cluster_title(["effects", "toxicity", "exposure", "risk", "assessment"], 0) == \
        "Effects, toxicity, exposure, risk"
    # a term contained in a longer one is dropped; so is an author-name particle
    assert sim.cluster_title(["reproduction", "life", "life history", "van", "size"], 1) == \
        "Reproduction, life history, size"
    assert sim.cluster_title(["growth", "growth"], 2) == "Growth"
    assert sim.cluster_title([], 3) == "Cluster 3" and sim.cluster_title(["van", " "], 4) == "Cluster 4"
    vertex = next(sim.cluster_vertices(
        "document", [{"cluster": 2, "size": 5, "label": ["fish", "marine"], "nearest_cluster": 1,
                      "central_members": [{"id": "d1", "title": "T1"}, {"id": "d2"}]}],
        model="m", run_id="r", method="louvain", params={}, extra={2: {"n_sf_best_document_here": 7}}))
    assert vertex["title"] == "Fish, marine" and vertex["central_members"] == ["d1", "d2"]
    assert vertex["central_titles"] == ["T1", ""] and vertex["nearest_cluster"] == 1
    assert vertex["n_sf_best_document_here"] == 7


def test_coverage_documents_type_csv_values_and_key_by_run():
    sf_rows = [{"sf_id": "s1", "sf_number": "12", "category": "c", "statement": "S", "n_docs": "0",
                "best_doc_sim": "0.4567", "best_doc_id": "d9", "top_docs_mean_sim": "nan", "n_similar_facts": "3",
                "n_fact_docs": "2", "n_support": "1", "n_oppose": "0", "weakness_rank": "1", "best_doc_title": "T"}]
    cat_rows = [{"category": "c", "n_sf": "1", "mean_n_docs": "0.0", "median_n_docs": "0.0",
                 "share_sf_without_docs": "1.0", "total_support": "1"}]
    docs = list(sim.coverage_documents(sf_rows, cat_rows, run_id="r1", model="m", doc_threshold=0.7,
                                       fact_threshold=0.5))
    sf, cat = docs
    assert sf["level"] == "stylized_fact" and sf["sf_number"] == 12 and sf["n_docs"] == 0 and sf["n_similar_facts"] == 3
    assert sf["best_doc_sim"] == pytest.approx(0.4567) and sf["top_docs_mean_sim"] is None      # NaN is not JSON
    assert sf["doc_threshold"] == 0.7 and sf["run_id"] == "r1" and sf["best_doc_title"] == "T"
    assert cat["level"] == "category" and cat["n_sf"] == 1 and cat["share_sf_without_docs"] == 1.0
    assert cat["total_support"] == 1 and cat["_key"] != sf["_key"]
    other = list(sim.coverage_documents(sf_rows, cat_rows, run_id="r2", model="m", doc_threshold=0.7,
                                        fact_threshold=0.5))
    assert {d["_key"] for d in other}.isdisjoint({d["_key"] for d in docs})


def test_persist_stores_the_coverage_table_when_the_run_has_one(tmp_path):
    make_run(tmp_path)
    (tmp_path / "coverage").mkdir()
    (tmp_path / "coverage" / "stylized_facts.csv").write_text(
        "sf_id,sf_number,category,statement,n_docs,best_doc_sim,best_doc_id,weakness_rank\n"
        "sf0,1,c,S0,0,0.41,doc3,1\nsf1,2,c,S1,4,0.93,doc7,2\n")
    (tmp_path / "coverage" / "by_category.csv").write_text("category,n_sf,share_sf_without_docs\nc,2,0.5\n")
    script, db = load_script(), FakeDB()
    assert script.cmd_persist(persist_args(tmp_path, apply=True), db=db) == 0
    assert db.created == [("similar_to", True), ("clusters", False), ("in_cluster", True),
                          ("similarity_coverage", False), ("similarity_runs", False)]
    assert len(db.collections["similarity_coverage"].docs) == 3
    run = db.collections["similarity_runs"].docs["run-1"]
    assert run["coverage"] == {"stylized_facts": 2, "without_document_above_threshold": 1,
                               "share_without_document": 0.5}
    assert run["caveats"] and run["persisted_at"]
    assert all(c["title"] == "W" for c in db.collections["clusters"].docs.values())


def test_document_text_sources():
    script = load_script()
    assert script.document_text({"title": "T", "abstract": "A"}) == ("T. A", "title+abstract")
    assert script.document_text({"title": "Kooy96.pdf", "abstract": None, "content_head": "Body"}) == ("Body", "content_head")
    assert script.document_text({"title": "T", "abstract": "", "content_head": "Body"}) == ("T. Body", "title+content_head")
    assert script.document_text({"title": "x.pdf", "abstract": None, "content_head": ""}) == (None, "none")
