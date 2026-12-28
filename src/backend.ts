import { spawn, type ChildProcess } from 'node:child_process'
import { once } from 'node:events'
import { fileURLToPath } from 'node:url'
import { join, resolve, posix } from 'node:path'
import { flags } from './commands.js'
import { previewFile } from './preview.js'
import {
  closeSync,
  existsSync,
  openSync,
  readFileSync,
  readSync,
  statSync,
  readdirSync,
  lstatSync,
  constants,
  fstatSync,
} from 'node:fs'
import { setTimeout as delay } from 'node:timers/promises'
import { getMimeType } from 'hono/utils/mime'
import { parse as parseYaml } from 'yaml'
import { createTwoFilesPatch } from 'diff'
import sharp from 'sharp'
import { BrowserSession, browserActions, chromeActions, controls, pointer } from './browser.js'
import { Desktop } from './desktop.js'
import { atomic, check, directory, home, inside, safePath, validId, type Row } from './runtime.js'
import type { Backend } from './transport.js'

const MiB = 1024 ** 2
const win = process.platform === 'win32'
function stop(child: ChildProcess) {
  if (!child.pid) return
  try {
    if (win)
      spawn('taskkill', ['/PID', String(child.pid), '/T', '/F'], { stdio: 'ignore' }).on('error', () =>
        child.kill(),
      )
    else process.kill(-child.pid, 'SIGKILL')
  } catch {}
}
function shell(root: string, command: string) {
  const wsl = win && process.env.MINI_DESKTOP_BASH_KIND === 'wsl'
  const bash = win
    ? process.env.MINI_DESKTOP_BASH_PATH ||
      (wsl ? 'wsl.exe' : join(process.env.ProgramFiles || 'C:\\Program Files', 'Git/bin/bash.exe'))
    : '/bin/bash'
  const args = ['--noprofile', '--norc', '-p', '-c', command]
  if (wsl) {
    args[4] = 'export HOME="$PWD" TMPDIR="$PWD"; ' + command
    args.unshift('--cd', root, '--exec', '/bin/bash')
  }
  const env: NodeJS.ProcessEnv = {
    HOME: root,
    TMPDIR: root,
    LANG: 'C.UTF-8',
    PATH: '/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/opt/homebrew/sbin',
  }
  if (win)
    Object.assign(env, {
      SystemRoot: process.env.SystemRoot,
      PATH: process.env.PATH,
      TEMP: root,
      TMP: root,
      USERPROFILE: root,
    })
  return { bash, args, opts: { cwd: root, env, detached: !win, windowsHide: true } }
}
// Dedicated pipe keeps ordinary tool output separate from file delivery requests.
const setup = String.raw`readonly harness_root="$PWD"
function harness {
 case "$1" in
   view|register)
    local action="$1"; shift
    if [ "$1" = "--help" ]; then
      echo "harness $action FILE ..."
      if [ "$action" = view ]; then echo 'Options: --crop X,Y,W,H --pages 1-3,5 --overview --detail low|auto|high --sheet NAME --frames N --start SEC --end SEC --fps RATE'; fi
      return 0
    fi
    if [ "$#" = 0 ]; then return 2; fi
    printf '%s\0' "$action" "$harness_root" "$PWD" "$#" "$@" >&3 ;;
   *) echo 'Use a standalone harness command for browser, computer, chrome, memory, task or schedule.' >&2; return 2 ;;
 esac
}
`
async function collect(root: string, requests: string, caps: Row) {
  const fields = requests.split('\0'),
    blocks: Row[] = []
  let total = 0,
    output = 0
  for (let i = 0; i < fields.length - 1;) {
    const kind = fields[i++],
      base = fields[i++],
      cwd = fields[i++],
      count = Number(fields[i++])
    check(
      (kind === 'register' || kind === 'view') &&
        caps[kind] &&
        Number.isSafeInteger(count) &&
        count > 0 &&
        i + count < fields.length,
      'Invalid or disabled file request',
    )
    const { args, options } = flags(fields.slice(i, i + count))
    i += count
    check(args.length, 'Specify a workspace file')
    for (const file of args) {
      const path = posix.relative(base, posix.resolve(cwd, file))
      const filename = inside(root, path)
      const size = statSync(filename).size
      check(size <= 20 * MiB && (total += size) <= 40 * MiB, 'File exceeds size limit')
      const name = path.split('/').at(-1)!,
        mime_type = getMimeType(path) || 'application/octet-stream'
      const data = readFileSync(filename)
      const previews: Row[] =
        kind === 'register'
          ? [{ type: 'artifact', name, path, mime_type, data }]
          : await previewFile(path, mime_type, data, options)
      for (const item of previews) {
        output += item.data?.length || 0
        check(output <= 40 * MiB && blocks.length < 16, 'Too many files or oversized previews')
        blocks.push({ ...item, source_path: path })
      }
    }
  }
  return blocks
}

type Task = { child: ChildProcess; daemon: boolean }
function pidAlive(pid: number) {
  if (!Number.isSafeInteger(pid) || pid <= 0) return false
  try {
    process.kill(pid, 0)
    return true
  } catch (e: any) {
    return e.code !== 'ESRCH'
  }
}
function tail(path: string, n = 100) {
  const fd = openSync(path, constants.O_RDONLY | (constants.O_NOFOLLOW ?? 0))
  try {
    const size = fstatSync(fd).size,
      bytes = Buffer.alloc(Math.min(size, 65536))
    readSync(fd, bytes, 0, bytes.length, size - bytes.length)
    return bytes
      .toString()
      .split('\n')
      .slice(-Math.max(1, Math.min(n, 1000)))
      .join('\n')
  } finally {
    closeSync(fd)
  }
}
export class Worker implements Backend {
  caps: Row
  active?: { id: string; path: string; browser: BrowserSession; desktop: Desktop; abort: AbortController }
  tasks = new Map<string, Task>()
  upload?: { path: string; offset: number; total: number; parts: Buffer[] }
  root: string
  pause: string
  busy = false
  states = new Map<string, { state: string; id: string; depth: number }>()
  constructor(public desktop: boolean) {
    check(
      !desktop ||
        (['darwin', 'win32'].includes(process.platform) && process.env.MINI_DESKTOP_CONTROL === '1'),
      'Desktop control requires an authorized macOS or Windows desktop',
    )
    this.root = resolve(
      process.env.MINI_WORKER_WORKSPACE_ROOT || join(home, desktop ? 'workspaces' : 'browser-workspaces'),
    )
    this.pause = process.env.MINI_DESKTOP_PAUSE_FILE || join(this.root, '.paused')
    const target = desktop ? 'desktop' : 'browser'
    const actions = desktop
      ? [...pointer, ...chromeActions, ...(win ? [] : [...controls, 'apps', 'open_app'])]
      : browserActions
    this.caps = {
      environment: desktop ? (win ? 'windows-desktop' : 'macos-desktop') : 'cloud-browser',
      operating_system: win ? 'Windows' : process.platform === 'darwin' ? 'macOS' : 'Linux',
      desktop,
      bash: !desktop || process.env.MINI_DESKTOP_BASH === '1',
      computer: true,
      computer_cli: true,
      artifact_workspace: true,
      session_workspace: true,
      cli_capability_toggles: true,
      actions,
      computer_targets: { [target]: actions },
      download: !desktop,
      upload: !desktop,
      browser_view: !desktop,
      browser_stream: !desktop,
    }
  }
  metadata() {
    const dir = process.env.MINI_WORKER_SKILLS_DIR
    if (!dir || !existsSync(dir) || !this.caps.bash) return {}
    const skill_profiles = []
    for (const entry of readdirSync(dir, { withFileTypes: true }).slice(0, 100)) {
      if (!entry.isDirectory() || !validId.test(entry.name)) continue
      const path = join(dir, entry.name, 'SKILL.md')
      if (!lstatSync(path, { throwIfNoEntry: false })?.isFile() || statSync(path).size > 128 * 1024) continue
      const header = readFileSync(path, 'utf8')
        .slice(0, 8192)
        .match(/^---\r?\n([\s\S]+?)\r?\n---\r?\n/)
      if (!header) continue
      try {
        const cfg = parseYaml(header[1], { maxAliasCount: 0 })
        if (
          cfg?.name !== entry.name ||
          typeof cfg.description !== 'string' ||
          (cfg.environments?.length && !cfg.environments.includes(this.caps.environment))
        )
          continue
        skill_profiles.push({ name: entry.name, description: cfg.description.trim().slice(0, 1024), path })
      } catch {
        continue
      }
    }
    return { skill_profiles, skill_directory: dir }
  }
  async close() {
    const run = this.active
    this.active = undefined
    this.upload = undefined
    this.states.clear()
    run?.abort.abort()
    await run?.browser.close()
  }
  async stop() {
    await this.close()
    for (const t of this.tasks.values())
      if (!t.daemon && t.child.exitCode === null && !t.child.signalCode) t.child.kill()
  }
  async execute(method: string, p: Row): Promise<Row> {
    if (method === 'worker.metadata') return this.metadata()
    if (['task.status', 'task.kill', 'task.logs'].includes(method)) {
      check(
        typeof p.task_id === 'string' &&
          validId.test(p.task_id) &&
          typeof p.workspace_id === 'string' &&
          validId.test(p.workspace_id),
        'Invalid task',
      )
      const rel = p.workspace_id + '/.harness-tasks/' + p.task_id + '.log'
      const file = inside(this.root, rel)
      const state = existsSync(file + '.exit') ? JSON.parse(tail(inside(this.root, rel + '.exit'), 1)) : null
      const child = this.tasks.get(p.task_id)?.child
      const running = !state && (child ? child.exitCode === null && !child.signalCode : pidAlive(p.pid))
      if (method === 'task.kill' && running) {
        check(/^[a-f0-9]{32}$/.test(p.task_id), 'Cannot signal a legacy task by PID alone')
        atomic(inside(this.root, rel + '.stop', true), 'stop')
      }
      const status =
        (running && method === 'task.kill') || state?.stopped ? 'killed' : running ? 'running' : 'exited'
      return {
        task_id: p.task_id,
        pid: p.pid,
        exit_code: state?.exit_code ?? child?.exitCode ?? null,
        status,
        output: method === 'task.logs' ? tail(file, p.tail_lines) : '',
      }
    }
    check(typeof p.run_id === 'string' && validId.test(p.run_id), 'Invalid run')
    if (method === 'run.close') {
      if (this.active?.id === p.run_id) await this.close()
      return {}
    }
    if (method === 'run.open') {
      check(
        !this.active && typeof p.workspace_id === 'string' && validId.test(p.workspace_id),
        'Worker busy or invalid workspace',
      )
      const path = join(directory(this.root), p.workspace_id)
      check(!p.workspace_must_exist || existsSync(path), 'Original workspace missing')
      this.active = {
        id: p.run_id,
        path: directory(path),
        browser: new BrowserSession(this.desktop),
        desktop: new Desktop(this.pause),
        abort: new AbortController(),
      }
      return this.metadata()
    }
    const run = this.active
    check(run && run.id === p.run_id, 'Invalid active run')
    if (method === 'browser.frame') return run.browser.frame()
    if (method === 'run.metadata' || method === 'run.resume') return this.metadata()
    check(!this.busy && (!this.desktop || !existsSync(this.pause)), 'Worker busy or paused')
    if (method === 'artifacts.stage') {
      check(
        /^uploads\/[0-9a-f]{32}\/[^/]+$/.test(safePath(p.path)) &&
          Number.isInteger(p.total) &&
          p.total >= 0 &&
          p.total <= 20 * MiB,
        'Invalid upload',
      )
      if (p.offset === 0) this.upload = { path: p.path, total: p.total, offset: 0, parts: [] }
      const u = this.upload,
        chunk = Buffer.from(p.data, 'base64')
      check(
        u &&
          u.path === p.path &&
          u.total === p.total &&
          u.offset === p.offset &&
          u.offset + chunk.length <= p.total,
        'Invalid upload chunk',
      )
      u.parts.push(chunk)
      u.offset += chunk.length
      if (u.offset === p.total) {
        atomic(inside(run.path, u.path, true), Buffer.concat(u.parts))
        this.upload = undefined
      }
      return {}
    }
    this.busy = true
    try {
      if (method === 'bash.execute' || method === 'task.start') {
        check(
          this.caps.bash && typeof p.command === 'string' && p.command.trim(),
          'Bash is disabled or command missing',
        )
        return method === 'task.start'
          ? await this.startTask(run.path, p)
          : await this.bash(run.path, p, run.abort.signal)
      }
      check(
        ['computer.cli', 'computer.execute'].includes(method) && this.caps.actions.includes(p.action?.action),
        'Unsupported command',
      )
      const act = (a: Row) =>
        this.desktop && !a.action.startsWith('chrome_') ? run.desktop.act(a) : run.browser.act(a, run.path)
      const a = p.action,
        chrome = a.action.startsWith('chrome_') ? 'chrome_' : ''
      check(
        !p.output || (a.action === 'screenshot' && /\.(png|jpe?g|webp)$/i.test(safePath(p.output))),
        'Only screenshot --output FILE.png|jpg|webp is supported',
      )
      const r = await act(a)
      if (a.return_state || (p.observe && !r.image)) {
        await delay(250, undefined, { signal: run.abort.signal })
        try {
          Object.assign(r, await act({ action: chrome + (a.return_state ? 'state' : 'observe') }))
        } catch {
          r.observation_error = 'Could not capture the resulting UI.'
        }
      }
      if (r.state_id && typeof r.state === 'string') {
        const prior = this.states.get(chrome)
        let depth = 0
        if (prior && !a.full && !r.state_partial && prior.depth < 6) {
          const patch =
            prior.state === r.state
              ? ''
              : createTwoFilesPatch('previous', 'current', prior.state, r.state, undefined, undefined, {
                  context: 1,
                })
          if (patch.length < r.state.length) {
            r.state_base = prior.id
            r.state_diff = patch
            depth = prior.depth + 1
          }
        }
        if (r.state_partial) this.states.delete(chrome)
        else this.states.set(chrome, { state: r.state, id: r.state_id, depth })
      }
      if (p.output && r.image) {
        const data = /\.png$/i.test(p.output)
          ? r.image
          : await sharp(r.image)
              .toFormat(/\.webp$/i.test(p.output) ? 'webp' : 'jpeg')
              .toBuffer()
        atomic(inside(run.path, p.output, true), data)
        r.path = p.output
      }
      return r
    } finally {
      this.busy = false
    }
  }
  async bash(path: string, p: Row, signal: AbortSignal) {
    check(Number.isInteger(p.timeout) && p.timeout > 0 && p.timeout <= 3600, 'Invalid timeout')
    const { bash, args, opts } = shell(path, setup + p.command)
    const child = spawn(bash, args, { ...opts, stdio: ['ignore', 'pipe', 'pipe', 'pipe'] })
    const buffers = ['', '', '']
    let truncated = false,
      timed_out = false
    const interrupt = () => stop(child)
    signal.addEventListener('abort', interrupt, { once: true })
    const timer = setTimeout(() => {
      timed_out = true
      interrupt()
    }, p.timeout * 1000)
    for (const [index, stream] of child.stdio.slice(1).entries())
      if (stream && 'setEncoding' in stream) {
        stream.setEncoding('utf8')
        stream.on('data', (chunk: string) => {
          if (buffers[index].length + chunk.length > 64000) truncated = true
          buffers[index] = (buffers[index] + chunk).slice(0, 64000)
        })
      }
    try {
      const closed = once(child, 'close')
      child.once('exit', interrupt)
      const [code] = await closed
      signal.throwIfAborted()
      const [stdout, stderr, requests] = buffers
      const result: Row = { stdout, stderr, timed_out, truncated, exit_code: code ?? -1 }
      if (requests)
        result.content = await collect(path, requests, p.cli_capabilities ?? { view: true, register: true })
      return result
    } finally {
      clearTimeout(timer)
      signal.removeEventListener('abort', interrupt)
    }
  }
  async startTask(path: string, p: Row) {
    check(
      !this.desktop &&
        typeof p.task_id === 'string' &&
        /^[a-f0-9]{32}$/.test(p.task_id) &&
        !this.tasks.has(p.task_id),
      'Invalid background task',
    )
    const log_path = inside(path, '.harness-tasks/' + p.task_id + '.log', true)
    const { bash, args, opts } = shell(path, p.command)
    const fd = openSync(log_path, 'wx', 0o600)
    let child
    const wrapper = fileURLToPath(new URL('./task-runner.js', import.meta.url))
    try {
      child = spawn(process.execPath, [wrapper, log_path, bash, ...args], {
        ...opts,
        stdio: ['ignore', fd, fd],
      })
    } finally {
      closeSync(fd)
    }
    await once(child, 'spawn')
    child.unref()
    this.tasks.set(p.task_id, { child, daemon: !!p.daemon })
    child.once('exit', () => this.tasks.delete(p.task_id))
    if (p.wait_seconds && !p.daemon)
      await new Promise<void>((resolve) => {
        const timer = setTimeout(resolve, Math.min(3600, p.wait_seconds) * 1000)
        child.once('exit', () => {
          clearTimeout(timer)
          resolve()
        })
      })
    return {
      status: child.exitCode === null && !child.signalCode ? 'running' : 'exited',
      task_id: p.task_id,
      pid: child.pid,
      exit_code: child.exitCode,
      log_path,
      stdout: tail(log_path),
    }
  }
}
