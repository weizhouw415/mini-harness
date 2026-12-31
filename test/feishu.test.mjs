import test, { after } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { Readable } from 'node:stream'
import {
  defaultHttpInstance,
  LarkChannel,
  LoggerLevel,
  normalizeCardAction,
  WSClient,
} from '@larksuiteoapi/node-sdk'

const home = mkdtempSync(join(tmpdir(), 'mini-feishu-'))
after(() => rmSync(home, { recursive: true, force: true }))
for (const k of Object.keys(process.env)) if (/^HARNESS_|^MINI_/.test(k)) delete process.env[k]
process.env.MINI_HARNESS_HOME = home
const { directory, data, atomic, settings, uid, memorySettings } = await import('../dist/runtime.js')
directory(data)
const { Store } = await import('../dist/store.js')
const { Feishu } = await import('../dist/feishu.js')
const { Agent } = await import('../dist/agent.js')
const { Worker } = await import('../dist/backend.js')
const { Jobs } = await import('../dist/jobs.js')
const { Models } = await import('../dist/models.js')
const { markdownParts, progressCard, approvalCode } = await import('../dist/feishu-cards.js')

// Exercise the actual SDK's reaction and patch methods, stubbing only its IM API.
function fixture(t) {
  const s = new Store()
  t.after(() => s.db.close())
  const queue = [],
    sent = [],
    reactions = [],
    updates = [],
    uploads = [],
    downloads = []
  const app_id = 'cli_' + uid()
  const cfg = { enabled: true, app_id, allowed_open_ids: ['ou_test', 'ou_other'] }
  const agent = {
    s,
    models: new Models(false),
    queue: (id) => queue.push(id),
    async change(id, op, body) {
      if (op === 'approve') {
        assert.equal(body.call_id, s.run(id).approval.call_id)
        s.event(id, 'approval_decision', body)
        s.transition(id, 'queued')
      } else if (op === 'cancel') s.transition(id, 'cancelled')
      else assert.fail(op)
    },
  }
  const ch = new LarkChannel({ appId: app_id, appSecret: 'example', loggerLevel: LoggerLevel.fatal })
  const im = ch.rawClient.im.v1
  const send = async ({ path, data }) => {
    sent.push({
      id: path?.message_id ?? data.receive_id,
      kind: data.msg_type,
      uuid: data.uuid,
      body: JSON.parse(data.content),
    })
    return { code: 0, data: { message_id: 'om_reply_' + sent.length } }
  }
  im.message.reply = im.message.create = send
  im.message.patch = async ({ path, data }) =>
    updates.push({ id: path.message_id, card: JSON.parse(data.content) })
  im.messageReaction.create = async ({ path, data }) => {
    reactions.push([path.message_id, data.reaction_type.emoji_type])
    return { data: { reaction_id: 'r_' + path.message_id } }
  }
  im.messageReaction.delete = async ({ path }) => reactions.push([path.message_id, path.reaction_id])
  im.image.create = async ({ data }) => ({ image_key: 'img_' + uploads.push(data.image) })
  im.file.create = async ({ data }) => ({ file_key: 'file_' + uploads.push(data.file_name) })
  im.messageResource.get = async (args) => {
    downloads.push(args)
    return { getReadableStream: () => Readable.from([Buffer.from('content')]) }
  }
  const connect = () => Object.assign(new Feishu(agent), { cfg, channel: ch, state: 'connected' })
  const feishu = connect()
  const receive = (messageId, content = 'hello', extra = {}) =>
    feishu.receive(ch, { senderId: 'ou_test', messageId, content, chatType: 'p2p', resources: [], ...extra })
  return { agent, s, queue, sent, updates, reactions, im, receive, feishu, connect, uploads, downloads }
}
const elements = (m) => m.body.body.elements
const content = (m) => elements(m)[0].content
const call = (call_id, command) => ({ call_id, tool: 'bash', arguments: { command } })
const assistant = (text) => ({ message: { content: text, reasoning_content: 'PRIVATE' }, calls: [{}] })

// Run the SDK's token, bot identity, handshake and event handlers without contacting Feishu.
function connection(t) {
  t.mock.timers.enable({ apis: ['setTimeout', 'Date'], now: Date.now() })
  const feishu = new Feishu({ models: { accounts: { status: () => ({ feishu: {} }) } } })
  feishu.cfg = {
    enabled: true,
    app_id: 'cli_' + uid().slice(0, 16),
    app_secret: 'test-secret',
    allowed_open_ids: ['ou_test'],
  }
  t.after(() => feishu.close())
  const token = t.mock.method(defaultHttpInstance, 'post', async () => ({
    tenant_access_token: 'test-token',
    expire: 7200,
  }))
  const request = t.mock.method(defaultHttpInstance, 'request', async () => ({ bot: { open_id: 'ou_bot' } }))
  const start = t.mock.method(WSClient.prototype, 'start', function () {
    this.onReady()
  })
  const tick = async (ms = 0) => {
    t.mock.timers.tick(ms)
    await new Promise(setImmediate)
  }
  return { feishu, token, request, start, tick }
}

test('Feishu retries startup DNS failures with bounded backoff then leaves reconnects to the SDK', async (t) => {
  const { feishu, token, request, start, tick } = connection(t)
  const delays = [5, 10, 20, 40, 60, 60]
  for (const i of delays.keys()) {
    token.mock.mockImplementationOnce(async () => {
      throw Object.assign(new Error('getaddrinfo ENOTFOUND'), { code: 'ENOTFOUND' })
    }, i)
  }
  await feishu.connect()
  await tick()
  for (const [i, seconds] of delays.entries()) {
    assert.equal(feishu.status().status, 'error')
    assert.equal(feishu.status().error, `飞书域名解析失败，${seconds} 秒后自动重试。`)
    await tick(seconds * 1000 - 1)
    assert.equal(token.mock.callCount(), i + 1)
    await tick(1)
  }
  assert.equal(feishu.status().status, 'connected')
  assert.equal(feishu.status().error, '')
  assert.equal(start.mock.callCount(), 1)
  assert.ok(token.mock.calls[0].arguments[2].signal instanceof AbortSignal)
  assert.ok(request.mock.calls[0].arguments[0].signal instanceof AbortSignal)
  const ch = feishu.channel
  ch.rawWsClient.onReconnecting()
  await tick(120000)
  assert.equal(feishu.status().status, 'connecting')
  assert.equal(start.mock.callCount(), 1)
  ch.rawWsClient.onReconnected()
  assert.equal(feishu.status().status, 'connected')
  await ch.rawClient.request({ url: '/test', method: 'GET' })
  assert.equal(request.mock.calls.at(-1).arguments[0].signal, undefined)
})

test('Feishu closes a timed-out handshake before retrying and ignores stale events', async (t) => {
  const { feishu, start, tick } = connection(t)
  start.mock.mockImplementationOnce(() => {})
  await feishu.connect()
  await tick()
  const ws = feishu.channel.rawWsClient
  const close = t.mock.method(ws, 'close')
  await tick(15000)
  assert.equal(feishu.status().status, 'error')
  assert.equal(close.mock.callCount(), 1)
  assert.deepEqual(close.mock.calls[0].arguments, [{ force: true }])
  await tick(5000)
  assert.equal(start.mock.callCount(), 2)
  ws.onReconnecting()
  assert.equal(feishu.status().status, 'connected')
  assert.notEqual(feishu.channel.rawWsClient, ws)
})

test('Feishu stops on permission denial and an explicit save retries immediately', async (t) => {
  const { feishu, request, start, tick } = connection(t)
  request.mock.mockImplementationOnce(async () => {
    throw Object.assign(new Error('forbidden'), { response: { status: 403 } })
  })
  await feishu.connect()
  await tick()
  await tick(120000)
  assert.equal(feishu.status().status, 'error')
  assert.match(feishu.status().error, /权限/)
  assert.equal(request.mock.callCount(), 1)
  await feishu.save(feishu.cfg)
  await tick()
  assert.equal(feishu.status().status, 'connected')
  assert.equal(start.mock.callCount(), 1)
})

test('Feishu cancels scheduled retries on save, disable and shutdown', async (t) => {
  const { feishu, token, tick } = connection(t)
  token.mock.mockImplementation(async () => {
    throw new Error('offline')
  })
  await feishu.connect()
  await tick()
  await tick(2000)
  await feishu.save(feishu.cfg)
  await tick()
  assert.equal(token.mock.callCount(), 2)
  await tick(3000)
  assert.equal(token.mock.callCount(), 2)
  await feishu.save({ ...feishu.cfg, enabled: false })
  await tick(120000)
  assert.equal(token.mock.callCount(), 2)
  assert.equal(feishu.status().status, 'disabled')
  assert.equal(feishu.status().error, '')
  await feishu.save({ ...feishu.cfg, enabled: true })
  await tick()
  await feishu.close()
  await tick(120000)
  assert.equal(token.mock.callCount(), 3)
  assert.equal(feishu.status().status, 'disabled')
})

test('Feishu aborts a superseded startup request and ignores its late failure', async (t) => {
  const { feishu, token, start, tick } = connection(t)
  const pending = Promise.withResolvers()
  token.mock.mockImplementationOnce(() => pending.promise)
  await feishu.connect()
  await tick()
  const signal = token.mock.calls[0].arguments[2].signal
  await feishu.save({ ...feishu.cfg, app_id: 'cli_' + uid().slice(0, 16) })
  await tick()
  assert.equal(signal.aborted, true)
  pending.reject(new Error('old connection'))
  await tick()
  await tick(120000)
  assert.equal(token.mock.callCount(), 2)
  assert.equal(start.mock.callCount(), 1)
  assert.equal(feishu.status().status, 'connected')
})

test('Feishu inbox, typing, message attachment, original reply target, dedup and delivery', async (t) => {
  const { s, queue, feishu, sent, receive, reactions, uploads, downloads } = fixture(t)
  const msg = { resources: [{ type: 'file', fileKey: 'key', fileName: 'foo.txt' }] }
  await receive('om_fake', 'hello', msg)
  await receive('om_fake', 'hello', msg)
  await receive('om_no', 'hello', { senderId: 'ou_unknown' })
  assert.deepEqual(downloads, [
    { path: { message_id: 'om_fake', file_key: 'key' }, params: { type: 'file' } },
  ])
  assert.equal(queue.length, 1)
  const run = s.run(queue[0])
  assert.equal(run.channel, 'feishu')
  assert.equal(s.readFile(run.files[0]).toString(), 'content')
  assert.deepEqual(reactions, [['om_fake', 'Typing']])
  s.saveFile(run.id, 'output', 'test.txt', Buffer.from('content'))
  s.transition(run.id, 'completed', { output: 'done' })
  await Promise.all([feishu.deliver(), feishu.deliver()])
  await feishu.deliver()
  assert.equal(sent.length, 2)
  assert.deepEqual(uploads, ['test.txt'])
  assert.equal(sent[0].kind, 'file')
  assert.equal(sent[1].id, 'om_fake')
  assert.equal(sent[1].kind, 'interactive')
  assert.equal(sent[1].body.schema, '2.0')
  assert.deepEqual(elements(sent[1]), [{ tag: 'markdown', content: 'done', text_size: 'reply_body' }])
  assert.deepEqual(reactions[1], ['om_fake', 'r_om_fake'])
})
test('queued messages get typing immediately even when the first reaction is delayed', async (t) => {
  const { s, queue, receive, reactions, im, feishu } = fixture(t)
  const { promise, resolve } = Promise.withResolvers()
  const create = im.messageReaction.create
  im.messageReaction.create = async (args) => {
    if (args.path.message_id === 'om_slow') await promise
    return create(args)
  }
  const first = receive('om_slow')
  await receive('om_followup')
  assert.equal(queue.length, 1)
  assert.deepEqual(reactions, [['om_followup', 'Typing']])
  resolve()
  await first
  s.transition(queue[0], 'completed', { output: 'ok' })
  await feishu.deliver()
  await feishu.deliver()
  assert.equal(queue.length, 2)
  assert.deepEqual(reactions.slice(1), [
    ['om_slow', 'Typing'],
    ['om_slow', 'r_om_slow'],
  ])
})
test('timeline survives reconnect, edits a single card per stage, sends previews and no private model or worker data', async (t) => {
  const { s, queue, sent, updates, receive, feishu, connect, uploads } = fixture(t)
  await receive('om_demo')
  const [id] = queue
  s.transition(id, 'running')
  s.event(id, 'assistant_delta', { content: 'PRIVATE' })
  s.event(id, 'assistant', assistant('**开始制作**'))
  s.event(id, 'tool_call', call('a', "API_TOKEN='PRIVATE' echo hello"))
  await feishu.deliver()
  assert.equal(content(sent[0]), '**开始制作**')
  assert.match(content(sent[1]), /执行中 1/)
  assert.equal(sent[1].body.config.update_multi, true)
  const img = s.saveFile(id, 'preview', 'preview.png', Buffer.from('img'))
  const file = s.saveFile(id, 'output', 'deck.pptx', Buffer.from('pptx'))
  s.event(id, 'tool_result', {
    call_id: 'a',
    result: {
      stdout: 'PRIVATE',
      content: [
        { type: 'image', artifact_id: img.id },
        { type: 'artifact', artifact_id: file.id },
      ],
    },
  })
  s.event(id, 'assistant', assistant('正在检查'))
  s.event(id, 'tool_call', call('b', 'printf verify'))
  const again = connect()
  await again.deliver()
  await again.deliver()
  assert.deepEqual(
    sent.map((m) => m.kind),
    ['interactive', 'interactive', 'image', 'file', 'interactive', 'interactive'],
  )
  assert.equal(updates.at(-1).id, 'om_reply_2')
  assert.match(updates.at(-1).card.body.elements[0].content, /本阶段完成.*成功 1/)
  assert.equal(content(sent[4]), '正在检查')
  assert.equal(elements(sent[5])[1].text.content, '…  printf verify')
  s.event(id, 'tool_result', { call_id: 'b', result: { exit_code: 2 } })
  s.event(id, 'assistant', { message: { content: '最终答复' }, calls: [] })
  s.transition(id, 'completed', { output: '最终答复' })
  await again.deliver()
  assert.equal(updates.at(-1).id, 'om_reply_6')
  assert.match(updates.at(-1).card.body.elements[0].content, /已完成.*未成功 1/)
  assert.equal(sent.length, 7)
  assert.equal(content(sent[6]), '最终答复')
  assert.equal(uploads.length, 2)
  assert.doesNotMatch(JSON.stringify([sent, updates]), /PRIVATE/)
  assert.equal(new Set(sent.map((m) => m.uuid)).size, 7)
})
test('long markdown answers keep inner shell blocks and Unicode intact across cards', () => {
  const code = '\x60\x60\x60',
    bash = code + 'bash\ngit status\n' + code
  const text = '示例\n\n' + code + 'markdown\n# 标题\n\n' + bash + '\n\n|a|b|\n|---|---|\n|1|2|\n' + code
  assert.deepEqual(markdownParts(text), ['示例\n\n# 标题\n\n' + bash + '\n\n|a|b|\n|---|---|\n|1|2|'])
  assert.deepEqual(markdownParts(bash), [bash])
  const separate = code + 'md\n## source\n' + code + '\n' + bash
  assert.deepEqual(markdownParts(separate), [separate])
  const lines = markdownParts(code + 'bash\n' + '🍐'.repeat(6000) + '\n' + code)
  assert.equal(lines.length, 3)
  assert.ok(
    lines.every(
      (l) => l.startsWith(code + 'bash\n') && l.endsWith(code) && l.length <= 5000 && l.isWellFormed(),
    ),
  )
  assert.equal(lines.join('').match(/🍐/gu).length, 6000)
})
test('compact tool card summarizes the whole stage and redacts credentials and typed values', () => {
  const events = Array.from({ length: 7 }, (_, i) => ({ type: 'tool_call', data: call(i, 'echo ' + i) }))
  events[3].data.arguments.command = "curl -H 'Authorization: Bearer PRIVATE' https://u:PRIVATE@localhost"
  events[4].data = { ...call(4, 'PRIVATE'), arguments: { action: 'chrome_fill', text: 'PRIVATE' } }
  events[5].data.arguments.command = 'ls\nPRIVATE'
  events[6].data.arguments.command = 'tool --api-key PRIVATE'
  events.push({ type: 'tool_result', data: { call_id: 1, result: { outcome_unknown: true } } })
  const result = progressCard(events, 'running').body.elements
  assert.match(result[0].content, /7 条.*执行中 6.*结果未知 1.*最近 5 条/)
  assert.equal(result[1].text.tag, 'plain_text')
  assert.equal(result[1].text.content.split('\n').length, 5)
  assert.doesNotMatch(JSON.stringify(result), /PRIVATE/)
})
test('missing reaction permission, deleted progress and rejected markdown still deliver a single answer', async (t) => {
  const { s, queue, feishu, sent, receive, im } = fixture(t)
  im.messageReaction.create = async () => {
    throw Error('denied')
  }
  await receive('om_deleted')
  const [id] = queue
  s.transition(id, 'running')
  s.event(id, 'tool_call', call('a', 'ls'))
  await feishu.deliver()
  im.message.patch = async () => {
    throw { response: { data: { code: 230031 } } }
  }
  const send = im.message.reply
  im.message.reply = async (args) => (args.data.msg_type === 'interactive' ? { code: 230099 } : send(args))
  s.transition(id, 'completed', { output: 'hello' })
  await feishu.deliver()
  await feishu.deliver()
  assert.equal(sent.length, 2)
  assert.deepEqual(sent[1].body, { text: 'hello' })
})
test('retry after attachment send failure reuses uploaded key and stable uuid', async (t) => {
  const { s, queue, sent, receive, im, uploads, feishu, connect } = fixture(t)
  await receive('om_retry')
  s.saveFile(queue[0], 'output', 'a.txt', Buffer.from('a'))
  s.transition(queue[0], 'completed', { output: 'done' })
  const send = im.message.reply
  let key
  im.message.reply = async (args) => {
    key = args.data.uuid
    throw Error('timeout')
  }
  await feishu.deliver()
  im.message.reply = send
  await connect().deliver()
  assert.equal(uploads.length, 1)
  assert.equal(sent[0].uuid, key)
  assert.equal(content(sent[1]), 'done')
})
function liveAgent(t, { s, agent: { models }, feishu }) {
  const worker = new Worker(false)
  const remote = {
    id: 'cloud',
    run: null,
    connected: true,
    caps: worker.caps,
    request: worker.execute.bind(worker),
  }
  const pool = { remotes: new Map([['cloud', remote]]), release: () => worker.close() }
  models.providers = [
    { id: 'fixture', name: 'Fixture', model: 'demo', models: ['demo'], base_url: 'https://fixture.invalid' },
  ]
  models.active = 'fixture'
  const runner = (feishu.agent = new Agent(s, models, pool))
  t.after(() => runner.stop())
  return runner
}
test('Feishu through the actual agent, stream parser, Bash worker and SDK preserves delivery order', async (t) => {
  const f = fixture(t)
  const { s, feishu, sent, reactions, receive, uploads } = f
  const runner = liveAgent(t, f)
  const fence = '```'
  const exports = [
    {
      content: '我先生成文件。',
      tool_calls: [
        {
          index: 0,
          id: 'file',
          type: 'function',
          function: {
            name: 'bash',
            arguments: JSON.stringify({ command: 'printf test > output.txt && harness register output.txt' }),
          },
        },
      ],
    },
    { content: fence + 'markdown\n# 完成\n\n' + fence + 'bash\ngit status\n' + fence + '\n' + fence },
  ]
  t.mock.method(globalThis, 'fetch', async () => {
    const delta = exports.shift()
    const event = JSON.stringify({
      choices: [{ delta, finish_reason: delta.tool_calls ? 'tool_calls' : 'stop' }],
    })
    return new Response('data: ' + event + '\n\ndata: [DONE]\n\n')
  })
  await receive('om_e2e', '测试')
  const { run_id } = s.one(
    'SELECT run_id FROM feishu_inbox WHERE app_id=? AND message_id=?',
    feishu.cfg.app_id,
    'om_e2e',
  )
  await runner.active.get(run_id)?.done
  assert.equal(s.run(run_id).status, 'completed', s.run(run_id).error)
  await feishu.deliver()
  assert.deepEqual(
    sent.map((m) => m.kind),
    ['interactive', 'interactive', 'file', 'interactive'],
  )
  assert.equal(content(sent[0]), '我先生成文件。')
  assert.match(content(sent[1]), /成功 1/)
  assert.deepEqual(uploads, ['output.txt'])
  assert.equal(content(sent[3]), '# 完成\n\n' + fence + 'bash\ngit status\n' + fence)
  assert.deepEqual(reactions, [
    ['om_e2e', 'Typing'],
    ['om_e2e', 'r_om_e2e'],
  ])
})
test('Feishu memory edits respect memory settings without sending approval cards', async (t) => {
  const { s, agent, queue, receive, feishu, sent } = fixture(t)
  const previous = memorySettings()
  t.after(() => memorySettings(previous))
  memorySettings({ enabled: true, automatic: false, personal: true })
  const runner = new Agent(s, agent.models, {})
  const worker = { id: 'cloud', caps: { environment: 'cloud-browser', bash: true } }
  async function edit(task, command) {
    await receive('om_memory_' + queue.length, task)
    const id = queue.at(-1)
    s.transition(id, 'running')
    const call = { name: 'bash', call_id: uid(), arguments: JSON.stringify({ command }) }
    assert(await runner.processCalls(s.run(id), worker, [call], {}, new AbortController().signal))
    s.transition(id, 'completed', { output: '完成' })
    await feishu.deliver()
    const events = s.events(id)
    assert(!events.some((e) => e.type === 'approval_requested'))
    return events.find((e) => e.type === 'tool_result').data.result
  }
  const remember = 'harness memory remember "preference.name" "小 测"'
  assert.equal((await edit('我的昵称是小测', remember)).error, 'Explicit request required')
  const saved = JSON.parse((await edit('记住我的昵称', remember)).stdout)
  assert.equal(saved.content, '小 测')
  memorySettings({ enabled: true, automatic: true, personal: true })
  const correction = await edit('叫我小测就行', 'harness memory remember preference.name 小测')
  assert.equal(JSON.parse(correction.stdout).version, 2)
  const forget = 'harness memory forget ' + saved.id
  assert.equal((await edit('我的昵称是什么？', forget)).error, 'Explicit request required')
  assert.equal(JSON.parse((await edit('请忘记我的昵称', forget)).stdout).forgotten, true)
  assert.equal((await edit('我的昵称是什么？', remember)).error, 'Memory was forgotten')
  assert.doesNotMatch(JSON.stringify(sent), /等待审批|\/approve|小 测/)
})
test('Feishu approval buttons resume once and replace each prompt with its own decision', async (t) => {
  const f = fixture(t)
  const { s, feishu, sent, updates, receive } = f
  const runner = liveAgent(t, f)
  const calls = ['first', 'second'].map((id) => ({
    name: 'bash',
    call_id: id,
    provider_id: id,
    arguments: JSON.stringify({ command: 'printf "rm ' + id + '"' }),
  }))
  const replies = [
    { message: { role: 'assistant', content: '' }, calls },
    { message: { role: 'assistant', content: '完成' }, calls: [] },
  ]
  t.mock.method(runner.models, 'complete', async () => replies.shift())
  await receive('om_buttons')
  const { run_id } = s.one("SELECT run_id FROM feishu_inbox WHERE message_id='om_buttons'")
  await runner.active.get(run_id)?.done
  await feishu.deliver()
  const click = (index, sender = 'ou_test') => {
    const evt = normalizeCardAction({
      context: { open_message_id: 'om_reply_' + sent.length, open_chat_id: 'oc_fixture' },
      operator: { open_id: sender },
      action: { tag: 'button', value: elements(sent.at(-1))[index].behaviors[0].value },
    })
    return feishu.cardAction(feishu.channel, evt)
  }
  assert.equal(s.run(run_id).approval.call_id, 'first')
  assert(sent[0].body.config.update_multi)
  await click(1, 'ou_other')
  assert.equal(s.run(run_id).status, 'awaiting_approval')
  await click(1)
  await runner.active.get(run_id)?.done
  assert.equal(s.run(run_id).approval.call_id, 'second')
  await click(1)
  assert.equal(s.run(run_id).approval.call_id, 'second')
  await feishu.deliver()
  const secondId = 'om_reply_' + sent.length
  await click(2)
  await runner.active.get(run_id)?.done
  await feishu.deliver()
  assert.equal(s.run(run_id).status, 'completed')
  const events = s.events(run_id)
  assert.deepEqual(
    events.filter((e) => e.type === 'tool_call').map((e) => e.data.call_id),
    ['first'],
  )
  assert.equal(events.find((e) => e.type === 'tool_result').data.result.stdout, 'rm first')
  for (const [id, result] of [
    ['om_reply_1', '已同意'],
    [secondId, '已拒绝'],
  ]) {
    const edits = updates.filter((m) => m.id === id)
    assert.equal(edits.length, 1)
    assert(edits[0].card.body.elements[0].content.includes(result))
    assert.doesNotMatch(JSON.stringify(edits[0]), /button|等待审批|\/approve/)
  }
})
test('an approved old memory card resumes without keywords and retries only the card after reconnect', async (t) => {
  const f = fixture(t)
  const { s, feishu, queue, receive, im, connect, updates } = f
  const previous = memorySettings()
  t.after(() => memorySettings(previous))
  memorySettings({ enabled: true, automatic: false, personal: true })
  await receive('om_pre_upgrade', '小测是你的名字')
  const [id] = queue
  const runner = liveAgent(t, f)
  t.mock.method(runner.models, 'complete', async () => ({
    message: { role: 'assistant', content: '完成' },
    calls: [],
  }))
  const approval = call('legacy', 'harness memory remember preference.name 小测')
  const tool = {
    name: 'bash',
    call_id: 'legacy',
    provider_id: 'legacy',
    arguments: JSON.stringify(approval.arguments),
  }
  s.event(id, 'assistant', { message: { role: 'assistant', content: '' }, calls: [tool] })
  s.event(id, 'approval_requested', approval)
  s.transition(id, 'awaiting_approval', { approval })
  await feishu.cardAction(feishu.channel, {
    messageId: 'om_existing_card',
    operator: { openId: 'ou_test' },
    action: { value: { run_id: id, call_id: 'legacy', approved: true } },
  })
  await runner.active.get(id)?.done
  assert.equal(s.run(id).status, 'completed')
  assert.equal(runner.memory.search(s.run(id).session_id)[0].content, '小测')
  const patch = im.message.patch
  im.message.patch = async () => {
    throw Error('offline')
  }
  await feishu.deliver()
  assert.equal(s.one('SELECT attempts FROM feishu_approval_cards WHERE run_id=?', id).attempts, 1)
  s.exec('UPDATE feishu_approval_cards SET next_retry_at=NULL WHERE run_id=?', id)
  im.message.patch = patch
  const reconnected = connect()
  await Promise.all([reconnected.deliver(), reconnected.deliver()])
  assert.deepEqual(
    updates.map((m) => m.id),
    ['om_existing_card'],
  )
  assert.equal(s.events(id).filter((e) => e.type === 'tool_call').length, 1)
  assert.equal(s.one('SELECT 1 FROM feishu_approval_cards WHERE run_id=?', id), undefined)
})
test('long approvals show the whole command before enabling a decision', async (t) => {
  const { s, queue, receive, feishu, sent } = fixture(t)
  await receive('om_long')
  const [id] = queue
  s.transition(id, 'awaiting_approval', {
    approval: call('long', 'echo ' + '测'.repeat(10500) + ' end-of-command'),
  })
  await feishu.deliver()
  await feishu.deliver()
  assert.equal(sent.map(content).join('').match(/测/g).length, 10500)
  assert.match(sent.map(content).join(''), /end-of-command/)
  assert(sent.slice(0, -1).every((m) => elements(m).length === 1))
  assert.deepEqual(
    elements(sent.at(-1))
      .slice(1)
      .map((b) => b.behaviors[0].value.approved),
    [true, false],
  )
})
test('approvals scoped to sender and call, queued followup enters new session after /new', async (t) => {
  const { s, queue, receive, feishu, sent, updates } = fixture(t)
  await receive('om_work')
  const [id] = queue
  s.transition(id, 'awaiting_approval', { approval: call('xyz', 'echo test') })
  await feishu.deliver()
  await receive('om_next', '下一条')
  await receive('om_new', '/new')
  assert.equal(queue.length, 1)
  const code = approvalCode(id, 'xyz')
  assert.ok(content(sent[0]).includes(code))
  await assert.rejects(feishu.approve('ou_other', code, true))
  await receive('om_ok', '/approve ' + code)
  assert.equal(s.run(id).status, 'queued')
  assert.match(updates[0].card.body.elements[0].content, /已同意/)
  await assert.rejects(feishu.approve('ou_test', code, true))
  s.transition(id, 'completed', { output: 'done' })
  await feishu.deliver()
  await feishu.deliver()
  assert.equal(queue.length, 2)
  assert.notEqual(s.run(queue[1]).session_id, s.run(id).session_id)
  await receive('om_stop', '/stop')
  await receive('om_stop', '/stop')
  assert.equal(s.run(queue[1]).status, 'cancelled')
})
test('per-chat model switches, status, command dedup and unsupported sticker', async (t) => {
  const { agent, s, queue, receive, sent } = fixture(t)
  agent.models.providers = [
    { id: 'one', name: 'First', model: 'solo', models: ['solo', 'other'], api_key: 'PRIVATE' },
  ]
  agent.models.active = 'one'
  await receive('om_select', '/model 2')
  await receive('om_status', '/status')
  await receive('om_status', '/status')
  await receive('om_stick', '', { rawContentType: 'sticker' })
  assert.equal(sent.length, 3)
  assert.match(sent[1].body.text, /other/)
  assert.match(sent[2].body.text, /表情包/)
  assert.doesNotMatch(JSON.stringify(sent), /PRIVATE/)
  await receive('om_go')
  assert.equal(s.run(queue[0]).model_id, 'other')
  assert.equal(agent.models.current.model, 'solo')
})
test('personal model selection is specific to the bound sender and /new returns to the API', async (t) => {
  const { agent, feishu, receive, sent, queue, s } = fixture(t)
  const models = agent.models
  models.local = true
  models.providers = [{ id: 'public', name: 'Default', model: 'api', models: ['api'] }]
  models.active = 'public'
  const id = 'siwc-private'
  const binding = { id, model: 'one', app_id: feishu.cfg.app_id, open_id: 'ou_test' }
  models.accounts.status = () => ({
    profiles: [{ id, granted: true, models: [{ slug: 'one' }, { slug: 'two' }] }],
    feishu: { binding },
  })
  await receive('om_list', '/model list')
  assert.match(sent.at(-1).body.text, /ChatGPT 套餐 \/ two/)
  assert.doesNotMatch(sent.at(-1).body.text, /siwc-private|ou_test/)
  await receive('om_other', '/model list', { senderId: 'ou_other' })
  assert.doesNotMatch(sent.at(-1).body.text, /ChatGPT/)
  await receive('om_unauth', '/model chatgpt', { senderId: 'ou_other' })
  assert.match(sent.at(-1).body.text, /绑定/)
  await receive('om_select', '/model ChatGPT/two')
  await receive('om_selected_task', 'hello')
  const run = s.run(queue[0])
  assert.equal(run.model_provider_id, id)
  assert.equal(run.model_id, 'two')
  s.transition(run.id, 'completed', { output: 'ok' })
  await feishu.deliver()
  await receive('om_new', '/new')
  await receive('om_after', '/model')
  assert.match(sent.at(-1).body.text, /Default \/ api/)
})
test('scheduled delivery is proactive, skips intermediates and retries safely', async (t) => {
  const { s, feishu, agent, im, sent, reactions } = fixture(t)
  atomic(settings('feishu.json'), JSON.stringify({ ...feishu.cfg, enabled: false }))
  const jobs = new Jobs(s, {}, agent.queue)
  const plan = jobs.save({
    name: '报告',
    task: 'task',
    every: '1h',
    delivery_channel: 'feishu',
    delivery_recipient: 'ou_test',
  })
  const { run_id: id } = jobs.change(plan.id, 'run')
  assert.equal(jobs.history(plan.id)[0].delivery_status, 'blocked')
  atomic(settings('feishu.json'), JSON.stringify(feishu.cfg))
  assert.equal(jobs.history(plan.id)[0].delivery_status, 'pending')
  const delivered = s.saveFile(id, 'output', 'already.txt', Buffer.from('sent'))
  s.exec(
    'INSERT INTO schedule_feishu_messages(run_id,message_key,sent_at) VALUES(?,?,?)',
    id,
    'file:' + delivered.id,
    '2026-01-01',
  )
  s.event(id, 'assistant', assistant('hidden'))
  s.transition(id, 'completed', { output: '**ok**' })
  const send = im.message.create
  im.message.create = async () => {
    throw Error('timeout')
  }
  await feishu.deliver()
  assert.equal(jobs.history(plan.id)[0].delivery_status, 'retrying')
  s.exec('UPDATE schedule_feishu_deliveries SET next_retry_at=NULL WHERE run_id=?', id)
  im.message.create = send
  await feishu.deliver()
  assert.equal(jobs.history(plan.id)[0].delivery_status, 'delivered')
  assert.equal(sent.length, 1)
  assert.equal(sent[0].id, 'ou_test')
  assert.match(content(sent[0]), /报告.*\n\n\*\*ok\*\*/)
  assert.equal(reactions.length, 0)
})
