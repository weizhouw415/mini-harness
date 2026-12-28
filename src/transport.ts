import { createHmac, randomBytes } from 'node:crypto'
import { WebSocket, WebSocketServer, type RawData } from 'ws'
import type { Server } from 'node:http'
import { setTimeout as delay } from 'node:timers/promises'
import { check, equal, loopback, uid, validId, type Row } from './runtime.js'
const MiB = 1024 ** 2
const nonce = () => randomBytes(32).toString('hex')
const validNonce = /^[0-9a-f]{64}$/
function proof(secret: string, identity: Row, role: string) {
  const transcript = JSON.stringify({ version: 1, role, identity }, (_, v) =>
    v && typeof v === 'object' && !Array.isArray(v)
      ? Object.fromEntries(Object.entries(v).sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0)))
      : v,
  ).replace(/[\u007f-\uffff]/g, (c) => '\\u' + c.charCodeAt(0).toString(16).padStart(4, '0'))
  return createHmac('sha256', secret).update(transcript).digest('hex')
}
function send(ws: WebSocket, message: Row) {
  const text = JSON.stringify(message)
  check(Buffer.byteLength(text) <= MiB, 'Worker message too large')
  ws.send(text)
}
function decode(data: RawData) {
  check(Buffer.isBuffer(data) && data.length <= MiB, 'Worker message too large')
  return JSON.parse(data.toString()) as Row
}
type Reply = { resolve: (value: Row) => void; reject: (error: Error) => void }
export class Remote {
  pending = new Map<string, Reply>()
  run: string | null = null
  connected = true
  releasing = false
  constructor(
    public id: string,
    public caps: Row,
    public ws: WebSocket,
  ) {}
  request(method: string, params: Row, timeout = 30, id = uid()): Promise<Row> {
    check(this.connected && !this.pending.has(id), 'Worker unavailable', 409)
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id)
        reject(new Error('Worker request timed out'))
        this.ws.terminate()
      }, timeout * 1000)
      this.pending.set(id, {
        resolve: (r) => {
          clearTimeout(timer)
          resolve(r)
        },
        reject: (e) => {
          clearTimeout(timer)
          reject(e)
        },
      })
      try {
        send(this.ws, { id, method, params })
      } catch (e) {
        clearTimeout(timer)
        this.pending.delete(id)
        reject(e)
      }
    })
  }
  private transfer?: {
    id: string
    result: Row
    entries: { target: Row; key: string; size: number; bytes: Buffer[] }[]
  }
  receive(data: RawData, binary: boolean) {
    if (binary) {
      const t = this.transfer,
        entry = t?.entries[0]
      check(
        t && entry && Buffer.isBuffer(data) && data.length > 0 && data.length <= entry.size,
        'Invalid worker payload',
      )
      entry.bytes.push(data)
      entry.size -= data.length
      if (entry.size === 0) {
        entry.target[entry.key] = Buffer.concat(entry.bytes)
        t.entries.shift()
      }
      if (!t.entries.length) {
        this.pending.get(t.id)?.resolve(t.result)
        this.pending.delete(t.id)
        this.transfer = undefined
      }
      return
    }
    check(!this.transfer, 'Incomplete worker payload')
    const msg = decode(data)
    if (msg.event === 'heartbeat') return
    const p = this.pending.get(msg.id)
    check(p, 'Unsolicited worker reply')
    if (msg.error) p.reject(new Error(String(msg.error).slice(0, 1000)))
    else {
      const result = msg.result
      check(result && typeof result === 'object' && !result.image, 'Invalid worker response')
      const entries: NonNullable<Remote['transfer']>['entries'] = []
      let total = 0
      function add(target: Row, key: string, size: number, max: number) {
        check(
          Number.isSafeInteger(size) && size >= 0 && size <= max && (total += size) <= 48 * MiB,
          'Invalid payload size',
        )
        if (size) entries.push({ target, key, size, bytes: [] })
        else target[key] = Buffer.alloc(0)
      }
      if (result.image_bytes) add(result, 'image', result.image_bytes, 8 * MiB)
      if (result.content) {
        check(Array.isArray(result.content) && result.content.length <= 32, 'Invalid payload count')
        for (const b of result.content) if (b.type !== 'text') add(b, 'data', b.data_bytes, 20 * MiB)
      }
      if (entries.length) {
        this.transfer = { id: msg.id, result, entries }
        return
      }
      p.resolve(result)
    }
    this.pending.delete(msg.id)
  }
  async release() {
    if (!this.run || this.releasing) return
    this.releasing = true
    try {
      if (this.connected) await this.request('run.close', { run_id: this.run }, 8)
    } catch {
      this.ws.terminate()
    } finally {
      this.run = null
      this.releasing = false
    }
  }
}
export class Pool {
  remotes = new Map<string, Remote>()
  wss = new WebSocketServer({ noServer: true, maxPayload: 8 * MiB, perMessageDeflate: false })
  constructor(server: Server, secrets: string | Record<string, string>) {
    server.on('upgrade', (req, socket, head) => {
      if (req.url !== '/v1/workers/ws' || req.headers.origin) {
        socket.destroy()
        return
      }
      this.wss.handleUpgrade(req, socket, head, (ws) => {
        const server_nonce = nonce(),
          heartbeat_interval = 5
        let remote: Remote | undefined
        let timer = setTimeout(() => ws.terminate(), 10000)
        ws.on('error', () => ws.terminate())
        ws.on('close', () => {
          clearTimeout(timer)
          if (remote) {
            remote.connected = false
            for (const p of remote.pending.values()) p.reject(new Error('Worker disconnected'))
            remote.pending.clear()
          }
        })
        ws.on('message', (raw, binary) => {
          try {
            clearTimeout(timer)
            timer = setTimeout(() => ws.terminate(), 20000)
            if (remote) {
              remote.receive(raw, binary)
              return
            }
            const hello = decode(raw)
            const { worker_id, client_nonce, capabilities, active_run } = hello
            check(
              !binary &&
                hello.event === 'hello' &&
                hello.version === 1 &&
                typeof worker_id === 'string' &&
                validId.test(worker_id) &&
                validNonce.test(client_nonce) &&
                typeof capabilities?.environment === 'string' &&
                active_run === null,
              'Invalid worker hello',
            )
            const identity = {
              server_nonce,
              client_nonce,
              worker_id,
              capabilities,
              active_run,
              heartbeat_interval,
            }
            const secret = typeof secrets === 'string' ? secrets : secrets[worker_id]
            check(
              typeof secret === 'string' &&
                secret &&
                equal(proof(secret, identity, 'worker'), hello.proof) &&
                !this.remotes.get(worker_id)?.connected,
              'Worker authentication failed',
            )
            remote = new Remote(worker_id, capabilities, ws)
            this.remotes.set(worker_id, remote)
            send(ws, { event: 'ready', proof: proof(secret, identity, 'server') })
          } catch {
            ws.close(1008)
          }
        })
        send(ws, { event: 'challenge', version: 1, server_nonce, heartbeat_interval })
      })
    })
  }
  list() {
    return Array.from(this.remotes.values(), (r) => ({
      worker_id: r.id,
      environment: r.caps.environment,
      capabilities: r.caps,
      connected: r.connected,
      run_id: r.run,
      releasing: r.releasing,
    })).sort((a, b) => a.worker_id.localeCompare(b.worker_id))
  }
  async release(id: string) {
    await Promise.all([...this.remotes.values()].filter((r) => r.run === id).map((r) => r.release()))
  }
  close() {
    for (const client of this.wss.clients) client.terminate()
    this.wss.close()
  }
}
export interface Backend {
  caps: Row
  execute(method: string, params: Row): Promise<Row>
  close(): Promise<void>
}
function respond(socket: WebSocket, id: string, result: Row) {
  const frames: Buffer[] = []
  if (result.image) {
    check(result.image.length <= 8 * MiB, 'Screenshot exceeds limit')
    result.image_bytes = result.image.length
    frames.push(result.image)
    delete result.image
  }
  for (const b of result.content ?? []) {
    if (b.type === 'text') continue
    b.data_bytes = b.data.length
    for (let i = 0; i < b.data.length; i += MiB / 4) frames.push(b.data.subarray(i, i + MiB / 4))
    delete b.data
  }
  send(socket, { id, result })
  for (const f of frames) socket.send(f)
}
export async function connect(
  endpoint: string,
  worker_id: string,
  secret: string,
  backend: Backend,
  signal: AbortSignal,
) {
  const url = new URL(endpoint)
  check(
    validId.test(worker_id) &&
      secret &&
      !url.username &&
      !url.password &&
      !url.hash &&
      (url.protocol === 'wss:' ||
        (url.protocol === 'ws:' &&
          (loopback(url.hostname) || process.env.MINI_WORKER_ALLOW_INSECURE === '1'))),
    'Invalid worker credentials or endpoint. Remote connections require wss://.',
  )
  while (!signal.aborted) {
    const socket = new WebSocket(url, { maxPayload: MiB, perMessageDeflate: false, handshakeTimeout: 10000 })
    const abort = () => socket.terminate()
    signal.addEventListener('abort', abort, { once: true })
    let identity: Row | undefined, heartbeat: NodeJS.Timeout | undefined
    const timeout = setTimeout(abort, 12000)
    const calls = new Set<string>()
    let pending = 0
    await new Promise<void>((resolve) => {
      socket.on('error', () => socket.terminate())
      socket.on('close', () => resolve())
      socket.on('message', async (raw) => {
        try {
          const msg = decode(raw)
          if (!identity) {
            const { server_nonce, heartbeat_interval } = msg
            check(
              msg.event === 'challenge' &&
                msg.version === 1 &&
                validNonce.test(server_nonce) &&
                heartbeat_interval >= 0.25 &&
                heartbeat_interval <= 60,
              'Invalid challenge',
            )
            identity = {
              server_nonce,
              client_nonce: nonce(),
              worker_id,
              capabilities: backend.caps,
              active_run: null,
              heartbeat_interval,
            }
            send(socket, {
              ...identity,
              event: 'hello',
              version: 1,
              proof: proof(secret, identity, 'worker'),
            })
            return
          }
          if (!heartbeat) {
            check(
              msg.event === 'ready' && equal(msg.proof, proof(secret, identity, 'server')),
              'Invalid server proof',
            )
            clearTimeout(timeout)
            heartbeat = setInterval(
              () => send(socket, { event: 'heartbeat' }),
              identity.heartbeat_interval * 1000,
            )
            return
          }
          const { id, method, params } = msg
          check(
            typeof id === 'string' && validId.test(id) && typeof method === 'string' && params && pending < 8,
            'Invalid request',
          )
          pending++
          try {
            if (method === 'run.open') calls.clear()
            if (['bash.execute', 'task.start', 'computer.cli', 'computer.execute'].includes(method)) {
              check(!calls.has(id) && calls.size < 2048, 'Duplicate or excessive calls')
              calls.add(id)
            }
            const result = await backend.execute(method, params)
            if (socket.readyState === WebSocket.OPEN) respond(socket, id, result)
          } catch (e) {
            send(socket, { id, error: (e instanceof Error ? e.message : 'Worker error').slice(0, 1000) })
          } finally {
            pending--
          }
        } catch {
          socket.close(1008)
        }
      })
    })
    clearInterval(heartbeat)
    clearTimeout(timeout)
    signal.removeEventListener('abort', abort)
    await backend.close()
    if (!signal.aborted) await delay(1000)
  }
}
