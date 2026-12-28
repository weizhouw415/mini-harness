import { randomBytes, timingSafeEqual, createHash } from 'node:crypto'
import {
  existsSync,
  lstatSync,
  mkdirSync,
  readFileSync,
  writeFileSync,
  renameSync,
  linkSync,
  unlinkSync,
  realpathSync,
} from 'node:fs'
import { homedir } from 'node:os'
import { resolve, join, dirname } from 'node:path'
import { z } from 'zod'

export type Row = Record<string, any>
export const uid = () => randomBytes(16).toString('hex')
export const digest = (data: Buffer | string) => createHash('sha256').update(data).digest('hex')
export const stamp = (date = new Date()) => date.toISOString().replace('Z', '000+00:00')
export const validId = /^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$/
export const loopback = (host: string) =>
  ['127.0.0.1', '::1', '[::1]', 'localhost', '::ffff:127.0.0.1'].includes(host)
export function equal(a: string, b: string) {
  const x = Buffer.from(a),
    y = Buffer.from(b)
  return !!x.length && x.length === y.length && timingSafeEqual(x, y)
}
export class Problem extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message)
  }
}
export function check(value: unknown, message: string, status = 422): asserts value {
  if (!value) throw new Problem(status, message)
}
export function directory(path: string) {
  mkdirSync(path, { recursive: true, mode: 0o700 })
  check(lstatSync(path).isDirectory(), 'Expected a directory: ' + path)
  return path
}
export function atomic(path: string, data: string | Buffer, exclusive = false) {
  directory(dirname(path))
  const tmp = path + '.' + uid() + '.tmp'
  writeFileSync(tmp, data, { mode: 0o600, flag: 'wx' })
  try {
    if (exclusive) linkSync(tmp, path)
    else renameSync(tmp, path)
  } finally {
    if (existsSync(tmp)) unlinkSync(tmp)
  }
}
export function readJSON<T>(path: string, fallback: T): T {
  try {
    return JSON.parse(readFileSync(path, 'utf8'))
  } catch (err: any) {
    if (err.code === 'ENOENT') return fallback
    throw new Error('Invalid or inaccessible configuration: ' + path)
  }
}
export function safePath(name: string) {
  check(
    typeof name === 'string' &&
      name.length <= 512 &&
      name
        .split('/')
        .every(
          (p) =>
            p.trim() &&
            p.length <= 160 &&
            Buffer.byteLength(p) <= 240 &&
            !/[<>:"\\|?*\x00-\x1f\x7f]|[. ]$/.test(p) &&
            !/^(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³]) *(?:\.|$)/i.test(p),
        ),
    'Invalid workspace path',
  )
  return name
}
export function inside(root: string, name: string, write = false) {
  const parts = safePath(name).split('/')
  let dir = realpathSync(root)
  for (const part of parts.slice(0, -1)) {
    dir = join(dir, part)
    if (write) directory(dir)
    check(lstatSync(dir).isDirectory(), 'Unsafe workspace directory')
  }
  const path = join(dir, parts.at(-1)!)
  const file = lstatSync(path, { throwIfNoEntry: false })
  check(file ? file.isFile() && file.nlink === 1 : write, 'Unsafe or missing file', 404)
  return path
}
function absolute(name: string) {
  return resolve(name.replace(/^~(?=\/|$)/, homedir()))
}
export const home = absolute(process.env.MINI_HARNESS_HOME || join(homedir(), '.mini-harness'))
export const data = absolute(process.env.HARNESS_DATA_DIR || join(home, 'data'))
export const stateRoot = data === join(home, 'data') ? home : data
export const settings = (name: string) => join(data, name)
export const skills = absolute(process.env.HARNESS_SKILLS_DIR || settings('skills'))
export function credentials(create = false) {
  const file = settings('local.env')
  if (create && !existsSync(file)) {
    try {
      atomic(
        file,
        ['HARNESS_API_TOKEN', 'HARNESS_WORKER_SECRET']
          .map((k) => k + '=' + randomBytes(32).toString('base64url') + '\n')
          .join(''),
        true,
      )
    } catch (e: any) {
      if (e.code !== 'EEXIST') throw e
    }
  }
  const env: Record<string, string> = {}
  if (existsSync(file))
    for (const line of readFileSync(file, 'utf8').split(/\r?\n/)) {
      const i = line.indexOf('=')
      if (i > 0) env[line.slice(0, i)] = line.slice(i + 1)
    }
  if (create)
    for (const suffix of ['BASE_URL', 'MODEL', 'API_KEY']) {
      const name = 'HARNESS_MEMORY_EMBEDDING_' + suffix
      if (env[name]) process.env[name] ??= env[name]
    }
  return {
    token: process.env.HARNESS_API_TOKEN || env.HARNESS_API_TOKEN,
    secret: process.env.HARNESS_WORKER_SECRET || env.HARNESS_WORKER_SECRET,
    desktopBash: (process.env.MINI_DESKTOP_BASH ?? env.MINI_DESKTOP_BASH ?? '1') === '1',
  }
}
function alive(pid: number) {
  if (!Number.isSafeInteger(pid) || pid < 1) return false
  try {
    process.kill(pid, 0)
    return true
  } catch (e: any) {
    return e.code !== 'ESRCH'
  }
}
// The old launcher may terminate PIDs in local.pid. Keep our own lock separate.
export function lock() {
  directory(data)
  const pidfile = settings('node.pid')
  const old = readJSON<number[]>(settings('local.pid'), [])
  check(
    Array.isArray(old) && !old.some(alive),
    'A legacy Mini Harness instance is running. Stop it first or use a separate HARNESS_DATA_DIR.',
    409,
  )
  if (existsSync(pidfile)) {
    check(!alive(readJSON(pidfile, 0)), 'This data directory is in use.', 409)
    unlinkSync(pidfile)
  }
  atomic(pidfile, String(process.pid), true)
  return () => {
    if (readJSON(pidfile, 0) === process.pid) unlinkSync(pidfile)
  }
}
const capability = z.strictObject({ view: z.boolean(), register: z.boolean(), computer_use: z.boolean() })
const memory = z.strictObject({ enabled: z.boolean(), automatic: z.boolean(), personal: z.boolean() })
export function capabilities(value?: unknown) {
  const path = settings('capabilities.json')
  const current = capability.parse(
    value ?? { view: true, register: true, computer_use: true, ...readJSON(path, {}) },
  )
  if (value !== undefined) atomic(path, JSON.stringify(current))
  return current
}
export function memorySettings(value?: unknown) {
  const path = settings('memory-settings.json')
  const current = memory.parse(
    value ?? { enabled: false, automatic: true, personal: false, ...readJSON(path, {}) },
  )
  if (value !== undefined) atomic(path, JSON.stringify(current))
  return current
}
