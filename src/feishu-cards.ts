import { digest, type Row } from './runtime.js'

export const states: Record<string, string> = {
  queued: '排队中',
  running: '进行中',
  awaiting_approval: '等待审批',
  paused: '已暂停',
  completed: '已完成',
  segment_complete: '本阶段完成',
  failed: '任务失败',
  cancelled: '已取消',
}

// A model may wrap the whole answer (including inner shell examples) in a
// Markdown fence. Only unwrap an outer md/markdown document, never a code sample
// inside another fenced block.
function documentText(text: string) {
  const lines = text.replace(/\r\n?/g, '\n').split('\n')
  const start = lines.findIndex((line) => /^ {0,3}(?:\x60{3,}|~{3,})/.test(line))
  const wrapper = lines[start]?.match(/^ {0,3}(\x60{3,}|~{3,})\s*(?:md|markdown)\s*$/i)
  if (wrapper) {
    let end = lines.length - 1
    while (end > start && !lines[end].trim()) end--
    if (
      end > start + 1 &&
      lines[end].trim() === wrapper[1] &&
      lines.slice(0, start).join('\n').length < 200 &&
      // Two independent fenced examples must stay independent. An inner
      // opening fence may include a language, as in a nested bash example.
      lines
        .slice(start + 1, end)
        .find((line) => line.trim().startsWith(wrapper[1]))
        ?.trim() !== wrapper[1]
    ) {
      lines.splice(end, 1)
      lines.splice(start, 1)
    }
  }
  return lines.join('\n')
}

export function markdownParts(text: string) {
  const parts: string[] = []
  let part = '',
    opening = '',
    fence = ''
  // Keep a complete fenced block on each card and split long Unicode lines
  // at a code point boundary. Leave room for closing the fence.
  const flush = () => {
    parts.push(part + (fence ? '\n' + fence : ''))
    part = opening
  }
  for (let line of documentText(text).match(/[^\n]*\n|[^\n]+$/g) ?? []) {
    const marker = line.length < 128 && /^ {0,3}(\x60{3,}|~{3,})(.*)/.exec(line)
    const limit = 5000 - (fence.length || (marker ? marker[1].length : 0)) - 1
    if (part && part !== opening && part.length + line.length > limit) flush()
    while (line.length + part.length > limit) {
      let n = limit - part.length
      if (/[\uD800-\uDBFF]/.test(line[n - 1])) n--
      part += line.slice(0, n)
      flush()
      line = line.slice(n)
    }
    part += line
    if (marker) {
      if (!fence) {
        fence = marker[1]
        opening = line.trimEnd() + '\n'
      } else if (marker[1].startsWith(fence) && !marker[2].trim()) {
        fence = opening = ''
      }
    }
  }
  if (part) parts.push(part)
  return parts
}

export function markdownCard(content: string) {
  return {
    schema: '2.0',
    config: { style: { text_size: { reply_body: { default: 'heading', pc: 'normal', mobile: 'heading' } } } },
    body: { elements: [{ tag: 'markdown', text_size: 'reply_body', content }] },
  }
}

export const approvalCode = (id: string, call: string) => digest(id + ':' + call).slice(0, 12)

export function approvalText(run: Row) {
  const { tool, reason, arguments: args, call_id } = run.approval
  const code = approvalCode(run.id, call_id)
  return (
    '**等待审批 · ' +
    tool +
    '**\n\n' +
    (reason ? reason + '\n\n' : '') +
    '```json\n' +
    JSON.stringify(args, null, 2) +
    '\n```\n\n' +
    '- `/approve ' +
    code +
    '` 同意本次\n- `/deny ' +
    code +
    '` 拒绝本次'
  )
}

export function approvalCard(part: string, run: Row, last: boolean) {
  const { call_id } = run.approval
  const buttons = last
    ? [true, false].map((approved) => ({
        tag: 'button',
        type: approved ? 'primary' : 'danger',
        text: { tag: 'plain_text', content: approved ? '同意本次' : '拒绝' },
        behaviors: [{ type: 'callback', value: { approved, call_id, run_id: run.id } }],
      }))
    : []
  return {
    schema: '2.0',
    config: { update_multi: true },
    body: {
      elements: [
        { tag: 'markdown', content: last ? part : part.replace(/^\*\*等待审批 · /, '**操作详情 · ') },
        ...buttons,
      ],
    },
  }
}

export function approvalReceipt(approved: number | null) {
  const content = approved == null ? '本次审批已结束' : approved ? '已同意本次操作' : '已拒绝本次操作'
  return {
    schema: '2.0',
    config: { update_multi: true },
    body: { elements: [{ tag: 'markdown', content: '**' + content + '**' }] },
  }
}

const secret =
  /(\b(?:bearer|basic)\s+|\b[\w-]*(?:password|passwd|secret|api[-_]?key|access[-_]?key|token)['"]?\s*[:=]\s*|--[\w-]*(?:password|passwd|secret|api[-_]?key|access[-_]?key|token)\s+)(?:"(?:\\.|[^"\\])*(?:"|$)|'[^']*(?:'|$)|(?:\\.|[^\s"'\\,;&|<>])+)/gi

function preview(call: Row) {
  const args = call.arguments ?? {}
  if (['type', 'fill', 'chrome_type', 'chrome_fill'].includes(args.action)) return '输入文本'
  if (call.internal === 'memory') return 'harness memory ' + (call.pos?.[0] ?? '')
  const command = call.command || args.command || '执行工具'
  const [first, ...rest] = command.trim().split(/[\r\n\u2028\u2029]/)
  const line = first
    .replace(/[\x00-\x08\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069]/g, '')
    .replace(/\t/g, ' ')
    .replace(secret, '$1[已隐藏]')
    .replace(/(:\/\/)[^\s/@]+:[^\s/@]+@/g, '$1[已隐藏]@')
    .replace(/\b(?:sk-|ghp_|gho_|github_pat_|AKIA)[\w-]{10,}/g, '[已隐藏]')
  const chars = Array.from<string>(line)
  return rest.length || chars.length > 120 ? chars.slice(0, 119).join('').trimEnd() + '…' : line
}
const labels = ['成功', '执行中', '未成功', '结果未知']
const icons = ['✓', '…', '×', '?']
export function progressCard(events: Row[], status: string) {
  const calls = new Map<string, Row>(),
    results = new Map<string, Row>()
  for (const { type, data } of events) {
    if (type === 'tool_call') calls.set(data.call_id, data)
    if (type === 'tool_result') results.set(data.call_id, data.result)
  }
  if (!calls.size) return
  const ended = ['completed', 'segment_complete', 'failed', 'cancelled'].includes(status)
  const counts = [0, 0, 0, 0],
    rows: string[] = []
  let remaining = calls.size
  for (const [id, call] of calls) {
    const r = results.get(id)
    const state = !r ? (ended ? 3 : 1) : r.outcome_unknown ? 3 : r.error || r.exit_code ? 2 : 0
    counts[state]++
    if (remaining-- <= 5) rows.push(icons[state] + '  ' + preview(call))
  }
  const summary = ['**执行工具**', states[status] || '进行中', calls.size + ' 条']
  counts.forEach((n, i) => {
    if (n) summary.push(labels[i] + ' ' + n)
  })
  if (calls.size > 5) summary.push('最近 5 条')
  return {
    schema: '2.0',
    config: { update_multi: true },
    body: {
      padding: '6px 10px 6px 10px',
      vertical_spacing: '2px',
      elements: [
        { tag: 'markdown', text_size: 'notation', content: summary.join(' · ') },
        { tag: 'div', text: { tag: 'plain_text', text_size: 'notation', content: rows.join('\n') } },
      ],
    },
  }
}
