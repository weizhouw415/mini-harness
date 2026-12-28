// Manage only the current user's Mini Harness login item, never a system daemon.
import { execFileSync, spawnSync } from 'node:child_process'
import {
  copyFileSync,
  cpSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  realpathSync,
  renameSync,
  writeFileSync,
} from 'node:fs'
import { homedir } from 'node:os'
import { join, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'
import { setTimeout as delay } from 'node:timers/promises'
import { randomUUID } from 'node:crypto'

if (process.platform !== 'darwin' || !process.getuid())
  throw new Error('Run as the logged-in macOS user, without sudo.')
process.umask(0o077)
const root = fileURLToPath(new URL('../', import.meta.url))
const home = homedir()
const domain = 'gui/' + process.getuid()
const label = 'local.mini-harness'
const legacy = 'com.mini-harness.local-session'
const plist = join(home, 'Library/LaunchAgents', label + '.plist')
const support = join(home, 'Library/Application Support/mini-harness')
const state = join(home, '.mini-harness')
const data = join(state, 'data')
const logs = join(home, 'Library/Logs/mini-harness')
const origin = 'http://127.0.0.1:8000'
const node =
  ['/opt/homebrew/bin/node', '/usr/local/bin/node'].find(
    (p) => existsSync(p) && realpathSync(p) === realpathSync(process.execPath),
  ) || process.execPath
const read = (p) => readFileSync(p, 'utf8')
const pidFile = (name) => join(data, name + '.pid')
const stamp = () => new Date().toISOString().replace(/[:.]/g, '-')
function folder(path) {
  mkdirSync(path, { recursive: true, mode: 0o700 })
  return path
}
function manifest(release) {
  const config = {
    Label: label,
    LimitLoadToSessionType: 'Aqua',
    RunAtLoad: true,
    KeepAlive: { SuccessfulExit: false },
    ThrottleInterval: 30,
    ExitTimeOut: 30,
    ProgramArguments: [node, join(release, 'dist/cli.js'), 'local', '--port', '8000'],
    WorkingDirectory: release,
    EnvironmentVariables: {
      HOME: home,
      LANG: 'en_US.UTF-8',
      NODE_ENV: 'production',
      PATH: [
        ...new Set([
          dirname(node),
          '/opt/homebrew/bin',
          '/opt/homebrew/sbin',
          '/usr/local/bin',
          '/usr/bin',
          '/bin',
          '/usr/sbin',
          '/sbin',
        ]),
      ].join(':'),
      MINI_HARNESS_HOME: state,
      HARNESS_DATA_DIR: data,
      HARNESS_SKILLS_DIR: join(data, 'skills'),
      MINI_DESKTOP_CONTROL: '1',
      MINI_DESKTOP_BASH: '1',
    },
    StandardOutPath: join(logs, 'local.log'),
    StandardErrorPath: join(logs, 'local.error.log'),
  }
  return execFileSync('/usr/bin/plutil', ['-convert', 'xml1', '-o', '-', '-'], {
    input: JSON.stringify(config),
  })
}
function installPlist(contents) {
  folder(dirname(plist))
  const tmp = plist + '.' + randomUUID() + '.tmp'
  writeFileSync(tmp, contents, { flag: 'wx', mode: 0o600 })
  execFileSync('/usr/bin/plutil', ['-lint', tmp])
  renameSync(tmp, plist)
}
function launch(...args) {
  const res = spawnSync('/bin/launchctl', args, { encoding: 'utf8', timeout: 30000 })
  if (res.error) throw res.error
  if (res.status === 0) return res.stdout
  if (args[0] === 'print' && (res.status === 113 || /Could not find service/.test(res.stderr))) return null
  throw new Error('launchctl ' + args.join(' ') + ' failed: ' + res.stderr.trim())
}
function job(name) {
  const info = launch('print', domain + '/' + name)
  if (info === null) return null
  return {
    pid: Number(info.match(/^\s*pid = (\d+)/m)?.[1] || 0),
    program: info.match(/^\s*program = (.+)$/m)?.[1],
  }
}
function listener() {
  const r = spawnSync('/usr/sbin/lsof', ['-nP', '-t', '-iTCP:8000', '-sTCP:LISTEN'], { encoding: 'utf8' })
  if (r.error) throw r.error
  if (r.status === 1 && !r.stdout.trim()) return 0
  const id = Number(r.stdout.trim())
  if (r.status !== 0 || !id) throw new Error('Cannot identify the listener on port 8000')
  return id
}
async function waitFor(fn, ms, reason) {
  const end = Date.now() + ms
  while (Date.now() < end) {
    const result = await fn()
    if (result) return result
    await delay(400)
  }
  throw new Error(reason)
}
async function status() {
  const service = job(label)
  if (
    !service?.pid ||
    !existsSync(pidFile('node')) ||
    service.pid !== Number(read(pidFile('node'))) ||
    listener() !== service.pid
  )
    return
  const token = read(join(data, 'local.env')).match(/^HARNESS_API_TOKEN=([^\r\n]+)/m)?.[1]
  if (!token) throw new Error('Missing local API credentials')
  async function request(path) {
    const r = await fetch(origin + path, {
      headers: { authorization: 'Bearer ' + token },
      signal: AbortSignal.timeout(2500),
      redirect: 'error',
    })
    if (!r.ok) throw new Error(path + ' returned HTTP ' + r.status)
    return r.json()
  }
  if ((await request('/health')).status !== 'ok') return
  const workers = (await request('/v1/workers'))
    .filter((w) => w.connected)
    .map((w) => w.worker_id)
    .sort()
  if (!['cloud', 'cloud-2', 'cloud-3', 'desktop'].every((id) => workers.includes(id))) return
  const feishu = await request('/v1/settings/feishu')
  return { label, pid: service.pid, node: service.program, url: origin, workers, feishu: feishu.status }
}
async function verify() {
  const result = await waitFor(
    async () => {
      try {
        return await status()
      } catch (e) {
        if (e.cause?.code !== 'ECONNREFUSED' && e.name !== 'TimeoutError') throw e
      }
    },
    45000,
    'Service did not become ready. Check ' + logs,
  )
  console.log(JSON.stringify(result, null, 2))
}
function stage() {
  const version = JSON.parse(read(join(root, 'package.json'))).version
  const release = mkdtempSync(join(folder(join(support, 'releases')), version + '-' + stamp() + '-'))
  console.log('Staging', release)
  for (const file of ['package.json', 'package-lock.json', 'dist', 'harness/api/web'])
    cpSync(join(root, file), join(release, file), { recursive: true })
  // The build is already complete. No TypeScript or install hooks at login.
  execFileSync(
    node,
    [
      process.env.npm_execpath,
      'ci',
      '--omit=dev',
      '--ignore-scripts',
      '--no-audit',
      '--no-fund',
      '--prefer-offline',
    ],
    { cwd: release, stdio: 'inherit' },
  )
  execFileSync(
    node,
    [
      '--input-type=module',
      '-e',
      `
  await import('./dist/server.js')
  await import('./dist/backend.js')
  await import('./dist/macos.js')
  const {LarkChannel}=await import('@larksuiteoapi/node-sdk')
  if(!LarkChannel)throw Error('Feishu dependency unavailable')
 `,
    ],
    { cwd: release, stdio: 'inherit' },
  )
  return manifest(release)
}
async function assertIdle() {
  const dbFile = join(data, 'runs.sqlite3')
  if (!existsSync(dbFile)) return
  const { DatabaseSync } = await import('node:sqlite')
  const db = new DatabaseSync(dbFile, { readOnly: true })
  try {
    const busy = db
      .prepare("SELECT count(*) AS n FROM runs WHERE status IN ('queued','running','awaiting_approval')")
      .get().n
    const background = db
      .prepare("SELECT count(*) AS n FROM background_tasks WHERE status='running' AND is_daemon=0")
      .get().n
    if (busy || background) throw new Error('Finish active or pending tasks before switching the service.')
  } finally {
    db.close()
  }
}
function managedJobs() {
  const jobs = [label, legacy].map((name) => ({ name, service: job(name) })).filter((j) => j.service)
  const port = listener()
  if (port) {
    const old = existsSync(pidFile('local')) ? JSON.parse(read(pidFile('local'))) : []
    const owned = jobs.some(
      ({ service: { pid } }) => pid && (pid === port || (pid === old[0] && old.includes(port))),
    )
    if (!owned) throw new Error('Port 8000 belongs to an unmanaged process. No service was changed.')
  }
  return jobs
}
async function unload(jobs) {
  for (const { name } of jobs) launch('bootout', domain + '/' + name)
  await waitFor(
    () =>
      !listener() &&
      jobs.every(({ name }) => !job(name)) &&
      jobs.every(({ service: { pid } }) => {
        if (!pid) return true
        try {
          process.kill(pid, 0)
          return false
        } catch (e) {
          return e.code === 'ESRCH'
        }
      }),
    30000,
    'Previous service did not exit cleanly',
  )
}
async function switchService(deploy) {
  const previous = existsSync(plist) ? readFileSync(plist) : null
  const old = previous
    ? JSON.parse(
        execFileSync('/usr/bin/plutil', ['-convert', 'json', '-o', '-', plist], { encoding: 'utf8' }),
      )
    : null
  if (old && old.Label !== label) throw new Error('Unexpected LaunchAgent label')
  const installed = old?.ProgramArguments?.[1]?.startsWith(join(support, 'releases') + '/')
  if (!deploy && !installed) throw new Error('Run npm run deploy:macos first')
  const next = deploy ? stage() : previous
  const jobs = managedJobs()
  await assertIdle()
  folder(logs)
  const backup = deploy ? mkdtempSync(join(folder(join(support, 'backups')), stamp() + '-')) : null
  if (backup) {
    console.log('Backup', backup)
    if (previous) copyFileSync(plist, join(backup, label + '.plist'))
  }
  try {
    await unload(jobs)
    if (backup && !installed && existsSync(state)) {
      cpSync(state, join(backup, '.mini-harness'), { recursive: true, verbatimSymlinks: true })
      console.log('Original data and workspaces backed up')
    }
    if (deploy) installPlist(next)
    if (deploy) launch('enable', domain + '/' + label)
    launch('bootstrap', domain, plist)
    await verify()
  } catch (e) {
    if (previous && deploy) {
      console.error('Restoring the previous LaunchAgent after failed deployment')
      const current = job(label)
      if (current && !job(legacy)) await unload([{ name: label, service: current }])
      installPlist(previous)
      if (!job(label) && !job(legacy) && !listener()) launch('bootstrap', domain, plist)
    }
    throw e
  }
}
try {
  switch (process.argv[2]) {
    case 'deploy':
      await switchService(true)
      break
    case 'restart':
      await switchService(false)
      break
    case 'status': {
      const result = await status()
      if (!result) throw new Error('Node service is not ready. Check ' + logs)
      console.log(JSON.stringify(result, null, 2))
      break
    }
    case 'plist':
      process.stdout.write(manifest(root))
      break
    default:
      throw new Error('Use deploy, restart, status or plist')
  }
} catch (e) {
  console.error(e.message)
  process.exitCode = 1
}
