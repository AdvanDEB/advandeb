import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'

/**
 * The Related sources page (/related).
 *
 * The similarity index is computed offline and may simply not be there. That
 * must read as a plain "not available yet", with no tabs that would each fail,
 * and without a single further request. When it is there: clusters lead to
 * their members, a member to its related sources with scores, and the coverage
 * table shows the numbers that make a stylized fact "weakly covered" — next to
 * the statement that this is not a verified absence of literature.
 */

const api = vi.hoisted(() => ({
  fetchSimilarityStatus: vi.fn(),
  fetchClusters: vi.fn(),
  fetchClusterMembers: vi.fn(),
  fetchElements: vi.fn(),
  fetchRelatedDocuments: vi.fn(),
  fetchRelatedForStylizedFact: vi.fn(),
  searchSimilar: vi.fn(),
  fetchCoverageGaps: vi.fn(),
  fetchCoverageCategories: vi.fn(),
}))

vi.mock('@/utils/similarityApi', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/utils/similarityApi')>()),
  ...api,
}))

const route = vi.hoisted(() => ({ query: {} as Record<string, string> }))
const replace = vi.hoisted(() => vi.fn(async () => undefined))
vi.mock('vue-router', () => ({
  useRoute: () => route,
  useRouter: () => ({ replace }),
}))

const { default: SimilarityView } = await import('@/views/SimilarityView.vue')

const RUN = {
  run_id: 'r1', created_at: '2026-12-02T14:12:08+00:00', persisted_at: null, model: 'all-MiniLM-L6-v2',
  metric: 'cosine', neighbours_stored: 10, counts: { document: 1218, stylized_fact: 1236 },
  doc_threshold: 0.695, fact_threshold: 0.53, levels: ['document', 'stylized_fact'],
  coverage: { stylized_facts: 1236, without_document_above_threshold: 786, share_without_document: 0.6359 },
}
const BUILT = {
  built: true, run: RUN, coverage_available: true, free_text_search: false,
  caveats: ['A stylized fact with no document above it is not a verified absence of literature.'],
}
const CLUSTER = {
  level: 'document', cluster: 6, title: 'Mussels, mussel growth, mytilus, seston', size: 68,
  label: ['mussels', 'mytilus'], cohesion: 0.8, nearest_cluster: 3,
  central_members: [{ id: 'd9', title: 'Validation of a DEB model for the blue mussel' }],
}
const MEMBER = { id: 'd1', title: 'Mussel growth under starvation', year: 2011, authors: ['A. Author', 'B. Author', 'C. Author'], cluster: 6 }
const RELATED = {
  built: true, total: 1, score_note: 'Cosine between document vectors.',
  document: { ...MEMBER, cluster_title: CLUSTER.title },
  items: [{ id: 'd2', title: 'Seston and mussel filtration', year: 2008, authors: ['D. Author'], score: 0.9224, rank: 1,
            cluster: 6, cluster_title: CLUSTER.title, same_cluster: true }],
  stylized_facts: [{ id: 's1', sf_number: 12, statement: 'Mussels shrink during starvation.', score: 0.61, rank: 1 }],
}
const GAP = {
  sf_id: 's3', sf_number: 1172, category: 'toxicology_and_ecotoxicology',
  statement: 'Tire wear particles release chemicals affecting roadside organism energy allocation.',
  n_docs: 0, best_doc_sim: 0.4849, best_doc_id: 'd7', best_doc_title: 'Nanomaterial impacts',
  n_similar_facts: 0, n_fact_docs: 0, n_support: 3, n_oppose: 0, weakness_rank: 2,
}

function mountView() {
  return mount(SimilarityView)
}

beforeEach(() => {
  vi.clearAllMocks()
  route.query = {}
  api.fetchSimilarityStatus.mockResolvedValue(BUILT)
  api.fetchClusters.mockResolvedValue({ built: true, items: [CLUSTER], total: 1 })
  api.fetchClusterMembers.mockResolvedValue({ built: true, items: [MEMBER], total: 1 })
  api.fetchElements.mockResolvedValue({ built: true, items: [MEMBER], total: 1 })
  api.fetchRelatedDocuments.mockResolvedValue(RELATED)
  api.fetchCoverageGaps.mockResolvedValue({ built: true, items: [GAP], total: 786 })
  api.fetchCoverageCategories.mockResolvedValue({
    built: true, total: 1,
    items: [{ category: 'toxicology_and_ecotoxicology', n_sf: 100, share_sf_without_docs: 0.9, mean_n_docs: 0.2,
              median_n_similar_facts: 41, total_support: 102 }],
  })
  api.fetchRelatedForStylizedFact.mockResolvedValue({
    built: true, total: 1, score_note: 'Document scores use the document vector.',
    items: [{ id: 'd7', title: 'Nanomaterial impacts', score: 0.41, rank: 1 }],
    facts: [{ id: 'f1', text: 'Particles were ingested.', document_id: 'd7', document_title: 'Nanomaterial impacts',
              score: 0.44, rank: 1, above_threshold: false }],
  })
})

describe('SimilarityView', () => {
  it('says so when the index has not been built, and asks for nothing else', async () => {
    api.fetchSimilarityStatus.mockResolvedValue({ built: false, message: 'The similarity index has not been built.' })
    const wrapper = mountView()
    await flushPromises()

    const notice = wrapper.get('[data-test="not-built"]')
    expect(notice.text()).toContain('Not available yet')
    expect(notice.text()).toContain('The similarity index has not been built.')
    expect(wrapper.find('.tab-bar').exists()).toBe(false)
    expect(api.fetchClusters).not.toHaveBeenCalled()
    expect(api.fetchCoverageGaps).not.toHaveBeenCalled()
  })

  it('offers a retry when the status cannot be read', async () => {
    api.fetchSimilarityStatus.mockRejectedValueOnce({ response: { status: 503, data: { detail: 'The similarity index could not be read.' } } })
    const wrapper = mountView()
    await flushPromises()

    const error = wrapper.get('[data-test="status-error"]')
    expect(error.text()).toContain('could not be read')
    await error.get('button').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-test="status-error"]').exists()).toBe(false)
    expect(wrapper.find('.cluster-card').exists()).toBe(true)
  })

  it('shows clusters, their members, and a member\'s related sources with scores', async () => {
    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.get('[data-test="run-info"]').text()).toContain('1,218 documents')
    expect(wrapper.get('[data-test="caveats"]').text()).toContain('not a verified absence')
    const card = wrapper.get('.cluster-card')
    expect(card.text()).toContain('Mussels, mussel growth, mytilus, seston')
    expect(card.text()).toContain('68')
    expect(card.text()).toContain('Validation of a DEB model for the blue mussel')

    await card.trigger('click')
    await flushPromises()
    expect(api.fetchClusterMembers).toHaveBeenCalledWith('document', 6, { search: '', skip: 0, limit: 25 })
    const members = wrapper.get('[data-test="members"]')
    expect(members.text()).toContain('Mussel growth under starvation')
    expect(members.text()).toContain('A. Author, B. Author et al.')

    await members.get('button.link-btn').trigger('click')
    await flushPromises()
    expect(api.fetchRelatedDocuments).toHaveBeenCalledWith('d1', 10)
    expect(replace).toHaveBeenLastCalledWith({ query: { tab: 'related', doc: 'd1' } })
    const related = wrapper.get('[data-test="related"]')
    expect(related.text()).toContain('Sources related to')
    expect(related.text()).toContain('Seston and mussel filtration')
    expect(related.text()).toContain('0.92')
    expect(related.find('.tag-chip.same').exists()).toBe(true)
    expect(related.text()).toContain('SF12')
    expect(related.text()).toContain('Cosine between document vectors.')
  })

  it('opens the document a link names', async () => {
    route.query = { doc: 'd1' }
    const wrapper = mountView()
    await flushPromises()

    expect(api.fetchRelatedDocuments).toHaveBeenCalledWith('d1', 10)
    expect(wrapper.find('[data-test="related"]').exists()).toBe(true)
    expect(api.fetchClusters).not.toHaveBeenCalled()
  })

  it('says when a document is not in the index', async () => {
    route.query = { doc: 'new-doc' }
    api.fetchRelatedDocuments.mockRejectedValue({ response: { status: 404 } })
    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.get('[data-test="related-missing"]').text()).toContain('not in the similarity index')
  })

  it('lists coverage gaps with the numbers behind the label', async () => {
    route.query = { tab: 'gaps' }
    const wrapper = mountView()
    await flushPromises()

    const summary = wrapper.get('[data-test="coverage-summary"]').text()
    expect(summary).toContain('786')
    expect(summary).toContain('63.6%')
    expect(summary).toContain('similarity 0.695.')   // the threshold as set, not rounded to 0.69
    expect(summary).toContain('not a verified absence')
    expect(api.fetchCoverageGaps).toHaveBeenCalledWith({ max_docs: 0, category: '', search: '', skip: 0, limit: 25 })

    const row = wrapper.get('.gap-row')
    expect(row.text()).toContain('1172')
    expect(row.text()).toContain('Tire wear particles')
    expect(row.get('.count-pill.zero').text()).toBe('0')
    expect(row.text()).toContain('0.48')
    expect(row.text()).toContain('Nanomaterial impacts')
    expect(wrapper.get('[data-test="categories"]').text()).toContain('90%')
    expect(wrapper.text()).toContain('786 stylized facts')

    await row.get('.row-toggle').trigger('click')
    await flushPromises()
    expect(api.fetchRelatedForStylizedFact).toHaveBeenCalledWith('s3', 5)
    const detail = wrapper.get('.expanded-content')
    expect(detail.text()).toContain('Particles were ingested.')
    expect(detail.text()).toContain('0.44')
  })

  it('filters the gaps by category from the category table', async () => {
    route.query = { tab: 'gaps' }
    const wrapper = mountView()
    await flushPromises()

    await wrapper.get('[data-test="categories"] button.title-btn').trigger('click')
    await flushPromises()
    expect(api.fetchCoverageGaps).toHaveBeenLastCalledWith(
      { max_docs: 0, category: 'toxicology_and_ecotoxicology', search: '', skip: 0, limit: 25 })
  })
})
