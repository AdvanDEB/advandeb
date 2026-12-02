# Knowledge base guide: use, maintenance, upgrade

This guide is for researchers who use the AdvanDEB knowledge base and for the
person who maintains it. It covers the multi-level index, the similarity
layer, how retrieval quality is measured, and what to run after the corpus
changes. Figures are from the production system on 2026-12-02.

## 1. What the knowledge base holds

| Layer | Store | Size |
|---|---|---|
| Curated full-text library (DEB literature) | ArangoDB `documents` (`source_type == "pdf_local"`) | 1,253 documents, 1,218 with text |
| Passages (chunks) | ArangoDB `chunks` | 2,455,719, of which 254,806 belong to the library |
| Passage vectors | ChromaDB, model `all-MiniLM-L6-v2` (384 dimensions) | 2,455,719 |
| Facts and stylized facts | ArangoDB `facts`, `stylized_facts` | 88,874 and 1,236 |
| Sections of library documents | ArangoDB `sections`, `section_of`, `chunk_in_section` | 28,436 sections |
| Clusters | ArangoDB `clusters`, `in_cluster` | 7 document clusters, 10 stylized-fact clusters |
| Similarity links | ArangoDB `similar_to` | 61,440 |
| Coverage table | ArangoDB `similarity_coverage` | 1,236 stylized facts, 13 categories |

The multi-level index covers the curated library only. Abstracts and other
passages are still searched, through the flat search described below.

## 2. Using it

### 2.1 Chat

Ask in plain language. The assistant searches the knowledge base and cites
its sources. Since 2026-12-02:

- Every passage from the library is cited as **paper › section**, for
  example "Resource allocation to reproduction in animals (2014) ›
  DISCUSSION".
- The first results come from different papers (one passage per paper per
  round), so one long paper no longer fills the list.
- The assistant can look inside one paper or one section
  (`search_within`) and list the sections of a paper (`document_outline`).
  Ask for it directly: "search only in the Methods of that paper", "show
  the outline of Kooijman 2000".
- Two further tools answer questions about the collection itself:
  `find_related_sources` ("which papers are closest to this one / to this
  topic / to stylized fact 12?") and `find_coverage_gaps` ("what is weakly
  covered about starvation?").

### 2.2 The Related page

`/related` in the web app (sidebar: **Related**) has three tabs.

- **Clusters** — groups of related papers and of related stylized facts,
  with their members.
- **Related sources** — for a paper or a topic: the closest papers with
  similarity scores, and the nearest stylized facts.
- **Coverage gaps** — stylized facts and categories for which the library
  has no sufficiently similar paper, with the numbers behind each row.

### 2.3 How to read the numbers

- **Similarity** is the cosine between embedding vectors. It measures
  closeness of topic and wording. It is not a measure of agreement and not a
  judgement of quality.
- **Weakly covered** means: no library paper has a passage above the
  calibrated similarity threshold (0.695) for that stylized fact. It is a
  pointer for a literature check, not proof that literature is missing. In
  the current run 786 of 1,236 stylized facts (63.6%) fall in this group.
- Two measures appear side by side: the "closest papers" list compares a
  stylized fact with whole-paper vectors, the coverage column with the best
  passage of each paper. The values differ for the same pair.
- **Cluster names** are generated from frequent distinctive terms. Some read
  awkwardly; the member list is the reliable description.
- **Section titles** come from headings found in the PDF text. 83% of
  library documents were split by their own headings; the rest were split
  partly or entirely by length, and such sections carry generic titles.

## 3. How search works

1. **Flat hybrid search** over all passages: vector search (ChromaDB) and
   keyword search (BM25 over the ArangoSearch view `chunks_text_search`),
   fused by reciprocal rank at passage level.
2. **Hierarchy** (library only): the query is also compared with section
   vectors; passages in well-matching sections are promoted
   (`section_boost`), and results are diversified to one passage per paper.
3. If the hierarchy index cannot be loaded, search stays flat and the agent
   logs the reason.

Levels of the index: cluster › document › section › chunk. A section vector
is the normalised mean of its passage vectors; document vectors combine title
and abstract with the mean of the passages; clusters come from a Louvain
partition of the document nearest-neighbour graph.

## 4. Measured quality

Query set: 59 queries built from stylized facts, relevance judged per paper
by two independent language-model judges that must agree (`knowledge-builder/eval/README.md`). Relevance is
pooled, so the figures compare configurations; they are not absolute recall.

| Configuration | R@5 | R@10 | R@20 | MRR |
|---|---|---|---|---|
| Before (vector + MongoDB text search, old corpus; 2026-10-28) | 0.385 | 0.452 | 0.565 | 0.694 |
| Flat hybrid, repaired corpus (2026-12-02) | 0.437 | 0.537 | 0.668 | 0.750 |
| Flat hybrid, one passage per paper | 0.462 | 0.599 | 0.709 | 0.754 |
| Section boost, one passage per paper (in production) | 0.463 | 0.639 | 0.753 | 0.756 |

- Production configuration against flat hybrid: R@10 +0.103, 95% bootstrap
  interval [+0.042, +0.164]. This combination was added after the first
  evaluation run, so the result is exploratory until confirmed on new
  queries.
- The hierarchy on top of diversification alone: R@10 +0.040
  [−0.022, +0.101]; not established.
- Section level (configuration fixed in advance): the first result falls in
  a judged section for 56.9% of queries with section boost against 39.7%
  flat, difference +0.172 [+0.034, +0.310].
- Routing strictly top-down through clusters and documents is much worse
  than flat search (R@10 0.232) and is not used.
- The hierarchy adds about 4 ms per query.

## 5. Maintenance

All commands run on the server as the application user:

```bash
cd ~/dev/advandeb && set -a && . app/backend/.env && set +a
PY=~/miniforge3/envs/advandeb/bin/python
```

Rules that the scripts enforce, and that should not be worked around:

- Every script is a dry run unless `--apply` is given; writing to the
  production database also needs `--production` and a backup of that store
  from the last 26 hours.
- Only one process may open the live vector store (`data/chromadb`). Work on
  a copy; anything that replaces the store needs the services stopped.
- Restarting needs `sudo`. Always finish with
  `sudo systemctl start advandeb-stack advandeb`: stopping the agent stack
  also stops the web backend, and starting the stack does not bring it back.

### 5.1 Backups

```bash
$PY scripts/backup/advandeb_backup.py --profile daily --only arango:advandeb_kb --no-prune
$PY scripts/backup/advandeb_backup.py --profile weekly      # includes the vector store
```

Backups land in `~/backups/advandeb/`. The systemd timers in
`scripts/systemd/` are not installed yet; until they are, run a backup by
hand before any maintenance. Details and restore drill:
`scripts/backup/README.md`.

### 5.2 After adding or re-chunking documents

New papers enter through the Knowledge Builder in the web app (setup:
`knowledge-builder/INGESTION-SETUP.md`). The section, similarity and
hierarchy layers are derived data and do not update themselves. Passages
that are not in the index are still found by flat search; they simply carry
no section citation and get no boost. To bring the layers up to date:

```bash
RUN=$(date -u +%Y%m%dT%H%MZ)

# 1. sections of every library document (about 40 s)
$PY knowledge-builder/scripts/build_section_index.py --chunk-offsets stored \
    --out-dir data/kb-index/sections-$RUN

# 2. vectors, neighbours, clusters, coverage (about 6 min on one GPU)
$PY knowledge-builder/scripts/build_similarity_index.py build \
    --out data/kb-index/similarity-$RUN --run-id $RUN --device cuda:0

# 3. hierarchy index (about 15 s)
$PY knowledge-builder/scripts/build_hierarchical_index.py build \
    --sections-dir data/kb-index/sections-$RUN \
    --similarity-run data/kb-index/similarity-$RUN --out data/kb-index/hier-$RUN

# 4. fresh backup, then write to ArangoDB: hierarchy first, similarity second
$PY scripts/backup/advandeb_backup.py --profile daily --only arango:advandeb_kb --no-prune
$PY knowledge-builder/scripts/build_hierarchical_index.py persist \
    --run-dir data/kb-index/hier-$RUN --production --apply
$PY knowledge-builder/scripts/build_similarity_index.py persist \
    --run-dir data/kb-index/similarity-$RUN --production --apply --prune-other-runs
```

Then point `RETRIEVAL_HIERARCHY_DIR` and `SIMILARITY_RUN_DIR` in
`app/backend/.env` at the new directories and restart:

```bash
sudo systemctl restart advandeb-stack; sudo systemctl start advandeb-stack advandeb
```

Notes:

- Use `--device cuda:0` (or `cpu`) in step 2. On the other GPUs the first
  embedding call has returned all-zero vectors; the hierarchy build refuses
  non-unit vectors, so a bad run fails loudly at step 3.
- The order in step 4 matters: both steps write `clusters` and `in_cluster`,
  and the similarity step adds the cluster titles.
- Free-text search on the Related page works only while `SIMILARITY_RUN_DIR`
  holds the vectors of the run that is in the database.

### 5.3 Checking that it works

```bash
curl -s -o /dev/null -w "%{http_code}\n" https://advandeb.com/api/health
grep "hierarchy index loaded\|RetrievalAgent initialized" logs/retrieval_agent.log | tail -2
```

The second command should show the index counts and
`hierarchical=section_boost (diversify=True)`.

### 5.4 Re-measuring quality

Run after every change to the corpus, the chunker, the embedding model or the
fusion. Use a copy of the vector store, never the live directory.

```bash
mkdir -p /tmp/chroma_copy && ionice -c3 cp -a data/chromadb/. /tmp/chroma_copy/
cd knowledge-builder
$PY scripts/eval_retrieval.py run --chroma-dir /tmp/chroma_copy \
    --arango-db advandeb_kb --out /tmp/eval-flat.json
$PY scripts/eval_hierarchical_retrieval.py --chroma-dir /tmp/chroma_copy \
    --arango-db advandeb_kb --index-dir ../data/kb-index/hier-<run> \
    --analysis-dir ../analysis/sf_support_fullcorpus/raw --post-hoc --out /tmp/eval-hier.json
```

Both scripts only read the production database. Compare with the table in
section 4; a drop in R@10 outside the reported intervals is a regression.

### 5.5 Switching the hierarchy off

Set `RETRIEVAL_HIERARCHICAL=false` in `app/backend/.env` and restart. Search
returns to flat hybrid. The collections in ArangoDB can stay; flat search
does not read them.

## 6. Upgrading

| Change | What it requires |
|---|---|
| New embedding model | Rebuild the vector store (`repair_corpus.py build-store`, about 2 h for the current corpus, then `swap` with services stopped), then all of 5.2, then 5.4. Vectors of different models cannot be mixed. |
| New chunker or chunk size | `repair_corpus.py rechunk-library`, then as above. |
| More clusters or another resolution | `build_similarity_index.py build --cluster-k … --cluster-resolution …`, then steps 3–4 of 5.2. |
| Other retrieval mode | `RETRIEVAL_HIERARCHY_MODE` (`section_boost`, `hier_rrf`, `doc_first`, `topdown`, `flat`) and `RETRIEVAL_HIERARCHY_DIVERSIFY`; measure with 5.4 before keeping it. |
| New evaluation queries | `eval_retrieval.py build-queries`; a second, independent query set is the most useful addition, because the current one has been used to choose the production configuration. |

The full migration procedure for the vector store, with rollback, is in
`knowledge-builder/scripts/RETRIEVAL-MIGRATION.md`.

## 7. Known limits

- **43 full-text PDFs have passages but no document record** (11,879
  passages), among them `Kooy2010.pdf`. They are found by flat search but
  have no sections, no similarity links and no cluster. Ten of the 133
  relevant papers in the evaluation set exist only in this group.
- **Section kinds are coarse**: 43% of sections are of kind "other", and
  front matter or acknowledgements can be promoted like any other section.
- **The cluster level is coarse**: seven clusters; the three nearest clusters
  contain 76.5% of the relevant papers for an average query.
- **The stylized-fact catalogue contains some off-topic statements**, which
  appear as coverage gaps although they are outside the scope of the library.
- **Abstracts are outside the hierarchy.** About 3.28 million imported
  abstracts have no passages or vectors at all and cannot be retrieved.
- **Coverage thresholds were calibrated on the 59-query evaluation set** and
  should be re-derived when that set changes.
