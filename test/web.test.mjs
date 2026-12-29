import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { runInNewContext } from 'node:vm'

test('Web UI distinguishes outdated routes from validation errors and hides sensitive input', () => {
  const source = readFileSync(new URL('../web/app.js', import.meta.url), 'utf8')
  const start = source.indexOf('function requestErrorMessage(')
  const end = source.indexOf('async function request(', start)
  assert.ok(start >= 0 && end > start)
  const message = runInNewContext(source.slice(start, end) + '\nrequestErrorMessage')
  const oldRoute = { detail: [{ loc: ['path', 'asset'], type: 'literal_error' }] }
  for (const path of ['/ui/providers', '/ui/capabilities']) {
    for (const text of [message(path, 422, oldRoute), message(path, 404, {})]) {
      assert.match(text, /页面与服务端版本不一致.*先处理进行中或暂停的任务.*重启 Mini Harness/)
    }
  }
  assert.doesNotMatch(message('/v1/runs', 422, oldRoute), /重启/)
  const validation = (error) => message('/ui/providers', 422, { detail: [error] })
  assert.match(validation({ loc: ['body', 'model'], type: 'missing' }), /model.*缺少必填/)
  const secret = validation({
    loc: ['body', 'api_key'],
    type: 'string_too_long',
    input: 'sensitive-token',
    msg: 'sensitive-token',
  })
  assert.match(secret, /api_key/)
  assert.doesNotMatch(secret, /sensitive-token/)
})
