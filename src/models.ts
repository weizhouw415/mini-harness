import { z } from 'zod'
import { setTimeout as delay } from 'node:timers/promises'
import { Accounts, resource } from './accounts.js'
import { atomic, readJSON, settings, check, uid, Problem, type Row } from './runtime.js'

const modelId = z
  .string()
  .trim()
  .min(1)
  .max(256)
  .regex(/^[^\x00-\x1f]+$/)
const input = z.object({
  name: z.string().trim().min(1).max(256).default('默认供应商'),
  model: modelId,
  models: z.array(modelId).max(500).nullish(),
  api_key: z
    .string()
    .max(8192)
    .regex(/^[!-~]*$/)
    .nullish(),
  base_url: z
    .string()
    .trim()
    .max(2048)
    .url()
    .refine((s) => /^https?:\/\//.test(s) && !/[?#]/.test(s) && !new URL(s).username && !new URL(s).password)
    .transform((s) => s.replace(/\/+$/, '')),
})
type Provider = {
  id: string
  name: string
  model: string
  models: string[]
  api_key: string
  base_url: string
}
const defaultBase = (process.env.HARNESS_LLM_BASE_URL || resource).replace(/\/+$/, '')
const path = settings('model.json')
function headers(key: string, session?: string) {
  return {
    'content-type': 'application/json',
    ...(key ? { Authorization: 'Bearer ' + key } : {}),
    ...(session ? { 'x-harness-session-id': session } : {}),
  }
}
export class Models {
  // Opaque Responses reasoning is transient and belongs only to its run.
  private opaque = new Map<string, Map<string, Row[]>>()
  release(runId: string) {
    this.opaque.delete(runId)
  }
  providers: Provider[]
  active: string | null
  accounts = new Accounts()
  constructor(public local: boolean) {
    const cfg = readJSON<Row>(path, {
      model: process.env.HARNESS_MODEL || '',
      base_url: defaultBase,
      api_key: process.env.HARNESS_LLM_API_KEY || '',
    })
    const list =
      cfg.providers ??
      (cfg.model || cfg.api_key || cfg.base_url !== resource
        ? [{ ...cfg, id: 'default', name: '默认供应商' }]
        : [])
    this.providers = list.map((p: Provider) => ({
      ...p,
      models: p.models?.length ? p.models : p.model ? [p.model] : [],
    }))
    this.active = cfg.providers ? cfg.active_provider_id : (this.providers[0]?.id ?? null)
  }
  get current() {
    return this.providers.find((p) => p.id === this.active)
  }
  get(id: string) {
    const p = this.providers.find((p) => p.id === id)
    check(p, 'Provider not found', 404)
    return p
  }
  status() {
    const chatgpt = this.local ? this.accounts.status() : null
    return {
      chatgpt,
      active_provider_id: this.active,
      configured: chatgpt?.selected ? chatgpt.ready : !!this.current?.model,
      providers: this.providers.map(({ id, name, models, model, base_url, api_key }) => ({
        id,
        name,
        models,
        model,
        base_url,
        has_api_key: !!api_key,
      })),
    }
  }
  summary() {
    const p = this.current
    return {
      model: p?.model || '',
      base_url: p?.base_url || defaultBase,
      configured: !!p?.model,
      has_api_key: !!p?.api_key,
    }
  }
  commit(list: Provider[], active: string | null) {
    atomic(path, JSON.stringify({ providers: list, active_provider_id: active }))
    this.providers = list
    this.active = active
  }
  save(body: Row, id?: string) {
    const old = id ? this.get(id) : null
    const p = input.parse(body)
    const models = [...new Set(p.models ?? [p.model])]
    check(models.includes(p.model), '请添加默认模型。')
    const next = {
      ...p,
      id: id || uid(),
      models,
      api_key: p.api_key ?? (old?.base_url === p.base_url ? old.api_key : ''),
    }
    this.commit(
      old ? this.providers.map((v) => (v === old ? next : v)) : [...this.providers, next],
      this.active || next.id,
    )
  }
  remove(id: string) {
    this.get(id)
    const list = this.providers.filter((p) => p.id !== id)
    this.commit(list, this.active === id ? (list[0]?.id ?? null) : this.active)
  }
  activate(id: string, model?: string) {
    const current = this.get(id)
    check(model === undefined || current.models.includes(model), '该供应商没有配置此模型。')
    this.commit(
      this.providers.map((p) => (p === current ? { ...p, model: model ?? p.model } : p)),
      id,
    )
    this.accounts.useApi()
  }
  async probe(body: Row, list: boolean) {
    const p = input.parse({ ...body, model: list ? 'probe' : body.model })
    const old = this.providers.find((v) => v.id === body.provider_id)
    const key = p.api_key ?? (old?.base_url === p.base_url ? old.api_key : '')
    const r = await fetch(p.base_url + (list ? '/models' : '/chat/completions'), {
      redirect: 'error',
      headers: headers(key),
      signal: AbortSignal.timeout(20000),
      ...(!list
        ? {
            method: 'POST',
            body: JSON.stringify({
              model: p.model,
              messages: [{ role: 'user', content: 'Reply OK.' }],
              stream: false,
              max_tokens: 8,
            }),
          }
        : {}),
    })
    check(r.ok, 'Model service returned HTTP ' + r.status, 502)
    const result = (await r.json()) as Row
    if (!list) {
      check(result.choices?.length, 'Invalid completion', 502)
      return { ok: true }
    }
    check(Array.isArray(result.data), 'Invalid model list', 502)
    return {
      models: [...new Set(result.data.map((v) => v?.id).filter((s) => modelId.safeParse(s).success))].slice(
        0,
        500,
      ),
    }
  }
  catalog(allowPlan = true) {
    const a = allowPlan && this.local ? this.accounts.status() : null
    const entries = this.providers.flatMap((p) =>
      p.models.map((model) => ({ id: p.id, model, name: p.name, source: 'api', limited: false })),
    )
    for (const p of a?.profiles ?? [])
      if (p.granted)
        for (const m of p.models)
          entries.push({
            id: p.id,
            model: m.slug,
            name: 'ChatGPT 套餐',
            source: 'chatgpt',
            limited: p.limited,
          })
    return entries.map((m, i) => ({
      ...m,
      number: i + 1,
      label: m.name + ' / ' + m.model,
      active:
        (a?.selected?.id ?? this.active) === m.id && (a?.selected?.model ?? this.current?.model) === m.model,
    }))
  }
  resolve(selector: string, allowPlan = true) {
    const s = z.string().trim().min(1).parse(selector).toLowerCase()
    const matches = this.catalog(allowPlan).filter(
      (m) =>
        [
          String(m.number),
          m.model.toLowerCase(),
          m.name.toLowerCase(),
          (m.name + '/' + m.model).toLowerCase(),
          m.id,
          ...(m.source === 'chatgpt' ? ['chatgpt', 'chatgpt/' + m.model.toLowerCase()] : []),
        ].includes(s) &&
        (!/^chatgpt(?:\/|$)/.test(s) || m.source === 'chatgpt'),
    )
    if (s === 'chatgpt' && matches.length && new Set(matches.map((m) => m.id)).size === 1)
      return matches.find((m) => m.active) ?? matches[0]
    check(matches.length === 1, '模型不存在或有多个匹配项，请按编号切换。')
    return matches[0]
  }
  cli(selector?: string) {
    if (selector === 'default') {
      check(this.current, '未配置默认模型')
      this.accounts.useApi()
    } else if (selector !== undefined) {
      const v = this.resolve(selector)
      if (v.source === 'api') this.activate(v.id, v.model)
      else this.accounts.select(v.id, v.model)
    }
    const models = this.catalog().map(({ id, name, ...rest }) => rest)
    const api = this.current ? this.current.name + ' / ' + this.current.model : '尚未配置'
    return {
      current: models.find((v) => v.active)?.label ?? '所选模型不可用',
      source: this.accounts.status().selected ? 'chatgpt' : 'api',
      models,
      api_default: api,
    }
  }
  async complete(
    run: Row,
    messages: Row[],
    tools: Row[],
    signal: AbortSignal,
    emit: (type: string, data: Row) => void,
  ) {
    const id = run.model_provider_id
    const plan = !!id?.startsWith('siwc-')
    if (plan) {
      check(this.local, 'Local model required', 403)
      this.accounts.check(id, run.model_id)
    }
    const api = plan ? undefined : id ? this.get(id) : this.current
    const model = run.model_id || api?.model
    check(model && (plan || api?.models.includes(model)), '请先在设置里选择可用的模型。', 409)
    const opaque = this.opaque.get(run.id) ?? new Map<string, Row[]>()
    if (plan && run.id) this.opaque.set(run.id, opaque)
    let payload: Row = plan
      ? responsesPayload(model, messages, tools, opaque)
      : { model, messages, stream: true, ...(tools.length ? { tools } : {}) }
    const url = plan ? resource + '/responses' : api!.base_url + '/chat/completions'
    for (let attempt = 0; ; attempt++) {
      if (attempt) {
        emit('model_retry', { attempt })
        await delay(300 * attempt, undefined, { signal })
      }
      const key = plan ? await this.accounts.access(id) : api!.api_key
      const response = await fetch(url, {
        method: 'POST',
        headers: headers(key, run.session_id),
        body: JSON.stringify(payload),
        redirect: 'error',
        signal: AbortSignal.any([signal, AbortSignal.timeout(900000)]),
      })
      if (!response.ok) {
        const detail = (await response.text()).slice(0, 4000)
        if (plan && detail.includes('subscription_sharing_usage_limit_exceeded')) {
          this.accounts.limited.add(id)
          throw new Problem(429, 'ChatGPT 套餐用量已达上限。')
        }
        if (
          !plan &&
          !payload.reasoning_effort &&
          /reasoning_effort/i.test(detail) &&
          /none/i.test(detail) &&
          /tool/i.test(detail)
        ) {
          payload.reasoning_effort = 'none'
          emit('model_compatibility', { reasoning_effort: 'none' })
          continue
        }
        if (attempt < 2 && [408, 429, 500, 502, 503, 504].includes(response.status)) continue
        if (/context_length_exceeded|maximum context|context window/i.test(detail))
          throw new Problem(413, 'Context overflow')
        if (/(?:unsupported|not support).*image|image.*not supported/i.test(detail))
          throw new Problem(415, 'Image input unsupported')
        throw new Problem(502, 'Model service returned HTTP ' + response.status)
      }
      return await parseReply(response, plan, (d) => emit('assistant_delta', d), opaque)
    }
  }
}
function responsesPayload(model: string, messages: Row[], tools: Row[], opaque: Map<string, Row[]>) {
  const input: Row[] = []
  for (const m of messages) {
    if (m.role === 'tool') {
      input.push({ type: 'function_call_output', call_id: m.tool_call_id, output: m.content })
      continue
    }
    if (m.content)
      input.push({
        role: m.role === 'system' ? 'developer' : m.role,
        content:
          typeof m.content === 'string'
            ? m.content
            : m.content.map((p: Row) =>
                p.type === 'text'
                  ? { type: 'input_text', text: p.text }
                  : { type: 'input_image', image_url: p.image_url.url },
              ),
      })
    for (const t of m.tool_calls ?? [])
      input.push(...(opaque.get(t.id) ?? []), {
        type: 'function_call',
        namespace: 'mini_harness',
        call_id: t.id,
        ...t.function,
      })
  }
  return {
    model,
    store: false,
    stream: true,
    input,
    ...(tools.length
      ? {
          tools: [
            {
              type: 'namespace',
              name: 'mini_harness',
              description: 'Mini Harness worker commands',
              tools: tools.map((t) => ({ type: 'function', ...t.function, strict: false })),
            },
          ],
          include: ['reasoning.encrypted_content'],
        }
      : {}),
  }
}
async function* stream(response: Response): AsyncGenerator<Row> {
  if (!response.headers.get('content-type')?.includes('text/event-stream')) {
    yield (await response.json()) as Row
    return
  }
  const reader = response.body!.pipeThrough(new TextDecoderStream()).getReader()
  let pending = ''
  try {
    for (;;) {
      const { value, done } = await reader.read()
      pending += (value || '') + (done ? '\n\n' : '')
      const parts = pending.split(/\r?\n\r?\n/)
      pending = parts.pop()!
      check(pending.length < 8 * 1024 ** 2, 'Stream event too large', 502)
      for (const part of parts) {
        const raw = part
          .split(/\r?\n/)
          .filter((s) => s.startsWith('data:'))
          .map((s) => s.slice(5).trimStart())
          .join('\n')
        if (raw.trim() === '[DONE]') return
        if (raw) yield JSON.parse(raw)
      }
      if (done) return
    }
  } finally {
    await reader.cancel().catch(() => {})
  }
}
async function parseReply(r: Response, plan: boolean, delta: (d: Row) => void, opaque: Map<string, Row[]>) {
  let content = '',
    reasoning = '',
    usage: Row | undefined,
    done = false
  const calls: Row[] = [],
    items: Row[] = []
  for await (const part of stream(r)) {
    check(
      !part.error && !['response.failed', 'response.incomplete', 'error'].includes(part.type),
      'Model response failed',
      502,
    )
    if (plan) {
      if (['response.output_text.delta', 'response.refusal.delta'].includes(part.type)) {
        content += part.delta
        delta({ content: part.delta })
      }
      if (part.type === 'response.output_item.done') items.push(part.item)
      if (part.type === 'response.completed' || part.output) {
        const response = part.response || part
        done = true
        usage = response.usage
        if (!items.length) items.push(...(response.output ?? []))
      }
      continue
    }
    usage = part.usage || usage
    const c = part.choices?.[0]
    if (!c) continue
    done = !!(c.finish_reason || c.message)
    check(!['length', 'content_filter'].includes(c.finish_reason), 'Model output incomplete', 502)
    const d = c.delta || c.message || {}
    if (d.content || d.reasoning_content) {
      content += d.content ?? ''
      reasoning += d.reasoning_content ?? ''
      delta({ content: d.content ?? '', reasoning_content: d.reasoning_content ?? '' })
    }
    for (const [i, t] of (d.tool_calls ?? []).entries()) {
      const index = t.index ?? i
      check(Number.isInteger(index) && index >= 0 && index < 128, 'Invalid tool index', 502)
      const result = (calls[index] ??= { type: 'function', id: '', function: { name: '', arguments: '' } })
      result.id += t.id || ''
      result.function.name += t.function?.name || ''
      result.function.arguments += t.function?.arguments || ''
    }
  }
  if (plan) {
    if (!content)
      content = items
        .flatMap((i) => i.content ?? [])
        .map((p) => p.text || p.refusal || '')
        .join('')
    const pending: Row[] = []
    for (const i of items) {
      if (i.type === 'reasoning' && i.encrypted_content) pending.push(i)
      if (i.type !== 'function_call') continue
      check(
        (!i.namespace || i.namespace === 'mini_harness') && (!i.status || i.status === 'completed'),
        'Unsupported or incomplete tool call',
        502,
      )
      if (pending.length) opaque.set(i.call_id, pending.splice(0))
      calls.push({ type: 'function', id: i.call_id, function: { name: i.name, arguments: i.arguments } })
    }
    if (usage)
      usage = {
        ...usage,
        prompt_tokens: usage.input_tokens,
        completion_tokens: usage.output_tokens,
        prompt_tokens_details: usage.input_tokens_details,
        completion_tokens_details: usage.output_tokens_details,
      }
  }
  check(
    done && (content || calls.length) && new Set(calls.map((t) => t?.id)).size === calls.length,
    'Incomplete model reply',
    502,
  )
  for (const c of calls)
    check(
      c?.id &&
        c.function?.name &&
        typeof c.function.arguments === 'string' &&
        c.function.arguments.length <= 65536,
      'Invalid tool call',
      502,
    )
  const message = {
    role: 'assistant',
    content: content || null,
    ...(reasoning ? { reasoning_content: reasoning } : {}),
    ...(calls.length ? { tool_calls: calls } : {}),
  }
  return { message, calls: calls.map((t) => ({ call_id: uid(), provider_id: t.id, ...t.function })), usage }
}
