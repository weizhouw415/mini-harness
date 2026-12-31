import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, readFileSync, writeFileSync, existsSync, mkdirSync, readdirSync, rmSync } from 'node:fs'
import { join } from 'node:path'
import { tmpdir } from 'node:os'
import { once } from 'node:events'
import { createServer } from 'node:http'
import { DatabaseSync } from 'node:sqlite'
import { spawn } from 'node:child_process'
import { setTimeout as delay } from 'node:timers/promises'
import { launch } from '../dist/browser.js'
import { previewFile } from '../dist/preview.js'
import { schema } from '../dist/schema.js'
import { preview } from '../dist/jobs.js'
import { approval, dispatch } from '../dist/commands.js'
import { inside, safePath } from '../dist/runtime.js'

function temporary(t) {
  const dir = mkdtempSync(join(tmpdir(), 'mini-harness-test-'))
  t.after(() => rmSync(dir, { recursive: true, force: true }))
  return dir
}
async function wait(fn, timeout = 15000) {
  const end = Date.now() + timeout
  while (Date.now() < end) {
    const value = await fn()
    if (value) return value
    await delay(60)
  }
  throw new Error('Condition timed out')
}
function cleanEnv(home) {
  const env = { ...process.env, MINI_HARNESS_HOME: home }
  for (const k of Object.keys(env)) if (/^HARNESS_|^MINI_WORKER_|^MINI_DESKTOP_/.test(k)) delete env[k]
  return env
}
async function boot(t, home, opts = {}) {
  const child = spawn(process.execPath, ['dist/cli.js', 'local', '--headless', '--port', '0'], {
    env: { ...cleanEnv(home), ...opts },
  })
  let output = ''
  child.stderr.on('data', (data) => (output += data))
  child.stdout.on('data', (data) => (output += data))
  const done = once(child, 'exit')
  const stop = async () => {
    if (child.exitCode === null && !child.signalCode) {
      child.kill()
      await done
    }
  }
  t.after(stop)
  const origin = await wait(() => {
    assert.equal(child.exitCode, null, output)
    return output.match(/http:\/\/127.0.0.1:\d+/)?.[0]
  })
  const token = readFileSync(join(home, 'data/local.env'), 'utf8').match(/HARNESS_API_TOKEN=(.+)/)[1]
  async function req(path, method = 'GET', body, auth = 'api', status, headers = {}) {
    const h =
      auth === 'api'
        ? { authorization: 'Bearer ' + token }
        : auth === 'ui'
          ? { 'X-Harness-UI': '1', 'Sec-Fetch-Site': 'same-origin' }
          : {}
    const raw = Buffer.isBuffer(body)
    const res = await fetch(origin + path, {
      method,
      headers: {
        ...h,
        ...(body ? { 'content-type': raw ? 'application/octet-stream' : 'application/json' } : {}),
        ...headers,
      },
      body: body ? (raw ? body : JSON.stringify(body)) : undefined,
    })
    const text = await res.text()
    if (status) assert.equal(res.status, status, path + ' ' + text.slice(0, 300))
    else assert.ok(res.ok, path + ' ' + text.slice(0, 300))
    return text && res.headers.get('content-type')?.includes('json') ? JSON.parse(text) : text
  }
  async function awaitRun(id, status = 'completed') {
    return wait(async () => {
      const run = await req('/v1/runs/' + id)
      if (run.status === status) return run
      assert(!['failed', 'cancelled', 'paused'].includes(run.status), JSON.stringify(run))
    }, 30000)
  }
  return { req, origin, stop, token, awaitRun }
}
async function mock(t) {
  const requests = []
  const replies = []
  const server = createServer(async (req, res) => {
    if (req.method === 'GET' && req.url === '/v1/models') {
      res.end(JSON.stringify({ data: [{ id: 'mock' }, { id: 'mock' }, { id: 'other' }] }))
      return
    }
    if (req.method === 'GET') {
      res.writeHead(200, { 'content-type': 'text/html; charset=utf-8' })
      res.end('<title>Fixture</title><button id="save">Save</button><input aria-label="Name">')
      return
    }
    let data = ''
    for await (const part of req) data += part
    const body = JSON.parse(data)
    requests.push({ body, sid: req.headers['x-harness-session-id'] })
    const response = replies.shift() ?? '测试完成'
    if (typeof response === 'function') return response(res, body)
    res.writeHead(200, { 'content-type': 'text/event-stream' })
    const push = (delta, finish_reason = null) =>
      res.write('data: ' + JSON.stringify({ choices: [{ index: 0, delta, finish_reason }] }) + '\r\n\r\n')
    if (typeof response === 'string') {
      push({ content: response.slice(0, 1) })
      push({ content: response.slice(1) }, 'stop')
    } else {
      const args = JSON.stringify(response)
      push({
        tool_calls: [
          {
            index: 0,
            id: 'call' + requests.length,
            type: 'function',
            function: { name: 'bash', arguments: args.slice(0, 6) },
          },
        ],
      })
      push({ tool_calls: [{ index: 0, function: { arguments: args.slice(6) } }] }, 'tool_calls')
    }
    res.end('data: [DONE]\n\n')
  })
  server.listen(0, '127.0.0.1')
  await once(server, 'listening')
  const url = 'http://127.0.0.1:' + server.address().port
  t.after(() => {
    server.close()
    server.closeAllConnections()
  })
  return { requests, replies, url, env: { HARNESS_MODEL: 'mock', HARNESS_LLM_BASE_URL: url + '/v1' } }
}
test('provider discovery, forced SSE during a connection test and non-streaming Chat Completions API', async (t) => {
  const model = await mock(t),
    { req } = await boot(t, temporary(t), model.env)
  const cfg = { base_url: model.env.HARNESS_LLM_BASE_URL, model: 'mock' }
  assert.deepEqual((await req('/ui/providers/models', 'POST', cfg, 'ui')).models, ['mock', 'other'])
  assert.equal((await req('/ui/providers/test', 'POST', cfg, 'ui')).ok, true)
  assert.equal(model.requests[0].body.stream, false)
  const body = { model: 'mock', messages: [{ role: 'user', content: '你好呀' }] }
  await req('/v1/chat/completions', 'POST', body, 'ui', 401)
  const answer = await req('/v1/chat/completions', 'POST', body)
  assert.equal(answer.choices[0].message.content, '测试完成')
  assert.equal((await req('/v1/runs/' + answer.run_id)).session_id, answer.session_id)
})
test('skill review on correction publishes a skill for the next worker run and backs up changes', async (t) => {
  const model = await mock(t),
    home = temporary(t),
    { req, awaitRun } = await boot(t, home, model.env)
  const first = await req('/v1/runs', 'POST', { task: 'make a chart' })
  await awaitRun(first.id)
  const file = join(home, 'data', 'skills', 'plot-chart', 'SKILL.md')
  const source = '---\nname: plot-chart\ndescription: Plot a chart\n---\nSteps and verification.\n'
  for (const action of ['create', 'update']) {
    const content = source + action
    model.replies.push('changed', JSON.stringify({ action, name: 'plot-chart', content }))
    const next = await req('/v1/runs', 'POST', { session_id: first.session_id, task: '不对，改成柱状图' })
    await awaitRun(next.id)
    const review = await wait(async () => {
      const result = await req('/v1/runs/' + next.id + '/skill-review')
      return ['failed', 'skipped', 'completed'].includes(result.status) && result
    })
    assert.equal(review.action, action, JSON.stringify(review))
    assert.equal(readFileSync(file, 'utf8'), content)
    if (action === 'update') {
      const trace = await req('/v1/runs/' + next.id + '/events')
      assert(
        trace.find((e) => e.type === 'worker_bound').data.skill_profiles.some((p) => p.name === 'plot-chart'),
      )
      const backups = join(home, 'data', 'skill-backups')
      assert.equal(readFileSync(join(backups, readdirSync(backups)[0]), 'utf8'), source + 'create')
    }
  }
})
test('legacy schema backup, token reuse, model isolation and local-only access', async (t) => {
  const home = temporary(t),
    data = join(home, 'data')
  mkdirSync(data)
  const db = new DatabaseSync(join(data, 'runs.sqlite3'))
  db.exec(schema)
  db.exec(`INSERT INTO sessions(id,created_at) VALUES('old','2020');
 INSERT INTO runs(id,session_id,workspace_id,task,status,created_at,updated_at,output) VALUES('one','old','old','旧消息','completed','2020','2020','已保存');
 INSERT INTO events(run_id,type,data,created_at) VALUES ('one','status','{"status":"completed"}','2020');
 INSERT INTO sessions(id,created_at) VALUES('other','2021');
 INSERT INTO runs(id,session_id,workspace_id,task,status,created_at,updated_at) VALUES('two','other','other','待处理','running','2021','2021');`)
  db.close()
  const legacy = { model: 'old-model', base_url: 'https://example.invalid/v1', api_key: 'do-not-expose' }
  writeFileSync(join(data, 'model.json'), JSON.stringify(legacy))
  const { req, token, stop } = await boot(t, home)
  assert.equal((await req('/v1/sessions/old/runs'))[0].output, '已保存')
  assert.equal((await req('/v1/runs/one/events'))[0].type, 'status')
  assert.equal((await req('/v1/runs/two')).status, 'paused')
  const backup = new DatabaseSync(join(data, 'backups', readdirSync(join(data, 'backups'))[0]), {
    readOnly: true,
  })
  assert.equal(backup.prepare("SELECT status FROM runs WHERE id='two'").get().status, 'running')
  backup.close()
  await req('/v1/workers', 'GET', null, 'none', 401)
  await req('/ui/providers', 'GET', null, 'api', 403)
  await req('/ui/providers', 'GET', null, 'ui', 403, { 'X-Forwarded-For': '127.0.0.1' })
  const providers = await req('/ui/providers', 'GET', null, 'ui')
  assert.equal(providers.providers[0].model, 'old-model')
  assert(!JSON.stringify(providers).includes(legacy.api_key))
  assert.deepEqual(JSON.parse(readFileSync(join(data, 'model.json'))), legacy)
  const changed = await req(
    '/ui/providers/default',
    'PUT',
    { model: 'new', name: 'test', base_url: 'http://localhost:3131/v1' },
    'ui',
  )
  assert.equal(changed.providers[0].has_api_key, false)
  assert.equal((await req('/v1/workers')).length, 3)
  await stop()
  const again = await boot(t, home)
  assert.equal(again.token, token)
  assert.equal(readdirSync(join(data, 'backups')).length, 1)
  assert.equal((await again.req('/v1/runs/one')).output, '已保存')
})
test('run, SSE, actual worker, manual approval, upload, deliverable, session and memory', async (t) => {
  const home = temporary(t),
    model = await mock(t)
  const { req, awaitRun, stop } = await boot(t, home, model.env)
  const file = await req('/v1/uploads', 'POST', Buffer.from('hello'), 'api', 201, {
    'x-file-name': 'note.txt',
  })
  model.replies.push(
    {
      command:
        'cat ' + file.path + ' > result.txt && printf " world" >> result.txt && harness register result.txt',
    },
    '处理完成',
  )
  const r = await req('/v1/runs', 'POST', {
    task: 'work',
    upload_ids: [file.id],
    route_by_tool: true,
    approval_mode: 'manual',
  })
  const pending = await awaitRun(r.id, 'awaiting_approval')
  const url = '/v1/runs/' + r.id
  await req(url + '/approve', 'POST', { call_id: 'invalid', approved: true }, 'api', 409)
  await req(url + '/approve', 'POST', { call_id: pending.approval.call_id, approved: true })
  const done = await awaitRun(r.id)
  assert.equal(done.output, '处理完成')
  const events = await req(url + '/events')
  assert(events.some((e) => e.type === 'assistant_delta'))
  assert.equal(events.filter((e) => e.type === 'tool_call').length, 1)
  const artifact = done.files.find((f) => f.source === 'output')
  assert(artifact, JSON.stringify(events))
  assert.equal(await req(url + '/files/' + artifact.id), 'hello world')
  assert.equal(
    await req(url + '/files/' + artifact.id, 'GET', null, 'api', 206, { range: 'bytes=0-4' }),
    'hello',
  )
  assert.equal(model.requests[0].sid, r.session_id)
  await req('/v1/runs', 'POST', { task: 'no', upload_ids: [file.id] }, 'api', 409)
  await req('/ui/memory/settings', 'PUT', { enabled: true, automatic: false, personal: true }, 'ui')
  const doc = await req('/ui/memory/documents/USER.md', 'GET', null, 'ui')
  await req('/ui/memory/documents/USER.md', 'PUT', { content: 'test', expected_version: doc.version }, 'ui')
  await req(
    '/ui/memory/documents/USER.md',
    'PUT',
    { content: 'lost', expected_version: doc.version },
    'ui',
    409,
  )
  const m = await req('/v1/memory', 'POST', {
    session_id: r.session_id,
    key: 'habit',
    content: '中文',
    scope: 'global',
  })
  assert(m.id)
  await stop()
  const b = await boot(t, home, model.env)
  assert.equal((await b.req('/ui/memory/documents/USER.md', 'GET', null, 'ui')).content, 'test')
  assert.equal((await b.req('/v1/memory?session_id=' + r.session_id))[0].content, '中文')
  model.replies.push({ command: 'cat result.txt' })
  const second = await b.req('/v1/runs', 'POST', {
    session_id: r.session_id,
    task: 'again',
    approval_mode: 'auto',
  })
  const secondDone = await b.awaitRun(second.id)
  assert.equal(secondDone.worker_id, done.worker_id)
  assert.equal(
    (await b.req('/v1/runs/' + second.id + '/events')).find((e) => e.type === 'tool_result').data.result
      .stdout,
    'hello world',
  )
  assert(JSON.stringify(model.requests.at(-1).body).includes('处理完成'))
})
test('schedules, tool rejection, cancellation and CLI', async (t) => {
  const model = await mock(t),
    home = temporary(t),
    { req, awaitRun, origin } = await boot(t, home, model.env)
  const job = await req('/v1/schedules', 'POST', {
    name: 'daily',
    task: 'say hello',
    every: '1h',
    paused: true,
  })
  assert.equal(job.status, 'paused')
  const tick = await req('/v1/schedules/' + job.id + '/run', 'POST')
  await awaitRun(tick.run_id)
  assert.equal((await req('/v1/schedules/' + job.id + '/history'))[0].run_status, 'completed')
  model.replies.push({ command: 'printf should-not-run' })
  const r = await req('/v1/runs', 'POST', { task: 'wait', approval_mode: 'manual' })
  const a = await awaitRun(r.id, 'awaiting_approval')
  await req('/v1/runs/' + r.id + '/approve', 'POST', { call_id: a.approval.call_id, approved: false })
  await awaitRun(r.id)
  assert(!(await req('/v1/runs/' + r.id + '/events')).some((e) => e.type === 'tool_call'))
  model.replies.push({ command: 'sleep 10' })
  const c = await req('/v1/runs', 'POST', { task: 'cancel', approval_mode: 'auto' })
  await wait(async () => (await req('/v1/runs/' + c.id + '/events')).some((e) => e.type === 'tool_call'))
  assert.equal((await req('/v1/runs/' + c.id + '/cancel', 'POST')).status, 'cancelled')
  const cli = spawn(
    process.execPath,
    ['dist/cli.js', 'run', 'cli', '--port', new URL(origin).port, '--wait'],
    { env: cleanEnv(home) },
  )
  let out = ''
  cli.stdout.on('data', (chunk) => (out += chunk))
  cli.stderr.on('data', (chunk) => (out += chunk))
  assert.equal((await once(cli, 'exit'))[0], 0, out)
  assert.equal(JSON.parse(out).status, 'completed')
})
test('standalone internal commands skip approval in every mode, worker actions keep their policy', () => {
  const worker = { desktop: true, environment: 'macos-desktop', bash: true, actions: ['click'] }
  const parse = (command) =>
    dispatch({ name: 'bash', arguments: JSON.stringify({ command }) }, { computer_use: true }, 'desktop')
  for (const command of [
    'harness memory remember "preference.name" "测试 名称"',
    'harness memory forget 123',
    'harness memory search "rm -rf"',
    'harness task kill 123',
    'harness schedule create --name test --task "git reset" --every 1h',
    'harness compact',
    'harness --help',
  ]) {
    const event = parse(command)
    for (const mode of ['auto', 'manual', 'legacy', 'allow'])
      assert.equal(approval(event, mode, worker), '', mode + ' ' + command)
  }
  assert.throws(() => parse('harness memory profile && rm -rf files'))
  assert.throws(() => parse('harness memory remember name "$(whoami)"'))
  assert(approval(parse('harness register report.txt && rm report.txt'), 'auto', worker))
  assert(approval(parse('harness computer click 10 20'), 'manual', worker))
  assert(approval(parse('printf ok'), 'legacy', worker))
})
test('workspace names, command rules and timezone preview', () => {
  for (const path of ['../x', 'x/../x', '/etc/passwd', 'foo\\bar', 'a//b', 'CON', 'a/..'])
    assert.throws(() => safePath(path))
  assert(
    approval({ tool: 'bash', arguments: { command: 'git reset --hard' } }, 'auto', {
      environment: 'cloud-browser',
      bash: true,
    }),
  )
  assert.throws(() =>
    dispatch(
      { name: 'bash', arguments: '{"command":"harness computer click 0 0 && echo x"}' },
      { computer_use: true },
      'desktop',
    ),
  )
  assert.equal(preview({ every: '2h' }).times.length, 5)
  assert.equal(preview({ cron: '0 9 * * *', timezone: 'Asia/Shanghai' }).times.length, 5)
  assert.equal(
    preview({ local_at: '2099-01-01T09:00', timezone: 'Asia/Shanghai' }).times[0].slice(0, 16),
    '2099-01-01T01:00',
  )
})
test(
  'real Chromium Web UI and browser worker',
  {
    skip:
      process.env.MINI_TEST_BROWSER !== '1' &&
      !['test:all', 'test:browser'].includes(process.env.npm_lifecycle_event),
  },
  async (t) => {
    const model = await mock(t),
      home = temporary(t),
      { req, origin, awaitRun } = await boot(t, home, model.env)
    const browser = await launch()
    t.after(() => browser.close())
    const page = await browser.newPage(),
      errors = []
    page.on('pageerror', (e) => errors.push(e.message))
    page.on('response', (r) => {
      if (r.status() >= 400) errors.push(r.url() + ' ' + r.status())
    })
    const mockWorker = async (route) => {
      const workers = await req('/v1/workers')
      workers.push({
        connected: true,
        worker_id: 'desktop',
        capabilities: { permissions: { post_events: false, screen_capture: false } },
      })
      await route.fulfill({ json: workers })
    }
    await page.route('**/v1/workers', mockWorker)
    await page.goto(origin)
    await page.getByText('桌面权限不足').click({ timeout: 5000 })
    assert.match(await page.locator('#missing-permissions').innerText(), /辅助功能.*屏幕与系统音频录制/)
    await page.unroute('**/v1/workers', mockWorker)
    await page.reload()
    await page.getByText('3 个 Worker 在线').waitFor({ timeout: 5000 })
    assert(await page.locator('#desktop-permissions').isHidden())
    await page.locator('#task').fill('你好')
    await page.locator('#send').click()
    await page.getByText('测试完成', { exact: true }).first().waitFor({ timeout: 10000 })
    assert.deepEqual(errors, [])
    model.replies.push(
      { command: 'harness browser navigate ' + model.url + ' --state' },
      { command: 'harness browser fill --ref b2 "abc" --observe' },
      'browser test done',
    )
    const run = await req('/v1/runs', 'POST', { task: 'browser', route_by_tool: true, approval_mode: 'auto' })
    const done = await awaitRun(run.id)
    const trace = await req('/v1/runs/' + run.id + '/events')
    const results = trace.filter((e) => e.type === 'tool_result').map((e) => e.data.result)
    assert.match(results[0].state ?? '', /Save/, JSON.stringify(results))
    assert.equal(results[1].value_matches, true, JSON.stringify(results))
    assert(done.files.some((f) => f.source === 'preview'))
    assert(JSON.stringify(model.requests.at(-1).body).includes('data:image/png;base64'))
    assert((await req('/v1/runs/' + run.id + '/browser')).length > 20)
  },
)

test(
  'real Chromium auto-saves power settings and keeps the current draft across service restart',
  {
    skip:
      !process.execve ||
      (process.env.MINI_TEST_BROWSER !== '1' &&
        !['test:all', 'test:browser'].includes(process.env.npm_lifecycle_event)),
  },
  async (t) => {
    const model = await mock(t)
    const { origin, req } = await boot(t, temporary(t), model.env)
    const browser = await launch()
    t.after(() => browser.close())
    const page = await browser.newPage()
    page.setDefaultTimeout(10000)
    await page.goto(origin)
    await page.locator('#task').fill('未发送的草稿')
    await page.locator('#settings').click()
    await page.getByRole('tab', { name: '后台运行' }).click()
    assert.equal(await page.locator('#panel-power').getByText('保存更改').count(), 0)
    const power = () => req('/ui/power', 'GET', null, 'ui')
    const { supported } = await power()
    const toggle = page.locator('#keep-awake')
    if (supported) {
      await toggle.click()
      await wait(async () => (await toggle.isEnabled()) && (await power()).active)
      await page.route('**/ui/power', (route) => route.fulfill({ status: 500 }), { times: 1 })
      await toggle.click()
      await page.getByText(/自动睡眠设置保存失败/).waitFor()
      assert(await toggle.isChecked())
    }
    const restart = page.getByRole('button', { name: '重启服务' })
    let requests = 0
    page.on('request', (r) => {
      if (r.url().endsWith('/ui/service/restart')) requests++
    })
    page.once('dialog', (d) => d.dismiss())
    await restart.click()
    assert.equal(requests, 0)
    page.once('dialog', (d) => d.accept())
    await restart.click()
    await page.getByText(/服务已重启/).waitFor({ timeout: 20000 })
    assert.equal(requests, 1)
    assert(await restart.isEnabled())
    if (supported) {
      assert((await power()).active)
      await toggle.click()
      await wait(async () => (await toggle.isEnabled()) && !(await power()).enabled)
      assert.equal((await power()).active, false)
    }
    await page.locator('#close-settings').click()
    assert.equal(await page.locator('#task').inputValue(), '未发送的草稿')
  },
)
test(
  'real Chromium offline video and macOS multipage PDF previews without optional binaries',
  {
    skip:
      process.env.MINI_TEST_BROWSER !== '1' &&
      !['test:all', 'test:browser'].includes(process.env.npm_lifecycle_event),
  },
  async (t) => {
    const browser = await launch()
    t.after(() => browser.close())
    const page = await browser.newPage()
    await page.setContent('<p>one</p><p style="break-before:page">two</p>')
    const pdf = await page.pdf()
    const base64 = await page.evaluate(async () => {
      const canvas = document.createElement('canvas')
      const ctx = canvas.getContext('2d')
      const recorder = new MediaRecorder(canvas.captureStream(10), { mimeType: 'video/webm;codecs=vp8' })
      const parts = []
      recorder.ondataavailable = (e) => parts.push(e.data)
      const done = new Promise((resolve) => {
        recorder.onstop = resolve
      })
      recorder.start()
      for (let i = 0; i < 8; i++) {
        ctx.fillStyle = i < 3 ? 'red' : 'green'
        ctx.fillRect(0, 0, 300, 150)
        await new Promise((resolve) => setTimeout(resolve, 100))
      }
      recorder.stop()
      await done
      const bytes = new Uint8Array(await new Blob(parts).arrayBuffer())
      return btoa(String.fromCharCode(...bytes))
    })
    const path = process.env.PATH
    try {
      process.env.PATH = temporary(t)
      if (process.platform === 'darwin') {
        const results = await previewFile('测'.repeat(64) + '.pdf', 'application/pdf', pdf, { pages: '1-3' })
        assert.equal(results.length, 2, JSON.stringify(results[0].text))
        assert.notEqual(results[0].name, results[1].name)
        assert(!results[0].data.equals(results[1].data))
      }
      const frames = await previewFile('check.webm', 'video/webm', Buffer.from(base64, 'base64'), {
        fps: 2,
        frames: 2,
      })
      assert.equal(frames.length, 2, frames[0]?.text)
      const { default: sharp } = await import('sharp')
      const rgb = await Promise.all(
        frames.map(async (f) => [...(await sharp(f.data).raw().toBuffer()).subarray(0, 3)]),
      )
      assert(rgb[0][0] > 200 && rgb[1][1] > 100, JSON.stringify(rgb))
    } finally {
      process.env.PATH = path
    }
  },
)
test('automatic extraction is scoped, forget redacts Markdown and stops automatic resurrection', async (t) => {
  const home = temporary(t),
    model = await mock(t)
  const { req, awaitRun } = await boot(t, home, model.env)
  const settings = '/ui/memory/settings'
  await req(settings, 'PUT', { enabled: true, automatic: true, personal: true }, 'ui')
  const extracted = JSON.stringify({
    memories: [{ key: 'preference.locale', kind: 'preference', content: 'prefer Mandarin' }],
  })
  model.replies.push('ok', extracted)
  const run = await req('/v1/runs', 'POST', { task: 'I prefer Mandarin.' })
  await awaitRun(run.id)
  const query = '?session_id=' + run.session_id
  const memory = await wait(async () => (await req('/v1/memory' + query))[0])
  const doc = '/ui/memory/documents/USER.md'
  const version = await req(doc, 'GET', null, 'ui')
  assert.match(version.content, /prefer Mandarin/)
  const again = await req('/v1/runs', 'POST', { task: 'new conversation' })
  await awaitRun(again.id)
  assert(JSON.stringify(model.requests.at(-1).body.messages).includes('prefer Mandarin'))
  await req('/v1/memory/' + memory.id + query, 'DELETE')
  assert(!(await req(doc, 'GET', null, 'ui')).content.includes('prefer Mandarin'))
  assert(
    !(await req(doc + '?version=' + version.version, 'GET', null, 'ui')).content.includes('prefer Mandarin'),
  )
  model.replies.push(extracted)
  await wait(() => model.requests.length >= 4)
  await delay(250)
  assert.equal((await req('/v1/memory' + query)).length, 0)
  await req(settings, 'PUT', { enabled: true, automatic: false, personal: true }, 'ui')
  const before = model.requests.length
  const last = await req('/v1/runs', 'POST', { task: 'do not extract' })
  await awaitRun(last.id)
  await delay(1300)
  assert.equal(model.requests.length, before + 1)
})
test('local UI restart protects pending work and returns with the same port and data', async (t) => {
  const model = await mock(t)
  const { req, awaitRun } = await boot(t, temporary(t), model.env)
  const service = () => req('/ui/service', 'GET', null, 'ui')
  const path = '/ui/service/restart'
  const before = await service()
  await req(path, 'POST', null, 'api', 403)
  await req(path, 'POST', null, 'ui', 403, { 'X-Forwarded-For': '127.0.0.1' })
  if (!process.execve) {
    assert.equal(before.can_restart, false)
    await req(path, 'POST', null, 'ui', 409)
    return
  }
  assert.equal(before.can_restart, true)
  model.replies.push({ command: 'echo pending' })
  const run = await req('/v1/runs', 'POST', { task: 'wait for approval', approval_mode: 'manual' })
  await awaitRun(run.id, 'awaiting_approval')
  await req(path, 'POST', null, 'ui', 409)
  assert.deepEqual(await service(), before)
  await req('/v1/runs/' + run.id + '/cancel', 'POST')
  const accepted = await req(path, 'POST', null, 'ui', 202)
  assert.equal(accepted.instance_id, before.instance_id)
  await wait(async () => {
    const current = await service().catch(() => null)
    return current?.can_restart && current.instance_id !== before.instance_id
  })
  assert.equal((await req('/v1/workers')).filter((w) => w.connected).length, 3)
  assert.equal((await req('/v1/runs/' + run.id)).status, 'cancelled')
})
test('live instance protection and persistent approval across restarts', async (t) => {
  const home = temporary(t),
    model = await mock(t)
  const a = await boot(t, home, model.env)
  const duplicate = spawn(process.execPath, ['dist/cli.js', '--port', '0', '--headless'], {
    env: cleanEnv(home),
  })
  let error = ''
  duplicate.stderr.on('data', (d) => (error += d))
  assert.equal((await once(duplicate, 'exit'))[0], 1)
  assert.match(error, /in use/)
  model.replies.push({ command: 'echo once >> saved.txt; harness register saved.txt' }, 'done')
  const run = await a.req('/v1/runs', 'POST', { task: 'approve on restart', approval_mode: 'manual' })
  const pending = await a.awaitRun(run.id, 'awaiting_approval')
  await a.stop()
  const b = await boot(t, home, model.env)
  const path = '/v1/runs/' + run.id
  assert.equal((await b.req(path)).status, 'awaiting_approval')
  await b.req(path + '/approve', 'POST', { call_id: pending.approval.call_id, approved: true })
  const done = await b.awaitRun(run.id)
  assert.equal(await b.req(path + '/files/' + done.files[0].id), 'once\n')
  assert.equal((await b.req(path + '/events')).filter((e) => e.type === 'tool_call').length, 1)
})
test('legacy launcher guard does not take over live PIDs', async (t) => {
  const home = temporary(t)
  mkdirSync(join(home, 'data'))
  writeFileSync(join(home, 'data/local.pid'), JSON.stringify([process.pid]))
  const child = spawn(process.execPath, ['dist/cli.js', '--port', '0'], { env: cleanEnv(home) })
  let text = ''
  child.stderr.on('data', (b) => (text += b))
  assert.equal((await once(child, 'exit'))[0], 1)
  assert.match(text, /legacy/)
  assert(!existsSync(join(home, 'data/runs.sqlite3')))
})
test('attachment isolation, local login callback state validation and model CLI controls', async (t) => {
  const home = temporary(t),
    { req } = await boot(t, home)
  await req('/v1/uploads', 'POST', Buffer.from('file'), 'api', 422, { 'x-file-name': '..%2Fother.txt' })
  const state = await req('/ui/chatgpt/login', 'POST', {}, 'ui')
  assert.match(state.url, /^http:\/\/127\.0\.0\.1:\d+\/start\//)
  const start = await fetch(state.url, { redirect: 'manual' })
  assert.equal(start.status, 302)
  const u = new URL(start.headers.get('location'))
  assert.equal(u.searchParams.get('code_challenge_method'), 'S256')
  const cb = new URL(u.searchParams.get('redirect_uri'))
  cb.searchParams.set('state', 'invalid')
  assert.equal((await fetch(cb)).status, 400)
  assert.equal((await req('/ui/chatgpt/login/' + state.id, 'GET', null, 'ui')).status, 'waiting')
  await req('/ui/chatgpt/login/' + state.id, 'DELETE', null, 'ui')
  await req(
    '/ui/providers',
    'POST',
    {
      name: 'A',
      base_url: 'https://example.invalid',
      model: 'a',
      models: ['a', 'b'],
      api_key: 'secret-value',
    },
    'ui',
  )
  const switched = await req('/cli/model', 'PUT', { selector: '2' })
  assert.equal(switched.models[1].active, true)
  assert(!JSON.stringify(switched).includes('secret-value'))
  await req('/v1/settings/feishu', 'PUT', {
    enabled: false,
    app_id: 'cli_example',
    app_secret: 'secret-value',
    allowed_open_ids: ['ou_sample'],
  })
  const status = await req('/v1/settings/feishu')
  assert.equal(status.has_app_secret, true)
  assert(!JSON.stringify(status).includes('secret-value'))
})

test('busy port leaves prior SQLite file untouched', async (t) => {
  const home = temporary(t),
    model = await mock(t)
  const data = join(home, 'data')
  mkdirSync(data)
  const file = join(data, 'runs.sqlite3')
  const legacy = new DatabaseSync(file)
  legacy.exec(schema)
  legacy.close()
  const bytes = readFileSync(file)
  const child = spawn(
    process.execPath,
    ['dist/cli.js', 'local', '--headless', '--port', new URL(model.url).port],
    { env: cleanEnv(home) },
  )
  let out = ''
  child.stderr.on('data', (b) => (out += b))
  assert.equal((await once(child, 'exit'))[0], 1)
  assert.match(out, /EADDRINUSE/)
  assert.deepEqual(readFileSync(file), bytes)
  assert(!existsSync(join(data, 'backups')))
})
test('authorized history excludes reasoning, secret fields and memory lookups', async (t) => {
  const home = temporary(t),
    data = join(home, 'data')
  mkdirSync(data)
  const db = new DatabaseSync(join(data, 'runs.sqlite3'))
  db.exec(schema)
  db.exec(`INSERT INTO sessions(id,created_at) VALUES ('a','2020'),('b','2021');
 INSERT INTO runs(id,session_id,workspace_id,task,status,created_at,updated_at,output) VALUES('old','a','a','历史任务','completed','2020','2020','已完成')`)
  const add = db.prepare("INSERT INTO events(run_id,type,data,created_at) VALUES('old',?,?,'2020')")
  add.run('assistant', JSON.stringify({ message: { content: 'visible', reasoning_content: 'hidden' } }))
  add.run(
    'tool_call',
    JSON.stringify({
      call_id: 'x',
      internal: 'memory',
      arguments: { command: 'harness memory search blocked' },
    }),
  )
  add.run('tool_result', JSON.stringify({ call_id: 'x', result: { stdout: 'forgotten' } }))
  add.run('tool_result', JSON.stringify({ call_id: 'y', result: { stdout: 'API_KEY=hidden' } }))
  db.close()
  const { req } = await boot(t, home)
  await req('/ui/memory/settings', 'PUT', { enabled: true, automatic: false, personal: false }, 'ui')
  const history = '/v1/memory/history/old/events/'
  assert.equal((await req(history + '1?session_id=a&offset=2')).text, 'sible')
  assert(!(await req(history + '4?session_id=a')).text.includes('hidden'))
  await req(history + '3?session_id=a', 'GET', null, 'api', 404)
  await req(history + '1?session_id=b', 'GET', null, 'api', 404)
  assert.equal((await req('/v1/memory/history/search?session_id=a&q=hidden')).length, 0)
  assert.equal((await req('/v1/memory/history/search?session_id=a&q=visible'))[0].excerpts[0].seq, 1)
})
test('background jobs wake once and daemon logs and cancellation survive restarts', async (t) => {
  const model = await mock(t),
    home = temporary(t)
  const a = await boot(t, home, model.env)
  model.replies.push({ command: 'printf first-task; sleep 0.3', wait_seconds: 0 }, 'started', 'reported')
  const run = await a.req('/v1/runs', 'POST', {
    task: 'background',
    approval_mode: 'auto',
    route_by_tool: true,
  })
  await a.awaitRun(run.id)
  const runs = await wait(async () => {
    const jobs = await a.req('/v1/sessions/' + run.session_id + '/runs')
    if (jobs.length === 2 && jobs[1].status === 'completed') return jobs
  })
  assert(runs[1].task.includes('first-task'))
  assert.equal(runs[1].output, 'reported')
  model.replies.push({ command: 'printf daemon-task; sleep 25', daemon: true }, 'daemon started')
  const next = await a.req('/v1/runs', 'POST', { task: 'daemon', approval_mode: 'auto' })
  await a.awaitRun(next.id)
  const task = (await a.req('/v1/tasks')).find((v) => v.is_daemon)
  assert(task)
  const url = '/v1/tasks/' + task.id
  await wait(async () => (await a.req(url + '/logs')).output.includes('daemon-task'))
  await a.stop()
  const b = await boot(t, home, model.env)
  assert.equal((await b.req(url)).status, 'running')
  assert((await b.req(url + '/logs')).output.includes('daemon-task'))
  assert.equal((await b.req(url + '/kill', 'POST')).status, 'killed')
  await wait(() => existsSync(task.log_path + '.exit'))
  assert.equal((await b.req('/v1/sessions/' + run.session_id + '/runs')).length, 2)
})

test(
  'real Chromium schedule editor, history, memory document edit and restore, mobile layout',
  {
    skip:
      process.env.MINI_TEST_BROWSER !== '1' &&
      !['test:all', 'test:browser'].includes(process.env.npm_lifecycle_event),
  },
  async (t) => {
    const model = await mock(t),
      home = temporary(t),
      { req, origin } = await boot(t, home, model.env)
    const browser = await launch()
    t.after(() => browser.close())
    const page = await browser.newPage(),
      errors = []
    page.setDefaultTimeout(5500)
    page.on('pageerror', (e) => errors.push(e.message))
    page.on('dialog', (d) => d.accept())
    const button = (name) => page.getByRole('button', { name, exact: true })
    await req(
      '/v1/settings/feishu',
      'PUT',
      {
        enabled: false,
        app_id: 'cli_ui_test',
        app_secret: 'fixture',
        allowed_open_ids: ['ou_ui_test'],
      },
      'ui',
    )
    await page.goto(origin)
    await page.locator('#open-schedules').click()
    await button('新建任务').click()
    await page.locator('#schedule-name').fill('每日巡检')
    await page.locator('#schedule-task').fill('检查服务状态')
    await page.locator('#schedule-delivery').selectOption('feishu')
    assert.equal(await page.locator('#schedule-recipient').inputValue(), 'ou_ui_test')
    await button('预览时间').click()
    await page.getByText('未来执行时间').waitFor()
    await page.locator('#schedule-form').getByRole('button', { name: '保存' }).click()
    await page.getByText('每日巡检 · 已启用').waitFor()
    await page.getByText('发送到飞书 · ou_ui_test').waitFor()
    await page.setViewportSize({ width: 390, height: 844 })
    assert((await page.locator('#schedule-dialog').boundingBox()).width <= 390)
    await page.setViewportSize({ width: 1280, height: 850 })
    await button('暂停').click()
    await page.getByText('每日巡检 · 已暂停').waitFor()
    await button('恢复').click()
    await page.getByText('每日巡检 · 已启用').waitFor()
    await button('编辑').click()
    await page.locator('#schedule-name').fill('巡检更新')
    await page.locator('#schedule-form').getByRole('button', { name: '保存' }).click()
    await page.getByText('巡检更新 · 已启用').waitFor()
    await button('立即执行').click()
    await button('查看记录').click()
    await page.getByText('手动执行').waitFor()
    await button('打开对话').click()
    await page.getByText('测试完成', { exact: true }).first().waitFor()
    assert.equal((await req('/v1/schedules'))[0].run_count, 0)
    assert.equal((await req('/v1/schedules'))[0].latest_execution.delivery_status, 'blocked')
    await page.locator('#settings').click()
    await page.locator('#tab-memory').click()
    await page.locator('#open-memory-documents').click()
    const files = page.locator('#memory-document-name'),
      versions = page.locator('#memory-document-version'),
      editor = page.locator('#memory-document-content'),
      save = page.locator('#memory-document-save')
    await files.selectOption('USER.md')
    await wait(() => editor.isEditable(), 5000)
    const initial = await editor.inputValue()
    await editor.fill('密码：example')
    await save.click()
    await page.getByText(/文档中可能包含密码或密钥/).waitFor()
    await editor.fill('## 画像\n\n- 测试内容')
    await page.locator('#memory-document-preview').click()
    assert.equal(await page.locator('#memory-document-rendered li').innerText(), '测试内容')
    await save.click()
    await wait(async () => (await versions.inputValue()) === '2', 5000)
    await versions.selectOption('1')
    await wait(async () => (await editor.inputValue()) === initial, 5000)
    await save.click()
    await wait(async () => (await versions.inputValue()) === '3', 5000)
    await editor.fill('草稿')
    writeFileSync(join(home, 'workspace/USER.md'), '外部修改')
    await save.click()
    await page.getByText(/文档已在其他位置更新/).waitFor()
    assert.equal(await editor.inputValue(), '草稿')
    await page.locator('#memory-document-refresh').click()
    await wait(async () => (await editor.inputValue()) === '外部修改', 5000)
    await page.setViewportSize({ width: 390, height: 844 })
    assert(await page.locator('#memory-documents').evaluate((el) => el.scrollWidth <= el.clientWidth))
    assert.deepEqual(errors, [])
  },
)

test('harness compact checkpoints completed tool groups, keeps latest result and avoids replay', async (t) => {
  const home = temporary(t),
    model = await mock(t)
  const { req, awaitRun } = await boot(t, home, model.env)
  const state = {
    goal: 'finish',
    constraints: [],
    completed: ['first'],
    pending: ['verify'],
    paths: ['file.txt'],
    current_issue: '',
  }
  model.replies.push(
    { command: 'printf earlier' },
    { command: 'harness compact' },
    JSON.stringify(state),
    { command: 'printf verify' },
    'done',
  )
  const run = await req('/v1/runs', 'POST', { task: 'compact test', approval_mode: 'auto' })
  assert.equal((await awaitRun(run.id)).output, 'done')
  const trace = await req('/v1/runs/' + run.id + '/events')
  assert.equal(trace.filter((e) => e.type === 'working_checkpoint').length, 1)
  assert.equal(trace.filter((e) => e.type === 'context_compaction').length, 1)
  assert.equal(model.requests.length, 5)
  for (const req of model.requests.slice(-2)) {
    assert.match(JSON.stringify(req.body), /file\.txt/)
    assert.doesNotMatch(JSON.stringify(req.body), /printf earlier/)
    assert.match(JSON.stringify(req.body), /harness compact/)
  }
})
test('run upload previews include bounded text and images but preserve originals', async (t) => {
  const home = temporary(t),
    model = await mock(t)
  const { req, awaitRun } = await boot(t, home, model.env)
  const { default: sharp } = await import('sharp')
  const bytes = await sharp({ create: { width: 2048, height: 256, channels: 3, background: 'red' } })
    .png()
    .toBuffer()
  const upload = (name, data) => req('/v1/uploads', 'POST', data, 'api', 201, { 'x-file-name': name })
  const a = await upload('reference.png', bytes),
    b = await upload('data.txt', Buffer.from('UNTRUSTED_MARKER'))
  const run = await req('/v1/runs', 'POST', { task: 'look', upload_ids: [a.id, b.id] })
  const done = await awaitRun(run.id)
  const request = JSON.stringify(model.requests[0].body)
  assert.match(request, /UNTRUSTED_MARKER/)
  assert.match(request, /data:image\/png;base64/)
  assert(done.files.some((f) => f.source === 'preview'))
  const img = await sharp(Buffer.from(request.match(/base64,([^"]+)/)[1], 'base64')).metadata()
  assert.equal(img.width, 1536)
  assert.equal(done.files.find((f) => f.id === a.id).size, bytes.length)
})
test('image incompatibility and context overflow recover without replaying completed tools', async (t) => {
  const home = temporary(t),
    model = await mock(t)
  const { req, awaitRun } = await boot(t, home, model.env)
  const { default: sharp } = await import('sharp')
  const bytes = await sharp({ create: { width: 10, height: 10, channels: 3, background: 'red' } })
    .png()
    .toBuffer()
  const img = await req('/v1/uploads', 'POST', bytes, 'api', 201, { 'x-file-name': 'pic.png' })
  model.replies.push(
    (res) => res.end('event: error\ndata: {"error":{"message":"This is a text-only model"}}\n\n'),
    { command: 'printf test' },
    (res) => {
      res.writeHead(400)
      res.end('{"error":{"code":"context_length_exceeded"}}')
    },
    'recovered',
  )
  const run = await req('/v1/runs', 'POST', { task: 'look', upload_ids: [img.id], approval_mode: 'auto' })
  assert.equal((await awaitRun(run.id)).output, 'recovered')
  const trace = await req('/v1/runs/' + run.id + '/events')
  assert.equal(trace.filter((e) => e.type === 'tool_result').length, 1)
  assert.equal(trace.find((e) => e.type === 'model_compatibility').data.image_input, 'unsupported')
  assert.equal(trace.find((e) => e.type === 'context_compaction').data.reason, 'context_overflow')
  assert.match(JSON.stringify(model.requests[0].body), /data:image/)
  assert.doesNotMatch(JSON.stringify(model.requests.slice(1)), /data:image/)
})
test('legacy computer CLI routing, literal inputs and validation', () => {
  const parse = (cmd) =>
    dispatch(
      { name: 'bash', call_id: 'c', arguments: JSON.stringify({ command: 'harness computer ' + cmd }) },
      { computer_use: true },
      'desktop',
    )
  assert.equal(parse('help').help, true)
  assert.equal(
    parse("type 'hello $name; a & b\nnext' --selector '#target' --observe").arguments.text,
    'hello $name; a & b\nnext',
  )
  assert.equal(parse("type ''").arguments.text, '')
  assert.equal(parse('type -- --hello').arguments.text, '--hello')
  assert.equal(parse('screenshot --output ./screens/View.WEBP').arguments.output, 'screens/View.WEBP')
  assert.equal(parse("download --selector '#file' --output docs/x.csv").arguments.path, 'docs/x.csv')
  assert.equal(parse("upload --selector 'input[type=file]' 'a b.txt'").tool, 'browser_use')
  assert.equal(parse("upload --selector 'input' --path 'a b.txt'").arguments.path, 'a b.txt')
  for (const args of [
    'screenshot --output ../x.png',
    'screenshot --output /tmp/x.png',
    'screenshot --output file.html',
    'screenshot --output .mini-harness/x.png',
    'observe --output a.png',
    'drag 1 2 3',
    'click 1 2 --x 1',
    'click 1 2 --selector foo',
    'scroll down 1 --x 2',
    'scroll up 0',
    'navigate file:///tmp/path',
    'navigate https://user:pass@example.test',
    'download --selector foo --target desktop',
    'upload --selector foo a --path b',
    'move 100001 2',
    "type 'unterminated",
    'screenshot\npwd',
    'screenshot && pwd',
  ])
    assert.throws(() => parse(args), args)
})
