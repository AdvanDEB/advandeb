# Retrieval evaluation

`scripts/eval_retrieval.py` measures hybrid retrieval offline: recall@k and MRR
against judged evidence, on a copy of the vector store and a scratch ArangoDB.
It never needs the live ChromaDB store (it refuses to open it) and only reads
production ArangoDB/MongoDB.

## Query set

`sf_support_queries.json` is built by `eval_retrieval.py build-queries` from
`analysis/sf_support_fullcorpus/raw/*.json`: one query per stylized fact (the SF
statement), and a paper is relevant when **both** judges (gpt-oss:120b and
Claude) labelled one of its passages as supporting or contradicting the SF.
60 queries; 300 (deb) + 201 (reproduction) relevant papers, 320 distinct.

Relevance is judged per paper, because the passages came from a differently
chunked corpus. Every chunk lineage of a paper maps to one key
(`file:<pdf basename>` or `oa:<OpenAlex id>`).

Caveats:

* Pooled relevance: the judged passages were themselves found by retrieval
  (nomic-embed, top hits per SF), so unlabelled papers may be relevant. Read the
  numbers as comparisons between configurations.
* Only 192 of the 320 relevant papers have any chunk in the corpus. On the
  reproduction side, 59 of 187: the rest are among the ~3.28M abstracts that
  were never chunked or embedded. The few that are retrievable sit at ranks
  14-1800 in a 2.2M-chunk pool where a handful of labels per SF cannot
  measure top-20 ranking, so **the deb slice (59 queries) is the measure**;
  reproduction numbers are reported for coverage only.

## Commands

```bash
cd /home/adeb/dev/advandeb && set -a && . app/backend/.env && set +a
PY=~/miniforge3/envs/advandeb/bin/python
cd knowledge-builder

# a copy of the vector store (never the live directory)
mkdir -p /tmp/chroma_copy
ionice -c3 cp -a ../data/chromadb/chroma.sqlite3 ../data/chromadb/<segment-uuid> /tmp/chroma_copy/

# chunks + BM25 view in a scratch database
arangorestore --server.database advandeb_kb_retrieval_scratch --create-database true \
    --collection chunks --input-directory ~/backups/advandeb/<run>/arango/advandeb_kb ...
$PY scripts/setup_chunks_search_view.py --db advandeb_kb_retrieval_scratch --apply --wait

$PY scripts/eval_retrieval.py run --chroma-dir /tmp/chroma_copy \
    --arango-db advandeb_kb_retrieval_scratch --rerank-model gemma3:latest --out report.json
$PY scripts/eval_retrieval.py chunker-ab --device cuda:0
```

`run` compares, per query, on the same vector and keyword hits:

| config | what |
|---|---|
| before (vec+mongo) | the deployed code (`--old-rev main`): vector + MongoDB `$text` over the frozen legacy `chunks`, RRF by chunk id |
| vec+bm25, old fusion | BM25 over the Arango view, old fusion — isolates the keyword-arm switch |
| vector only / bm25 only | one arm, repeated passages dropped |
| after (vec+bm25) | this branch: BM25 view + passage-level fusion |
| after + rerank | plus the LLM reranker |

## Results (2026-10-28, deb slice, 59 queries, top 20)

| config | R@5 | R@10 | R@20 | MRR | duplicate passages in top 10 |
|---|---|---|---|---|---|
| before (vec+mongo) | 0.385 | 0.452 | 0.565 | 0.694 | 1.83 |
| vec+bm25, old fusion | 0.373 | 0.458 | 0.570 | 0.715 | 2.64 |
| vector only | 0.397 | 0.494 | 0.608 | 0.685 | 0.09 |
| bm25 only | 0.374 | 0.456 | 0.538 | 0.727 | 0.17 |
| **after (vec+bm25)** | **0.416** | **0.508** | **0.640** | 0.715 | **0.12** |
| after + rerank (gemma3) | 0.411 | 0.508 | 0.640 | 0.738 | 0.12 |

Paired differences (mean, 95% bootstrap CI, queries won/lost):

* after vs before: R@10 **+0.055 [+0.023, +0.095]** 16/3; R@5 +0.031 [−0.013, +0.080];
  MRR +0.022 [−0.043, +0.086].
* Passage-level fusion (after vs old fusion): R@5 **+0.042 [+0.016, +0.074]** 10/0,
  R@10 **+0.050 [+0.029, +0.074]** 16/0, MRR ±0. The same PDF is in the store under
  two (vector) or three (Arango) chunk-id lineages, chunked identically; keyed
  by id, copies took 1.8 of the top 10 slots before (2.6 once BM25 also returns
  the Arango lineage), and a passage both arms found was not fused.
* Keyword arm switch alone (old fusion, Mongo → BM25): R@10 +0.005 [−0.024, +0.037]
  on the deb slice — Mongo's legacy collection holds the same library, so this
  slice cannot show the gain; what changes is that the keyword arm now covers
  the 2.2M abstract chunks too, and its median latency drops from 383 ms to 32 ms.
* Reranking (after + rerank vs after): MRR +0.023 [−0.061, +0.108], R@5 −0.005,
  at +1.26 s median per search. Not significant, so `CHAT_USE_RERANKING`
  defaults to false; `RERANK_MODEL` defaults to the installed `gemma3:latest`.

Median latency per arm: vector 192 ms (copy, cold disk cache), BM25 32 ms,
Mongo `$text` 383 ms, rerank 1,258 ms.

### Chunker (old vs fixed), full-text library only

`chunker-ab` re-chunks the 1,218 library documents (116.7M chars) with both
chunkers, embeds both (all-MiniLM-L6-v2), and runs vector search over each.

| chunker | chunks | chunks with a 100-char run without spaces | R@5 | R@10 | R@20 | MRR |
|---|---|---|---|---|---|---|
| old | 250,585 | 5,089 | 0.469 | 0.577 | 0.688 | 0.703 |
| fixed | 254,806 | 270 | 0.459 | 0.614 | 0.693 | 0.725 |

Paired (fixed vs old): R@10 +0.038 [−0.004, +0.084] 15/9, MRR +0.021 [−0.062, +0.108],
R@5 −0.010 [−0.057, +0.039]. The direction favours the fix but 59 queries do not
resolve it; what is unambiguous is the text: 19× fewer chunks with glued words.

The remaining 270 runs are in the extracted PDF text itself ("occursduring"
is in `documents.content`), not made by the chunker.

## Store health findings (on the copy)

* ~32% of the `doc_<hash>` lineage (~86k of 269,275 vectors) is in
  `chroma.sqlite3` but missing from the HNSW index: never returned by vector
  search; `get(..., include=["embeddings"])` and any metadata-filtered query that
  touches them fail with "Error finding id". The ObjectId and OpenAlex lineages
  are intact (0 of 10,000 sampled).
* A `where` filter on `general_domain` takes 1.5-15 s (unfiltered: ~10 ms);
  `$ne` fails outright. Domain filtering is therefore done on an over-fetched
  unfiltered query.
* `general_domain` is `"reproduction"` on 2.2M vectors, `""` on 343k and absent
  on 269k: the domain filter only works as `deb` = "not reproduction".

## Vector store build throughput (`scripts/repair_corpus.py build-store`)

Fresh ChromaDB 1.5.5 store, 5,000-vector upserts: ~520/s falling to ~420/s by
200k vectors (cumulative 469/s), with documents stored. Without documents the
same upserts run at ~1,100/s — the documents' full-text index is most of the
cost — but the retrieval code reads chunk text from Chroma, so the build keeps
them. all-MiniLM-L6-v2 embeds ~1,000 chunks/s on one (shared) Quadro RTX 8000;
build-store overlaps embedding with upserts, so Chroma is the bound.

## ArangoSearch view (`scripts/setup_chunks_search_view.py`)

Measured on the scratch copy of `chunks` (3,077,659 documents, Arango 3.12.8):
build 129 s, link index 371 MB on disk (the unused FULLTEXT index on
`chunks.text` is 1.09 GB), arangod RSS +1.0 GB during the build. Built with
`inBackground: true`, so the collection stays writable.

## Hierarchical retrieval (cluster > document > section > chunk)

`scripts/build_hierarchical_index.py` assembles a four-level index of the
full-text library from a section run (`build_section_index.py`) and a similarity
run (`build_similarity_index.py`); `HierarchicalRetrievalService`
(`advandeb_kb/services/hierarchical_retrieval_service.py`) fuses it with the flat
hybrid search; `scripts/eval_hierarchical_retrieval.py` measures it with the
query set, metrics and paired bootstrap above. All configurations are computed
per query from the same vector and BM25 hits.

```bash
$PY scripts/build_hierarchical_index.py build \
    --sections-dir ~/agent-work/kb-sections/<run> --similarity-run ~/agent-work/kb-similarity \
    --out ~/agent-work/kb-hier/<run>
$PY scripts/eval_hierarchical_retrieval.py --chroma-dir <copy of data/chromadb> \
    --arango-db advandeb_kb --index-dir ~/agent-work/kb-hier/<run> --ablations --post-hoc --out report.json
```

Index of 2026-12-02 (`20261202-rechunked`): 7 clusters, 1,216 documents, 28,436
sections (476 without chunks), 254,806 chunks, every chunk in exactly one
section. Built in 15 s (12 s of it the heading ablation vectors); 532 MB on
disk, of which 391 MB are the chunk vectors. Loading takes 0.3 s and ~170 MB
of resident memory (the chunk vectors are memory-mapped).

Section vector = L2-normalised mean of the section's chunk vectors: no model
call, and consistent with the chunk level by construction. Combining it with an
embedding of the heading ("document title. parent heading. heading", weight 0.2)
changed nothing measurable (ablation below), so the mean is the default.

### Configurations

| config | what |
|---|---|
| flat (vec+bm25) | baseline, `HybridRetrievalService` ("after (vec+bm25)" above) |
| flat, 1/doc | **control without any hierarchy**: flat candidates, one passage per document per round |
| topdown | the hierarchy alone: best 3 clusters > 50 documents > 150 sections > chunks; chunk score = mean of chunk, section and document cosine; reference lists and acknowledgements excluded |
| hier-rrf | RRF of three lists: vector, BM25, topdown |
| section-boost | flat candidates + 1/(60+rank of their section among all sections) + 1/(60+rank of their document) |
| doc-first | documents ranked by RRF of (best flat passage, document vector, best section), one passage per document per round |

Route widths (3 / 50 / 150), the RRF constant (60) and the scoring were fixed
before the first run and never changed. The `1/doc` variants of section-boost
and hier-rrf were added **after** the first run had been read (it showed that
paper diversity, not the hierarchy, moves paper-level recall); they are
exploratory.

### Results (2026-12-02, deb slice, 59 queries, top 20)

| config | R@5 | R@10 | R@20 | MRR | repeated papers in top 10 |
|---|---|---|---|---|---|
| flat (vec+bm25) | 0.437 | 0.537 | 0.668 | 0.750 | 2.81 |
| flat, 1/doc (control) | 0.462 | 0.599 | 0.709 | 0.754 | 0 |
| topdown | 0.211 | 0.232 | 0.263 | 0.418 | 6.85 |
| hier-rrf | 0.412 | 0.487 | 0.631 | 0.719 | 3.69 |
| section-boost | 0.388 | 0.512 | 0.649 | 0.739 | 4.42 |
| doc-first | 0.415 | 0.513 | 0.618 | 0.631 | 0.03 |
| *post hoc:* **section-boost, 1/doc** | 0.463 | **0.639** | **0.753** | 0.756 | 0 |
| *post hoc:* hier-rrf, 1/doc | 0.458 | 0.578 | 0.722 | 0.731 | 0 |
| *ablation:* topdown, all clusters | 0.259 | 0.298 | 0.354 | 0.537 | 6.95 |
| *ablation:* hier-rrf, all clusters | 0.411 | 0.516 | 0.643 | 0.730 | 3.88 |
| *ablation:* topdown, heading section vectors | 0.205 | 0.231 | 0.255 | 0.405 | 7.00 |
| *ablation:* hier-rrf, heading section vectors | 0.404 | 0.498 | 0.639 | 0.720 | 3.78 |

Paired differences vs flat (mean, 95% bootstrap CI, queries won/lost):

| config | R@5 | R@10 | R@20 | MRR |
|---|---|---|---|---|
| flat, 1/doc | +0.025 [+0.010, +0.043] 9/0 | **+0.062 [+0.036, +0.091]** 17/0 | +0.041 [+0.021, +0.062] 14/0 | +0.004 [+0.001, +0.008] |
| topdown | −0.226 [−0.301, −0.156] | −0.305 [−0.394, −0.218] | −0.405 [−0.505, −0.308] | −0.332 [−0.475, −0.185] |
| hier-rrf | −0.025 [−0.059, +0.007] | −0.050 [−0.105, +0.001] | −0.037 [−0.072, −0.001] | −0.031 [−0.108, +0.051] |
| section-boost | −0.049 [−0.109, +0.008] | −0.025 [−0.096, +0.046] | −0.019 [−0.082, +0.042] | −0.011 [−0.102, +0.083] |
| doc-first | −0.022 [−0.087, +0.038] | −0.024 [−0.107, +0.056] | −0.050 [−0.133, +0.029] | −0.118 [−0.230, −0.003] |
| section-boost, 1/doc | +0.025 [−0.035, +0.083] 19/15 | **+0.103 [+0.042, +0.164]** 29/10 | **+0.085 [+0.023, +0.144]** 27/7 | +0.006 [−0.083, +0.096] |
| hier-rrf, 1/doc | +0.021 [−0.013, +0.056] | +0.041 [+0.004, +0.082] | +0.054 [+0.025, +0.087] | −0.019 [−0.093, +0.060] |

Against the control (same diversification, no hierarchy): section-boost, 1/doc
R@10 +0.040 [−0.022, +0.101] 21/12, R@20 +0.045 [−0.013, +0.099] 22/10 — the
direction favours the hierarchy, the interval includes zero. hier-rrf, 1/doc vs
control: R@10 −0.021 [−0.064, +0.022].

**Reading.** None of the configurations fixed in advance improves paper-level
recall; the top-down route alone is far worse than flat search. What moves
paper-level recall is paper diversity (control: R@10 +0.062, 17 queries better,
none worse), which needs no hierarchy. The hierarchy's supported contribution is
at the section level (next table): with section-boost the top hit lies in a
judged section for 57% of the queries instead of 40%.

Why the upper levels route poorly — share of a query's relevant papers among
the top-N documents when documents are ranked by one level alone (library only):

| ranked by | top 10 | top 20 | top 50 | top 100 |
|---|---|---|---|---|
| document vector | 0.378 | 0.464 | 0.552 | 0.658 |
| best section | 0.527 | 0.632 | 0.749 | 0.841 |
| best chunk | 0.644 | 0.754 | 0.899 | 0.948 |

and 76.5% of the relevant papers are in the 3 clusters closest to the query.
A stylized fact is typically supported by one passage of a paper about
something else; the mean vector of a 200-chunk paper (or of a 15-chunk
section) does not carry that passage, so every pruning step loses relevant
papers that the chunk level finds.

### Section level

The 700-character judged passages were located by text in `documents.content`
(329 of the 344 passages whose paper is in the index; 234 by an exact match of
the whole passage, the rest by a unique 120-character probe); the section
holding a passage's midpoint is a judged section: 295 sections, 58 queries.
`sec_recall@k` = judged sections among the sections of the top-k chunks;
`sec_mrr` = 1/rank of the first chunk in a judged section; `top_sec` = the top
chunk is in a judged section.

| config | sec_recall@5 | sec_recall@10 | sec_recall@20 | sec_mrr | top_sec |
|---|---|---|---|---|---|
| flat (vec+bm25) | 0.321 | 0.431 | 0.534 | 0.531 | 0.397 |
| flat, 1/doc | 0.262 | 0.360 | 0.410 | 0.511 | 0.397 |
| topdown | 0.154 | 0.170 | 0.198 | 0.304 | 0.259 |
| hier-rrf | 0.306 | 0.363 | 0.502 | 0.558 | 0.466 |
| **section-boost** | 0.316 | 0.404 | 0.559 | **0.646** | **0.569** |
| doc-first | 0.249 | 0.308 | 0.382 | 0.488 | 0.379 |
| *post hoc:* section-boost, 1/doc | 0.291 | 0.423 | 0.477 | 0.648 | 0.569 |
| *post hoc:* hier-rrf, 1/doc | 0.263 | 0.346 | 0.422 | 0.567 | 0.466 |

Paired vs flat: section-boost sec_mrr **+0.115 [+0.016, +0.216]** 22/13, top_sec
**+0.172 [+0.034, +0.310]** 14/4, sec_recall@10 −0.027 [−0.089, +0.037];
section-boost, 1/doc sec_mrr +0.117 [+0.019, +0.217], sec_recall@10 −0.008
[−0.084, +0.065], sec_recall@20 −0.058 [−0.135, +0.015]. One passage per
document costs section recall when several sections of one paper are judged
(control: sec_recall@10 −0.071 [−0.148, −0.003], sec_recall@20 −0.125).

Caveat: a judged section is one known to hold evidence (pooled, top hits of
another retrieval). Other sections of the same paper may hold it too and count
as misses, so these are lower bounds, comparable between configurations only.

### Outside the hierarchy

The hierarchy covers `documents` rows of the full-text library (1,216 with
sections and a document vector). Production `chunks` also holds 43 full-text
PDFs (11,879 chunks) whose `document_id` has **no `documents` row** — among them
`Kooy2010.pdf` (the DEB book, 2,952 chunks), `Kooy2010_c.pdf` (1,916) and
`Kooy2010_i.pdf`; none of these file names occurs in the library. They are found
by the flat arms but have no sections, no document vector and no cluster, so
they get no section metadata and no boost. 10 of the 133 distinct relevant deb
papers of the query set exist only there. In the flat top 20, 70% of the hits
lie in the hierarchy; the rest are these PDFs and abstracts. Giving the 43 PDFs
`documents` rows (then re-running the section, similarity and hierarchy builds)
is the first thing that would extend the hierarchy's reach.

### Cost

Median per query: embed 8 ms, vector 188 ms (copy of the store), BM25 50 ms,
flat fusion 8 ms; the hierarchy adds 4 ms (section-boost), 10 ms (hier-rrf,
including reading chunk text from Arango) or 13 ms (doc-first). End to end
through `retrieve()`: flat 227 ms (p95 251), section-boost with 1/doc 227 ms
(p95 253), hier-rrf 236 ms (p95 258) — within the noise of the vector arm.

### Switch (default off)

```
RETRIEVAL_HIERARCHICAL=true
RETRIEVAL_HIERARCHY_DIR=/home/adeb/agent-work/kb-hier/<run>
RETRIEVAL_HIERARCHY_MODE=section_boost      # section_boost | hier_rrf | doc_first | topdown | flat
RETRIEVAL_HIERARCHY_DIVERSIFY=true          # one passage per document per round
```

With it on, the RetrievalAgent's `hybrid_search` goes through the hierarchical
service, every library hit carries `metadata.section_key / section_title /
section_kind / document_title / citation` ("paper › section"), and two tools
appear: `search_within(query, document_id | section_key)` and
`document_outline(document_id)`. If the index cannot be loaded (missing
directory, other embedding model) the agent logs it and stays flat. Abstracts
and any chunk outside the library are reached by the flat arms only;
`domain_filter="reproduction"` never touches the hierarchy.

The index is derived data: rebuild it (sections, similarity run, then this
index) after any re-chunking or ingestion — chunk ids that are not in the index
simply get no section metadata and no boost.

### ArangoDB

`build_hierarchical_index.py persist --run-dir <run> --db <db> --apply` writes
`sections`, `section_of`, `chunk_in_section` (replacing each document's rows),
`clusters` + `in_cluster` (keyed by the similarity run id, so it writes the same
documents as `build_similarity_index.py persist`) and one row in
`hierarchy_runs`. Without `--apply` it prints the plan. A database not marked
as scratch needs `--production` and an `arango:<db>` backup from the last 26 h.
Written so far only to `advandeb_kb_hier_scratch` (25 s): 28,436 sections,
28,436 `section_of`, 254,806 `chunk_in_section`, 7 clusters, 1,216 `in_cluster`.
Vectors stay in files; retrieval reads the files, not these collections.
