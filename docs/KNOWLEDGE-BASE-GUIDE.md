# Knowledge base guide: use, maintenance, upgrade

This guide is for researchers who use the AdvanDEB knowledge base and for the
person who maintains it. Sections 1–5 cover use: what the knowledge base
holds, how to talk to the assistant, how to work with the Related page and the
knowledge base browser, and how to read the numbers. Sections 6–9 are for maintenance: what to run after the
corpus changes, how to check that the system works, what to do when it does
not, and how to upgrade it. Figures are from the production system on
2026-12-02.

## 1. What the knowledge base holds

The knowledge base has two parts. The first is the **curated library**: full
texts of papers on DEB theory chosen by the project team. The second is a
large set of abstracts imported from an external bibliographic catalogue.
**Facts** (single statements from one paper) were extracted from the texts,
and the project keeps a catalogue of **stylized facts**: general, repeatedly
confirmed regularities that models should explain.

| Layer | Store | Size |
|---|---|---|
| Curated full-text library | ArangoDB `documents` (`source_type == "pdf_local"`) | 1,253 documents, 1,218 with text |
| Passages (chunks) | ArangoDB `chunks` | 2,455,719, of which 254,806 belong to the library |
| Passage vectors | ChromaDB, model `all-MiniLM-L6-v2` (384 dimensions) | 2,455,719 |
| Facts and stylized facts | ArangoDB `facts`, `stylized_facts` | 88,874 and 1,236 |
| Sections of library documents | ArangoDB `sections`, `section_of`, `chunk_in_section` | 28,436 sections |
| Clusters | ArangoDB `clusters`, `in_cluster` | 7 document clusters, 10 stylized-fact clusters |
| Similarity links | ArangoDB `similar_to` | 61,440 |
| Coverage table | ArangoDB `similarity_coverage` | 1,236 stylized facts, 13 categories |

Terms used throughout:

- A **passage** (chunk) is a short piece of a paper's text, a few sentences
  long. It is the unit of search: the assistant retrieves passages, not whole
  papers.
- A **section** is the part of a paper under one heading (Introduction,
  Methods, Discussion…).
- A **cluster** is a group of mutually similar papers or stylized facts.
- **Similarity** is a number between 0 and 1 that says how close two texts
  are in topic and wording.

The library is indexed on four levels: cluster › document › section › chunk.
The multi-level index covers the curated library only. Abstracts and other
passages are still searched, through the flat search described in section 4.

## 2. Talking to the assistant

### 2.1 Asking a question

1. Sign in at <https://advandeb.com> and open Chat in the sidebar.
2. Type the question in plain language. The literature is in English, so
   technical terms are best given in English ("maintenance", "reserve
   mobilisation", "kappa rule").
3. The assistant searches the knowledge base; the language model writes the
   answer from the passages found and cites them as sources.

A specific question works better than a general one. "How does temperature
affect maintenance rate in fish?" yields better sources than "Tell me about
temperature", because search looks for passages similar to the question
itself.

### 2.2 Reading the sources in an answer

The assistant cites sources by number in square brackets, for example
"[15, 20]", and lists the sources it used at the end of the answer. A source
badge with the paper title is shown with the answer; hovering over it shows
the authors, the year and the beginning of the passage the statement was
taken from.

The first search results come from different papers: at most one passage per
paper is taken per round, so one long paper no longer fills the list.
Passages in sections that match the question are promoted, but the section
name itself is not shown in the chat yet (section 9).

The answer is built from retrieved passages, but it is written by a language
model. Check any statement that matters in the cited paper.

### 2.3 Questions about the collection

Two tools answer questions about the library rather than about the content of
one paper. Asking in words is enough.

| What you want | How to ask | Tool |
|---|---|---|
| Papers related to a given paper | "Which papers are closest to Sublethal toxicant effects with DEB theory?" | `find_related_sources` |
| Papers on a topic | "Which papers in the library are closest to metabolic scaling?" | `find_related_sources` |
| Papers near a stylized fact | "Which papers are closest to stylized fact 12?" | `find_related_sources` |
| Weakly covered topics | "What is weakly covered about starvation?" | `find_coverage_gaps` |

The Related page shows the same data in more detail.

## 3. The Related page

Open it with **Related** in the sidebar (address `/related`). The header shows
how many documents and stylized facts are in the index and when it was
computed. Below it is a collapsible note, **How to read these numbers**, and
then three tabs: Clusters, Related sources and Coverage gaps.

### 3.1 Clusters

The tab shows groups of related papers or of related stylized facts. The
selector on the left chooses what is grouped: **Documents** or **Stylized
facts**.

![The Clusters tab: document clusters with size, key terms and examples.](img/kb-guide/related-1-clusters.png)

Each cluster card shows:

- the cluster name, composed automatically from its most distinctive terms;
- the number of members;
- up to six key terms;
- the two papers (or statements) closest to the centre, as examples.

Clicking a card opens its member list below. **Filter members…** narrows the
list by text, and the counter shows how many members match. The list is paged
by 25. Each paper has a **Related sources** link, which opens the second tab
with the papers related to that one.

![Members of the selected cluster; the Related sources link leads to related papers.](img/kb-guide/related-2-cluster-members.png)

Cluster names are generated from frequent distinctive terms, and some read
awkwardly. The member list is the reliable description.

### 3.2 Related sources

The tab answers "which papers are closest to this one?". Type a paper title
or describe a topic in the search box. Results come in two groups:

- **Title matches** — papers whose title contains the text;
- **Closest by topic** — papers closest in meaning to the description, with a
  similarity score.

![Finding a paper by title or by a description of the topic.](img/kb-guide/related-3-find.png)

After a paper is chosen, a table lists the most similar papers:

| Column | Meaning |
|---|---|
| # | rank, most similar first |
| Document | title and reference; clicking the title shows the papers related to that paper |
| Cluster | the paper's cluster; highlighted when it is the cluster of the starting paper |
| Similarity | similarity to the starting paper, between 0 and 1 |

Below the table is **Nearest stylized facts**: the stylized facts closest to
the chosen paper, with their number (SF) and similarity.

![The papers most similar to the chosen paper, and the nearest stylized facts.](img/kb-guide/related-4-related-sources.png)

"This document is not in the similarity index" means the paper was added
after the index was computed; see section 6.2.

### 3.3 Coverage gaps

The tab shows the stylized facts for which the library has no sufficiently
similar paper. A summary line at the top says how many statements have no
paper above the threshold; below it is a collapsible table, **Coverage by
category**:

| Column | Meaning |
|---|---|
| Category | stylized-fact category; clicking filters the list to it |
| Stylized facts | number of statements in the category |
| Without a document | share of statements with no paper above the threshold |
| Median similar facts | median number of similar extracted facts per statement |
| sf_support edges | number of support edges in the knowledge graph |

The list can be narrowed in three ways: by text search, by category, and by
how weak the coverage is:

- **No document above threshold** — only statements with no paper above the
  threshold;
- **At most 2 documents** — statements with at most two papers above it;
- **All stylized facts, weakest first** — every statement, weakest first.

![The Coverage gaps tab: weakly covered stylized facts with their numbers.](img/kb-guide/related-5-coverage-gaps.png)

Columns of the list:

| Column | Meaning |
|---|---|
| SF | number of the stylized fact |
| Statement | text of the statement and its category; clicking opens the detail |
| Documents | library papers with a passage at or above similarity 0.695 |
| Closest document | similarity of the best passage of the closest paper, and its title |
| Similar facts | extracted facts at or above similarity 0.53 |
| Support edges | support edges in the knowledge graph |

Clicking a statement opens its detail: **Closest documents** (with a link to
their related papers) and **Closest extracted facts** (with the paper each
comes from).

![Detail of one statement: closest papers and closest extracted facts.](img/kb-guide/related-6-gap-detail.png)

### 3.4 Typical uses

| Task | Steps |
|---|---|
| Find literature related to a paper I am reading | Related sources → type the title → read the table; click a title to continue from that paper |
| Find papers on a topic without knowing a title | Related sources → describe the topic → Closest by topic |
| Get an overview of the library by topic | Clusters → Documents → open a cluster and page through its members |
| Check whether a statement is covered by literature | Coverage gaps → search the statement → open the detail |
| Find what is worth adding to the library | Coverage gaps → No document above threshold → pick a category → check the literature outside the library |

### 3.5 The knowledge base browser (the Knowledge page)

The **Knowledge** page (address `/kb`, Knowledge in the sidebar) shows the
knowledge base itself: its graphs, its collections and the tools for adding
and reviewing content. Its title is Knowledge Builder. It is visible to users
who have the capability to work with the knowledge base. It has five tabs:

| Tab | What it is for |
|---|---|
| Graph | interactive graphs of the knowledge base |
| Ingestion | adding new papers (PDF) to the library |
| Database | the collections in the database with their record counts |
| KG Builder | linking papers to organisms (taxa) |
| Suggestions | queues: what is waiting for a curator's review |

The **Reset DB** button in the top right corner is shown to administrators
only. It resets the database and is not used in normal work.

**Graph.** In the left panel, **Filters › Graph** chooses which graph is
shown. Each has its node count beside it.

| Graph | What it shows | Size |
|---|---|---|
| `citation` | library papers and the citations between them, grouped into communities | 1.0k nodes, 8.5k edges |
| `sf_support` | the evidence network: stylized facts, extracted facts and papers | 20.5k nodes, 49.4k edges |
| `taxonomical` | the taxonomy tree of organisms, kingdom to species | 5.5k nodes, 5.5k edges |
| `knowledge_graph` | the integrated graph: papers, abstracts, facts, stylized facts and taxa | 28.7k nodes, 63.9k edges |
| `reproduction` | the reproduction sub-corpus, grouped into communities | 50.0k nodes |
| `chatbot` | conversations with the assistant and the knowledge base items they cited | 17.5k nodes, 26.9k edges |
| `physiological_process` | stylized facts and the taxa that exhibit them | 1.6k nodes, 9.6k edges |

The rest of the left panel:

- **Search node…** finds a node by its label.
- **Groups** lists the node and edge types of the chosen graph, with counts.
- **Display** sets node size, link width, and whether labels and particles
  moving along the links are shown.
- **Forces** (Repulsion, Link dist., Gravity) changes the layout.
- **Stats** shows the number of nodes and edges and the graph density.
- **Fit view** brings the whole graph back into view.

The **i** button in the top right corner of the graph ("What am I looking
at?") explains, for the chosen graph, how nodes are grouped, what their
position means and what the link colours mean. In the evidence network green
links support a stylized fact, red links oppose it, and blue links join a
fact to the paper it was extracted from. The layout is chosen in the same
place: **Auto**, **Computed** (stored) or **Force** (simulated in the
browser).

The **Table** button below the graph opens a table of nodes with the
columns Type, Label, Deg (number of links), Sup and Opp (supporting and
opposing links), Entity ID and Properties. The table can be narrowed by node
type and searched by label. Clicking a row opens the **node inspector** on
the right: for a paper it shows authors, year, DOI, journal, citation count,
degree, processing status and abstract. The button with the circular arrow beside it reloads the
graph data from the server.

Communities in the citation graph come from citation links. Clusters on the
Related page come from text similarity. They are two different partitions of
the same library and need not coincide.

**Ingestion.** New papers are added to the library here. Drop PDF files on
**Drag & drop files here** or choose them with **Browse files**; the
alternative is **File Explorer**, which offers folders on the server. **Start
Ingestion** starts processing. The **Ingestion Batches** table on the right
shows each batch with its progress, status and date. After new papers are
added, run the procedure in section 6.2 so that they enter the sections,
clusters and coverage.

**Database.** Shows every collection of the knowledge base with its record
count. Clicking a collection shows its first 20 records. The collections of
the multi-level index and the similarity layer are listed here too:
`sections`, `section_of`, `chunk_in_section`, `clusters`, `in_cluster`,
`similar_to`, `similarity_coverage`, `hierarchy_runs` and `similarity_runs`.
This is the quickest check that the index is in the database.

**KG Builder.** Links papers to the organisms they study. **Link Documents
(keyword)** scans paper titles for taxon names and creates suggested links.
**Resolve automatically** settles the links that need no judgement, such as
an exact match of a complete binomial. The rest is reviewed under **Review
what's left**: links are loaded as a random sample or by confidence, and each
is confirmed or rejected. The counters at the top show the total number of
links and how many are suggested and confirmed.

**Suggestions.** Shows what is waiting for a curator:

- **Pipeline review queues** — machine-generated output awaiting review:
  document–organism links, fact–stylized-fact links, extracted facts, and
  documents judged off-domain;
- **Document, Fact and Stylized Fact Suggestions** — submissions by users; a
  suggested paper carries no PDF, so it has to be added under Ingestion;
- **Expert evidence candidates** — papers that experts named while assessing
  stylized facts.

## 4. How search works

1. **Flat hybrid search** over all passages: vector search (ChromaDB), which
   searches by meaning, and keyword search (BM25 over the ArangoSearch view
   `chunks_text_search`), fused by reciprocal rank at passage level.
2. **Hierarchy** (library only): the query is also compared with section
   vectors; passages in well-matching sections are promoted
   (`section_boost`), and results are diversified to one passage per paper.
3. If the hierarchy index cannot be loaded, search stays flat and the agent
   logs the reason.

The retrieval service also returns "paper › section" with every library
passage and offers two further tools: `search_within` (search inside one
paper or one section) and `document_outline` (the sections of a paper). The
chat interface does not use them yet.

A section vector is the normalised mean of its passage vectors; document
vectors combine title and abstract with the mean of the passages; clusters
come from a Louvain partition of the document nearest-neighbour graph.

## 5. Reading the numbers

### 5.1 Similarity and coverage

- **Similarity** is the cosine between embedding vectors. It measures
  closeness of topic and wording. It is not a measure of agreement and not a
  judgement of quality: a paper that disputes a statement can be as similar
  to it as one that supports it.
- For orientation: a randomly chosen pair of library papers has a mean
  similarity of 0.49, and a pair in which one paper cites the other 0.69.
- **Weakly covered** means: no library paper has a passage above the
  calibrated similarity threshold (0.695) for that stylized fact. It is a
  pointer for a literature check, not proof that literature is missing. In
  the current run 786 of 1,236 stylized facts (63.6%) fall in this group.
- Two measures appear side by side: the "closest papers" list compares a
  stylized fact with whole-paper vectors, the coverage column with the best
  passage of each paper. The values differ for the same pair.
- **Section titles** come from headings found in the PDF text. 83% of
  library documents were split by their own headings; the rest were split
  partly or entirely by length.

### 5.2 Measured search quality

Quality was measured on 59 queries built from stylized facts. Relevance was
judged per paper by two independent language-model judges that must agree
(`knowledge-builder/eval/README.md`). Relevance is pooled, so the figures
compare configurations; they are not absolute recall.

R@k is the share of relevant papers found among the first k results. MRR is
the mean reciprocal rank of the first relevant result: 1 means the first
result is always relevant.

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

## 6. Maintenance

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

When to run what:

| Event | What to do |
|---|---|
| New papers were added to the library | procedure 6.2, then check 6.3 |
| Before any change to the database | backup 6.1 |
| After restarting the services | check 6.3 |
| Corpus, chunker, model or fusion changed | re-measure 6.4 |
| Hierarchical search causes a problem | switch it off, 6.5 |

### 6.1 Backups

```bash
$PY scripts/backup/advandeb_backup.py --profile daily --only arango:advandeb_kb --no-prune
$PY scripts/backup/advandeb_backup.py --profile weekly      # includes the vector store
```

The first command copies the knowledge base (about 6 minutes, about 3.3 GB).
The second also copies the vector store. Backups land in
`~/backups/advandeb/`, each in a directory named by its time. The systemd
timers in `scripts/systemd/` are not installed yet; until they are, run a
backup by hand before any maintenance. Details and restore drill:
`scripts/backup/README.md`.

### 6.2 After adding or re-chunking documents

New papers enter through the Knowledge Builder in the web app (setup:
`knowledge-builder/INGESTION-SETUP.md`). The section, similarity and
hierarchy layers are derived data and do not update themselves. Passages
that are not in the index are still found by flat search; they simply get
no section boost. The layers are refreshed in four steps:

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

What each step does:

| Step | What it does | What it leaves |
|---|---|---|
| 1 | splits each paper's text into sections by its headings and assigns every passage to a section | section files and a `report.md` with the shares of each splitting method |
| 2 | computes vectors of papers, passages, facts and stylized facts, nearest neighbours, clusters and the coverage table | vectors, neighbours, clusters and a `report.json` with quality indicators |
| 3 | assembles the cluster › document › section › chunk index from steps 1 and 2 | the index directory that the retrieval service loads |
| 4 | writes sections, clusters, similarity links and coverage to the database | the collections listed in section 1 |

Steps 1–3 do not change the production database and can be repeated freely.
Only step 4 writes to it, which is why it needs a fresh backup.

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

### 6.3 Checking that it works

```bash
curl -s -o /dev/null -w "%{http_code}\n" https://advandeb.com/api/health
grep "hierarchy index loaded\|RetrievalAgent initialized" logs/retrieval_agent.log | tail -2
```

The first command should print `200`. The second should show the index counts
and `hierarchical=section_boost (diversify=True)`, for example:

```
hierarchy index loaded from data/kb-index/hier-20261202-rechunked:
  {'clusters': 7, 'documents': 1216, 'sections': 28436, 'chunks': 254806}
RetrievalAgent initialized — model=all-MiniLM-L6-v2 chromadb_count=2455719
  hierarchical=section_boost (diversify=True)
```

Finally open the Related page and ask the assistant one question: the page
header should show the date of the new run, and the answer should cite its
sources.

### 6.4 Re-measuring quality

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
section 5.2; a drop in R@10 outside the reported intervals is a regression.

### 6.5 Switching the hierarchy off

Set `RETRIEVAL_HIERARCHICAL=false` in `app/backend/.env` and restart. Search
returns to flat hybrid. The collections in ArangoDB can stay; flat search
does not read them.

## 7. When something does not work

| What you see | Likely cause | What to do |
|---|---|---|
| The Related page says "Not available yet" | the similarity index is not in the database | step 4 of 6.2 |
| The Related page says "The similarity index could not be read." | the database or the web backend is unavailable | Try again; then check 6.3 |
| The search box on Related sources offers title search only | `SIMILARITY_RUN_DIR` does not hold the vectors of the run in the database | correct the setting and restart |
| "This document is not in the similarity index" | the paper was added after the index was built | procedure 6.2 |
| The retrieval log says `hierarchical=flat` or has no line about a loaded index | the hierarchy index is not loaded | check `RETRIEVAL_HIERARCHY_DIR` and restart |
| The site returns 502 after a restart | the web backend was not started after the agent stack was stopped | `sudo systemctl start advandeb-stack advandeb` |
| A script refuses to write to the database | no backup from the last 26 hours | backup 6.1, then repeat |
| Step 3 of 6.2 stops on non-unit vectors | step 2 ran on a GPU that returns zeros | repeat step 2 with `--device cuda:0` |

## 8. Upgrading

| Change | What it requires |
|---|---|
| New embedding model | Rebuild the vector store (`repair_corpus.py build-store`, about 2 h for the current corpus, then `swap` with services stopped), then all of 6.2, then 6.4. Vectors of different models cannot be mixed. |
| New chunker or chunk size | `repair_corpus.py rechunk-library`, then as above. |
| More clusters or another resolution | `build_similarity_index.py build --cluster-k … --cluster-resolution …`, then steps 3–4 of 6.2. |
| Other retrieval mode | `RETRIEVAL_HIERARCHY_MODE` (`section_boost`, `hier_rrf`, `doc_first`, `topdown`, `flat`) and `RETRIEVAL_HIERARCHY_DIVERSIFY`; measure with 6.4 before keeping it. |
| New evaluation queries | `eval_retrieval.py build-queries`; a second, independent query set is the most useful addition, because the current one has been used to choose the production configuration. |

The full migration procedure for the vector store, with rollback, is in
`knowledge-builder/scripts/RETRIEVAL-MIGRATION.md`.

## 9. Known limits

- **Sections are not visible in the chat.** Sections affect ranking, but the
  assistant cites sources by number and paper title, without the section
  name. `search_within` and `document_outline` exist in the retrieval
  service but are not offered to the assistant in the chat.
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
