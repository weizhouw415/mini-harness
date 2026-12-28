import { createHash, randomBytes, randomUUID } from 'node:crypto'
import { existsSync, readdirSync, unlinkSync } from 'node:fs'
import { createServer } from 'node:http'
import { once } from 'node:events'
import { createRemoteJWKSet, jwtVerify } from 'jose'
import { atomic, check, equal, readJSON, settings, uid, type Row } from './runtime.js'

export const resource = 'https://api.openai.com/v1'
const issuer = 'https://auth.openai.com'
const dynamic = 'dynamic_agent_client'
const scope = 'chatgpt.tokens.use.direct'
const jwks = createRemoteJWKSet(new URL(issuer + '/.well-known/jwks.json'))
const root = settings('siwc')
const file = (name: string) => settings('siwc/' + name + '.json')
const read = (name: string) => readJSON<Row>(file(name), {})
const write = (name: string, value: Row) => atomic(file(name), JSON.stringify(value))
const remove = (name: string) => {
  if (existsSync(file(name))) unlinkSync(file(name))
}
const random = () => randomBytes(32).toString('base64url')
const profilePattern = /^siwc-[0-9a-f]{32}$/
const reconnect = '请在模型设置中重新连接 ChatGPT 账号。'
async function token(request: Record<string, string>, before?: Row) {
  const result = await fetch(issuer + '/api/accounts/oauth/token', {
    method: 'POST',
    redirect: 'error',
    signal: AbortSignal.timeout(18000),
    body: new URLSearchParams({ ...request, resource }),
  })
  check(result.ok, reconnect, 502)
  const body = (await result.json()) as Row
  const scopes = body.scope?.split(/\s+/) ?? before?.scopes ?? []
  check(
    body.access_token &&
      body.token_type?.toLowerCase() === 'bearer' &&
      Number.isInteger(body.expires_in) &&
      body.expires_in > 0 &&
      (!scopes.includes('offline_access') || body.refresh_token),
    reconnect,
    502,
  )
  return {
    scopes,
    access_token: body.access_token,
    refresh_token: body.refresh_token,
    id_token: body.id_token || before?.id_token,
    expires_at: Date.now() / 1000 + body.expires_in,
    earliest_refresh_at: body.earliest_refresh_at,
  }
}
export class Accounts {
  limited = new Set<string>()
  refreshing = new Map<string, Promise<string>>()
  login?: Row
  stop = () => {}
  account(id: string) {
    check(profilePattern.test(id), 'Invalid profile')
    const a = read(id)
    check(a.client_id, reconnect, 409)
    return a
  }
  status() {
    const profiles = (existsSync(root) ? readdirSync(root) : [])
      .filter((f) => /^siwc-[a-f0-9]{32}\.json$/.test(f))
      .sort()
      .map((f) => {
        const id = f.slice(0, -5),
          a = this.account(id)
        return {
          id,
          label: a.label,
          connected: !!a.session,
          limited: this.limited.has(id),
          granted: !!a.session?.scopes.includes(scope),
          models: (a.models ?? []).map((m: Row) => ({ slug: m.slug, display_name: m.display_name })),
        }
      })
    const s = read('selected'),
      selected = s.id ? { id: s.id, model: s.model } : null
    const feishu = readJSON<Row>(settings('feishu.json'), {}),
      b = read('feishu')
    return {
      profiles,
      selected,
      ready: profiles.some(
        (p) =>
          p.id === selected?.id &&
          p.granted &&
          !p.limited &&
          p.models.some((m: Row) => m.slug === selected?.model),
      ),
      feishu: {
        app_id: feishu.app_id || '',
        open_ids: feishu.enabled ? feishu.allowed_open_ids : [],
        binding:
          b.id && feishu.enabled && feishu.app_id === b.app_id && feishu.allowed_open_ids?.includes(b.open_id)
            ? { app_id: b.app_id, open_id: b.open_id, id: b.id, model: b.model }
            : null,
      },
    }
  }
  check(id: string, model: string) {
    const a = this.account(id)
    check(!this.limited.has(id), 'ChatGPT 套餐已达限额，请检查用量并手动重试。', 429)
    check(a.session?.scopes.includes(scope) && a.models?.some((m: Row) => m.slug === model), reconnect, 409)
  }
  select(id: string, model: string) {
    this.check(id, model)
    write('selected', { id, model })
  }
  useApi() {
    remove('selected')
  }
  bind(id: string, value?: Row) {
    if (!value) {
      if (read('feishu').id === id) remove('feishu')
      return
    }
    const { model, app_id, open_id } = value,
      f = this.status().feishu
    this.check(id, model)
    check(app_id && app_id === f.app_id && f.open_ids?.includes(open_id), '请确认飞书允许名单。', 409)
    write('feishu', { id, model, app_id, open_id })
  }
  async access(id: string): Promise<string> {
    if (this.refreshing.has(id)) return this.refreshing.get(id)!
    const a = this.account(id),
      session = a.session,
      now = Date.now() / 1000
    check(!this.limited.has(id) && session?.scopes.includes(scope), reconnect, 409)
    if (session.expires_at > now + 60 || (session.earliest_refresh_at > now && session.expires_at > now))
      return session.access_token
    check(session.refresh_token, reconnect, 409)
    const job = token(
      { grant_type: 'refresh_token', client_id: a.client_id, refresh_token: session.refresh_token },
      session,
    )
      .then((renewed) => {
        const current = this.account(id)
        check(current.session?.refresh_token === session.refresh_token, reconnect, 409)
        write(id, { ...current, session: renewed })
        check(renewed.scopes.includes(scope), reconnect, 409)
        return renewed.access_token
      })
      .finally(() => this.refreshing.delete(id))
    this.refreshing.set(id, job)
    return job
  }
  async catalog(id: string) {
    const key = await this.access(id)
    const r = await fetch(resource + '/models', {
      headers: { Authorization: 'Bearer ' + key },
      redirect: 'error',
      signal: AbortSignal.timeout(20000),
    })
    check(r.ok, '无法获取套餐模型', 502)
    const models = (((await r.json()) as Row).models ?? [])
      .filter(
        (m: Row) =>
          m?.visibility === 'list' && typeof m.slug === 'string' && m.slug.length && m.slug.length <= 256,
      )
      .map((m: Row) => ({ slug: m.slug, display_name: m.display_name || m.slug }))
    const a = this.account(id)
    check(a.session && models.length, '该账号尚未返回可用的套餐模型。', 409)
    write(id, { ...a, models })
    return { models }
  }
  async logout(id: string) {
    if (this.login?.profile === id) this.stop()
    await this.refreshing.get(id)?.catch(() => {})
    const { session, ...account } = this.account(id)
    this.bind(id)
    this.limited.delete(id)
    write(id, account)
    if (!session?.refresh_token) return true
    return fetch(issuer + '/api/accounts/oauth/revoke', {
      method: 'POST',
      redirect: 'error',
      signal: AbortSignal.timeout(5000),
      body: new URLSearchParams({
        token: session.refresh_token,
        token_type_hint: 'refresh_token',
        client_id: account.client_id,
      }),
    }).then(
      (r) => r.ok,
      () => false,
    )
  }
  async start(profile?: string) {
    check(this.login?.status !== 'waiting', '已有登录正在进行。', 409)
    const old = profile ? this.account(profile) : {},
      client = old.client_id || dynamic
    if (!read('host').id) write('host', { id: 'urn:uuid:' + randomUUID() })
    const state = random(),
      nonce = random(),
      verifier = random() + random(),
      id = uid()
    const login: Row = (this.login = {
      id,
      profile,
      status: 'waiting',
      error: '',
      granted: false,
      welcome: false,
    })
    let addr = '',
      claimed = false
    const listener = createServer({ headersTimeout: 5000 }, async (req, res) => {
      res.setHeader('Cache-Control', 'no-store')
      res.setHeader('Referrer-Policy', 'no-referrer')
      res.setHeader('Content-Type', 'text/plain; charset=utf-8')
      try {
        check(
          req.method === 'GET' && req.headers.host === addr && login.status === 'waiting' && !claimed,
          'Invalid callback',
        )
        const uri = 'http://' + addr,
          redirect = uri + '/auth/callback'
        const url = new URL(req.url!, uri)
        check(url.origin === uri, 'Invalid origin')
        if (url.pathname === '/start/' + id) {
          const params = new URLSearchParams({
            client_id: client,
            response_type: 'code',
            redirect_uri: redirect,
            resource,
            state,
            nonce,
            scope: 'openid profile email offline_access resource.invoke ' + scope,
            ext_agent_host_id: read('host').id,
            code_challenge_method: 'S256',
            code_challenge: createHash('sha256').update(verifier).digest('base64url'),
          })
          if (client === dynamic) params.set('agent_name_hint', 'Mini Harness')
          if (old.session?.id_token) {
            params.set('id_token_hint', old.session.id_token)
            if (!old.session.scopes.includes(scope)) params.set('prompt', 'consent')
          }
          res.writeHead(302, { Location: issuer + '/api/accounts/authorize?' + params })
          res.end()
          return
        }
        const p = url.searchParams
        check(
          url.pathname === '/auth/callback' &&
            p.getAll('state').length === 1 &&
            equal(state, p.get('state') || ''),
          'Invalid state',
        )
        claimed = true
        try {
          const client_id = p.get('client_id') ?? client,
            code = p.get('code')
          check(
            !p.has('error') &&
              p.getAll('iss').length <= 1 &&
              (p.get('iss') ?? issuer) === issuer &&
              p.getAll('client_id').length <= 1 &&
              client_id &&
              client_id.length <= 512 &&
              client_id !== dynamic &&
              (client === dynamic || client === client_id) &&
              code &&
              p.getAll('code').length === 1,
            'Invalid login',
          )
          const session = await token({
            client_id,
            code,
            code_verifier: verifier,
            redirect_uri: redirect,
            grant_type: 'authorization_code',
          })
          const { payload } = await jwtVerify(session.id_token, jwks, {
            issuer,
            audience: client_id,
            algorithms: ['RS256'],
            requiredClaims: ['exp', 'sub', 'nonce'],
          })
          check(
            payload.nonce === nonce &&
              payload.sub &&
              (payload.azp ?? client_id) === client_id &&
              (!profile || payload.sub === old.subject) &&
              login.status === 'waiting',
            'Identity mismatch',
          )
          const key = profile || 'siwc-' + uid(),
            granted = session.scopes.includes(scope)
          write(key, {
            subject: payload.sub,
            client_id,
            label: (payload.email || 'ChatGPT') + ' · ' + key.slice(-6),
            session,
            models: granted ? (old.models ?? []) : [],
          })
          Object.assign(login, { profile: key, granted, welcome: granted && !existsSync(file('welcome')) })
          if (login.welcome) write('welcome', { seen: true })
          finish('complete')
          res.end('登录完成，请返回 Mini Harness 选择模型。')
        } catch {
          finish('error', reconnect)
          res.end('登录失败，请返回 Mini Harness。')
        }
      } catch {
        res.writeHead(400)
        res.end('Invalid login request')
      }
    })
    const timer = setTimeout(() => finish('error', '登录已超时。'), 300000)
    function finish(status: string, error = '') {
      if (login.status === 'waiting') {
        Object.assign(login, { status, error })
        clearTimeout(timer)
        listener.close()
      }
    }
    this.stop = () => finish('cancelled')
    listener.listen(0, '127.0.0.1')
    try {
      await once(listener, 'listening')
    } catch (e) {
      this.stop()
      throw e
    }
    const address = listener.address()
    check(address && typeof address === 'object', 'Login listener unavailable')
    addr = '127.0.0.1:' + address.port
    return { id, url: 'http://' + addr + '/start/' + id }
  }
}
