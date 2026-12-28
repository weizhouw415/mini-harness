import test, { after } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { Readable } from 'node:stream'
import { LarkChannel, LoggerLevel } from '@larksuiteoapi/node-sdk'

const home = mkdtempSync(join(tmpdir(), 'mini-feishu-'))
after(() => rmSync(home, { recursive: true, force: true }))
for (const k of Object.keys(process.env)) if (/^HARNESS_|^MINI_/.test(k)) delete process.env[k]
process.env.MINI_HARNESS_HOME = home
const { directory, data, atomic, settings, uid } = await import('../dist/runtime.js')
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
test('Feishu through the actual agent, stream parser, Bash worker and SDK preserves delivery order', async (t) => {
  const {
    s,
    agent: { models },
    feishu,
    sent,
    reactions,
    receive,
    uploads,
  } = fixture(t)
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
  const { s, queue, receive, feishu, sent } = fixture(t)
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
