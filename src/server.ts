import { Hono, type Context } from 'hono'
import { createAdaptorServer, type HttpBindings } from '@hono/node-server'
import { streamSSE } from 'hono/streaming'
import { getMimeType } from 'hono/utils/mime'
import { existsSync, readFileSync, readdirSync, unlinkSync } from 'node:fs'
import { spawn, type ChildProcess } from 'node:child_process'
import type { Server } from 'node:http'
import { once } from 'node:events'
import { setTimeout as delay } from 'node:timers/promises'
import { z } from 'zod'
import {
  atomic,
  capabilities,
  check,
  equal,
  loopback,
  memorySettings,
  Problem,
  settings,
  uid,
  type Row,
} from './runtime.js'
import { finalStates, Store } from './store.js'
import { Models } from './models.js'
import { Agent } from './agent.js'
import { Feishu } from './feishu.js'
import { Pool } from './transport.js'
import { preview } from './jobs.js'
const web = new URL('../web/', import.meta.url)
const assets = new Map(
  readdirSync(web)
    .filter((n) => /\.(html|js|css|svg)$/.test(n))
    .map((n) => [n, readFileSync(new URL(n, web))]),
)
async function readBody(c: Context, limit: number) {
  const chunks: Buffer[] = []
  let length = 0
  check(Number(c.req.header('content-length') ?? 0) <= limit, 'Request too large', 413)
  const reader = c.req.raw.body?.getReader()
  if (reader)
    try {
      for (;;) {
        const { done, value } = await reader.read()
        if (done) break
        length += value.length
        check(length <= limit, 'Request too large', 413)
        chunks.push(Buffer.from(value))
      }
    } finally {
      reader.releaseLock()
    }
  return Buffer.concat(chunks)
}
const json = async (c: Context): Promise<Row> => {
  const text = (await readBody(c, 1024 ** 2)).toString('utf8')
  if (!text) return {}
  try {
    const item = JSON.parse(text)
    check(item && typeof item === 'object' && !Array.isArray(item), 'Expected JSON object')
    return item
  } catch {
    throw new Problem(422, 'Invalid JSON request')
  }
}
function number(value: string | undefined, defaultValue: number) {
  return value === undefined ? defaultValue : z.coerce.number().int().nonnegative().parse(value)
}
function response(bytes: Buffer, mime: string) {
  return new Response(new Uint8Array(bytes), {
    headers: { 'content-type': mime, 'cache-control': 'no-store', 'x-content-type-options': 'nosniff' },
  })
}
export async function serve(
  host: string,
  port: number,
  token: string,
  secret: string | Record<string, string>,
) {
  check(token && secret, 'Set HARNESS_API_TOKEN and HARNESS_WORKER_SECRET')
  const local = loopback(host)
  const app = new Hono<{ Bindings: HttpBindings; Variables: { ui: boolean; cli: boolean } }>()
  // Reserve the port before opening, migrating or recovering any existing runs.
  let ready = false
  const server = createAdaptorServer({
    fetch: (req, env) => (ready ? app.fetch(req, env) : new Response(null, { status: 503 })),
    overrideGlobalObjects: false,
  }) as Server
  const models = new Models(local),
    accounts = models.accounts
  server.listen(port, host)
  await once(server, 'listening')
  const pool = new Pool(server, secret)
  let s: Store, agent: Agent, feishu: Feishu
  try {
    s = new Store()
    try {
      agent = new Agent(s, models, pool)
      feishu = new Feishu(agent)
    } catch (e) {
      s.db.close()
      throw e
    }
  } catch (e) {
    pool.close()
    server.close()
    throw e
  }
  const { memory, jobs } = agent
  const powerFile = settings('keep-awake'),
    supported = local && process.platform === 'darwin' && existsSync('/usr/bin/caffeinate')
  let awake: ChildProcess | undefined
  function power(enabled = existsSync(powerFile)) {
    if (enabled && supported && (!awake || awake.exitCode !== null)) {
      awake = spawn('/usr/bin/caffeinate', ['-i', '-w', String(process.pid)], { stdio: 'ignore' })
      awake.on('error', () => {
        awake = undefined
      })
    }
    if (!enabled) {
      awake?.kill()
      awake = undefined
    }
    return { supported, enabled, active: !!awake?.pid && awake.exitCode === null }
  }
  app.onError((e, c) => {
    if (e instanceof Problem) return c.json({ detail: e.message }, e.status as 422)
    if (e instanceof z.ZodError || e instanceof RangeError || e instanceof SyntaxError)
      return c.json({ detail: 'Invalid request parameters.' }, 422)
    if (e.name === 'TimeoutError' || e.message === 'fetch failed')
      return c.json({ detail: 'Upstream service unavailable.' }, 502)
    console.error('API error', c.req.method, c.req.path, e.name)
    return c.json({ detail: 'Operation failed.' }, 500)
  })
  app.use('*', async (c, next) => {
    c.header('Cache-Control', 'no-store')
    c.header('X-Content-Type-Options', 'nosniff')
    await next()
  })
  app.get('/health', (c) => c.json({ status: 'ok' }))
  app.get('/', () => {
    const page = response(assets.get('index.html')!, 'text/html; charset=utf-8')
    page.headers.set(
      'Content-Security-Policy',
      "default-src 'self'; img-src 'self' blob:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
    )
    return page
  })
  app.get('/ui/:asset', async (c, next) => {
    const name = c.req.param('asset'),
      bytes = assets.get(name)
    if (!bytes || name === 'index.html') return next()
    return response(bytes, getMimeType(name) || 'application/octet-stream')
  })
  app.use('*', async (c, next) => {
    const h = (name: string) => c.req.header(name),
      peer = c.env.incoming.socket.remoteAddress || ''
    const direct =
      local &&
      loopback(peer) &&
      loopback(new URL(c.req.url).hostname) &&
      !['forwarded', 'x-forwarded-host', 'x-forwarded-for'].some((n) => h(n) !== undefined)
    const ui = direct && h('sec-fetch-site') === 'same-origin' && h('x-harness-ui') === '1'
    const cli = direct && h('sec-fetch-site') === undefined && h('origin') === undefined
    const authorized = equal(token, h('authorization')?.match(/^Bearer (.+)$/i)?.[1] || '')
    c.set('ui', ui)
    c.set('cli', cli && authorized)
    if (c.req.path.startsWith('/ui/')) check(ui, 'Local browser access required', 403)
    else {
      check(
        authorized || (ui && !c.req.path.startsWith('/cli/') && c.req.path !== '/v1/chat/completions'),
        'Bearer authentication required',
        401,
      )
      if (c.req.path.startsWith('/cli/') && (local || c.req.path !== '/cli/runs'))
        check(authorized && cli, 'Local CLI required', 403)
    }
    await next()
  })
  app.get('/ui/providers', (c) => c.json(models.status()))
  app.get('/ui/model', (c) => c.json(models.summary()))
  app.put('/ui/model', async (c) => {
    models.save({ name: models.current?.name, ...(await json(c)) }, models.active ?? undefined)
    return c.json(models.summary())
  })
  app.post('/ui/providers', async (c) => {
    models.save(await json(c))
    return c.json(models.status(), 201)
  })
  app.post('/ui/providers/:action', async (c) => {
    const op = c.req.param('action')
    check(['models', 'test'].includes(op), 'Invalid operation', 404)
    return c.json(await models.probe(await json(c), op === 'models'))
  })
  app.put('/ui/providers/:id', async (c) => {
    models.save(await json(c), c.req.param('id'))
    return c.json(models.status())
  })
  app.put('/ui/providers/:id/activate', async (c) => {
    models.activate(c.req.param('id'), (await json(c)).model)
    return c.json(models.status())
  })
  app.delete('/ui/providers/:id', (c) => {
    models.remove(c.req.param('id'))
    return c.json(models.status())
  })
  app.get('/cli/model', (c) => c.json(models.cli()))
  app.put('/cli/model', async (c) => c.json(models.cli(z.string().parse((await json(c)).selector))))
  app.get('/ui/capabilities', (c) => c.json(capabilities()))
  app.put('/ui/capabilities', async (c) => c.json(capabilities(await json(c))))
  app.get('/ui/memory/settings', (c) => c.json(memorySettings()))
  app.put('/ui/memory/settings', async (c) => c.json(memorySettings(await json(c))))
  app.get('/ui/power', (c) => c.json(power()))
  app.put('/ui/power', async (c) => {
    check(supported, 'Unsupported platform', 409)
    const enabled = z.boolean().parse((await json(c)).enabled)
    if (enabled) atomic(powerFile, '')
    else if (existsSync(powerFile)) unlinkSync(powerFile)
    return c.json(power(enabled))
  })
  const instanceId = uid()
  let restart: (() => void) | undefined
  app.get('/ui/service', (c) => c.json({ instance_id: instanceId, can_restart: !!restart }))
  app.post('/ui/service/restart', (c) => {
    check(restart, '当前启动方式不支持从网页重启服务。', 409)
    check(
      !s.one("SELECT 1 FROM runs WHERE status IN ('queued','running','awaiting_approval') LIMIT 1") &&
        !s.one("SELECT 1 FROM background_tasks WHERE status='running' AND is_daemon=0 LIMIT 1"),
      '还有任务在排队、运行或等待审批，请先处理这些任务再重启。',
      409,
    )
    // Stop accepting work now, but let the response reach the browser before shutdown.
    ready = false
    clearInterval(timer)
    c.env.outgoing.once('close', restart)
    return c.json({ instance_id: instanceId }, 202)
  })
  app.post('/ui/chatgpt/login', async (c) => c.json(await accounts.start((await json(c)).profile)))
  app.on(['GET', 'DELETE'], '/ui/chatgpt/login/:ticket', (c) => {
    check(accounts.login && accounts.login.id === c.req.param('ticket'), 'Login not found', 404)
    if (c.req.method === 'DELETE') accounts.stop()
    return c.json(accounts.login)
  })
  app.on(['POST', 'PUT', 'DELETE'], '/ui/chatgpt/accounts/:id/:action?', async (c) => {
    const id = c.req.param('id'),
      action = c.req.param('action'),
      body = await json(c)
    accounts.account(id)
    switch (c.req.method + '/' + (action || '')) {
      case 'POST/models':
        return c.json(await accounts.catalog(id))
      case 'POST/retry':
        accounts.limited.delete(id)
        break
      case 'PUT/activate':
        accounts.select(id, body.model)
        break
      case 'PUT/feishu':
        accounts.bind(id, body)
        break
      case 'DELETE/feishu':
        accounts.bind(id)
        break
      case 'DELETE/':
        return c.json({ revoked: await accounts.logout(id) })
      case 'POST/test':
        await models.complete(
          { model_provider_id: id, model_id: body.model },
          [{ role: 'user', content: 'Reply OK.' }],
          [],
          c.req.raw.signal,
          () => {},
        )
        break
      default:
        return c.notFound()
    }
    return c.json({ ok: true })
  })
  app.get('/v1/settings/feishu', (c) => c.json(feishu.status()))
  app.put('/v1/settings/feishu', async (c) => c.json(await feishu.save(await json(c))))
  app.post('/v1/settings/feishu/registration', (c) =>
    c.json(feishu.register(c.req.query('mode') || 'create'), 202),
  )
  app.on(['GET', 'DELETE'], '/v1/settings/feishu/registration/:id', (c) => {
    check(feishu.registration?.id === c.req.param('id'), 'Registration expired', 404)
    if (c.req.method === 'DELETE') {
      feishu.registrationAbort?.abort()
      feishu.registration = undefined
      return c.body(null, 204)
    }
    return c.json(feishu.registration)
  })
  app.get('/ui/memory/documents', (c) => c.json(memory.names()))
  app.on(['GET', 'PUT'], '/ui/memory/documents/:name{.+}', async (c) =>
    c.json(
      memory.document(
        c.req.param('name'),
        c.req.method === 'PUT' ? await json(c) : undefined,
        number(c.req.query('version'), 0),
      ),
    ),
  )
  app.post('/v1/memory', async (c) => c.json(memory.remember(await json(c))))
  app.on(['GET', 'DELETE'], '/v1/memory/:id?/:op?/:key?/:sub?', (c) => {
    const sid = z.string().parse(c.req.query('session_id')),
      q = c.req.query('q') || '',
      { id, op = '', key = '', sub = '' } = c.req.param()
    if (!id || id === 'profile') {
      const list = memory.search(sid, q)
      return c.json(id ? list.filter((i) => i.kind === 'preference').slice(0, 10) : list)
    }
    if (id === 'history') {
      const list = memory.history(
        sid,
        key ? '' : q,
        number(c.req.query('limit'), 10),
        ['recent', 'search'].includes(op) ? undefined : op,
      )
      if (['recent', 'search'].includes(op)) return c.json(list)
      check(list.length, 'History not found', 404)
      if (!key) return c.json(list[0])
      const offset = number(c.req.query('offset'), 0)
      return c.json(memory.slice(sid, op, key, sub, offset))
    }
    return c.json(memory.item(sid, id, c.req.method === 'DELETE' ? 'forget' : op))
  })
  app.get('/v1/schedules', (c) => c.json(jobs.list()))
  app.post('/v1/schedules', async (c) => c.json(jobs.save(await json(c)), 201))
  app.post('/v1/schedules/preview', async (c) => c.json(preview(await json(c))))
  app.get('/v1/schedules/:id', (c) => c.json(jobs.get(c.req.param('id'))))
  app.patch('/v1/schedules/:id', async (c) => c.json(jobs.save(await json(c), c.req.param('id'))))
  app.delete('/v1/schedules/:id', (c) => c.json(jobs.change(c.req.param('id'), 'delete')))
  app.get('/v1/schedules/:id/history', (c) =>
    c.json(jobs.history(c.req.param('id'), number(c.req.query('limit'), 50))),
  )
  app.post('/v1/schedules/:id/:op', (c) => c.json(jobs.change(c.req.param('id'), c.req.param('op'))))
  app.get('/v1/tasks', (c) =>
    c.json(jobs.tasks(c.req.query('session_id'), c.req.query('status'), number(c.req.query('limit'), 100))),
  )
  app.get('/v1/tasks/:id', async (c) => c.json(await jobs.task(c.req.param('id'))))
  app.get('/v1/tasks/:id/logs', async (c) =>
    c.json(await jobs.task(c.req.param('id'), 'logs', number(c.req.query('tail'), 200))),
  )
  app.post('/v1/tasks/:id/kill', async (c) => c.json(await jobs.task(c.req.param('id'), 'kill')))
  app.get('/v1/workers', (c) => c.json(pool.list()))
  app.get('/v1/sessions', (c) => c.json(s.sessions(c.req.query('channel') ?? null)))
  app.get('/v1/sessions/:id/runs', (c) => {
    const id = c.req.param('id')
    check(s.one('SELECT 1 FROM sessions WHERE id=?', id), 'Session not found', 404)
    return c.json(
      s.all('SELECT id FROM runs WHERE session_id=? ORDER BY created_at,id', id).map((r) => s.run(r.id)),
    )
  })
  app.post('/v1/uploads', async (c) => {
    check(c.req.header('content-type') === 'application/octet-stream', 'Use application/octet-stream', 415)
    return c.json(
      s.saveFile(
        null,
        'upload',
        decodeURIComponent(c.req.header('x-file-name') || ''),
        await readBody(c, 20 * 1024 ** 2),
      ),
      201,
    )
  })
  app.get('/v1/runs', (c) =>
    c.json(
      s.all(
        'SELECT id,session_id,substr(task,1,160) task,status,updated_at FROM runs ORDER BY updated_at DESC,id DESC LIMIT 100',
      ),
    ),
  )
  app.post('/v1/runs', async (c) => {
    if (c.get('ui')) check(!accounts.status().selected, '请刷新页面确认模型。', 409)
    return c.json(agent.start(await json(c)), 202)
  })
  app.post('/cli/runs', async (c) => {
    const plan = local ? accounts.status().selected : null
    if (plan) accounts.check(plan.id, plan.model)
    return c.json(agent.start(await json(c), plan ?? undefined), 202)
  })
  app.post('/ui/chatgpt/runs', async (c) => {
    const p = await json(c),
      selected = accounts.status().selected
    check(
      selected && selected.id === p.chatgpt?.id && selected.model === p.chatgpt.model,
      '请刷新页面确认模型。',
      409,
    )
    accounts.check(selected.id, selected.model)
    return c.json(agent.start(p, selected), 202)
  })
  app.get('/v1/runs/:id', (c) => c.json(s.run(c.req.param('id'))))
  app.get('/v1/runs/:id/events', (c) => {
    const id = c.req.param('id')
    s.run(id)
    return c.json(s.events(id, number(c.req.query('after'), 0)))
  })
  app.get('/v1/runs/:id/skill-review', (c) => {
    const id = c.req.param('id')
    s.run(id)
    const review = s.one('SELECT status,result FROM skill_review_jobs WHERE run_id=?', id)
    return c.json(
      review?.status === 'done' && review.result
        ? JSON.parse(review.result)
        : { status: review?.status ?? 'not_scheduled' },
    )
  })
  app.get('/v1/runs/:id/files', (c) => c.json(s.run(c.req.param('id')).files))
  app.get('/v1/runs/:id/files/:fid', (c) => {
    const file = s.one(
      'SELECT * FROM run_files WHERE run_id=? AND id=?',
      c.req.param('id'),
      c.req.param('fid'),
    )
    check(file, 'File missing', 404)
    const data = s.readFile(file),
      range = /^bytes=0-(\d+)$/.exec(c.req.header('range') || '')
    const end = range ? Math.min(+range[1] + 1, data.length) : data.length
    const r = response(data.subarray(0, end), 'application/octet-stream')
    r.headers.set('Content-Disposition', "attachment; filename*=UTF-8''" + encodeURIComponent(file.name))
    r.headers.set('Content-Security-Policy', "default-src 'none'; sandbox")
    if (range && end) {
      r.headers.set('Content-Range', `bytes 0-${end - 1}/${data.length}`)
      return new Response(r.body, { headers: r.headers, status: 206 })
    }
    return r
  })
  app.get('/v1/runs/:id/artifacts/:name', (c) => {
    const path = s.filePath(c.req.param('id'), c.req.param('name'))
    check(existsSync(path), 'Artifact not found', 404)
    return response(readFileSync(path), getMimeType(path) || 'application/octet-stream')
  })
  app.get('/v1/runs/:id/browser', async (c) => {
    const id = c.req.param('id'),
      path = s.filePath(id, 'browser.jpg')
    const live = await agent.frame(id),
      frame = live ?? (existsSync(path) ? readFileSync(path) : null)
    if (!frame) return c.body(null, 204)
    const r = response(frame, 'image/jpeg')
    r.headers.set('X-Browser-Frame', live ? 'live' : 'final')
    return r
  })
  app.get('/v1/runs/:id/browser/stream', (c) => {
    const id = c.req.param('id')
    s.run(id)
    return streamSSE(c, async (stream) => {
      while (!stream.aborted && !agent.closing && !finalStates.includes(s.run(id).status)) {
        const frame = await agent.frame(id).catch(() => null)
        if (frame) await stream.writeSSE({ data: frame.toString('base64') })
        else await stream.write(': waiting\n\n')
        await stream.sleep(frame ? 250 : 500)
      }
      if (!stream.aborted) await stream.writeSSE({ event: 'end', data: 'done' })
    })
  })
  app.on(['POST', 'PATCH'], '/v1/runs/:id/:op', async (c) => {
    const { id, op } = c.req.param()
    check(
      c.req.method === 'POST'
        ? ['cancel', 'compact', 'approve', 'resume'].includes(op)
        : op === 'approval-mode',
      'Unsupported operation',
      404,
    )
    if (op !== 'cancel' && s.run(id).model_provider_id?.startsWith('siwc-'))
      check(
        c.get('ui') || (c.get('cli') && c.req.header('X-Harness-CLI') === '1'),
        'Local model access only',
        403,
      )
    return c.json(
      await agent.change(id, op, await json(c)),
      ['approve', 'resume', 'compact'].includes(op) ? 202 : 200,
    )
  })
  app.post('/v1/chat/completions', async (c) => {
    const p = await json(c),
      messages = z
        .array(z.object({ role: z.enum(['user', 'system', 'developer', 'assistant']), content: z.string() }))
        .min(1)
        .max(32)
        .parse(p.messages)
    check(
      !p.stream && messages.at(-1)?.role === 'user',
      'Use non-streaming requests ending with a user message',
    )
    const model = models.current?.model
    check(!p.model || p.model === model, 'Model mismatch', 404)
    const task =
      messages.length === 1
        ? messages[0].content
        : messages.map((m) => m.role + ': ' + m.content).join('\n\n')
    let r = agent.start({ task, session_id: p.session_id, worker_id: p.worker_id })
    for (let i = 0; i < 400 && ['running', 'queued'].includes(r.status) && !agent.closing; i++) {
      await delay(150)
      r = s.run(r.id)
    }
    if (r.status !== 'completed')
      return c.json({ detail: { run_id: r.id, status: r.status, error: r.error } }, 409)
    return c.json({
      id: 'chatcmpl-' + r.id,
      object: 'chat.completion',
      created: Math.floor(Date.parse(r.created_at) / 1000),
      model,
      session_id: r.session_id,
      run_id: r.id,
      choices: [{ index: 0, message: { role: 'assistant', content: r.output }, finish_reason: 'stop' }],
    })
  })
  ready = true
  power()
  void feishu.connect().catch(() => {
    feishu.state = 'error'
  })
  let tick = 0,
    poll: Promise<void> | undefined
  const timer = setInterval(() => {
    if (pool.list().some((w) => w.connected)) jobs.tick()
    agent.learning.tick()
    void feishu.deliver().catch(() => {
      console.error('Feishu delivery failed')
    })
    if (++tick % 3 === 0) {
      poll ??= jobs
        .poll()
        .catch(() => {
          console.error('Task refresh failed')
        })
        .finally(() => {
          poll = undefined
        })
    }
  }, 1000)
  const address = server.address()
  check(address && typeof address !== 'string', 'No TCP address')
  return {
    port: address.port,
    pool,
    enableRestart(request: () => void) {
      restart = request
    },
    async close() {
      clearInterval(timer)
      power(false)
      accounts.stop()
      server.close()
      server.closeAllConnections()
      await agent.stop()
      pool.close()
      await feishu.close()
      await poll
      s.db.close()
    },
  }
}
