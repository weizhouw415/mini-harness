// Exercise the same executable npm consumers get, outside the source checkout.
import assert from 'node:assert/strict'
import { spawn, execFileSync } from 'node:child_process'
import { once } from 'node:events'
import { existsSync, mkdtempSync, rmSync, mkdirSync, writeFileSync, symlinkSync } from 'node:fs'
import { join, dirname } from 'node:path'
import { tmpdir } from 'node:os'
import { setTimeout as delay } from 'node:timers/promises'

const root = mkdtempSync(join(tmpdir(), 'mini-npx-'))
const npm = process.env.npm_execpath
assert(npm, 'Run with npm run test:pack')
const env = {
  ...process.env,
  HOME: root,
  USERPROFILE: root,
  npm_config_cache: process.env.npm_config_cache || join(process.env.HOME || root, '.npm'),
  MINI_HARNESS_HOME: join(root, 'home'),
  npm_config_yes: 'false',
}
for (const key in env) if (/^HARNESS_|^MINI_WORKER_|^MINI_DESKTOP_|^npm_package_/.test(key)) delete env[key]
let service
let pidFile
try {
  const [pack] = JSON.parse(
    execFileSync(process.execPath, [npm, 'pack', '--pack-destination', root, '--json'], { encoding: 'utf8' }),
  )
  assert(pack.files.some((f) => f.path === 'dist/cli.js' && f.mode & 0o111))
  const files = new Set(pack.files.map((f) => f.path))
  assert(files.has('LICENSE'), 'Missing project license')
  for (const path of files) {
    assert.doesNotMatch(path, /(^|\/)(\.workbuddy|\.venv|siwc)(\/|$)/i)
    assert.doesNotMatch(path, /\.env($|\.)|\.sqlite|\.(pyc?|log|pid)$|(^|\/)(model|feishu)\.json$/i)
  }
  for (const name of ['workflow', 'memory-flow']) {
    for (const lang of ['', '.en']) {
      const path = `doc/assets/${name}${lang}.svg`
      assert(files.has(path), `Missing README image: ${path}`)
    }
  }
  for (const name of [
    'third-party.txt',
    'marked-LICENSE.txt',
    'dompurify-LICENSE.txt',
    'dompurify-LICENSE-MPL.txt',
  ]) {
    assert(files.has('web/' + name), `Missing browser license or notice: ${name}`)
  }
  console.log('npm pack verified', pack.name, pack.version, pack.entryCount)
  writeFileSync(join(root, 'package.json'), '{"private":true}')
  const npx = join(dirname(npm), 'npx-cli.js')
  if (process.platform !== 'win32') {
    const bin = join(root, 'bin')
    mkdirSync(bin)
    symlinkSync(process.execPath, join(bin, 'node'))
    symlinkSync('/bin/sh', join(bin, 'sh'))
    env.PATH = bin
  }
  execFileSync(
    process.execPath,
    [npm, 'install', '--no-audit', '--no-fund', '--omit=dev', './' + pack.filename],
    { env, cwd: root, stdio: 'inherit' },
  )
  const args = [npx, '--offline', 'mini-harness']
  const preview = { ...env, HARNESS_DATA_DIR: join(root, 'must-not-use'), HARNESS_URL: 'http://127.0.0.1:1' }
  assert.equal(
    execFileSync(process.execPath, [...args, '--version'], { env, cwd: root, encoding: 'utf8' }).trim(),
    pack.version,
  )
  const usePreview = process.env.MINI_TEST_PREVIEW === '1'
  if (usePreview) {
    args.push('--preview')
    Object.assign(env, preview)
  }
  service = spawn(process.execPath, [...args, '--headless', '--port', '0'], {
    cwd: root,
    env,
    detached: process.platform !== 'win32',
  })
  let out = ''
  service.stderr.on('data', (d) => (out += d))
  service.stdout.on('data', (d) => (out += d))
  for (let i = 0; i < 300 && !out.includes('ready at') && service.exitCode === null; i++) await delay(100)
  const url = out.match(/http:\/\/127\.0\.0\.1:\d+/)?.[0]
  assert(url, out)
  assert.equal((await (await fetch(url + '/health')).json()).status, 'ok')
  const workers = JSON.parse(
    execFileSync(process.execPath, [...args, 'workers', '--port', new URL(url).port], {
      env,
      cwd: root,
      encoding: 'utf8',
    }),
  )
  assert.equal(workers.filter((w) => w.connected).length, 3)
  pidFile = join(root, usePreview ? '.mini-harness-node-preview' : 'home', 'data', 'node.pid')
  assert(existsSync(pidFile))
  if (usePreview) assert(!existsSync(join(root, 'must-not-use')))
  assert.match(await (await fetch(url)).text(), /Mini Harness/)
  console.log('Installed package passed npx, Web UI, API, CLI and 3 real workers')
} finally {
  if (service && service.exitCode === null && !service.signalCode) {
    const done = once(service, 'exit')
    if (process.platform === 'win32') execFileSync('taskkill.exe', ['/PID', String(service.pid), '/T', '/F'])
    else process.kill(-service.pid, 'SIGINT')
    await done
    if (process.platform !== 'win32' && pidFile) {
      for (let i = 0; i < 100 && existsSync(pidFile); i++) await delay(100)
      assert(!existsSync(pidFile), 'npx did not release the data directory after Ctrl+C')
    }
  }
  rmSync(root, { recursive: true, force: true })
}
