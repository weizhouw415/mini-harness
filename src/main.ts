import { fork, type ChildProcess } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import { join, resolve } from 'node:path'
import { existsSync, readFileSync, unlinkSync, writeFileSync } from 'node:fs'
import { setTimeout as delay } from 'node:timers/promises'
import {
  check,
  credentials,
  directory,
  lock,
  loopback,
  skills,
  stateRoot,
  atomic,
  type Row,
} from './runtime.js'
import { flags, idParam } from './commands.js'
const { args, options: o } = flags(process.argv.slice(2))
const [command = 'local', first, second, third, fourth, fifth] = args
const port = Number(o.port ?? process.env.HARNESS_PORT ?? 8000)
const cli = fileURLToPath(new URL('./cli.js', import.meta.url))
const usage = `Mini Harness · Node.js
  mini-harness --preview [workers|runs|...]   # isolated headless instance on port 8010
  mini-harness [local|start] [--port 8000] [--headless]
  mini-harness serve [--host 127.0.0.1] [--port 8000]
  mini-harness worker cloud|desktop [--url ws://127.0.0.1:8000/v1/workers/ws] [--worker-id ID]
  mini-harness worker desktop --pause|--resume
  mini-harness workers | sessions | runs
  mini-harness model [list|set SELECTOR] [--json]
  mini-harness run "TASK" [--session ID] [--worker ID] [--approval-mode auto|manual|allow] [--wait]
  mini-harness status|trace|resume|cancel|compact RUN_ID
  mini-harness approve RUN_ID CALL_ID allow|deny
  mini-harness browser RUN_ID --output FILE.jpg
  mini-harness schedule list|create|get|update|history|run|pause|resume|delete [ID] [--name NAME --task TASK --every 1h]
  mini-harness memory --session ID profile|search|remember|get|source|forget|history
  mini-harness task list|status|logs|kill [ID]
Set HARNESS_DATA_DIR to isolate data. Use --url and HARNESS_API_TOKEN for a remote service.
Local mode enables desktop control and Bash on macOS and Windows. --headless disables the desktop worker.`
function shutdown() {
  const signal = new AbortController()
  const stop = () => signal.abort()
  // npx can forward the same signal that the whole terminal group received.
  // Keep the handlers installed until all workers have exited and SQLite is closed.
  process.on('SIGINT', stop)
  process.on('SIGTERM', stop)
  process.on('SIGHUP', stop)
  if (process.connected) process.once('disconnect', stop)
  return signal
}
async function worker() {
  check(['desktop', 'cloud'].includes(first), 'Specify cloud or desktop')
  const desktop = first === 'desktop'
  if (desktop && (o.pause || o.resume)) {
    const path =
      process.env.MINI_DESKTOP_PAUSE_FILE ||
      join(process.env.MINI_WORKER_WORKSPACE_ROOT || join(stateRoot, 'workspaces'), '.paused')
    if (o.pause) atomic(path, '')
    else if (existsSync(path)) unlinkSync(path)
    return
  }
  const secret = process.env.MINI_WORKER_SECRET
  delete process.env.MINI_WORKER_SECRET
  check(secret, 'Set MINI_WORKER_SECRET')
  const stop = shutdown()
  const { Worker } = await import('./backend.js'),
    { connect } = await import('./transport.js')
  const backend = new Worker(desktop)
  if (desktop && process.platform === 'darwin') {
    const { desktopPermissions } = await import('./macos.js')
    backend.caps.permissions = desktopPermissions()
  }
  try {
    await connect(
      o.url || process.env.MINI_WORKER_URL || 'ws://127.0.0.1:' + port + '/v1/workers/ws',
      o.worker_id || process.env.MINI_WORKER_ID || first,
      secret,
      backend,
      stop.signal,
    )
  } finally {
    await backend.stop()
    if (process.connected) process.disconnect()
  }
}
async function start() {
  const local = command !== 'serve',
    host = local ? '127.0.0.1' : o.host || '127.0.0.1'
  check(Number.isInteger(port) && port >= 0 && port <= 65535, 'Invalid port')
  const unlock = lock()
  process.once('exit', unlock)
  // Snapshot the launch environment before credentials() loads settings from local.env.
  const restartEnv = local && process.execve && !process.connected ? { ...process.env } : undefined
  const stop = shutdown(),
    children: ChildProcess[] = []
  let server: Awaited<ReturnType<typeof import('./server.js').serve>> | undefined
  try {
    const cfg = local
      ? credentials(true)
      : {
          token: process.env.HARNESS_API_TOKEN,
          secret: process.env.HARNESS_WORKER_SECRET,
          desktopBash: false,
        }
    const secrets = process.env.HARNESS_WORKER_SECRETS
      ? JSON.parse(process.env.HARNESS_WORKER_SECRETS)
      : cfg.secret
    check(cfg.token && secrets, 'Set HARNESS_API_TOKEN and HARNESS_WORKER_SECRET')
    directory(skills)
    const { serve } = await import('./server.js')
    server = await serve(host, port, cfg.token, secrets)
    if (local) {
      const ids = ['cloud', 'cloud-2', 'cloud-3']
      if (!o.headless && ['darwin', 'win32'].includes(process.platform)) ids.unshift('desktop')
      const env = Object.fromEntries(
        Object.entries(process.env).filter(([key]) =>
          /^(PATH|HOME|TMPDIR|TMP|TEMP|SHELL|USER|LANG|LC_.+|SystemRoot|SYSTEMROOT|PROGRAMFILES|ProgramFiles|ProgramFiles\(x86\)|LOCALAPPDATA|USERPROFILE|APPDATA|PLAYWRIGHT_.+|MINI_CLOUD_.+|MINI_CHROME_PROFILE|MINI_DESKTOP_.+|DISPLAY|XDG_.+|NODE_EXTRA_CA_CERTS|HTTPS?_PROXY|NO_PROXY)$/i.test(
            key,
          ),
        ),
      )
      const cached = join(stateRoot, 'cache', 'playwright')
      if (!env.PLAYWRIGHT_BROWSERS_PATH && existsSync(cached)) env.PLAYWRIGHT_BROWSERS_PATH = cached
      for (const id of ids) {
        const desktop = id === 'desktop',
          secret = typeof secrets === 'string' ? secrets : secrets[id]
        check(secret, 'Missing worker secret for ' + id)
        const root = resolve(
          process.env.MINI_WORKER_WORKSPACE_ROOT ||
            join(stateRoot, desktop ? 'workspaces' : 'browser-workspaces'),
        )
        const child = fork(cli, ['worker', desktop ? 'desktop' : 'cloud'], {
          cwd: directory(stateRoot),
          execArgv: [],
          env: {
            ...env,
            MINI_WORKER_SECRET: secret,
            MINI_WORKER_ID: id,
            MINI_WORKER_URL: 'ws://127.0.0.1:' + server.port + '/v1/workers/ws',
            MINI_WORKER_SKILLS_DIR: skills,
            MINI_WORKER_WORKSPACE_ROOT: directory(root),
            MINI_DESKTOP_BASH: desktop && cfg.desktopBash ? '1' : '0',
            MINI_DESKTOP_CONTROL: desktop ? '1' : '0',
          },
        })
        children.push(child)
        child.on('error', () => stop.abort())
        child.once('exit', () => {
          if (!stop.signal.aborted) {
            console.error('Worker stopped:', id)
            process.exitCode = 1
            stop.abort()
          }
        })
      }
      const end = Date.now() + 30000
      while (!stop.signal.aborted && !ids.every((id) => server!.pool.remotes.get(id)?.connected)) {
        check(Date.now() < end, 'Timed out waiting for workers')
        await delay(50)
      }
    }
    if (stop.signal.aborted) return
    if (restartEnv) server.enableRestart(() => stop.abort('restart'))
    console.log(
      'Mini Harness ready at http://' +
        host +
        ':' +
        server.port +
        '/ (' +
        children.length +
        ' local workers, Ctrl+C to stop)',
    )
    await new Promise<void>((done) => stop.signal.addEventListener('abort', () => done(), { once: true }))
  } finally {
    stop.abort()
    try {
      await server?.close()
    } finally {
      for (const child of children) if (child.exitCode === null && !child.signalCode) child.kill()
      const limit = Date.now() + 4500
      while (children.some((p) => p.exitCode === null && !p.signalCode) && Date.now() < limit) await delay(50)
      for (const child of children) if (child.exitCode === null && !child.signalCode) child.kill('SIGKILL')
      unlock()
      process.off('exit', unlock)
    }
  }
  if (stop.signal.reason === 'restart' && restartEnv && process.execve) {
    // Replace this process so launchd and foreground terminals keep supervising it.
    const argv = [process.execPath, ...process.execArgv, ...process.argv.slice(1)]
    if (port === 0) argv.push('--port', String(server.port))
    process.execve(process.execPath, argv, restartEnv)
  }
}
async function client() {
  const origin = new URL(o.url || process.env.HARNESS_URL || 'http://127.0.0.1:' + port)
  const local = loopback(origin.hostname)
  const token =
    process.env.HARNESS_API_TOKEN ||
    (!o.url && !process.env.HARNESS_URL && local ? credentials().token : undefined)
  check(token, 'Set HARNESS_API_TOKEN')
  async function request(path: string, method = 'GET', body?: Row) {
    const r = await fetch(new URL(path, origin), {
      method,
      redirect: 'error',
      headers: {
        authorization: 'Bearer ' + token,
        'content-type': 'application/json',
        ...(local ? { 'x-harness-cli': '1' } : {}),
      },
      body: body && JSON.stringify(body),
      signal: AbortSignal.timeout(180000),
    })
    if (!r.ok) {
      const err = (await r.json().catch(() => ({}))) as Row
      throw new Error(err.detail || 'HTTP ' + r.status)
    }
    if (command === 'browser') {
      check(r.status !== 204 && o.output, 'Provide --output or wait for a frame')
      writeFileSync(o.output, Buffer.from(await r.arrayBuffer()), { mode: 0o600 })
      return { path: o.output, frame: r.headers.get('x-browser-frame') }
    }
    return (await r.json()) as Row
  }
  const base = '/v1/runs/'
  switch (command) {
    case 'workers':
    case 'runs':
    case 'sessions':
      return request('/v1/' + command)
    case 'run': {
      let run = await request(local ? '/cli/runs' : '/v1/runs', 'POST', {
        task: first,
        session_id: o.session,
        worker_id: o.worker,
        route_by_tool: !o.worker,
        approval_mode: o.approval_mode || 'auto',
      })
      while (o.wait && ['queued', 'running'].includes(run.status)) {
        await delay(200)
        run = await request(base + run.id)
      }
      return run
    }
    case 'status':
    case 'trace':
    case 'browser':
      return request(
        base + idParam(first) + (command === 'status' ? '' : command === 'trace' ? '/events' : '/browser'),
      )
    case 'cancel':
    case 'resume':
    case 'compact':
      return request(base + idParam(first) + '/' + command, 'POST')
    case 'approve':
      check(['allow', 'deny'].includes(third), 'Expected allow or deny')
      return request(base + idParam(first) + '/approve', 'POST', {
        call_id: idParam(second),
        approved: third === 'allow',
      })
    case 'model': {
      const value = first === 'set' ? second : first
      const result =
        !value || ['list', 'current'].includes(first)
          ? await request('/cli/model')
          : await request('/cli/model', 'PUT', { selector: value })
      if (o.json) return result
      return first === 'list'
        ? result.models.map((m: Row) => (m.active ? '* ' : '  ') + m.number + '. ' + m.label).join('\n')
        : '当前模型 ' + result.current
    }
    case 'task': {
      check(['list', 'status', 'logs', 'kill'].includes(first), 'Unknown task command')
      const query = new URLSearchParams()
      if (first === 'list') {
        if (o.session) query.set('session_id', idParam(o.session))
        if (o.status) query.set('status', o.status)
        if (o.limit) query.set('limit', String(o.limit))
      } else if (first === 'logs' && o.tail) query.set('tail', String(o.tail))
      return request(
        '/v1/tasks' +
          (first === 'list' ? '' : '/' + idParam(second) + (first === 'status' ? '' : '/' + idParam(first))) +
          (query.size ? '?' + query : ''),
        first === 'kill' ? 'POST' : 'GET',
      )
    }
    case 'schedule': {
      const { url, port, json, ...fields } = o
      const path =
        '/v1/schedules' + (['create', 'list', 'preview'].includes(first) ? '' : '/' + idParam(second))
      if (['create', 'update', 'preview'].includes(first))
        return request(
          path + (first === 'preview' ? '/preview' : ''),
          first === 'update' ? 'PATCH' : 'POST',
          fields,
        )
      if (first === 'delete') return request(path, 'DELETE')
      if (first === 'history') return request(path + '/history?limit=' + (o.limit || 50))
      if (['list', 'get'].includes(first)) return request(path)
      return request(path + '/' + idParam(first), 'POST')
    }
    case 'memory': {
      const sid = idParam(o.session),
        path = '/v1/memory'
      if (first === 'remember')
        return request(path, 'POST', {
          session_id: sid,
          key: o.key,
          content: o.value,
          kind: o.type,
          scope: o.scope,
          expected_version: o.expected_version,
        })
      const query = new URLSearchParams({ session_id: sid })
      let suffix = ''
      if (first === 'search') query.set('q', second || '')
      else if (first === 'history') {
        suffix = '/history/' + (['recent', 'search'].includes(second) ? second : idParam(third))
        if (second === 'search' || second === 'get') query.set('q', (second === 'get' ? fourth : third) || '')
        if (['field', 'event'].includes(second)) {
          suffix += '/' + second + 's/' + idParam(fourth)
          query.set('offset', fifth || '0')
        }
      } else
        suffix =
          first === 'profile' ? '/profile' : '/' + idParam(second) + (first === 'source' ? '/source' : '')
      return request(path + suffix + '?' + query, first === 'forget' ? 'DELETE' : 'GET')
    }
    default:
      throw new Error(usage)
  }
}
try {
  process.umask(0o077)
  if (o.help || command === 'help') console.log(usage)
  else if (o.version || command === 'version')
    console.log(JSON.parse(readFileSync(new URL('../package.json', import.meta.url), 'utf8')).version)
  else if (['start', 'local', 'serve'].includes(command)) await start()
  else if (command === 'worker') await worker()
  else {
    const result = await client()
    console.log(typeof result === 'string' ? result : JSON.stringify(result, null, 2))
  }
} catch (e) {
  console.error(e instanceof Error ? e.message : 'Mini Harness failed')
  process.exitCode = 1
}
