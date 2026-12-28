import { parse } from 'shell-quote'
import { z } from 'zod'
import { check, validId, type Row } from './runtime.js'
export const maxSeconds = Math.max(1, Math.min(3600, Number(process.env.HARNESS_MAX_TOOL_SECONDS || 3600)))
const seconds = z.number().int().min(0).max(maxSeconds)
const params = z.object({
  command: z.string().min(1).max(65536),
  timeout: seconds.min(1).default(Math.min(120, maxSeconds)),
  wait_seconds: seconds.optional(),
  daemon: z.boolean().default(false),
})
export const tools = [
  {
    type: 'function',
    function: {
      name: 'bash',
      description:
        'Execute Bash in the workspace. Submit one standalone harness command per GUI, memory or scheduling action.',
      parameters: {
        type: 'object',
        required: ['command'],
        properties: {
          command: { type: 'string' },
          timeout: { type: 'integer', minimum: 1, maximum: maxSeconds },
          wait_seconds: {
            type: 'integer',
            minimum: 0,
            description: 'Return a task_id if still running after waiting.',
          },
          daemon: { type: 'boolean' },
        },
      },
    },
  },
]
export const help =
  'Use one command per call. harness browser navigate URL | state | screenshot [--output FILE.png] | click X Y | click --ref b1 | click --selector CSS | fill --ref b1 TEXT | type TEXT | key Control+L | move X Y | drag X Y X Y | scroll down 400 | upload --selector CSS FILE | download --selector CSS --path FILE. Add --state or --observe. harness computer apps | open-app NAME | state | screenshot | click X Y. harness chrome connect | tabs | use ID | disconnect. harness register FILE ... | view FILE ... . harness memory profile | search QUERY | history recent | remember KEY VALUE | forget ID. harness task list | logs ID | kill ID. harness schedule create --name NAME --task TASK --cron "0 9 * * *" --timezone Asia/Shanghai | list | pause ID | resume ID | delete ID.'
export function flags(words: string[]) {
  const args: string[] = [],
    options: Row = Object.create(null)
  const switches = new Set([
    'version',
    'overview',
    'full',
    'observe',
    'state',
    'help',
    'paused',
    'headless',
    'wait',
    'json',
    'yes',
    'no',
    'approve',
    'deny',
    'pause',
    'resume',
  ])
  for (let i = 0; i < words.length; i++) {
    const word = words[i]
    if (word === '--') {
      args.push(...words.slice(i + 1))
      break
    }
    if (word.startsWith('--')) {
      const [k, ...values] = word.slice(2).split('=')
      const key =
        k === 'delivery'
          ? 'delivery_channel'
          : k === 'recipient'
            ? 'delivery_recipient'
            : k.replaceAll('-', '_')
      const v = values.length ? values.join('=') : switches.has(key) ? true : words[++i]
      check(v != null, 'Missing --' + k)
      options[key] = ['max_runs', 'limit', 'tail', 'x', 'y', 'port', 'expected_version'].includes(key)
        ? Number(v)
        : v
    } else args.push(word)
  }
  return { args, options }
}
export function dispatch(call: Row, caps: Row, defaultTarget: string): Row {
  check(call.name === 'bash', 'Use the bash tool')
  const args = params.parse(JSON.parse(call.arguments))
  const event: Row = { call_id: call.call_id, tool: 'bash', arguments: args }
  const command = args.command.trim()
  if (!/^harness\s+(browser|computer|chrome|schedule|memory|task|compact|--help)(?:\s|$)/.test(command))
    return event
  check(!/[\r\n\x60]/.test(command), 'Use a literal standalone harness command')
  const words = parse(command, () => {
    throw new Error('Shell expansion not allowed here')
  })
  check(
    words.every((w) => typeof w === 'string'),
    'Use a single standalone harness command',
  )
  const [, kind, ...rest] = words as string[]
  const { args: pos, options: o } = flags(rest)
  if (o.help || kind === '--help') return { ...event, help: true }
  if (['schedule', 'memory', 'task', 'compact'].includes(kind))
    return { ...event, internal: kind, pos, options: o }
  check(caps.computer_use, 'Computer use is disabled')
  const [op, x, y, u, v] = pos
  check(op, 'Specify an action')
  const action = op.replaceAll('-', '_')
  const target = kind === 'browser' ? 'browser' : kind === 'chrome' ? 'desktop' : o.target || defaultTarget
  check(['desktop', 'browser'].includes(target), 'Invalid target')
  const a: Row = { action, target }
  if (o.selector) {
    check(target === 'browser', 'Selectors require browser')
    a.selector = o.selector
  }
  if (o.ref) {
    check(['click', 'fill'].includes(action) && /^[mcb]\d+$/.test(o.ref), 'Invalid reference')
    a.ref = o.ref
    if (action === 'click') a.action = 'click_ref'
  }
  if (
    ['move', 'click', 'double_click', 'right_click', 'drag', 'download'].includes(a.action) &&
    !o.selector
  ) {
    a.x = Number(x)
    a.y = Number(y)
    if (action === 'drag') {
      a.end_x = Number(u)
      a.end_y = Number(v)
    }
  }
  if (action === 'navigate') a.url = x
  if (action === 'type' || action === 'fill') a.text = x
  if (action === 'open_app') a.app = x
  if (action === 'key' || action === 'press') a.key = x
  if (action === 'use') a.tab = Number(x)
  if (action === 'upload') a.path = x
  if (action === 'download' && o.path) a.path = o.path
  if (action === 'scroll') Object.assign(a, { direction: x, amount: Number(y), x: o.x, y: o.y })
  for (const key of ['x', 'y', 'end_x', 'end_y', 'tab', 'amount'])
    if (key in a && a[key] !== undefined)
      check(Number.isInteger(a[key]) && a[key] >= 0 && a[key] <= 100000, 'Invalid numeric argument')
  if (kind === 'chrome') a.action = 'chrome_' + a.action
  if (o.state) a.return_state = true
  if (o.full) a.full = true
  if (o.observe) a.observe = true
  if (o.output) a.output = o.output
  return {
    tool: target === 'browser' ? 'browser_use' : 'computer_use',
    call_id: call.call_id,
    arguments: a,
    entrypoint: 'bash',
    command,
    args,
    timeout: args.timeout,
  }
}
export function approval(event: Row, mode: string, worker: Row) {
  if (mode === 'manual') return '请确认本次操作。'
  if (mode === 'allow') return ''
  if (mode === 'legacy')
    return worker.desktop || (event.tool === 'bash' && process.env.HARNESS_TRUST_CLOUD_BASH !== '1')
      ? '此操作需要审批。'
      : ''
  if (event.tool !== 'bash')
    return worker.actions?.includes(event.arguments.action) ? '' : 'Worker 未声明支持该操作。'
  const command = event.arguments.command.replace(/\\\n/g, '').replace(/['"\\]/g, '')
  if (event.internal === 'memory' && ['remember', 'forget'].includes(event.pos[0])) return '请确认记忆变更。'
  if (event.internal) return ''
  if (!worker.bash || !['cloud-browser', 'macos-desktop', 'windows-desktop'].includes(worker.environment))
    return '未授权终端操作。'
  if (
    /(?:^|[\s/;&|()])(?:rm(?:dir)?|mkfs(?:\.\w+)?|mke2fs|newfs|diskutil|dd|shred|unlink|sudo|shutdown|reboot)(?:\s|$)|\bfind\b[^;\n]*-delete\b|\bgit\b[^;\n]*\b(?:reset|clean|restore)\b/i.test(
      command,
    )
  )
    return '此命令可能删除或覆盖数据，需要确认。'
  return ''
}
export function idParam(s: string) {
  check(typeof s === 'string' && validId.test(s), 'Invalid ID')
  return s
}
