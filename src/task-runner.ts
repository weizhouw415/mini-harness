// Run independently of a Worker. A restart can still read the exit status or
// request cancellation without ever sending a signal to a PID read from disk.
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { existsSync } from 'node:fs'
import { atomic } from './runtime.js'

const [log, bash, ...args] = process.argv.slice(2)
const win = process.platform === 'win32'
const child = spawn(bash, args, {
  stdio: ['ignore', 'inherit', 'inherit'],
  detached: !win,
  windowsHide: true,
})
let stopped = false
function cancel() {
  if (stopped || child.exitCode !== null || child.signalCode || !child.pid) return
  stopped = true
  if (win) {
    spawn('taskkill.exe', ['/PID', String(child.pid), '/T', '/F'], { stdio: 'ignore', windowsHide: true }).on(
      'error',
      () => child.kill(),
    )
  } else {
    try {
      process.kill(-child.pid, 'SIGKILL')
    } catch {}
  }
}
process.once('SIGTERM', cancel)
process.once('SIGINT', cancel)
const timer = setInterval(() => {
  if (existsSync(log + '.stop')) cancel()
}, 200)
let code = -1
try {
  const [exit] = await once(child, 'exit')
  code = exit ?? -1
} catch {
  console.error('Could not start background shell.')
} finally {
  clearInterval(timer)
  atomic(log + '.exit', JSON.stringify({ exit_code: code, stopped }))
}
process.exitCode = code < 0 ? 1 : code
