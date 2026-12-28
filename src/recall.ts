import { digest, type Row } from './runtime.js'
import type { Store } from './store.js'
// Only opt-in embedding configuration is eligible. Never reuse a chat credential.
export async function similarities(s: Store, query: string, rows: Row[], signal: AbortSignal) {
  const base = process.env.HARNESS_MEMORY_EMBEDDING_BASE_URL?.trim().replace(/\/+$/, ''),
    model = process.env.HARNESS_MEMORY_EMBEDDING_MODEL?.trim()
  const scores = new Map<string, number>()
  if (!base || !model || !query || query.length > 2000 || !rows.length) return scores
  const key = process.env.HARNESS_MEMORY_EMBEDDING_API_KEY
  const fingerprint = digest(base + '\n' + model)
  const vectors = new Map<string, number[]>(),
    missing = []
  try {
    for (const row of rows) {
      const cached = s.one(
        'SELECT vector FROM memory_embeddings WHERE memory_id=? AND version=? AND fingerprint=?',
        row.id,
        row.version,
        fingerprint,
      )
      if (cached) vectors.set(row.id, JSON.parse(cached.vector))
      else missing.push(row)
    }
    const input = [query, ...missing.map((r) => (r.memory_key + ': ' + r.content).slice(0, 512))]
    const response = await fetch(base + '/embeddings', {
      method: 'POST',
      redirect: 'error',
      signal: AbortSignal.any([signal, AbortSignal.timeout(4000)]),
      headers: { 'content-type': 'application/json', ...(key ? { authorization: 'Bearer ' + key } : {}) },
      body: JSON.stringify({ input, model }),
    })
    if (!response.ok) return scores
    const data = ((await response.json()) as Row).data as Row[]
    if (!Array.isArray(data) || data.length !== input.length) return scores
    const values = data
      .sort((a, b) => a.index - b.index)
      .map(({ index, embedding: v }, i) => {
        if (i !== index || !Array.isArray(v) || !v.length || v.length > 8192 || !v.every(Number.isFinite))
          throw Error()
        const n = Math.hypot(...v)
        if (!n || !Number.isFinite(n)) throw Error()
        return v.map((x) => x / n)
      })
    signal.throwIfAborted()
    const [q, ...fresh] = values
    missing.forEach(({ id, version }, i) => {
      vectors.set(id, fresh[i])
      s.exec(
        'INSERT OR REPLACE INTO memory_embeddings SELECT id,version,?,? FROM memories WHERE id=? AND version=?',
        fingerprint,
        JSON.stringify(fresh[i]),
        id,
        version,
      )
    })
    for (const [id, v] of vectors)
      if (v.length === q.length)
        scores.set(
          id,
          q.reduce((n, x, i) => n + x * v[i], 0),
        )
  } catch {
    /* Keyword recall remains available. */
  }
  return scores
}
