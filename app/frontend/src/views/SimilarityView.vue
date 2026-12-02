<template>
  <div class="similarity-view">
    <header class="page-header">
      <div class="header-left">
        <h1>Related sources</h1>
        <span class="subtitle">Similar documents, topic clusters and weakly covered stylized facts</span>
      </div>
      <span v-if="status?.built && status.run" class="run-info" data-test="run-info">
        {{ status.run.counts.document?.toLocaleString() ?? '—' }} documents ·
        {{ status.run.counts.stylized_fact?.toLocaleString() ?? '—' }} stylized facts ·
        computed {{ formatDate(status.run.created_at) }}
      </span>
    </header>

    <div v-if="loadingStatus" class="state-msg">Loading…</div>

    <div v-else-if="statusError" class="notice notice-error" role="alert" data-test="status-error">
      <strong>The similarity index could not be read.</strong>
      <span>{{ statusError }}</span>
      <button type="button" class="link-btn" @click="loadStatus">Try again</button>
    </div>

    <div v-else-if="!status?.built" class="notice" role="status" data-test="not-built">
      <strong>Not available yet</strong>
      <span>{{ status?.message || 'The similarity index has not been built for this knowledge base yet.' }}</span>
      <span class="notice-hint">
        Related sources, clusters and coverage gaps appear here once a curator has computed and published the index.
      </span>
    </div>

    <template v-else>
      <details class="caveats" data-test="caveats">
        <summary>How to read these numbers</summary>
        <ul>
          <li>
            Scores are {{ status.run?.metric }} similarities of text embeddings
            (<code>{{ status.run?.model }}</code>), between 0 and 1.
          </li>
          <li v-for="c in status.caveats" :key="c">{{ c }}</li>
        </ul>
      </details>

      <div class="tab-bar">
        <button
          v-for="t in TABS"
          :key="t.key"
          type="button"
          :class="['tab-btn', { active: activeTab === t.key }]"
          :aria-pressed="activeTab === t.key"
          @click="setTab(t.key)"
        >
          {{ t.label }}
        </button>
      </div>

      <!-- ── Clusters ─────────────────────────────────────────────── -->
      <section v-if="activeTab === 'clusters'" class="tab-panel" aria-label="Clusters">
        <div class="filters-bar">
          <select v-model="clusterLevel" class="filter-select" aria-label="Cluster what" @change="loadClusters">
            <option value="document">Documents</option>
            <option value="stylized_fact">Stylized facts</option>
          </select>
          <span class="hint">
            Groups of mutually similar {{ clusterLevel === 'document' ? 'documents' : 'stylized facts' }}.
            Names are the most distinctive terms of each group, chosen automatically.
          </span>
        </div>

        <div v-if="clusters.loading" class="state-msg">Loading…</div>
        <div v-else-if="clusters.items.length === 0" class="state-msg empty">No clusters.</div>
        <ul v-else class="cluster-grid">
          <li v-for="c in clusters.items" :key="c.cluster">
            <button
              type="button"
              :class="['cluster-card', { active: selectedCluster?.cluster === c.cluster }]"
              :aria-pressed="selectedCluster?.cluster === c.cluster"
              @click="selectCluster(c)"
            >
              <span class="cluster-title">{{ c.title }}</span>
              <span class="cluster-size">{{ c.size.toLocaleString() }}
                {{ clusterLevel === 'document' ? 'documents' : 'stylized facts' }}</span>
              <span v-if="c.label.length" class="term-row">
                <span v-for="term in c.label.slice(0, 6)" :key="term" class="tag-chip">{{ term }}</span>
              </span>
              <span v-for="m in c.central_members.slice(0, 2)" :key="m.id" class="cluster-example clamp-2">
                {{ m.title || m.id }}
              </span>
            </button>
          </li>
        </ul>

        <div v-if="selectedCluster" class="members" data-test="members">
          <div class="filters-bar">
            <h2 class="section-title">{{ selectedCluster.title }}</h2>
            <div class="search-wrap">
              <input
                v-model="members.search" type="search" class="search-input plain"
                placeholder="Filter members…" aria-label="Filter cluster members" @input="debouncedMembers"
              />
            </div>
            <span class="count-badge">{{ members.total.toLocaleString() }} member{{ members.total !== 1 ? 's' : '' }}</span>
          </div>
          <div v-if="members.loading" class="state-msg">Loading…</div>
          <div v-else-if="members.items.length === 0" class="state-msg empty">No members match.</div>
          <div v-else v-scroll-region="'Cluster members'" class="table-wrap">
            <table class="sim-table">
              <tbody>
                <tr v-for="m in members.items" :key="m.id">
                  <template v-if="clusterLevel === 'document'">
                    <td>
                      <div class="doc-title">{{ m.title || m.id }}</div>
                      <div class="text-muted">{{ formatReference(m) }}</div>
                    </td>
                    <td class="col-action">
                      <button type="button" class="link-btn" @click="openDocument(m.id)">Related sources</button>
                    </td>
                  </template>
                  <template v-else>
                    <td class="col-num text-muted">{{ m.sf_number }}</td>
                    <td>{{ m.statement }}</td>
                    <td class="col-cat"><span class="cat-chip">{{ formatCategory(m.category) }}</span></td>
                  </template>
                </tr>
              </tbody>
            </table>
          </div>
          <PagerBar :skip="members.skip" :limit="PAGE" :total="members.total" label="Cluster members" @go="membersGo" />
        </div>
      </section>

      <!-- ── Related sources ──────────────────────────────────────── -->
      <section v-if="activeTab === 'related'" class="tab-panel" aria-label="Related sources">
        <div class="filters-bar">
          <div class="search-wrap">
            <svg class="search-icon" aria-hidden="true" xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>
            <input
              v-model="finder.query" type="search" class="search-input"
              :placeholder="status.free_text_search ? 'Find a document by title, or describe a topic…' : 'Find a document by title…'"
              aria-label="Find a document" @input="debouncedFind"
            />
          </div>
        </div>

        <div v-if="finder.query.trim()" class="finder-results" data-test="finder">
          <div v-if="finder.loading" class="state-msg small">Searching…</div>
          <template v-else>
            <div v-if="finder.byTitle.length" class="finder-group">
              <h3 class="group-title">Title matches</h3>
              <ul class="pick-list">
                <li v-for="d in finder.byTitle" :key="d.id">
                  <button type="button" class="pick" @click="openDocument(d.id)">
                    <span class="doc-title">{{ d.title || d.id }}</span>
                    <span class="text-muted">{{ formatReference(d) }}</span>
                  </button>
                </li>
              </ul>
            </div>
            <div v-if="finder.byMeaning.length" class="finder-group">
              <h3 class="group-title">Closest by topic</h3>
              <ul class="pick-list">
                <li v-for="d in finder.byMeaning" :key="d.id">
                  <button type="button" class="pick" @click="openDocument(d.id)">
                    <span class="doc-title">{{ d.title || d.id }}</span>
                    <span class="text-muted">{{ formatReference(d) }}</span>
                    <ScoreBar :score="d.score" />
                  </button>
                </li>
              </ul>
            </div>
            <div v-if="!finder.byTitle.length && !finder.byMeaning.length" class="state-msg small empty">
              No document found.
            </div>
          </template>
        </div>

        <div v-if="related.loading" class="state-msg">Loading…</div>
        <div v-else-if="related.missing" class="state-msg empty" data-test="related-missing">
          This document is not in the similarity index (it may have been added after the index was computed).
        </div>
        <div v-else-if="related.data?.document" class="related" data-test="related">
          <div class="anchor-doc">
            <span class="anchor-label">Sources related to</span>
            <h2 class="section-title">{{ related.data.document.title || related.data.document.id }}</h2>
            <span class="text-muted">{{ formatReference(related.data.document) }}</span>
            <span v-if="related.data.document.cluster_title" class="cat-chip">
              {{ related.data.document.cluster_title }}
            </span>
          </div>

          <div v-scroll-region="'Related documents'" class="table-wrap">
            <table class="sim-table">
              <thead>
                <tr>
                  <th class="col-num">#</th>
                  <th>Document</th>
                  <th class="col-cluster">Cluster</th>
                  <th class="col-score">Similarity</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="d in related.data.items" :key="d.id">
                  <td class="col-num text-muted">{{ d.rank }}</td>
                  <td>
                    <button type="button" class="title-btn" :title="'Show sources related to this document'" @click="openDocument(d.id)">
                      {{ d.title || d.id }}
                    </button>
                    <div class="text-muted">{{ formatReference(d) }}</div>
                  </td>
                  <td class="col-cluster">
                    <span :class="['tag-chip', { same: d.same_cluster }]">{{ d.cluster_title || '—' }}</span>
                  </td>
                  <td class="col-score"><ScoreBar :score="d.score" /></td>
                </tr>
              </tbody>
            </table>
          </div>
          <p class="hint">{{ related.data.score_note }}</p>

          <div v-if="related.data.stylized_facts?.length" class="nearby-facts">
            <h3 class="group-title">Nearest stylized facts</h3>
            <ul class="plain-list">
              <li v-for="f in related.data.stylized_facts" :key="f.id">
                <span class="text-muted">SF{{ f.sf_number }}</span>
                <span class="grow">{{ f.statement }}</span>
                <ScoreBar :score="f.score" />
              </li>
            </ul>
          </div>
        </div>
        <div v-else-if="!finder.query.trim()" class="state-msg empty">
          Search for a document above, or pick one from a cluster, to see the sources closest to it.
        </div>
      </section>

      <!-- ── Coverage gaps ────────────────────────────────────────── -->
      <section v-if="activeTab === 'gaps'" class="tab-panel" aria-label="Coverage gaps">
        <p v-if="status.run?.coverage" class="summary" data-test="coverage-summary">
          <strong>{{ status.run.coverage.without_document_above_threshold.toLocaleString() }}</strong>
          of {{ status.run.coverage.stylized_facts.toLocaleString() }} stylized facts
          ({{ percent(status.run.coverage.share_without_document) }}) have no library document with a passage at or
          above similarity {{ formatThreshold(status.run.doc_threshold) }}.
          That is a lead for curation, not a verified absence of literature.
        </p>

        <div v-if="!status.coverage_available" class="state-msg empty">
          The coverage table has not been published with the current index.
        </div>
        <template v-else>
          <details v-if="categories.length" class="categories" data-test="categories">
            <summary>Coverage by category</summary>
            <div v-scroll-region="'Coverage by category'" class="table-wrap short">
              <table class="sim-table">
                <thead>
                  <tr>
                    <th>Category</th>
                    <th class="col-n">Stylized facts</th>
                    <th class="col-n">Without a document</th>
                    <th class="col-n">Median similar facts</th>
                    <th class="col-n">sf_support edges</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="c in categories" :key="c.category">
                    <td>
                      <button type="button" class="title-btn" @click="filterCategory(c.category)">
                        {{ formatCategory(c.category) }}
                      </button>
                    </td>
                    <td class="col-n">{{ c.n_sf }}</td>
                    <td class="col-n">{{ percent(c.share_sf_without_docs) }}</td>
                    <td class="col-n">{{ c.median_n_similar_facts }}</td>
                    <td class="col-n">{{ c.total_support.toLocaleString() }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </details>

          <div class="filters-bar">
            <div class="search-wrap">
              <svg class="search-icon" aria-hidden="true" xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>
              <input
                v-model="gaps.search" type="search" class="search-input" placeholder="Search statements…"
                aria-label="Search weakly covered stylized facts" @input="debouncedGaps"
              />
            </div>
            <select v-model="gaps.category" class="filter-select" aria-label="Category" @change="gapsReset">
              <option value="">All categories</option>
              <option v-for="c in categories" :key="c.category" :value="c.category">{{ formatCategory(c.category) }}</option>
            </select>
            <select v-model.number="gaps.maxDocs" class="filter-select" aria-label="How many documents count as weak" @change="gapsReset">
              <option :value="0">No document above threshold</option>
              <option :value="2">At most 2 documents</option>
              <option :value="100000">All stylized facts, weakest first</option>
            </select>
            <span class="count-badge">{{ gaps.total.toLocaleString() }} stylized fact{{ gaps.total !== 1 ? 's' : '' }}</span>
          </div>

          <div v-if="gaps.loading" class="state-msg">Loading…</div>
          <div v-else-if="gaps.items.length === 0" class="state-msg empty">Nothing matches.</div>
          <div v-else v-scroll-region="'Coverage gaps'" class="table-wrap">
            <table class="sim-table">
              <thead>
                <tr>
                  <th class="col-num">SF</th>
                  <th>Statement</th>
                  <th class="col-n" :title="`Library documents with a passage at or above similarity ${formatThreshold(status.run?.doc_threshold)}`">Documents</th>
                  <th class="col-score" title="Similarity of the closest library document's best passage">Closest document</th>
                  <th class="col-n" :title="`Extracted facts at or above similarity ${formatThreshold(status.run?.fact_threshold)}`">Similar facts</th>
                  <th class="col-n" title="Curated support edges in the knowledge graph">Support edges</th>
                </tr>
              </thead>
              <tbody>
                <template v-for="g in gaps.items" :key="g.sf_id">
                  <tr :class="['gap-row', { expanded: gaps.expandedId === g.sf_id }]">
                    <td class="col-num text-muted">{{ g.sf_number }}</td>
                    <td>
                      <button
                        type="button" class="row-toggle" :aria-expanded="gaps.expandedId === g.sf_id"
                        @click="toggleGap(g)"
                      >
                        {{ g.statement }}
                      </button>
                      <div><span class="cat-chip">{{ formatCategory(g.category) }}</span></div>
                    </td>
                    <td class="col-n"><span :class="['count-pill', { zero: g.n_docs === 0 }]">{{ g.n_docs }}</span></td>
                    <td class="col-score">
                      <ScoreBar :score="g.best_doc_sim" :threshold="status.run?.doc_threshold" />
                      <div v-if="g.best_doc_title" class="text-muted clamp-2">{{ g.best_doc_title }}</div>
                    </td>
                    <td class="col-n">{{ g.n_similar_facts.toLocaleString() }}</td>
                    <td class="col-n">{{ g.n_support.toLocaleString() }}</td>
                  </tr>
                  <tr v-if="gaps.expandedId === g.sf_id" class="expanded-row">
                    <td colspan="6">
                      <div class="expanded-content">
                        <div v-if="detail.loading" class="text-muted">Loading…</div>
                        <template v-else-if="detail.data">
                          <h3 class="group-title">Closest documents</h3>
                          <ul class="plain-list">
                            <li v-for="d in detail.data.items" :key="d.id">
                              <button type="button" class="title-btn grow" @click="openDocument(d.id)">{{ d.title || d.id }}</button>
                              <ScoreBar :score="d.score" />
                            </li>
                          </ul>
                          <template v-if="detail.data.facts?.length">
                            <h3 class="group-title">Closest extracted facts</h3>
                            <ul class="plain-list">
                              <li v-for="f in detail.data.facts" :key="f.id">
                                <span class="grow">{{ f.text }}
                                  <span v-if="f.document_title" class="text-muted">— {{ f.document_title }}</span>
                                </span>
                                <ScoreBar :score="f.score" :threshold="status.run?.fact_threshold" />
                              </li>
                            </ul>
                          </template>
                          <p class="hint">{{ detail.data.score_note }}</p>
                        </template>
                        <div v-else class="text-muted">No detail available.</div>
                      </div>
                    </td>
                  </tr>
                </template>
              </tbody>
            </table>
          </div>
          <PagerBar :skip="gaps.skip" :limit="PAGE" :total="gaps.total" label="Coverage gaps" @go="gapsGo" />
        </template>
      </section>
    </template>
  </div>
</template>

<script setup lang="ts">
import { defineComponent, h, onMounted, reactive, ref, watch, type PropType } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { vScrollRegion } from '@/directives/scrollRegion'
import {
  fetchClusterMembers, fetchClusters, fetchCoverageCategories, fetchCoverageGaps, fetchElements,
  fetchRelatedDocuments, fetchRelatedForStylizedFact, fetchSimilarityStatus, formatCategory, formatReference,
  formatScore, searchSimilar,
  type CoverageCategory, type CoverageRow, type RelatedDocuments, type RelatedForStylizedFact, type ScoredElement,
  type SimilarityCluster, type SimilarityElement, type SimilarityLevel, type SimilarityStatus,
} from '@/utils/similarityApi'

type TabKey = 'clusters' | 'related' | 'gaps'
const TABS: { key: TabKey; label: string }[] = [
  { key: 'clusters', label: 'Clusters' },
  { key: 'related', label: 'Related sources' },
  { key: 'gaps', label: 'Coverage gaps' },
]
const PAGE = 25

const route = useRoute()
const router = useRouter()

// A similarity as a number and a bar; the tick marks the threshold it is read against.
const ScoreBar = defineComponent({
  name: 'ScoreBar',
  props: {
    score: { type: Number as PropType<number | null | undefined>, default: null },
    threshold: { type: Number as PropType<number | null | undefined>, default: null },
  },
  setup(props) {
    return () => {
      const known = typeof props.score === 'number' && Number.isFinite(props.score)
      const width = known ? Math.max(0, Math.min(1, props.score as number)) * 100 : 0
      return h('span', { class: 'score' }, [
        h('span', { class: 'score-value' }, formatScore(props.score)),
        h('span', { class: 'score-track', 'aria-hidden': 'true' }, [
          h('span', { class: 'score-fill', style: { width: `${width}%` } }),
          typeof props.threshold === 'number'
            ? h('span', { class: 'score-tick', style: { left: `${props.threshold * 100}%` } })
            : null,
        ]),
      ])
    }
  },
})

const PagerBar = defineComponent({
  name: 'PagerBar',
  props: {
    skip: { type: Number, required: true },
    limit: { type: Number, required: true },
    total: { type: Number, required: true },
    label: { type: String, required: true },
  },
  emits: ['go'],
  setup(props, { emit }) {
    return () => props.total <= props.limit ? null : h('div', { class: 'pagination-bar' }, [
      h('button', {
        type: 'button', class: 'page-btn', disabled: props.skip <= 0,
        'aria-label': `${props.label}: previous page`, onClick: () => emit('go', Math.max(0, props.skip - props.limit)),
      }, '‹ Previous'),
      h('span', { class: 'page-range' },
        `${(props.skip + 1).toLocaleString()}–${Math.min(props.skip + props.limit, props.total).toLocaleString()} of ${props.total.toLocaleString()}`),
      h('button', {
        type: 'button', class: 'page-btn', disabled: props.skip + props.limit >= props.total,
        'aria-label': `${props.label}: next page`, onClick: () => emit('go', props.skip + props.limit),
      }, 'Next ›'),
    ])
  },
})

// ── Status ────────────────────────────────────────────────────────────────

const status = ref<SimilarityStatus | null>(null)
const loadingStatus = ref(true)
const statusError = ref('')

function initialTab(): TabKey {
  const wanted = String(route.query.tab ?? '')
  if (route.query.doc) return 'related'
  return (TABS.find(t => t.key === wanted)?.key) ?? 'clusters'
}
const activeTab = ref<TabKey>(initialTab())

async function loadStatus() {
  loadingStatus.value = true
  statusError.value = ''
  try {
    status.value = await fetchSimilarityStatus()
  } catch (e) {
    status.value = null
    statusError.value = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail
      || 'Please try again in a moment.'
  } finally {
    loadingStatus.value = false
  }
  if (status.value?.built) await enterTab(activeTab.value)
}

function setTab(tab: TabKey) {
  activeTab.value = tab
  void router.replace({ query: { ...route.query, tab } })
  void enterTab(tab)
}

async function enterTab(tab: TabKey) {
  if (tab === 'clusters' && !clusters.loaded) await loadClusters()
  if (tab === 'related' && route.query.doc && related.data?.document?.id !== route.query.doc) {
    await loadRelated(String(route.query.doc))
  }
  if (tab === 'gaps' && !gaps.loaded) {
    await Promise.all([loadCategories(), loadGaps()])
  }
}

function debounce(fn: () => void, ms = 300) {
  let timer: ReturnType<typeof setTimeout> | undefined
  return () => {
    clearTimeout(timer)
    timer = setTimeout(fn, ms)
  }
}

// ── Clusters ──────────────────────────────────────────────────────────────

const clusterLevel = ref<SimilarityLevel>('document')
const clusters = reactive({ items: [] as SimilarityCluster[], loading: false, loaded: false })
const selectedCluster = ref<SimilarityCluster | null>(null)
const members = reactive({ items: [] as SimilarityElement[], total: 0, skip: 0, search: '', loading: false })

async function loadClusters() {
  clusters.loading = true
  selectedCluster.value = null
  try {
    clusters.items = (await fetchClusters(clusterLevel.value)).items
    clusters.loaded = true
  } catch {
    clusters.items = []
  } finally {
    clusters.loading = false
  }
}

function selectCluster(c: SimilarityCluster) {
  selectedCluster.value = c
  members.search = ''
  void membersGo(0)
}

let membersRequest = 0
async function membersGo(skip: number) {
  const c = selectedCluster.value
  if (!c) return
  const request = ++membersRequest
  members.loading = true
  members.skip = skip
  try {
    const page = await fetchClusterMembers(clusterLevel.value, c.cluster, { search: members.search, skip, limit: PAGE })
    if (request !== membersRequest) return
    members.items = page.items
    members.total = page.total
  } catch {
    if (request === membersRequest) { members.items = []; members.total = 0 }
  } finally {
    if (request === membersRequest) members.loading = false
  }
}
const debouncedMembers = debounce(() => void membersGo(0))

// ── Related sources ───────────────────────────────────────────────────────

const finder = reactive({
  query: '', loading: false, byTitle: [] as SimilarityElement[], byMeaning: [] as ScoredElement[],
})
const related = reactive({ data: null as RelatedDocuments | null, loading: false, missing: false })

let findRequest = 0
async function find() {
  const query = finder.query.trim()
  const request = ++findRequest
  if (!query) { finder.byTitle = []; finder.byMeaning = []; return }
  finder.loading = true
  try {
    const [titles, meaning] = await Promise.all([
      fetchElements('document', { search: query, limit: 8 }),
      status.value?.free_text_search && query.length >= 4
        ? searchSimilar(query, 'document', 8).catch(() => null)
        : Promise.resolve(null),
    ])
    if (request !== findRequest) return
    finder.byTitle = titles.items
    const titled = new Set(titles.items.map(d => d.id))
    finder.byMeaning = (meaning?.items ?? []).filter(d => !titled.has(d.id))
  } catch {
    if (request === findRequest) { finder.byTitle = []; finder.byMeaning = [] }
  } finally {
    if (request === findRequest) finder.loading = false
  }
}
const debouncedFind = debounce(() => void find())

let relatedRequest = 0
async function loadRelated(docId: string) {
  const request = ++relatedRequest
  related.loading = true
  related.missing = false
  try {
    const data = await fetchRelatedDocuments(docId, 10)
    if (request !== relatedRequest) return
    related.data = data
  } catch (e) {
    if (request !== relatedRequest) return
    related.data = null
    related.missing = (e as { response?: { status?: number } })?.response?.status === 404
  } finally {
    if (request === relatedRequest) related.loading = false
  }
}

function openDocument(docId: string) {
  activeTab.value = 'related'
  finder.query = ''
  finder.byTitle = []
  finder.byMeaning = []
  void router.replace({ query: { tab: 'related', doc: docId } })
  void loadRelated(docId)
}

// ── Coverage gaps ─────────────────────────────────────────────────────────

const categories = ref<CoverageCategory[]>([])
const gaps = reactive({
  items: [] as CoverageRow[], total: 0, skip: 0, search: '', category: '', maxDocs: 0,
  loading: false, loaded: false, expandedId: null as string | null,
})
const detail = reactive({ data: null as RelatedForStylizedFact | null, loading: false })

async function loadCategories() {
  try {
    categories.value = (await fetchCoverageCategories()).items
  } catch {
    categories.value = []
  }
}

let gapsRequest = 0
async function loadGaps() {
  const request = ++gapsRequest
  gaps.loading = true
  gaps.expandedId = null
  try {
    const page = await fetchCoverageGaps({
      max_docs: gaps.maxDocs, category: gaps.category, search: gaps.search.trim(), skip: gaps.skip, limit: PAGE,
    })
    if (request !== gapsRequest) return
    gaps.items = page.items
    gaps.total = page.total
    gaps.loaded = true
  } catch {
    if (request === gapsRequest) { gaps.items = []; gaps.total = 0 }
  } finally {
    if (request === gapsRequest) gaps.loading = false
  }
}
function gapsReset() { gaps.skip = 0; void loadGaps() }
function gapsGo(skip: number) { gaps.skip = skip; void loadGaps() }
const debouncedGaps = debounce(gapsReset)
function filterCategory(category: string) { gaps.category = category; gapsReset() }

let detailRequest = 0
async function toggleGap(g: CoverageRow) {
  if (gaps.expandedId === g.sf_id) { gaps.expandedId = null; return }
  gaps.expandedId = g.sf_id
  const request = ++detailRequest
  detail.loading = true
  detail.data = null
  try {
    const data = await fetchRelatedForStylizedFact(g.sf_id, 5)
    if (request === detailRequest) detail.data = data
  } catch {
    if (request === detailRequest) detail.data = null
  } finally {
    if (request === detailRequest) detail.loading = false
  }
}

// ── Formatting ────────────────────────────────────────────────────────────

function percent(share: number | null | undefined): string {
  return typeof share === 'number' ? `${(share * 100).toFixed(1).replace(/\.0$/, '')}%` : '—'
}

/** A threshold as it was set (0.695), not rounded into another number (0.69). */
function formatThreshold(value: number | null | undefined): string {
  return typeof value === 'number' && Number.isFinite(value) ? String(Number(value.toFixed(3))) : '—'
}

function formatDate(iso: string | null | undefined): string {
  if (!iso) return '—'
  const date = new Date(iso)
  return Number.isNaN(date.getTime()) ? '—' : date.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' })
}

// A link to ?doc=… opened while the page is already showing (the chat, a bookmark).
watch(() => route.query.doc, (doc) => {
  if (doc && status.value?.built && related.data?.document?.id !== doc) {
    activeTab.value = 'related'
    void loadRelated(String(doc))
  }
})

onMounted(loadStatus)
</script>

<style scoped>
.similarity-view {
  padding: 1.5rem 2rem;
  display: flex;
  flex-direction: column;
  gap: 0.9rem;
  height: 100%;
  min-height: 0;
  overflow-y: auto;
}

.page-header { display: flex; align-items: flex-start; justify-content: space-between; gap: 1rem; flex-shrink: 0; }
.header-left { display: flex; flex-direction: column; gap: 0.1rem; }
.page-header h1 { font-size: 1.4rem; font-weight: 700; color: #111827; line-height: 1.2; }
.subtitle { font-size: 0.8rem; color: #6b7280; }
.run-info { font-size: 0.75rem; color: #6b7280; text-align: right; }

.notice {
  display: flex; flex-direction: column; gap: 0.35rem;
  border: 1px solid #e5e7eb; background: #f9fafb; border-radius: 8px;
  padding: 1.25rem 1.5rem; color: #374151; font-size: 0.9rem; max-width: 46rem;
}
.notice strong { color: #111827; }
.notice-hint { color: #6b7280; font-size: 0.82rem; }
.notice-error { border-color: #fecaca; background: #fef2f2; }

.caveats, .categories { font-size: 0.82rem; color: #4b5563; flex-shrink: 0; }
.caveats summary, .categories summary { cursor: pointer; color: #2563eb; width: fit-content; }
.caveats ul { margin: 0.4rem 0 0 1.1rem; display: flex; flex-direction: column; gap: 0.25rem; max-width: 60rem; }
.caveats code { font-size: 0.78rem; background: #f3f4f6; padding: 0 0.25rem; border-radius: 3px; }
.categories .table-wrap { margin-top: 0.5rem; }

.tab-bar { display: flex; gap: 0.25rem; border-bottom: 1px solid #e5e7eb; flex-shrink: 0; }
.tab-btn {
  background: none; border: none; border-bottom: 2px solid transparent;
  padding: 0.5rem 1rem; font-size: 0.875rem; color: #6b7280; cursor: pointer;
  transition: color 0.15s, border-color 0.15s; margin-bottom: -1px;
}
.tab-btn:hover { color: #374151; }
.tab-btn.active { color: #2563eb; border-bottom-color: #2563eb; font-weight: 600; }

.tab-panel { display: flex; flex-direction: column; gap: 0.9rem; min-height: 0; }

.filters-bar { display: flex; align-items: center; gap: 0.6rem; flex-wrap: wrap; }
.search-wrap { position: relative; flex: 1; min-width: 200px; }
.search-icon { position: absolute; left: 0.6rem; top: 50%; transform: translateY(-50%); color: #9ca3af; pointer-events: none; }
.search-input {
  width: 100%; border: 1px solid #d1d5db; border-radius: 6px;
  padding: 0.4rem 0.75rem 0.4rem 2rem; font-size: 0.875rem; outline: none;
}
.search-input.plain { padding-left: 0.75rem; }
.search-input:focus { border-color: #3b82f6; }
.filter-select {
  border: 1px solid #d1d5db; border-radius: 6px; padding: 0.4rem 0.5rem;
  font-size: 0.82rem; background: white; cursor: pointer; outline: none; max-width: 100%;
}
.filter-select:focus { border-color: #3b82f6; }
.count-badge { font-size: 0.78rem; color: #6b7280; white-space: nowrap; margin-left: auto; }
.hint { font-size: 0.78rem; color: #6b7280; margin: 0; }
.summary { font-size: 0.9rem; color: #374151; margin: 0; max-width: 60rem; line-height: 1.5; }

.state-msg { text-align: center; padding: 3rem; color: #6b7280; font-size: 0.9rem; }
.state-msg.small { padding: 1rem; }

/* Clusters */
.cluster-grid {
  list-style: none; margin: 0; padding: 0;
  display: grid; grid-template-columns: repeat(auto-fill, minmax(250px, 1fr)); gap: 0.75rem;
}
.cluster-card {
  width: 100%; height: 100%; text-align: left; cursor: pointer;
  display: flex; flex-direction: column; gap: 0.35rem;
  background: white; border: 1px solid #e5e7eb; border-radius: 8px; padding: 0.85rem 1rem;
  font: inherit; color: inherit; transition: border-color 0.15s, box-shadow 0.15s;
}
.cluster-card:hover { border-color: #93c5fd; }
.cluster-card.active { border-color: #2563eb; box-shadow: 0 0 0 1px #2563eb; }
.cluster-title { font-weight: 600; color: #111827; font-size: 0.95rem; }
.cluster-size { font-size: 0.78rem; color: #6b7280; }
.term-row { display: flex; flex-wrap: wrap; gap: 0.2rem; }
.cluster-example { font-size: 0.78rem; color: #4b5563; }

.members, .related { display: flex; flex-direction: column; gap: 0.6rem; }
.section-title { font-size: 1.02rem; font-weight: 600; color: #111827; margin: 0; }
.group-title {
  font-size: 0.72rem; font-weight: 600; text-transform: uppercase; letter-spacing: 0.04em; color: #6b7280;
  margin: 0.2rem 0;
}

/* Tables */
.table-wrap { border: 1px solid #e5e7eb; border-radius: 8px; overflow: auto; max-height: 62vh; }
.table-wrap.short { max-height: 40vh; }
.sim-table { width: 100%; border-collapse: collapse; font-size: 0.85rem; }
.sim-table thead th {
  position: sticky; top: 0; background: #f9fafb; padding: 0.5rem 0.75rem; text-align: left;
  font-size: 0.72rem; font-weight: 600; text-transform: uppercase; letter-spacing: 0.04em; color: #6b7280;
  border-bottom: 1px solid #e5e7eb; white-space: nowrap; z-index: 1;
}
.sim-table td { padding: 0.55rem 0.75rem; border-bottom: 1px solid #f3f4f6; vertical-align: top; }
.sim-table tbody tr:hover { background: #f9fafb; }
.sim-table thead th.col-num, .sim-table td.col-num { width: 48px; text-align: right; }
.sim-table thead th.col-n, .sim-table td.col-n { width: 110px; text-align: right; white-space: nowrap; }
.col-score { width: 190px; }
.col-cluster { width: 230px; }
.col-cat { width: 220px; }
.col-action { width: 130px; text-align: right; white-space: nowrap; }
.gap-row.expanded { background: #eff6ff; }
.expanded-row td { background: #f8faff; border-bottom: 1px solid #dbeafe; padding: 0; }
.expanded-content { padding: 0.65rem 1rem 0.75rem 3.5rem; display: flex; flex-direction: column; gap: 0.35rem; }

.doc-title { color: #111827; }
.text-muted { color: #6b7280; font-size: 0.78rem; }
.clamp-2 { display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.grow { flex: 1; min-width: 0; }

.title-btn, .row-toggle, .link-btn {
  background: none; border: none; padding: 0; font: inherit; text-align: left; cursor: pointer;
}
.title-btn, .row-toggle { color: #111827; }
.title-btn:hover, .row-toggle:hover { color: #2563eb; text-decoration: underline; }
.link-btn { color: #2563eb; font-size: 0.8rem; }
.link-btn:hover { text-decoration: underline; }
.title-btn:focus-visible, .row-toggle:focus-visible, .link-btn:focus-visible, .pick:focus-visible,
.cluster-card:focus-visible, .tab-btn:focus-visible { outline: 2px solid #2563eb; outline-offset: 2px; }

.cat-chip {
  display: inline-block; font-size: 0.7rem; background: #e0e7ff; color: #3730a3;
  border-radius: 4px; padding: 0.1rem 0.4rem;
}
.tag-chip {
  display: inline-block; font-size: 0.68rem; background: #f3f4f6; color: #4b5563;
  border-radius: 4px; padding: 0.1rem 0.35rem;
}
.tag-chip.same { background: #d1fae5; color: #065f46; }
.count-pill { display: inline-block; min-width: 1.6rem; text-align: center; border-radius: 4px; padding: 0.05rem 0.35rem; }
.count-pill.zero { background: #fef3c7; color: #92400e; font-weight: 600; }

/* Finder */
.finder-results { border: 1px solid #e5e7eb; border-radius: 8px; padding: 0.5rem 0.75rem; display: flex; flex-direction: column; gap: 0.4rem; }
.pick-list, .plain-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; }
.pick {
  width: 100%; display: flex; align-items: baseline; gap: 0.6rem; flex-wrap: wrap;
  background: none; border: none; border-radius: 5px; padding: 0.35rem 0.4rem;
  font: inherit; font-size: 0.85rem; text-align: left; cursor: pointer;
}
.pick:hover { background: #eff6ff; }
.pick .score { margin-left: auto; }
.plain-list li {
  display: flex; align-items: baseline; gap: 0.6rem; padding: 0.3rem 0; font-size: 0.85rem;
  border-bottom: 1px solid #f3f4f6;
}
.plain-list li:last-child { border-bottom: none; }

.anchor-doc { display: flex; flex-direction: column; gap: 0.2rem; align-items: flex-start; }
.anchor-label { font-size: 0.72rem; text-transform: uppercase; letter-spacing: 0.04em; color: #6b7280; }

/* Score */
:deep(.score) { display: inline-flex; align-items: center; gap: 0.45rem; white-space: nowrap; }
:deep(.score-value) { font-variant-numeric: tabular-nums; font-size: 0.82rem; color: #111827; min-width: 2.2rem; }
:deep(.score-track) {
  position: relative; display: inline-block; width: 90px; height: 6px; border-radius: 3px; background: #e5e7eb;
}
:deep(.score-fill) { position: absolute; left: 0; top: 0; bottom: 0; border-radius: 3px; background: #2563eb; }
:deep(.score-tick) { position: absolute; top: -3px; bottom: -3px; width: 2px; background: #92400e; }

/* Pagination */
:deep(.pagination-bar) { display: flex; align-items: center; justify-content: center; gap: 0.75rem; padding: 0.2rem; }
:deep(.page-btn) {
  background: white; border: 1px solid #d1d5db; border-radius: 5px; padding: 0.3rem 0.7rem;
  font-size: 0.8rem; cursor: pointer; color: #374151;
}
:deep(.page-btn:disabled) { opacity: 0.45; cursor: default; }
:deep(.page-range) { font-size: 0.78rem; color: #6b7280; }

@media (max-width: 720px) {
  .similarity-view { padding: 1rem; }
  .page-header { flex-direction: column; }
  .run-info { text-align: left; }
  .col-cluster { display: none; }
  .expanded-content { padding-left: 1rem; }
  :deep(.score-track) { width: 50px; }
}

@media (pointer: coarse) {
  .tab-btn, .filter-select, .search-input, :deep(.page-btn), .pick { min-height: var(--app-touch); }
}
</style>
