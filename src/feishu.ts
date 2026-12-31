import type {
  CardActionEvent,
  HttpInstance,
  HttpRequestOptions,
  LarkChannel,
  NormalizedMessage,
} from '@larksuiteoapi/node-sdk'
import timers from 'node:timers/promises'
import { z } from 'zod'
import { atomic, check, readJSON, settings, stamp, uid, type Row } from './runtime.js'
import { Delivery, apiCode } from './feishu-delivery.js'
import { approvalCode, approvalReceipt, states } from './feishu-cards.js'
import type { Agent } from './agent.js'
const configFile = settings('feishu.json')
// The SDK can log whole HTTP errors (including request credentials) even at level fatal.
const quiet = () => {}
const logger = { error: quiet, warn: quiet, info: quiet, debug: quiet, trace: quiet }
const config = z.object({
  enabled: z.boolean(),
  app_id: z.string().regex(/^(cli_[\w-]+)?$/),
  app_secret: z.string().trim().max(512).nullish(),
  allowed_open_ids: z.array(z.string().regex(/^ou_[\w-]+$/)).max(100),
})
export class Feishu {
  cfg = readJSON<Row>(configFile, { enabled: false, app_id: '', allowed_open_ids: [] })
  channel?: LarkChannel
  state = 'disabled'
  registration?: Row
  registrationAbort?: AbortController
  private pending = new Map<string, Promise<void>>()
  private connection?: AbortController
  private retry?: { at: number; reason: string }
  constructor(public agent: Agent) {}
  status() {
    const { enabled, app_id, app_secret, allowed_open_ids } = this.cfg
    const retry = this.retry
    let error = this.state === 'error' ? '飞书连接异常，请检查应用配置和权限。' : ''
    if (retry) {
      const seconds = Math.max(1, Math.ceil((retry.at - Date.now()) / 1000))
      error = `${retry.reason}，${seconds} 秒后自动重试。`
    }
    return {
      enabled,
      app_id,
      has_app_secret: !!app_secret,
      allowed_open_ids,
      approval_mode: 'auto',
      approval_buttons: true,
      status: this.state,
      error,
    }
  }
  async save(value: unknown) {
    const cfg = config.parse(value)
    cfg.app_secret = cfg.app_secret ?? (this.cfg.app_id === cfg.app_id ? this.cfg.app_secret : null)
    check(
      !cfg.enabled || (cfg.app_secret && cfg.app_id && cfg.allowed_open_ids.length),
      '缺少应用配置或允许名单。',
    )
    const accounts = this.agent.models.accounts
    const binding = accounts.status().feishu.binding
    atomic(configFile, JSON.stringify(cfg))
    if (
      binding &&
      (!cfg.enabled || cfg.app_id !== binding.app_id || !cfg.allowed_open_ids.includes(binding.open_id))
    )
      accounts.bind(binding.id)
    this.cfg = cfg
    await this.connect()
    return this.status()
  }
  private detach() {
    this.connection?.abort()
    this.retry = undefined
    const old = this.channel
    this.channel = undefined
    this.state = 'disabled'
    return old
  }
  async close() {
    this.registrationAbort?.abort()
    const old = this.detach()
    await Promise.allSettled(this.pending.values())
    await old?.disconnect().catch(() => {})
  }
  async connect() {
    const old = this.detach()
    const { signal } = (this.connection = new AbortController())
    if (this.cfg.enabled) this.state = 'connecting'
    await old?.disconnect().catch(() => {})
    if (signal.aborted || !this.cfg.enabled) return
    void this.connectUntilReady(signal).catch(() => {
      if (!signal.aborted) this.state = 'error'
    })
  }
  private async connectUntilReady(signal: AbortSignal) {
    const current = this.cfg
    const { LarkChannel, defaultHttpInstance } = await import('@larksuiteoapi/node-sdk')
    // The SDK's default Axios interceptor returns the body, as expected by HttpInstance.
    const http = defaultHttpInstance as HttpInstance
    // Once the first handshake succeeds the SDK owns subsequent reconnects.
    for (let seconds = 5; !signal.aborted; seconds = Math.min(60, seconds * 2)) {
      this.retry = undefined
      this.state = 'connecting'
      // Bound token and bot identity requests without limiting later file transfers.
      let startup: AbortSignal | undefined = AbortSignal.any([signal, AbortSignal.timeout(30000)])
      const options = <D>(opts?: HttpRequestOptions<D>) => ({ signal: startup, ...opts })
      const ch = (this.channel = new LarkChannel({
        appId: current.app_id,
        appSecret: current.app_secret,
        source: 'mini-harness',
        logger,
        httpInstance: {
          ...http,
          post: (url, data, opts) => http.post(url, data, options(opts)),
          request: (opts) => http.request(options(opts)),
        },
        handshakeTimeoutMs: 10000,
        policy: { dmMode: 'allowlist', dmAllowlist: current.allowed_open_ids, groupAllowlist: [] },
      }))
      this.listen(ch)
      // Until connect() resolves, SDK disconnect() does not stop a pending WebSocket.
      const cancel = () => ch.rawWsClient?.close({ force: true })
      signal.addEventListener('abort', cancel, { once: true })
      try {
        await ch.connect()
        startup = undefined
        if (signal.aborted) await ch.disconnect()
        else {
          this.state = 'connected'
          if (seconds > 5) console.info('Feishu connected after retry')
        }
        return
      } catch (err) {
        if (signal.aborted) return
        this.channel = undefined
        this.state = 'error'
        cancel()
        const code = apiCode(err)
        if (['permission_denied', 'format_error', 'target_revoked'].includes(code)) {
          console.warn('Feishu connection rejected, check app configuration and permissions')
          return
        }
        const dns = ['ENOTFOUND', 'EAI_AGAIN'].includes(apiCode((err as Row)?.cause) ?? code)
        const reason = dns ? '飞书域名解析失败' : '暂时无法连接飞书'
        this.retry = { at: Date.now() + seconds * 1000, reason }
        if (seconds === 5) console.warn(reason + '，将自动重试。')
      } finally {
        signal.removeEventListener('abort', cancel)
      }
      await timers.setTimeout(seconds * 1000, undefined, { signal, ref: false })
    }
  }
  private listen(ch: LarkChannel) {
    const current = this.cfg
    ch.on({
      message: async (msg) => {
        if (ch !== this.channel || msg.chatType !== 'p2p' || !current.allowed_open_ids.includes(msg.senderId))
          return
        try {
          // The SDK serializes messages within a chat. Release its handler as
          // soon as the inbox write commits so a slow upload can't block /stop.
          await this.receive(ch, msg, false)
        } catch {
          await ch.send(msg.senderId, { text: '任务未能提交，请检查当前会话、附件和配置。' }).catch(() => {})
        }
      },
      cardAction: (evt) => this.cardAction(ch, evt),
      reconnecting: () => {
        if (this.channel === ch) this.state = 'connecting'
      },
      reconnected: () => {
        if (this.channel === ch) this.state = 'connected'
      },
    })
  }
  register(mode: string) {
    check(!['waiting', 'starting', 'saving'].includes(this.registration?.status), '已有扫码配置正在进行', 409)
    check(mode === 'create' || (mode === 'upload' && this.cfg.app_id), 'Invalid registration mode')
    const state: Row = (this.registration = { id: uid(), mode, status: 'starting' }),
      old = this.cfg,
      abort = (this.registrationAbort = new AbortController())
    void (async () => {
      const { registerApp } = await import('@larksuiteoapi/node-sdk'),
        qr = await import('qrcode')
      const upload = mode === 'upload',
        tenant = ['im:message:readonly', 'im:resource']
      const result = await registerApp({
        source: 'mini-harness',
        signal: abort.signal,
        ...(upload
          ? { appId: old.app_id, addons: { preset: false, scopes: { tenant } } }
          : {
              createOnly: true,
              appPreset: { name: 'Mini Harness', desc: '通过飞书单聊提交 Mini Harness 任务' },
              addons: {
                preset: false,
                scopes: {
                  tenant: [
                    ...tenant,
                    'im:message.p2p_msg:readonly',
                    'im:message:send_as_bot',
                    'im:message.reactions:write_only',
                  ],
                },
                events: { items: { tenant: ['im.message.receive_v1'] } },
                callbacks: { items: ['card.action.trigger'] },
              },
            }),
        onQRCodeReady: async ({ url }) => {
          if (!['https://accounts.feishu.cn', 'https://open.feishu.cn'].includes(new URL(url).origin)) {
            abort.abort()
            state.status = 'error'
            return
          }
          const png = await qr.toBuffer(url)
          if (!abort.signal.aborted && state.status === 'starting')
            Object.assign(state, { status: 'waiting', url, qr_png: png.toString('base64') })
        },
      })
      if (abort.signal.aborted) return
      check(this.cfg === old && result.user_info?.tenant_brand !== 'lark', 'Registration invalid')
      state.status = 'saving'
      if (upload) {
        check(result.client_id === old.app_id, 'App mismatch')
        await this.connect()
      } else
        await this.save({
          app_id: result.client_id,
          app_secret: result.client_secret,
          enabled: true,
          allowed_open_ids: [result.user_info?.open_id],
        })
      this.registration = { id: state.id, mode, status: 'completed', config: this.status() }
    })().catch(() => {
      if (!abort.signal.aborted)
        this.registration = { id: state.id, mode, status: 'error', error: '飞书授权失败或已超时。' }
    })
    return state
  }
  async cardAction(ch: LarkChannel, evt: CardActionEvent) {
    const v = evt.action.value as Row
    const sender = evt.operator.openId
    if (
      ch !== this.channel ||
      !this.cfg.allowed_open_ids.includes(sender) ||
      typeof v?.approved !== 'boolean' ||
      (v.scope && v.scope !== 'once') ||
      typeof v.call_id !== 'string' ||
      typeof v.run_id !== 'string' ||
      !v.run_id
    )
      return
    await this.approve(sender, v.call_id, v.approved, v.run_id, evt.messageId).catch(() =>
      console.warn('Feishu approval was not accepted or already handled.'),
    )
  }
  async approve(sender: string, code: string, approved: boolean, runId?: string, messageId?: string) {
    const rows = this.agent.s.all(
      `SELECT r.id,json_extract(r.approval,'$.call_id') AS call_id FROM runs r
       LEFT JOIN feishu_inbox f ON f.run_id=r.id LEFT JOIN schedule_feishu_deliveries d ON d.run_id=r.id
       WHERE r.status='awaiting_approval' AND (f.sender=? AND f.app_id=? OR d.recipient=? AND d.app_id=?)`,
      sender,
      this.cfg.app_id,
      sender,
      this.cfg.app_id,
    )
    const matches = rows.filter((r) =>
      runId
        ? r.id === runId && code === r.call_id
        : code === r.call_id || code.toLowerCase() === approvalCode(r.id, r.call_id),
    )
    check(matches.length === 1, 'Invalid approval', 409)
    const { id, call_id } = matches[0]
    // Cards sent by older releases didn't persist the message ID.
    if (messageId)
      this.agent.s.exec(
        'INSERT OR IGNORE INTO feishu_approval_cards(run_id,call_id,app_id,sender,message_id) VALUES(?,?,?,?,?)',
        id,
        call_id,
        this.cfg.app_id,
        sender,
        messageId,
      )
    await this.agent.change(id, 'approve', { call_id, approved })
  }

  private session(sender: string, fresh = false) {
    const { s } = this.agent,
      app = this.cfg.app_id
    const session = s.one(
      'SELECT s.* FROM feishu_active_sessions f JOIN sessions s ON s.id=f.session_id WHERE app_id=? AND sender=?',
      app,
      sender,
    )
    if (!fresh && session) return session
    const id = s.session('feishu')
    s.exec('INSERT OR REPLACE INTO feishu_active_sessions VALUES(?,?,?)', app, sender, id)
    return { id }
  }

  private async command(sender: string, name: string, arg: string) {
    const { s, models } = this.agent,
      app = this.cfg.app_id
    const active = s.one(
      `SELECT i.run_id,r.status FROM feishu_inbox i LEFT JOIN runs r ON r.id=i.run_id
      WHERE i.app_id=? AND i.sender=? AND i.finished=0 AND i.command_reply IS NULL
      AND (r.status IS NULL OR r.status NOT IN ('completed','failed','cancelled')) ORDER BY i.rowid LIMIT 1`,
      app,
      sender,
    )
    if (['approve', 'deny'].includes(name)) {
      if (!arg) return '用法：/' + name + ' <审批码>'
      try {
        await this.approve(sender, arg, name === 'approve')
        return name === 'approve' ? '已同意执行。' : '已拒绝执行。'
      } catch {
        return '此审批已处理或已失效。'
      }
    }
    if (name === 'approval' || name === 'approve-session') return '飞书使用自动审批，高风险操作需要逐次确认。'
    if (arg && name !== 'model') return '用法：/' + name
    if (name === 'new') {
      this.session(sender, true)
      return active
        ? '已开启新会话。上一个任务还在跑，发 /stop 可以取消。'
        : '已开启新会话。之前的对话可在网页查看。'
    }
    if (name === 'stop' || name === 'cancel') {
      if (!active) return '当前没有可取消的任务。'
      if (active.status) await this.agent.change(active.run_id, 'cancel')
      else this.finish(active.run_id)
      return '已取消当前任务。'
    }
    if (name === 'help' || name === 'commands')
      return '/new 开启新会话\n/model 查看当前模型\n/model list 查看可用模型\n/model <编号或名称> 切换模型\n/model chatgpt 使用本人套餐\n/model default 恢复默认模型\n/status 查看状态\n/stop 取消任务\n/approve <审批码> 或 /deny <审批码> 处理单次审批'
    if (name !== 'model' && name !== 'status') return '未知指令。发送 /help 查看可用指令。'
    const session = this.session(sender)
    const binding = models.local ? models.accounts.status().feishu.binding : null
    const allowed = binding && binding.app_id === app && binding.open_id === sender
    const list = models
      .catalog(!!allowed)
      .filter((m) => m.source === 'api' || (allowed && m.id === binding.id))
    const current = list.find(
      (m) =>
        m.id === (session.provider_id ?? models.active) &&
        m.model === (session.model_id ?? models.current?.model),
    )
    const label = '当前模型：' + (current?.label ?? '不可用，请检查配置')
    if (name === 'status') {
      const state = active
        ? (active.status ?? 'queued')
        : s.one('SELECT status FROM runs WHERE session_id=? ORDER BY rowid DESC LIMIT 1', session.id)?.status
      return '任务状态：' + (states[state] ?? '暂无任务') + '\n' + label
    }
    const selector = arg.toLowerCase()
    if (!selector) return label + '\n发送 /model list 查看可用模型。'
    if (selector === 'list') return [label, ...list.map((m, i) => i + 1 + '. ' + m.label)].join('\n')
    if (active) return '还有任务未结束。处理完后再切换模型。'
    if (!allowed && /^chatgpt(?:\/|$)/.test(selector))
      return '请先在本机设置里将 ChatGPT 套餐绑定到本人飞书。'
    const matches = list.filter((m, i) =>
      selector === 'chatgpt'
        ? m.source === 'chatgpt' && m.model === binding?.model
        : [
            String(i + 1),
            m.model,
            m.name,
            m.name + '/' + m.model,
            ...(m.source === 'chatgpt' ? ['ChatGPT/' + m.model] : []),
          ].some((v) => v.toLowerCase() === selector),
    )
    if (selector !== 'default' && matches.length !== 1)
      return '模型不存在或有多个匹配项，请发送 /model list 查看选项。'
    const v = selector === 'default' ? null : matches[0]
    if (v?.limited) return 'ChatGPT 套餐已达限额，请检查用量。'
    s.exec(
      'UPDATE sessions SET provider_id=?,model_id=? WHERE id=?',
      v?.id ?? null,
      v?.model ?? null,
      session.id,
    )
    return '已切换至 ' + (v?.label || '默认模型 ' + (models.current?.model ?? '未配置'))
  }

  async receive(ch: LarkChannel, msg: NormalizedMessage, waitForDelivery = true) {
    const { s } = this.agent,
      app = this.cfg.app_id,
      sender = msg.senderId
    if (ch !== this.channel || msg.chatType !== 'p2p' || !this.cfg.allowed_open_ids.includes(sender)) return
    if (s.one('SELECT 1 FROM feishu_inbox WHERE app_id=? AND message_id=?', app, msg.messageId)) return
    const task = ['image', 'file', 'audio', 'media'].includes(msg.rawContentType) ? '' : msg.content.trim()
    const resources = [...new Map(msg.resources.map((f) => [f.fileKey, f])).values()]
    const slash =
      !resources.length &&
      (!msg.rawContentType || msg.rawContentType === 'text') &&
      /^\/([a-z][\w-]*)(?:\s+([\s\S]*))?$/i.exec(task)
    let reply: string | null = null
    if (slash) reply = await this.command(sender, slash[1].toLowerCase(), slash[2]?.trim() ?? '')
    else if (msg.rawContentType === 'sticker' || resources.some((f) => f.type === 'sticker'))
      reply = '飞书暂未提供表情包下载，请以图片形式发送。'
    else if (resources.length > 8) reply = '每条消息最多可附带 8 个文件，请拆分后重发。'
    else if (task.length > 16000) reply = '消息超过 16,000 个字符，请拆分后重发。'
    else if (
      (!task && !resources.length) ||
      (msg.rawContentType &&
        !['text', 'post', 'image', 'file', 'audio', 'media'].includes(msg.rawContentType))
    )
      reply = '请以文字、图片或文件形式重新发送。'
    if (ch !== this.channel) return
    const id = uid()
    s.exec(
      `INSERT OR IGNORE INTO feishu_inbox(run_id,app_id,message_id,sender,task,attachments,command_reply,reaction_id)
      VALUES(?,?,?,?,?,?,?,?)`,
      id,
      app,
      msg.messageId,
      sender,
      reply ? '' : task,
      reply ? null : JSON.stringify(resources),
      reply,
      reply ? '' : null,
    )
    if (!reply || (slash && slash[1] === 'new')) {
      const paused = s.all(
        "SELECT r.id FROM runs r JOIN feishu_inbox f ON f.run_id=r.id WHERE f.app_id=? AND f.sender=? AND f.finished=0 AND r.status='paused'",
        app,
        sender,
      )
      for (const r of paused) await this.agent.change(r.id, 'cancel')
    }
    if (waitForDelivery) await this.deliver()
    else void this.deliver().catch(() => console.error('Feishu inbox pending, will retry'))
  }

  private async start(ch: LarkChannel, item: Row) {
    const s = this.agent.s
    const files: { name: string; data: Buffer }[] = []
    let total = 0
    const attachments: Row[] = JSON.parse(item.attachments || '[]') ?? []
    for (const f of attachments) {
      const kind = f.type ?? f.kind,
        key = f.fileKey ?? f.key
      check(/^[\w-]{1,256}$/.test(key), 'Invalid attachment')
      const r = await ch.rawClient.im.v1.messageResource.get({
        path: { message_id: item.message_id, file_key: key },
        params: { type: kind === 'image' ? 'image' : 'file' },
      })
      const chunks: Buffer[] = []
      let size = 0
      for await (const chunk of r.getReadableStream()) {
        size += chunk.length
        total += chunk.length
        check(size <= 20 * 1024 ** 2 && total <= 40 * 1024 ** 2, 'Attachment too large', 413)
        chunks.push(chunk)
      }
      const ext =
        kind === 'image'
          ? r.headers?.['content-type'] === 'image/jpeg'
            ? '.jpg'
            : '.png'
          : kind === 'audio'
            ? '.opus'
            : ['video', 'media'].includes(kind)
              ? '.mp4'
              : '.bin'
      const name = f.fileName || f.name
      files.push({
        name: name && !/[\/\\\x00-\x1f]/.test(name) ? name : uid() + ext,
        data: Buffer.concat(chunks),
      })
    }
    if (
      ch !== this.channel ||
      !s.one('SELECT 1 FROM feishu_inbox WHERE run_id=? AND finished=0', item.run_id)
    )
      return
    s.transaction(() => {
      const upload_ids = files.map((f) => s.saveFile(null, 'upload', f.name, f.data).id)
      s.create(
        {
          task: item.task,
          upload_ids,
          session_id: this.session(item.sender).id,
          approval_mode: 'auto',
          worker_target: 'browser',
        },
        'feishu',
        undefined,
        item.run_id,
      )
    })
    this.agent.queue(item.run_id)
  }

  private finish(id: string) {
    this.agent.s.exec("UPDATE feishu_inbox SET finished=1,task='',attachments=NULL WHERE run_id=?", id)
  }

  private async process(ch: LarkChannel, item: Row) {
    const s = this.agent.s,
      id = item.run_id
    const active = () => ch === this.channel && this.cfg.allowed_open_ids.includes(item.sender)
    const delivery = new Delivery(s, ch, item, active)
    if (!active()) return
    if (item.command_reply != null) {
      await delivery.reply('command', item.command_reply)
      this.finish(id)
      return
    }
    if (s.one('SELECT finished FROM feishu_inbox WHERE run_id=?', id)?.finished) return
    if (!s.one('SELECT 1 FROM runs WHERE id=?', id)) {
      try {
        await this.start(ch, item)
      } catch (err) {
        const message =
          apiCode(err) === 413
            ? '附件超过单个 20 MiB 或合计 40 MiB 限制。'
            : '任务未能提交，请检查附件和飞书消息读取、资源权限。'
        s.exec('UPDATE feishu_inbox SET command_reply=? WHERE run_id=?', message, id)
        await delivery.reply('command', message)
        this.finish(id)
      }
      return
    }
    const finished = await delivery.deliver(s.run(id))
    if (item.scheduled) {
      if (!finished && item.status === 'pending' && !item.attempts) return
      s.exec(
        'UPDATE schedule_feishu_deliveries SET status=?,attempts=0,last_error=NULL,next_retry_at=NULL,updated_at=?,delivered_at=? WHERE run_id=?',
        finished ? 'delivered' : 'pending',
        stamp(),
        finished ? stamp() : null,
        id,
      )
    } else if (finished) this.finish(id)
  }

  // A slow or failed card edit must never hold up the decision or the resumed run.
  private async updateApproval(ch: LarkChannel, card: Row) {
    const { run_id, call_id, message_id, approved, attempts } = card
    const s = this.agent.s
    try {
      await ch.updateCard(message_id, approvalReceipt(approved))
    } catch (err) {
      if (attempts < 4 && ![230011, 230031, 230110, 404].includes(apiCode(err))) {
        s.exec(
          'UPDATE feishu_approval_cards SET attempts=attempts+1,next_retry_at=? WHERE run_id=? AND call_id=?',
          stamp(new Date(Date.now() + 5000 * 2 ** attempts)),
          run_id,
          call_id,
        )
        return
      }
      console.warn('Feishu approval card could not be updated.')
    }
    s.exec('DELETE FROM feishu_approval_cards WHERE run_id=? AND call_id=?', run_id, call_id)
  }

  async deliver() {
    const ch = this.channel
    if (!ch || this.state !== 'connected') return
    const s = this.agent.s,
      app = this.cfg.app_id
    const scheduled = s.all(
      `SELECT d.*,d.recipient sender,1 scheduled,j.name FROM schedule_feishu_deliveries d
      JOIN schedules j ON j.id=d.schedule_id JOIN runs r ON r.id=d.run_id
      WHERE d.app_id=? AND d.status!='delivered' AND (d.next_retry_at IS NULL OR d.next_retry_at<=?)
      AND r.status NOT IN ('running','queued')`,
      app,
      stamp(),
    )
    const pending = s.all(
      `SELECT * FROM feishu_inbox WHERE rowid IN (SELECT min(rowid) FROM feishu_inbox
      WHERE app_id=? AND finished=0 GROUP BY sender,command_reply IS NOT NULL) ORDER BY rowid`,
      app,
    )
    const jobs: Promise<void>[] = []
    // Decisions can come from a button, a slash command, or the local UI.
    for (const card of s.all(
      `SELECT c.*, (SELECT json_extract(e.data,'$.approved') FROM events e
         WHERE e.run_id=c.run_id AND e.type='approval_decision' AND json_extract(e.data,'$.call_id')=c.call_id
         ORDER BY e.seq DESC LIMIT 1) approved
       FROM feishu_approval_cards c JOIN runs r ON r.id=c.run_id
       WHERE c.app_id=? AND (c.next_retry_at IS NULL OR c.next_retry_at<=?)
       AND (r.status!='awaiting_approval' OR json_extract(r.approval,'$.call_id')!=c.call_id)`,
      app,
      stamp(),
    )) {
      const key = 'approval:' + card.message_id
      if (this.pending.has(key) || !this.cfg.allowed_open_ids.includes(card.sender)) continue
      const job = this.updateApproval(ch, card).finally(() => this.pending.delete(key))
      this.pending.set(key, job)
      jobs.push(job)
    }
    // Acknowledge queued follow-ups independently of the current run. Users
    // shouldn't have to wait for an upload or approval to see the reaction.
    for (const row of s.all(
      'SELECT run_id,message_id,sender FROM feishu_inbox WHERE app_id=? AND finished=0 AND reaction_id IS NULL AND command_reply IS NULL ORDER BY rowid',
      app,
    )) {
      const key = 'add:' + row.run_id
      if (this.pending.has(key) || !this.cfg.allowed_open_ids.includes(row.sender)) continue
      const job = ch
        .addReaction(row.message_id, 'Typing')
        .catch(() => '')
        .then((id) => {
          s.exec('UPDATE feishu_inbox SET reaction_id=? WHERE run_id=?', id, row.run_id)
        })
        .finally(() => this.pending.delete(key))
      this.pending.set(key, job)
      jobs.push(job)
    }
    for (const item of [...pending, ...scheduled]) {
      if (!this.cfg.allowed_open_ids.includes(item.sender)) {
        if (item.scheduled && item.status !== 'blocked')
          s.exec(
            "UPDATE schedule_feishu_deliveries SET status='blocked',last_error='接收人不在飞书允许名单中。' WHERE run_id=?",
            item.run_id,
          )
        continue
      }
      const id = item.run_id
      if (this.pending.has(id)) continue
      const job = this.process(ch, item)
        .catch((err) => {
          if (item.scheduled) {
            const next = new Date(Date.now() + Math.min(3600000, 5000 * 2 ** item.attempts))
            s.exec(
              "UPDATE schedule_feishu_deliveries SET status='retrying',attempts=attempts+1,last_error='飞书投递失败，正在重试。',next_retry_at=?,updated_at=? WHERE run_id=?",
              stamp(next),
              stamp(),
              id,
            )
          } else if ([230011, 230054, 230111].includes(apiCode(err))) this.finish(id)
          else console.error('Feishu delivery failed, will retry')
        })
        .finally(() => this.pending.delete(id))
      this.pending.set(id, job)
      jobs.push(job)
    }
    await Promise.all(jobs)
    if (this.channel !== ch) return
    for (const row of s.all(
      "SELECT run_id,message_id,reaction_id FROM feishu_inbox WHERE app_id=? AND finished=1 AND reaction_id<>'' LIMIT 100",
      app,
    )) {
      const key = 'remove:' + row.run_id
      if (this.pending.has(key)) continue
      const job = ch
        .removeReaction(row.message_id, row.reaction_id)
        .then(
          () => true,
          (err) => [230110, 231003, 231004, 231005, 231011, 404].includes(apiCode(err)),
        )
        .then((ok) => {
          if (ok) s.exec("UPDATE feishu_inbox SET reaction_id='' WHERE run_id=?", row.run_id)
        })
        .finally(() => this.pending.delete(key))
      this.pending.set(key, job)
      await job
    }
  }
}
