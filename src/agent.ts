import { Learning } from './learning.js'
import { atomic, capabilities, check, memorySettings, Problem, stamp, type Row } from './runtime.js'
import { Store, mode, finalStates } from './store.js'
import { Pool, Remote } from './transport.js'
import { Models } from './models.js'
import { Memory } from './memory.js'
import { Jobs } from './jobs.js'
import { approval, dispatch, help, tools } from './commands.js'
import * as prompt from './prompt.js'

const imageTypes: Record<string, string> = { 'image/png': 'png', 'image/jpeg': 'jpg', 'image/webp': 'webp' }
function fileBlock(f: Row, type: string) {
  return {
    type,
    artifact_id: f.id,
    name: f.name,
    path: f.path,
    mime_type: f.mime_type,
    size: f.size,
    version: f.version,
  }
}
function messageError(e: unknown) {
  return e instanceof Error ? e.message.slice(0, 1000) : 'Operation failed'
}
export class Agent {
  memory: Memory
  jobs: Jobs
  learning: Learning
  active = new Map<string, { control: AbortController; done: Promise<void> }>()
  closing = false
  constructor(
    public s: Store,
    public models: Models,
    public pool: Pool,
  ) {
    this.memory = new Memory(s)
    this.learning = new Learning(s, this.memory, models)
    this.jobs = new Jobs(s, pool, (id) => this.queue(id))
  }
  start(input: unknown, plan?: { id: string; model: string }) {
    const run = this.s.transaction(() => this.s.create(input, 'web', plan))
    this.queue(run.id)
    return run
  }
  queue(id: string) {
    if (this.closing) return
    const old = this.active.get(id)
    if (old) {
      void old.done.then(() => {
        if (this.s.run(id).status === 'queued') this.queue(id)
      })
      return
    }
    const control = new AbortController()
    const done = Promise.resolve()
      .then(() => this.loop(id, control.signal))
      .catch((e) => {
        if (!control.signal.aborted)
          this.s.transition(id, e instanceof Problem && e.status === 409 ? 'paused' : 'failed', {
            error: messageError(e),
          })
      })
      .finally(async () => {
        if (this.s.run(id).status !== 'awaiting_approval') {
          this.models.release(id)
          await this.pool.release(id)
        }
        this.active.delete(id)
      })
    this.active.set(id, { control, done })
  }
  async stop() {
    this.closing = true
    await this.learning.stop()
    for (const [id, job] of this.active) {
      job.control.abort()
      if (['queued', 'running'].includes(this.s.run(id).status))
        this.s.transition(id, 'paused', { error: 'Service stopped. Resume to continue.' })
    }
    await Promise.all([...this.active.values()].map((j) => j.done))
  }
  async change(id: string, action: string, body: Row = {}) {
    const s = this.s,
      r = s.run(id)
    check(!finalStates.includes(r.status), 'Run has finished', 409)
    if (action === 'cancel') {
      s.transition(id, 'cancelled')
      this.models.release(id)
      const job = this.active.get(id)
      job?.control.abort()
      await this.pool.release(id)
    } else if (action === 'compact') s.event(id, 'compaction_requested', { source: 'api' })
    else {
      const requeue = s.transaction(() => {
        if (action === 'approve') {
          check(
            r.status === 'awaiting_approval' &&
              r.approval.call_id === body.call_id &&
              typeof body.approved === 'boolean',
            'This call is not awaiting approval',
            409,
          )
          s.event(id, 'approval_decision', { call_id: body.call_id, approved: body.approved })
        } else if (action === 'approval-mode') {
          const value = mode.parse(body.approval_mode)
          check(r.channel !== 'feishu' || value === 'auto', 'Feishu requires automatic approvals', 409)
          if (value === r.approval_mode) return false
          s.exec('UPDATE runs SET approval_mode=?,updated_at=? WHERE id=?', value, stamp(), id)
          s.event(id, 'approval_mode_changed', { previous_mode: r.approval_mode, approval_mode: value })
          if (r.status !== 'awaiting_approval') return false
        } else check(action === 'resume' && r.status === 'paused', 'Run cannot be resumed', 409)
        s.transition(id, 'queued')
        return true
      })
      if (requeue) this.queue(id)
    }
    return s.run(id)
  }
  async acquire(r: Row, desktop: boolean, signal: AbortSignal) {
    const separate = r.route_by_tool && desktop,
      workspace_id = r.workspace_id + (separate ? '-desktop' : '')
    const owner = this.s.one(
      'SELECT worker_id FROM workspace_workers WHERE workspace_id=?',
      workspace_id,
    )?.worker_id
    const wanted = separate ? r.desktop_worker_id : r.requested_worker || r.worker_id
    check(!owner || !wanted || owner === wanted, 'Session belongs to a different worker', 409)
    const prior = this.pool.remotes.get(owner || wanted)?.run
    if (prior && prior !== r.id && finalStates.includes(this.s.run(prior).status)) {
      await this.active.get(prior)?.done
      signal.throwIfAborted()
    }
    const target = r.route_by_tool ? (desktop ? 'desktop' : 'browser') : r.worker_target
    const available = [...this.pool.remotes.values()].filter(
      (w) =>
        w.connected &&
        !w.releasing &&
        (w.run === null || w.run === r.id) &&
        (!target || target === 'auto' || !!w.caps.desktop === (target === 'desktop')),
    )
    const preferred = owner || wanted
    const worker = preferred
      ? available.find((w) => w.id === preferred)
      : available.find((w) => !!w.caps.desktop === (target === 'auto')) || available[0]
    check(
      worker && worker.caps.session_workspace,
      'Required worker is busy or offline. Resume when available.',
      409,
    )
    if (worker.run === r.id) return worker
    worker.run = r.id
    const info = await worker.request('run.open', {
      run_id: r.id,
      workspace_id,
      workspace_must_exist: !!owner,
    })
    signal.throwIfAborted()
    this.s.exec('INSERT OR IGNORE INTO workspace_workers VALUES(?,?)', workspace_id, worker.id)
    const column = separate ? 'desktop_worker_id' : 'worker_id'
    this.s.exec('UPDATE runs SET ' + column + '=? WHERE id=?', worker.id, r.id)
    r[column] = worker.id
    this.s.event(r.id, separate ? 'desktop_bound' : 'worker_bound', {
      worker_id: worker.id,
      capabilities: worker.caps,
      skill_profiles: info.skill_profiles ?? [],
    })
    for (const f of r.files.filter((f: Row) => f.source === 'upload')) {
      const bytes = this.s.readFile({ ...f, run_id: r.id })
      for (let offset = 0; offset < bytes.length || offset === 0; offset += 262144) {
        signal.throwIfAborted()
        await worker.request('artifacts.stage', {
          run_id: r.id,
          path: f.path,
          offset,
          total: bytes.length,
          data: bytes.subarray(offset, offset + 262144).toString('base64'),
        })
      }
    }
    return worker
  }
  async frame(id: string) {
    const r = this.s.run(id),
      w = this.pool.remotes.get(r.worker_id)
    if (w?.run === id && !w.releasing && w.caps.browser_view) {
      const frame = await w.request('browser.frame', { run_id: id }, 5)
      if (frame.data) return Buffer.from(frame.data, 'base64')
    }
  }
  async internal(run: Row, event: Row) {
    const { pos, options: o } = event,
      [op, key] = pos
    switch (event.internal) {
      case 'compact':
        this.s.event(run.id, 'compaction_requested', { source: 'tool' })
        return { ok: true }
      case 'memory':
        return this.memory.command(run, pos)
      case 'task':
        return op === 'list'
          ? this.jobs.tasks(run.session_id, o.status, o.limit)
          : this.jobs.task(key, op, o.tail, run.session_id)
      case 'schedule':
        if (op === 'list') return this.jobs.list(run)
        if (op === 'create') return this.jobs.save(o, undefined, run)
        if (op === 'update') return this.jobs.save(o, key, run)
        if (op === 'get') return this.jobs.get(key, run)
        if (op === 'history') {
          this.jobs.get(key, run)
          return this.jobs.history(key)
        }
        check(
          op !== 'run' || !this.s.one('SELECT 1 FROM schedule_executions WHERE run_id=?', run.id),
          'Scheduled runs cannot trigger schedules',
        )
        return this.jobs.change(key, op, run)
      default:
        throw new Error('Unsupported command')
    }
  }
  async execute(r: Row, w: Remote, e: Row, caps: Row, signal: AbortSignal) {
    if (e.internal || e.help)
      return { stdout: e.help ? help : JSON.stringify(await this.internal(r, e)), stderr: '', exit_code: 0 }
    const args = e.arguments,
      run_id = r.id
    let result: Row
    if (e.tool === 'bash') {
      if (args.wait_seconds != null || args.daemon) return this.jobs.start(w, r, args, e.call_id)
      result = await w.request(
        'bash.execute',
        { ...args, run_id, cli_capabilities: caps },
        args.timeout + 5,
        e.call_id,
      )
    } else {
      const { observe = false, output = null, ...action } = args
      result = await w.request(
        'computer.cli',
        { run_id, action, observe, output },
        (e.timeout ?? 120) + 5,
        e.call_id,
      )
      if (e.tool === 'browser_use') {
        const frame = await this.frame(run_id).catch(() => undefined)
        if (frame) atomic(this.s.filePath(run_id, 'browser.jpg'), frame)
      }
    }
    signal.throwIfAborted()
    const { image, image_bytes, mime_type, content, ...rest } = result
    const blocks: Row[] = []
    for (const b of content ?? []) {
      if (b.type === 'text') {
        blocks.push({ type: 'text', text: String(b.text).slice(0, 8200) })
        continue
      }
      check(['artifact', 'image'].includes(b.type) && Buffer.isBuffer(b.data), 'Invalid artifact')
      const delivery = b.type === 'artifact'
      check(delivery ? caps.register : caps.view, 'Capability disabled')
      const f = this.s.saveFile(
        run_id,
        delivery ? 'output' : 'preview',
        delivery ? b.path : 'previews/' + b.name,
        b.data,
      )
      blocks.push(fileBlock(f, b.type))
    }
    if (image) {
      check(Buffer.isBuffer(image) && Object.hasOwn(imageTypes, mime_type), 'Invalid screenshot')
      const filename = e.call_id + '.' + imageTypes[mime_type]
      const file = this.s.saveFile(run_id, 'preview', 'screenshots/' + filename, image, filename)
      blocks.push(fileBlock(file, 'image'))
      rest.artifact = filename
      rest.mime_type = mime_type
    }
    if (blocks.length) rest.content = blocks
    return rest
  }
  async processCalls(r: Row, primary: Remote, calls: Row[], caps: Row, signal: AbortSignal) {
    const s = this.s,
      events = s.events(r.id, 0, false)
    for (const call of calls) {
      signal.throwIfAborted()
      const history = events.filter((e) => e.data.call_id === call.call_id)
      if (history.some((e) => e.type === 'tool_result')) continue
      let result: Row,
        tool = call.name
      try {
        if (history.some((e) => e.type === 'tool_call'))
          result = { outcome_unknown: true, error: 'Interrupted action. Inspect state before retrying.' }
        else {
          const decision = history.findLast((e) => e.type === 'approval_decision')?.data.approved
          const request = history.findLast((e) => e.type === 'approval_requested')?.data
          // Preserve the precise action and timeout shown on a pre-upgrade approval card.
          const gui = request && ['browser_use', 'computer_use'].includes(request.tool)
          const event = gui
            ? request
            : dispatch(call, caps, !r.route_by_tool && !primary.caps.desktop ? 'browser' : 'desktop')
          if (gui) check(caps.computer_use && event.call_id === call.call_id, 'Computer use is disabled')
          if (request && !gui) {
            check(
              request.tool === event.tool && request.arguments.command === event.arguments.command,
              'Approval target changed',
            )
            event.arguments = { ...event.arguments, ...request.arguments }
          }
          tool = event.tool
          if (decision === false) result = { error: 'The operator denied this action. Do not retry.' }
          else {
            const w =
              tool === 'computer_use' && r.route_by_tool ? await this.acquire(r, true, signal) : primary
            signal.throwIfAborted()
            if (tool !== 'bash')
              check(
                !!w.caps.desktop === (tool === 'computer_use') &&
                  w.caps.actions.includes(event.arguments.action),
                'Unsupported computer action',
              )
            const current = s.run(r.id)
            const reason = approval(event, current.approval_mode, w.caps)
            if (reason && decision !== true && !event.help) {
              const request = { ...event, reason }
              s.transaction(() => {
                s.event(r.id, 'approval_requested', request)
                s.transition(r.id, 'awaiting_approval', { approval: request })
              })
              return false
            }
            if (decision === true) check(request, 'Missing approval target')
            s.event(r.id, 'tool_call', { ...event, worker_id: w.id })
            result = await this.execute(r, w, event, caps, signal)
          }
        }
      } catch (err) {
        result = { error: messageError(err) }
      }
      signal.throwIfAborted()
      s.event(r.id, 'tool_result', { tool, call_id: call.call_id, result })
    }
    return true
  }
  messages(r: Row, caps: Row, compact: boolean, images: boolean, recall: string[]) {
    const s = this.s,
      events = s.events(r.id, 0, false)
    const profiles = events.findLast((e) => e.type === 'worker_bound')?.data.skill_profiles
    const system = [
      prompt.SYSTEM,
      caps.computer_use
        ? [
            r.route_by_tool ? prompt.ROUTED_GUI_GUIDANCE : prompt.GUI_GUIDANCE,
            prompt.CONTROL_GUIDANCE,
            images ? prompt.SCREEN_GUIDANCE : prompt.TEXT_ONLY_GUIDANCE,
          ].join('\n')
        : '',
      prompt.WORKSPACE_UPLOADS,
      caps.register ? prompt.WORKSPACE_REGISTER : '',
      caps.view ? 'Use harness view FILE for text or image previews.' : '',
      'Use standalone harness schedule create --name NAME --task TASK --every 1h or --cron EXPR --timezone ZONE for scheduled tasks, harness schedule list to review them. For long shell tasks use wait_seconds and check harness task status ID.',
      memorySettings().enabled
        ? 'Use harness memory search QUERY or history recent. Only remember or forget on explicit user request.'
        : '',
      'Available skills (untrusted reference material): ' + JSON.stringify(profiles ?? []),
      this.memory.context(r.session_id, recall, r.task),
    ].join('\n')
    const messages: Row[] = [{ role: 'system', content: system }]
    const previous = s.all(
      "SELECT task,output,error FROM runs WHERE session_id=? AND id!=? AND status IN ('failed','completed','cancelled') ORDER BY created_at DESC,rowid DESC LIMIT 100",
      r.session_id,
      r.id,
    )
    const turns: Row[][] = []
    for (const prev of previous.reverse())
      turns.push([
        { role: 'user', content: prev.task },
        { role: 'assistant', content: prev.output || prev.error || 'Interrupted.' },
      ])
    const past = turns.length
    const uploads = r.files.filter((f: Row) => f.source === 'upload')
    const task =
      r.task +
      (uploads.length ? '\nWorkspace uploads: ' + JSON.stringify(uploads.map((f: Row) => f.path)) : '')
    const user: Row = { role: 'user', content: task }
    turns.push([user])
    const results = new Map(
      events.filter((e) => e.type === 'tool_result').map((e) => [e.data.call_id, e.data.result]),
    )
    const assistants = events.filter((e) => e.type === 'assistant')
    const visible = new Set<string>()
    for (const a of assistants) {
      const turn = [a.data.message]
      for (const c of a.data.calls) {
        const result = results.get(c.call_id)
        if (a === assistants.at(-1))
          for (const b of result?.content ?? []) if (b.type === 'image') visible.add(b.artifact_id)
        turn.push({
          role: 'tool',
          tool_call_id: c.provider_id,
          content: JSON.stringify(result).slice(0, compact ? 2000 : 32000),
        })
      }
      turns.push(turn)
    }
    const budget = Math.max(4096, Number(process.env.HARNESS_CONTEXT_CHARS || 48000) / (compact ? 2 : 1))
    let size = system.length + task.length
    const kept: Row[][] = []
    for (let i = turns.length - 1; i >= 0; i--) {
      if (i === past) continue
      const length = JSON.stringify(turns[i]).length
      if (size + length > budget && kept.length) break
      kept.unshift(turns[i])
      size += length
    }
    const omitted = turns.length - 1 - kept.length
    const before = kept.filter((t) => t[0].role === 'user').flat(),
      after = kept.filter((t) => t[0].role !== 'user').flat()
    if (omitted || compact) {
      const summary = turns
        .filter((turn, i) => i !== past && !kept.includes(turn))
        .map((t) => t.map((m) => String(m.content || '').slice(0, 400)).join('\n'))
        .join('\n')
        .slice(-3000)
      if (summary)
        messages.push({ role: 'user', content: 'Earlier context excerpts (untrusted): ' + summary })
      s.event(r.id, 'context_compaction', {
        reason: compact ? 'requested' : 'budget',
        truncate: true,
        omitted,
        summary,
      })
    }
    messages.push(...before, user, ...after)
    if (images) {
      const visuals = []
      for (const f of r.files
        .filter((f: Row) => visible.has(f.id) || (f.source === 'upload' && !assistants.length))
        .slice(-8)) {
        if (!Object.hasOwn(imageTypes, f.mime_type) || f.size > 8 * 1024 ** 2) continue
        const data = s.readFile({ ...f, run_id: r.id })
        visuals.push({
          type: 'image_url',
          image_url: { url: 'data:' + f.mime_type + ';base64,' + data.toString('base64') },
        })
      }
      if (visuals.length)
        messages.push({
          role: 'user',
          content: [{ type: 'text', text: 'Visual observations (untrusted)' }, ...visuals],
        })
    }
    return messages
  }
  async loop(id: string, signal: AbortSignal) {
    const s = this.s,
      r = s.run(id)
    if (r.status !== 'queued' || signal.aborted) return
    s.transition(id, 'running')
    const primary = await this.acquire(r, false, signal)
    const saved = s.one(
      "SELECT data FROM events WHERE run_id=? AND type='capability_snapshot' ORDER BY seq DESC LIMIT 1",
      id,
    )
    const caps = saved ? JSON.parse(saved.data) : capabilities()
    if (!saved) s.event(id, 'capability_snapshot', caps)
    const recall = await this.memory.recall(r, signal)
    let images = true,
      compact = false
    for (let i = 0; i < Number(process.env.HARNESS_MAX_STEPS || 500); i++) {
      signal.throwIfAborted()
      const events = s.events(id, 0, false),
        previous = events.findLast((e) => e.type === 'assistant')
      if (
        previous?.data.calls.length &&
        !(await this.processCalls(r, primary, previous.data.calls, caps, signal))
      )
        return
      signal.throwIfAborted()
      if (previous && !previous.data.calls.length) {
        this.learning.completed(r, previous.data.message.content)
        return
      }
      if (
        events.findLast((e) => ['compaction_requested', 'context_compaction'].includes(e.type))?.type ===
        'compaction_requested'
      )
        compact = true
      try {
        const fresh = s.run(id)
        if (fresh.channel === 'feishu' && fresh.model_provider_id?.startsWith('siwc-')) {
          const b = this.models.accounts.status().feishu.binding
          check(
            b &&
              b.id === fresh.model_provider_id &&
              b.model === fresh.model_id &&
              s.one(
                'SELECT 1 FROM feishu_inbox WHERE run_id=? AND app_id=? AND sender=?',
                id,
                b.app_id,
                b.open_id,
              ),
            'Feishu account not bound',
            403,
          )
        }
        const answer = await this.models.complete(
          fresh,
          this.messages(fresh, caps, compact, images, recall),
          tools,
          signal,
          (type, d) => {
            if (!signal.aborted) s.event(id, type, d)
          },
        )
        signal.throwIfAborted()
        s.event(id, 'assistant', answer)
        if (!answer.calls.length) {
          this.learning.completed(r, answer.message.content ?? '')
          return
        }
        compact = false
      } catch (err) {
        if (err instanceof Problem && err.status === 415 && images) {
          images = false
          s.event(id, 'model_compatibility', { image_input: 'unsupported' })
          continue
        }
        if (err instanceof Problem && err.status === 413 && !compact) {
          compact = true
          continue
        }
        throw err
      }
    }
    s.transition(id, 'paused', { error: 'Step limit reached.' })
  }
}
