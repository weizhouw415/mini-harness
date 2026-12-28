import test, { after } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { zipSync, strToU8 } from 'fflate'
import sharp from 'sharp'

// Resolve the application modules after setting paths. No real accounts, API
// credentials, or files from another instance should enter this process.
const home = mkdtempSync(join(tmpdir(), 'mini-integrations-'))
after(() => rmSync(home, { recursive: true, force: true }))
for (const k of Object.keys(process.env)) if (/^HARNESS_|^MINI_/.test(k)) delete process.env[k]
process.env.MINI_HARNESS_HOME = home
const { directory, settings, data } = await import('../dist/runtime.js')
directory(data)
const { Store } = await import('../dist/store.js')
const { Feishu } = await import('../dist/feishu.js')
const { Models } = await import('../dist/models.js')
const { previewFile } = await import('../dist/preview.js')
const { Worker } = await import('../dist/backend.js')

test('file previews, crop, worksheet selection and delivery from a subdirectory', async () => {
  const bytes = await sharp({ create: { width: 42, height: 35, channels: 3, background: 'green' } })
    .png()
    .toBuffer()
  const [preview] = await previewFile('a.png', 'image/png', bytes, { crop: '2,3,8,10' })
  const meta = await sharp(preview.data).metadata()
  assert.equal(meta.width, 8)
  assert.equal(meta.height, 10)
  const sheet = zipSync({
    'xl/workbook.xml': strToU8('<sheets><sheet name="Data" r:id="r1"/></sheets>'),
    'xl/_rels/workbook.xml.rels': strToU8('<Relationship Id="r1" Target="worksheets/sheet2.xml"/>'),
    'xl/sharedStrings.xml': strToU8('<sst><si><t>名字</t></si></sst>'),
    'xl/worksheets/sheet2.xml': strToU8(
      '<worksheet><row><c t="s"><v>0</v></c><c><v>12</v></c></row></worksheet>',
    ),
  })
  const rows = await previewFile('a.xlsx', 'application/octet-stream', sheet, { sheet: 'Data' })
  assert(rows[0].text.includes('名字\t12'))
  const worker = new Worker(false)
  const { content } = await worker.bash(
    directory(settings('work')),
    {
      timeout: 5,
      command:
        'mkdir docs && cd docs && echo result > "a b.txt" && harness view "a b.txt" && harness register "a b.txt"',
    },
    new AbortController().signal,
  )
  assert.equal(content[0].text, 'result\n')
  assert.equal(content[1].path, 'docs/a b.txt')
})
test('Feishu inbox, attachments, deduplication and delivery use only the simulated channel', async (t) => {
  const s = new Store()
  t.after(() => s.db.close())
  const queue = [],
    sent = []
  const feishu = new Feishu({ s, queue: (id) => queue.push(id) })
  feishu.cfg = { enabled: true, app_id: 'cli_test', allowed_open_ids: ['ou_test'] }
  const ch = (feishu.channel = {
    downloadResource: async () => Buffer.from('content'),
    send: async (...args) => sent.push(args),
  })
  feishu.state = 'connected'
  const msg = {
    senderId: 'ou_test',
    messageId: 'om_fake',
    content: 'hello',
    chatType: 'p2p',
    resources: [{ type: 'file', fileKey: 'id', fileName: 'foo.txt' }],
  }
  await feishu.receive(ch, msg)
  await feishu.receive(ch, msg)
  assert.equal(queue.length, 1)
  const run = s.run(queue[0])
  assert.equal(run.channel, 'feishu')
  assert.equal(s.readFile(run.files[0]).toString(), 'content')
  s.transition(run.id, 'completed', { output: 'done' })
  s.saveFile(run.id, 'output', 'test.txt', Buffer.from('content'))
  await feishu.deliver()
  await feishu.deliver()
  assert.equal(sent.length, 2)
  assert.equal(sent[0][0], msg.senderId)
  assert.equal(sent[0][1].text, 'done')
  assert.equal(sent[1][1].file.fileName, 'test.txt')
})
test('ChatGPT Responses replay is confined to the same run and stays out of events', async (t) => {
  const models = new Models(true)
  models.accounts = {
    check() {},
    async access() {
      return 'fake'
    },
  }
  const requests = [],
    events = []
  t.mock.method(globalThis, 'fetch', async (url, opts) => {
    const body = JSON.parse(opts.body)
    requests.push(body)
    assert.equal(body.store, false)
    const output =
      requests.length === 1
        ? [
            { type: 'reasoning', encrypted_content: 'opaque-example' },
            {
              type: 'function_call',
              call_id: 'c1',
              namespace: 'mini_harness',
              name: 'bash',
              arguments: '{"command":"pwd"}',
            },
          ]
        : [{ type: 'message', content: [{ type: 'output_text', text: 'done' }] }]
    return new Response(
      'data: ' + JSON.stringify({ type: 'response.completed', response: { output } }) + '\n\n',
      { headers: { 'content-type': 'text/event-stream' } },
    )
  })
  const run = { id: 'first', model_provider_id: 'siwc-example', model_id: 'mock' }
  const complete = (r, messages) =>
    models.complete(r, messages, [{ function: { name: 'bash' } }], new AbortController().signal, (...args) =>
      events.push(args),
    )
  const prompt = [{ role: 'user', content: 'test' }]
  const answer = await complete(run, prompt)
  assert.equal(answer.calls.length, 1)
  assert(!JSON.stringify([answer, events]).includes('opaque-example'))
  prompt.push(answer.message, { role: 'tool', tool_call_id: 'c1', content: 'ok' })
  assert.equal((await complete(run, prompt)).message.content, 'done')
  assert(JSON.stringify(requests[1]).includes('opaque-example'))
  await complete({ ...run, id: 'second' }, prompt)
  assert(!JSON.stringify(requests[2]).includes('opaque-example'))
})
