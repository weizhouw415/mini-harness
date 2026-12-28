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

function simulateModel(t, plan, fetch) {
  const models = new Models(true)
  const id = plan ? 'siwc-example' : 'fixture'
  if (plan)
    models.accounts = {
      check() {},
      limited: new Set(),
      async access() {
        return 'fixture'
      },
    }
  else models.providers = [{ id, model: 'fixture', models: ['fixture'], base_url: 'https://fixture.invalid' }]
  const events = []
  t.mock.method(globalThis, 'fetch', fetch)
  return {
    models,
    events,
    complete: () =>
      models.complete(
        { id: 'mock-run', model_provider_id: id, model_id: 'fixture' },
        [{ role: 'user', content: 'hello' }],
        [],
        new AbortController().signal,
        (type, data) => events.push({ type, data }),
      ),
  }
}
test('ChatGPT with no Content-Type handles split UTF-8, event fields, CRLF, completion and usage', async (t) => {
  const bytes = Buffer.from(
    '\ufeff: ping\r\n\r\nevent: response.output_text.delta\r\ndata: {"delta":"你好"}\r\n\r\nevent: response.completed\r\ndata: {"response":{"usage":{"input_tokens":7}}}',
  )
  const { complete, events } = simulateModel(t, true, async (_, opts) => {
    assert.equal(opts.headers.Accept, 'text/event-stream')
    return new Response(
      new ReadableStream({
        start(c) {
          for (const b of bytes) c.enqueue(Uint8Array.of(b))
          c.close()
        },
      }),
    )
  })
  const result = await complete()
  assert.equal(result.message.content, '你好')
  assert.equal(result.usage.prompt_tokens, 7)
  assert.deepEqual(events, [{ type: 'assistant_delta', data: { content: '你好' } }])
})
test('Chat Completions accepts mislabeled data frames, interleaved tool calls and ordinary JSON', async (t) => {
  const deltas = [
    { content: 'working', tool_calls: [{ index: 1, id: 'b', function: { name: 'bash', arguments: '{' } }] },
    { tool_calls: [{ index: 0, id: 'a', function: { name: 'bash', arguments: '{}' } }] },
    { tool_calls: [{ index: 1, function: { arguments: '}' } }] },
  ]
  const stream = deltas
    .map(
      (delta, i) =>
        'data: ' +
        JSON.stringify({ choices: [{ delta, finish_reason: i === 2 ? 'tool_calls' : null }] }) +
        '\n\n',
    )
    .join('')
  let n = 0
  const { complete } = simulateModel(t, false, async () =>
    n++
      ? new Response(' {"choices":[{"message":{"content":"OK"}}]}', {
          headers: { 'content-type': 'text/event-stream' },
        })
      : new Response(stream + 'data: [DONE]\n\n', { headers: { 'content-type': 'application/json' } }),
  )
  assert.deepEqual(
    (await complete()).calls.map((c) => c.provider_id),
    ['a', 'b'],
  )
  assert.equal((await complete()).message.content, 'OK')
})
test('truncated stream never executes partial commands and shares a bounded retry budget with HTTP errors', async (t) => {
  const frames = [
    new Response(
      'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"x","function":{"name":"bash","arguments":"{"}}]}}]}\n\n',
    ),
    new Response('{}', { status: 429 }),
    Response.json({ choices: [{ message: { content: 'OK' } }] }),
  ]
  const { complete, events } = simulateModel(t, false, async () => frames.shift())
  const result = await complete()
  assert.equal(result.message.content, 'OK')
  assert.deepEqual(result.calls, [])
  assert.equal(events.filter((e) => e.type === 'model_retry').length, 2)
})
test('stream usage and per-run compatibility fallbacks share a retry budget', async (t) => {
  const payloads = []
  const { models } = simulateModel(t, false, async (_url, opts) => {
    const body = JSON.parse(opts.body)
    payloads.push(body)
    if (body.stream_options) return new Response('Unsupported stream_options', { status: 400 })
    if (!body.reasoning_effort) return new Response('tools require reasoning_effort none', { status: 400 })
    return Response.json({ choices: [{ message: { content: 'ok' } }] })
  })
  const events = []
  for (let i = 0; i < 2; i++) {
    await models.complete(
      { id: 'legacy', model_provider_id: 'fixture', model_id: 'fixture' },
      [{ role: 'user', content: 'hello' }],
      [{ type: 'function' }],
      new AbortController().signal,
      (type, data) => events.push({ type, data }),
    )
  }
  assert.equal(payloads.length, 4)
  assert.equal(payloads[0].stream_options.include_usage, true)
  assert.deepEqual(payloads[2], payloads[3])
  assert.equal(events.filter((e) => e.type === 'model_compatibility').length, 1)
  models.release('legacy')
})
test('ChatGPT streamed quota and incomplete responses fail without leaking response details', async (t) => {
  const frames = [
    'event: response.incomplete\ndata: {"response":{"status":"incomplete"}}\n\n',
    'event: response.failed\ndata: {"response":{"error":{"code":"subscription_sharing_usage_limit_exceeded","message":"private"}}}\n\n',
  ]
  const { models, complete } = simulateModel(t, true, async () => new Response(frames.shift()))
  await assert.rejects(complete(), /Model response failed/)
  await assert.rejects(complete(), (e) => e.status === 429 && !e.message.includes('private'))
  assert.ok(models.accounts.limited.has('siwc-example'))
})

test('bounded working checkpoints include paths and reuse saved summaries across restart', async (t) => {
  const { compactHistory } = await import('../dist/compaction.js')
  const s = new Store()
  t.after(() => s.db.close())
  const before = s.create({ task: 'previous' })
  s.transition(before.id, 'completed', { output: 'done' })
  const r = s.create({ task: 'current', session_id: before.session_id })
  const groups = Array.from({ length: 8 }, (_, i) => ({
    seq: i + 1,
    data: { text: 'x '.repeat(20000) + ' /workspace/result.txt ' + 'y '.repeat(20000) },
  }))
  const requests = []
  const summarize = async (text) => {
    requests.push(JSON.parse(text))
    assert(text.length < 250000)
    return JSON.stringify({
      goal: 'goal',
      current_issue: '',
      constraints: [],
      pending: [],
      completed: [],
      paths: ['result.txt'],
    })
  }
  const signal = new AbortController().signal
  const result = await compactHistory(s, r, [before], groups, undefined, summarize, signal)
  assert.ok(requests.length >= 3)
  assert.equal(result.checkpoint.through_seq, 8)
  assert.ok(requests[1].trace[0].paths.includes('/workspace/result.txt'))
  assert.ok(requests[2].previous_checkpoint)
  const saved = s.events(r.id).at(-1).data
  const n = requests.length
  const next = await compactHistory(s, r, [before], [], saved, summarize, signal)
  assert.equal(requests.length, n)
  assert.deepEqual(next.checkpoint, saved)
})
