import api from '@/utils/api'
import type { WorkshopKey } from '@/utils/wikiText'

export type { WorkshopKey }

/**
 * The workshop wikis (/api/wiki, app/backend/app/api/routes/wiki.py), one per
 * workshop, chosen with ?workshop=.
 *
 * Read-only, and already filtered to what the caller may open: hidden notes
 * are absent from the index, links, backlinks, graph and search alike.
 */

export type WikiLang = 'hr' | 'en'

export interface WikiTitle {
  hr: string
  en: string | null
}

export interface WikiIndexNote {
  id: string
  section: string
  type: string
  tags: string[]
  aliases: string[]
  title: WikiTitle
  en_status: 'ok' | 'outdated' | 'missing'
  updated: string | null
  badges: Record<string, number>
  n_links: number
}

export interface WikiIndex {
  built: string | null
  sections: string[]
  tiers: string[]
  notes: WikiIndexNote[]
}

export interface WikiNote extends WikiIndexNote {
  tier: string
  created: string | null
  md: { hr: string; en: string | null }
  out: string[]
  in: string[]
  assets: Record<string, string>
}

export interface WikiGraph {
  nodes: { id: string; section: string; degree: number }[]
  edges: [string, string][]
}

export interface WikiHit {
  id: string
  section: string
  title: WikiTitle
  snippet: string
  score: number
}

// The index and the notes do not change while a tab is open (a republished
// bundle shows up on the next page load), so each is fetched once per
// workshop. Note ids repeat across workshops ("Početna", "Slaba homeostaza").
const cache = new Map<string, Promise<unknown>>()

function once<T>(key: string, load: () => Promise<T>): Promise<T> {
  let p = cache.get(key) as Promise<T> | undefined
  if (!p) {
    p = load().catch((err) => { cache.delete(key); throw err })
    cache.set(key, p)
  }
  return p
}

export function getWikiIndex(workshop: WorkshopKey): Promise<WikiIndex> {
  return once(`${workshop}:index`, () =>
    api.get<WikiIndex>('/wiki/index', { params: { workshop } }).then(r => r.data))
}

export function getWikiNote(workshop: WorkshopKey, id: string): Promise<WikiNote> {
  return once(`${workshop}:note:${id}`, () =>
    // A 404 is an answer here (a stale link, or a note the reader may not
    // open); the view says so itself.
    api.get<WikiNote>(`/wiki/notes/${encodeURIComponent(id)}`, { params: { workshop }, skipErrorToast: [404] })
      .then(r => r.data))
}

export function getWikiGraph(workshop: WorkshopKey): Promise<WikiGraph> {
  return once(`${workshop}:graph`, () =>
    api.get<WikiGraph>('/wiki/graph', { params: { workshop } }).then(r => r.data))
}

export async function searchWiki(workshop: WorkshopKey, q: string, lang: WikiLang): Promise<WikiHit[]> {
  const r = await api.get<{ results: WikiHit[] }>('/wiki/search', { params: { q, lang, workshop } })
  return r.data.results
}
