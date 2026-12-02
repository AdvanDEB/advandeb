import api from '@/utils/api'

/**
 * The similarity layer of the knowledge base (/api/kb/similarity,
 * app/backend/app/api/routes/kb/similarity.py): related sources, clusters and
 * coverage gaps.
 *
 * Read-only. Every response carries `built`; when no similarity run has been
 * persisted it is false, with a `message` and empty `items` — a state of the
 * deployment the page shows, not a failure.
 *
 * Scores are embedding cosines: closeness of topic and wording, not agreement.
 */

const BASE = '/kb/similarity'

export type SimilarityLevel = 'document' | 'stylized_fact'

export interface NotBuilt {
  built: false
  message: string
}

export interface SimilarityRun {
  run_id: string
  created_at: string | null
  persisted_at: string | null
  model: string | null
  metric: string
  neighbours_stored: number | null
  counts: Partial<Record<'document' | 'chunk' | 'stylized_fact' | 'fact', number>>
  doc_threshold: number | null
  fact_threshold: number | null
  coverage: {
    stylized_facts: number
    without_document_above_threshold: number
    share_without_document: number
  } | null
  levels: string[]
}

export interface SimilarityStatus {
  built: boolean
  message?: string
  run?: SimilarityRun
  caveats?: string[]
  coverage_available?: boolean
  free_text_search?: boolean
}

export interface SimilarityCluster {
  level: SimilarityLevel
  cluster: number
  title: string
  label: string[]
  size: number
  cohesion: number | null
  nearest_cluster: number | null
  central_members: { id: string; title: string | null }[]
  n_sf_best_document_here?: number
}

/** A document or a stylized fact, as the index knows it. */
export interface SimilarityElement {
  id: string
  title?: string | null
  year?: number | null
  doi?: string | null
  journal?: string | null
  authors?: string[]
  sf_number?: number
  statement?: string
  category?: string
  cluster?: number | null
  cluster_title?: string | null
}

export interface ScoredElement extends SimilarityElement {
  score: number
  rank: number
  same_cluster?: boolean
}

export interface ScoredFact {
  id: string
  text: string
  document_id: string | null
  document_title: string | null
  score: number
  rank: number
  above_threshold: boolean
}

export interface Page<T> {
  built: boolean
  message?: string
  items: T[]
  total: number
  skip?: number
  limit?: number
}

export interface RelatedDocuments extends Page<ScoredElement> {
  document?: SimilarityElement
  stylized_facts?: ScoredElement[]
  score_note?: string
}

export interface CoverageRow {
  sf_id: string
  sf_number: number | null
  category: string | null
  statement: string
  n_docs: number
  best_doc_sim: number | null
  best_doc_id: string | null
  best_doc_title: string | null
  n_similar_facts: number
  n_fact_docs: number
  n_support: number
  n_oppose: number
  weakness_rank: number
}

export interface RelatedForStylizedFact extends Page<ScoredElement> {
  stylized_fact?: SimilarityElement
  facts?: ScoredFact[]
  similar_stylized_facts?: ScoredElement[]
  coverage?: CoverageRow | null
  score_note?: string
}

export interface CoverageGaps extends Page<CoverageRow> {
  doc_threshold?: number | null
  fact_threshold?: number | null
  definition?: string
}

export interface CoverageCategory {
  category: string
  n_sf: number
  share_sf_without_docs: number
  mean_n_docs: number
  median_n_similar_facts: number
  total_support: number
}

export interface TextSearch extends Page<ScoredElement> {
  available?: boolean
}

export interface PageQuery {
  search?: string
  skip?: number
  limit?: number
}

/** A missing index element is an answer the page shows inline, not a toast. */
const QUIET_404 = { skipErrorToast: [404] }

export async function fetchSimilarityStatus(): Promise<SimilarityStatus> {
  return (await api.get<SimilarityStatus>(`${BASE}/status`)).data
}

export async function fetchClusters(level: SimilarityLevel): Promise<Page<SimilarityCluster>> {
  return (await api.get<Page<SimilarityCluster>>(`${BASE}/clusters`, { params: { level } })).data
}

export async function fetchClusterMembers(
  level: SimilarityLevel, cluster: number, query: PageQuery = {},
): Promise<Page<SimilarityElement>> {
  return (await api.get<Page<SimilarityElement>>(
    `${BASE}/clusters/${level}/${cluster}/members`, { params: query })).data
}

export async function fetchElements(level: SimilarityLevel, query: PageQuery = {}): Promise<Page<SimilarityElement>> {
  return (await api.get<Page<SimilarityElement>>(`${BASE}/elements`, { params: { level, ...query } })).data
}

export async function fetchRelatedDocuments(docId: string, limit = 10): Promise<RelatedDocuments> {
  return (await api.get<RelatedDocuments>(
    `${BASE}/documents/${encodeURIComponent(docId)}/related`, { params: { limit }, ...QUIET_404 })).data
}

export async function fetchRelatedForStylizedFact(ref: string, limit = 5): Promise<RelatedForStylizedFact> {
  return (await api.get<RelatedForStylizedFact>(
    `${BASE}/stylized-facts/${encodeURIComponent(ref)}/related`, { params: { limit }, ...QUIET_404 })).data
}

export async function searchSimilar(q: string, level: SimilarityLevel, limit = 10): Promise<TextSearch> {
  return (await api.get<TextSearch>(`${BASE}/search`, { params: { q, level, limit } })).data
}

export async function fetchCoverageGaps(
  query: PageQuery & { max_docs?: number; category?: string } = {},
): Promise<CoverageGaps> {
  return (await api.get<CoverageGaps>(`${BASE}/coverage/gaps`, { params: query })).data
}

export async function fetchCoverageCategories(): Promise<Page<CoverageCategory>> {
  return (await api.get<Page<CoverageCategory>>(`${BASE}/coverage/categories`)).data
}

/** "0.92" — two decimals are what the measure supports. */
export function formatScore(score: number | null | undefined): string {
  return typeof score === 'number' && Number.isFinite(score) ? score.toFixed(2) : '—'
}

/** "Kooijman, Sousa et al. 2010" from what the corpus holds. */
export function formatReference(el: Pick<SimilarityElement, 'authors' | 'year' | 'journal'>): string {
  const authors = el.authors ?? []
  const who = authors.slice(0, 2).join(', ') + (authors.length > 2 ? ' et al.' : '')
  return [who, el.year ? String(el.year) : '', el.journal ?? ''].filter(Boolean).join(' · ')
}

export function formatCategory(category: string | null | undefined): string {
  if (!category) return '—'
  const text = category.replace(/_/g, ' ')
  return text.charAt(0).toUpperCase() + text.slice(1)
}
