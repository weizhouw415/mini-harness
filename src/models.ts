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
  private reasoningNone = new Set<string>()
  private noStreamOptions = new Set<string>()
  release(runId: string) {
    this.opaque.delete(runId)
    this.reasoningNone.delete(runId)
    this.noStreamOptions.delete(runId)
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
    if (!list) {
      // Some gateways force streaming even when the probe asks for JSON.
      await parseReply(r, false, () => {}, new Map(), false)
      return { ok: true }
    }
    const result = (await r.json()) as Row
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
    const visual = messages.some(
      (m) => Array.isArray(m.content) && m.content.some((b: Row) => b.type === 'image_url'),
    )
    if (tools.length && messages[0]?.role === 'system') {
      const identity = JSON.stringify({ provider: plan ? 'ChatGPT' : api!.name, model })
      messages = [
        { role: 'system', content: 'Current configured model: ' + identity + '\n\n' + messages[0].content },
        ...messages.slice(1),
      ]
    }
    const payload: Row = plan
      ? responsesPayload(model, messages, tools, opaque)
      : { model, messages, stream: true, ...(tools.length ? { tools } : {}) }
    if (!plan) {
      if (!this.noStreamOptions.has(run.id)) payload.stream_options = { include_usage: true }
      if (tools.length && this.reasoningNone.has(run.id)) payload.reasoning_effort = 'none'
    }
    const url = plan ? resource + '/responses' : api!.base_url + '/chat/completions'
    for (let attempt = 0; ; attempt++) {
      if (attempt) {
        emit('model_retry', { attempt })
        await delay(300 * attempt, undefined, { signal })
      }
      const key = plan ? await this.accounts.access(id) : api!.api_key
      let response: Response
      try {
        response = await fetch(url, {
          method: 'POST',
          headers: {
            ...headers(key, run.session_id),
            Accept: plan ? 'text/event-stream' : 'text/event-stream, application/json',
          },
          body: JSON.stringify(payload),
          redirect: 'error',
          signal: AbortSignal.any([signal, AbortSignal.timeout(900000)]),
        })
      } catch (e) {
        if (attempt < 2 && !signal.aborted && e instanceof TypeError && e.message === 'fetch failed') continue
        throw e
      }
      if (!response.ok) {
        const detail = (await response.text()).slice(0, 4000)
        if (plan && detail.includes('subscription_sharing_usage_limit_exceeded')) this.limit(id)
        if (
          attempt < 2 &&
          payload.stream_options &&
          [400, 422].includes(response.status) &&
          /stream_options|include_usage/i.test(detail)
        ) {
          delete payload.stream_options
          if (tools.length && run.id) this.noStreamOptions.add(run.id)
          continue
        }
        if (
          !plan &&
          attempt < 2 &&
          response.status === 400 &&
          tools.length > 0 &&
          !payload.reasoning_effort &&
          /reasoning_effort/i.test(detail) &&
          /none/i.test(detail) &&
          /tool/i.test(detail)
        ) {
          payload.reasoning_effort = 'none'
          if (run.id) this.reasoningNone.add(run.id)
          emit('model_compatibility', { reasoning_effort: 'none' })
          continue
        }
        if (attempt < 2 && [408, 429, 500, 502, 503, 504].includes(response.status)) continue
        if ([400, 413, 422].includes(response.status)) checkInputError(detail, visual)
        throw new Problem(502, 'Model service returned HTTP ' + response.status)
      }
      try {
        return await parseReply(response, plan, (d) => emit('assistant_delta', d), opaque, visual)
      } catch (e) {
        if (plan && e instanceof Problem && e.status === 429) this.limit(id)
        if (
          attempt < 2 &&
          !signal.aborted &&
          (e instanceof InvalidStream || (e instanceof TypeError && e.message === 'terminated'))
        )
          continue
        throw e
      }
    }
  }
  private limit(id: string): never {
    this.accounts.limited.add(id)
    throw new Problem(429, 'ChatGPT 套餐用量已达上限。管理用量 https://chatgpt.com/settings/usage')
  }
}
class InvalidStream extends Problem {
  constructor() {
    super(502, '模型返回的数据无效或流中断，请重试。')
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
function responseObject(raw: string): Row {
  // Never surface fragments of the provider's response in a user-visible error.
  let value
  try {
    value = JSON.parse(raw)
  } catch {
    throw new InvalidStream()
  }
  check(value && typeof value === 'object' && !Array.isArray(value), 'Invalid model response', 502)
  return value
}

async function* stream(response: Response): AsyncGenerator<Row> {
  check(response.body, 'Empty model response', 502)
  // Proxies sometimes return SSE under application/json (and vice versa).
  // Detect the wire format from the first non-whitespace byte, without buffering SSE.
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader()
  const limit = 8 * 1024 ** 2
  let pending = '',
    json: boolean | undefined
  try {
    for (;;) {
      const { value, done } = await reader.read()
      pending += value ?? ''
      if (json === undefined) {
        pending = pending.trimStart()
        if (!pending && !done) continue
        json = pending.startsWith('{') || pending.startsWith('[')
      }
      if (json) {
        check(pending.length <= limit, 'Model response too large', 502)
        if (!done) continue
        yield responseObject(pending)
        return
      }
      // Hold a trailing CR until the next chunk so a split CRLF stays one line ending.
      const carry = !done && pending.endsWith('\r') ? '\r' : ''
      const parts = (carry ? pending.slice(0, -1) : pending).replace(/\r\n?/g, '\n').split('\n\n')
      pending = done ? '' : parts.pop()! + carry
      check(pending.length <= limit, 'Stream event too large', 502)
      for (const part of parts) {
        check(part.length <= limit, 'Stream event too large', 502)
        const lines = part.split('\n')
        const raw = lines
          .filter((s) => s.startsWith('data:'))
          .map((s) => s.slice(5).trimStart())
          .join('\n')
        if (raw.trim() === '[DONE]') return
        if (!raw.trim()) continue
        const body = responseObject(raw)
        const event = lines.find((s) => s.startsWith('event:'))
        if (event && !body.type) body.type = event.slice(6).trim()
        yield body
      }
      if (done) return
    }
  } finally {
    await reader.cancel().catch(() => {})
  }
}
function checkInputError(detail: string, visual: boolean) {
  if (
    /(?:context[_ ]?(?:length|window)|input[_ ]length)[_ ]?exceeded|maximum context|context window|prompt is too long|(?:input|prompt|request|messages?).{0,60}too (?:long|large)|(?:超出|超过).{0,16}(?:上下文|最大长度|token)|上下文(?:长度|窗口).{0,16}(?:超出|超过|限制|上限)/i.test(
      detail,
    )
  )
    throw new Problem(413, 'Context overflow')
  if (
    !visual ||
    /images?(?: inputs?)? (?:format|size|resolution|type|url)|(?:图片|图像)(?:输入|内容)?(?:格式|大小|尺寸|分辨率|类型)/i.test(
      detail,
    )
  )
    return
  if (
    /(?:not|cannot|doesn't|can't) support (?:images?|image_url|vision|visual input|multi[- ]?modal)|(?:images?|image inputs?|vision|multi[- ]?modal inputs?) (?:is|are) not supported|not an? multi[- ]?modal model|text[- ]only model|only supports? text|only text inputs? (?:are|is) supported|(?:不支持|无法处理|不能处理)\s*(?:图片|图像|视觉|多模态)/i.test(
      detail,
    )
  )
    throw new Problem(415, 'Image input unsupported')
}
async function parseReply(
  r: Response,
  plan: boolean,
  delta: (d: Row) => void,
  opaque: Map<string, Row[]>,
  visual: boolean,
) {
  let content = '',
    reasoning = '',
    usage: Row | undefined,
    done = false
  const calls: Row[] = [],
    items: Row[] = []
  for await (const part of stream(r)) {
    const failure = part.error ?? part.response?.error
    if (plan && failure?.code === 'subscription_sharing_usage_limit_exceeded')
      throw new Problem(429, 'Usage limit')
    if (failure || part.type === 'error')
      checkInputError(JSON.stringify(failure || part).slice(0, 4000), visual)
    check(
      !part.error && !['response.failed', 'response.incomplete', 'error'].includes(part.type),
      'Model response failed',
      502,
    )
    if (plan) {
      if (['response.output_text.delta', 'response.refusal.delta'].includes(part.type)) {
        check(typeof part.delta === 'string', 'Invalid model text', 502)
        content += part.delta
        delta({ content: part.delta })
      }
      if (part.type === 'response.output_item.done') items.push(part.item)
      if (part.type === 'response.completed' || part.output) {
        const response = part.response || part
        check(
          !response.error && (!response.status || response.status === 'completed'),
          'Model response failed',
          502,
        )
        done = true
        usage = response.usage
        if (response.output?.length) items.splice(0, items.length, ...response.output)
        break
      }
      continue
    }
    usage = part.usage || usage
    const c = part.choices?.find((choice: Row) => (choice.index ?? 0) === 0)
    if (!c) continue
    done = !!(c.finish_reason || c.message)
    const d = c.delta || c.message || {}
    const thought = d.reasoning_content ?? d.reasoning
    if (d.content || thought) {
      if ((d.content && typeof d.content !== 'string') || (thought && typeof thought !== 'string'))
        throw new InvalidStream()
      content += d.content ?? ''
      reasoning += thought ?? ''
      delta({ content: d.content ?? '', reasoning_content: thought ?? '' })
    }
    check(!['length', 'content_filter'].includes(c.finish_reason), 'Model output incomplete', 502)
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
    const finalText = items
      .filter((i) => i.type === 'message')
      .flatMap((i) => i.content ?? [])
      .map((p) => (p.type === 'output_text' ? p.text : p.type === 'refusal' ? p.refusal : ''))
      .join('')
    content = finalText || content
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
  if (!done) throw new InvalidStream()
  check(
    (content || calls.length) && new Set(calls.map((t) => t?.id)).size === calls.length,
    'Incomplete model reply',
    502,
  )
  for (const c of calls) {
    check(
      c?.id &&
        c.function?.name &&
        typeof c.function.arguments === 'string' &&
        c.function.arguments.length <= 65536,
      'Invalid tool call',
      502,
    )
    try {
      const args = JSON.parse(c.function.arguments)
      if (!args || typeof args !== 'object' || Array.isArray(args)) throw new InvalidStream()
    } catch {
      throw new InvalidStream()
    }
  }
  const message = {
    role: 'assistant',
    content: content || null,
    ...(reasoning ? { reasoning_content: reasoning } : {}),
    ...(calls.length ? { tool_calls: calls } : {}),
  }
  return { message, calls: calls.map((t) => ({ call_id: uid(), provider_id: t.id, ...t.function })), usage }
}
