import type { LarkChannel, NormalizedMessage } from '@larksuiteoapi/node-sdk'
import { z } from 'zod'
import { atomic, check, readJSON, settings, stamp, uid, type Row } from './runtime.js'
import { finalStates } from './store.js'
import type { Agent } from './agent.js'
const configFile = settings('feishu.json')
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
  notified = new Set<string>()
  sending = false
  constructor(public agent: Agent) {}
  status() {
    const { enabled, app_id, app_secret, allowed_open_ids } = this.cfg
    return {
      enabled,
      app_id,
      has_app_secret: !!app_secret,
      allowed_open_ids,
      approval_mode: 'auto',
      approval_buttons: true,
      status: this.state,
      error: this.state === 'error' ? '飞书连接异常，请检查应用配置。' : '',
    }
  }
  async save(value: unknown) {
    const cfg = config.parse(value)
    cfg.app_secret = cfg.app_secret ?? (this.cfg.app_id === cfg.app_id ? this.cfg.app_secret : null)
    check(
      !cfg.enabled || (cfg.app_secret && cfg.app_id && cfg.allowed_open_ids.length),
      '缺少应用配置或允许名单。',
    )
    atomic(configFile, JSON.stringify(cfg))
    this.cfg = cfg
    await this.connect()
    return this.status()
  }
  async close() {
    this.registrationAbort?.abort()
    const old = this.channel
    this.channel = undefined
    await old?.disconnect().catch(() => {})
  }
  async connect() {
    const old = this.channel
    this.channel = undefined
    await old?.disconnect().catch(() => {})
    this.state = 'disabled'
    const current = this.cfg
    if (!current.enabled) return
    this.state = 'connecting'
    const { LarkChannel, LoggerLevel } = await import('@larksuiteoapi/node-sdk')
    if (current !== this.cfg) return
    const ch = (this.channel = new LarkChannel({
      appId: current.app_id,
      appSecret: current.app_secret,
      source: 'mini-harness',
      loggerLevel: LoggerLevel.fatal,
      policy: { dmMode: 'allowlist', dmAllowlist: current.allowed_open_ids, groupAllowlist: [] },
    }))
    ch.on({
      message: async (msg) => {
        if (ch !== this.channel || msg.chatType !== 'p2p' || !current.allowed_open_ids.includes(msg.senderId))
          return
        try {
          await this.receive(ch, msg)
        } catch {
          await ch.send(msg.senderId, { text: '任务未能提交，请检查当前会话、附件和配置。' }).catch(() => {})
        }
      },
      cardAction: async (evt) => {
        const v = evt.action.value as Row
        if (
          ch === this.channel &&
          current.allowed_open_ids.includes(evt.operator.openId) &&
          v &&
          typeof v.approved === 'boolean'
        )
          await this.approve(evt.operator.openId, v.call_id, v.approved).catch(() => {})
      },
      reconnecting: () => {
        if (this.channel === ch) this.state = 'connecting'
      },
      reconnected: () => {
        if (this.channel === ch) this.state = 'connected'
      },
    })
    void ch.connect().then(
      () => {
        if (this.channel === ch) this.state = 'connected'
      },
      () => {
        if (this.channel === ch) this.state = 'error'
      },
    )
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
  async approve(sender: string, call_id: string, approved: boolean) {
    const r = this.agent.s.one(
      `SELECT r.id FROM runs r LEFT JOIN feishu_inbox f ON f.run_id=r.id LEFT JOIN schedule_feishu_deliveries d ON d.run_id=r.id
    WHERE r.status='awaiting_approval' AND json_extract(r.approval,'$.call_id')=? AND (f.sender=? AND f.app_id=? OR d.recipient=? AND d.app_id=?)`,
      call_id,
      sender,
      this.cfg.app_id,
      sender,
      this.cfg.app_id,
    )
    check(r, 'Invalid approval', 409)
    await this.agent.change(r.id, 'approve', { call_id, approved })
  }
  async receive(ch: LarkChannel, msg: NormalizedMessage) {
    const { s, models } = this.agent,
      app = this.cfg.app_id,
      sender = msg.senderId,
      task = msg.content.trim()
    if (s.one('SELECT 1 FROM feishu_inbox WHERE app_id=? AND message_id=?', app, msg.messageId)) return
    const reply = (text: string) => ch.send(sender, { text }, { replyTo: msg.messageId })
    let sid = s.one(
      'SELECT session_id FROM feishu_active_sessions WHERE app_id=? AND sender=?',
      app,
      sender,
    )?.session_id
    const active = s.one(
      "SELECT id,status FROM runs WHERE session_id=? AND status NOT IN ('completed','failed','cancelled')",
      sid ?? null,
    )
    if (!sid || (task === '/new' && !active)) {
      sid = s.session('feishu')
      s.exec('INSERT OR REPLACE INTO feishu_active_sessions VALUES(?,?,?)', app, sender, sid)
    }
    if (task === '/new') return reply(active ? '请先结束当前任务。' : '已开始新会话。')
    if (task === '/stop' || task === '/cancel') {
      if (active) await this.agent.change(active.id, 'cancel')
      return reply(active ? '已停止任务。' : '没有正在运行的任务。')
    }
    if (/^\/(approve|deny) /.test(task))
      return this.approve(sender, task.split(/\s+/)[1], task.startsWith('/approve '))
    if (task === '/status') return reply(active?.status || '空闲')
    if (task === '/help') return reply('/new /model list /model default /status /stop /approve /deny')
    if (/^\/model(?: |$)/.test(task)) {
      const b = models.local ? models.accounts.status().feishu.binding : null
      const allowed = b && b.app_id === app && b.open_id === sender
      const list = models
        .catalog(!!allowed)
        .filter((m) => m.source === 'api' || (allowed && m.id === b.id && m.model === b.model))
      const selector = task.slice(6).trim()
      if (selector === 'list')
        return reply(list.map((v, i) => i + 1 + '. ' + v.label).join('\n') || '没有可用模型。')
      if (!selector)
        return reply(
          s.one('SELECT model_id FROM sessions WHERE id=?', sid)?.model_id ||
            models.current?.model ||
            '未配置',
        )
      check(!active, 'Busy')
      const targets = list.filter((m, i) =>
        [
          String(i + 1),
          m.model,
          m.name,
          m.name + '/' + m.model,
          ...(m.source === 'chatgpt' ? ['chatgpt', 'ChatGPT/' + m.model] : []),
        ].includes(selector),
      )
      check(selector === 'default' || targets.length === 1, 'Invalid model')
      const v = selector === 'default' ? null : targets[0]
      s.exec('UPDATE sessions SET provider_id=?,model_id=? WHERE id=?', v?.id ?? null, v?.model ?? null, sid)
      return reply('已切换至 ' + (v?.label || '默认 API'))
    }
    if (active) return reply('当前任务尚未结束，可用 /stop 取消。')
    const upload_ids: string[] = []
    check(msg.resources.length <= 8, 'Too many attachments')
    for (const f of msg.resources) {
      const buf = await ch.downloadResource(f.fileKey, f.type === 'image' ? 'image' : 'file')
      upload_ids.push(
        s.saveFile(null, 'upload', f.fileName || uid() + (f.type === 'image' ? '.png' : '.bin'), buf).id,
      )
    }
    check(this.channel === ch, 'Connection changed')
    const r = s.transaction(() => {
      const run = s.create(
        { task, upload_ids, session_id: sid, approval_mode: 'auto', worker_target: 'browser' },
        'feishu',
      )
      s.exec(
        'INSERT INTO feishu_inbox(run_id,app_id,message_id,sender,task) VALUES(?,?,?,?,?)',
        run.id,
        app,
        msg.messageId,
        sender,
        task,
      )
      return run
    })
    this.agent.queue(r.id)
  }
  async deliver() {
    const ch = this.channel
    if (this.sending || !ch || this.state !== 'connected') return
    this.sending = true
    const s = this.agent.s
    try {
      const pending = s.all(
        `SELECT run_id,sender,0 scheduled FROM feishu_inbox WHERE app_id=? AND finished=0
        UNION ALL SELECT run_id,recipient,1 FROM schedule_feishu_deliveries WHERE app_id=? AND status='pending' AND (next_retry_at IS NULL OR next_retry_at<=?) LIMIT 50`,
        this.cfg.app_id,
        this.cfg.app_id,
        stamp(),
      )
      for (const row of pending) {
        const { sender, run_id: id } = row
        if (
          this.channel !== ch ||
          !this.cfg.allowed_open_ids.includes(sender) ||
          !s.one('SELECT 1 FROM runs WHERE id=?', id)
        )
          continue
        const run = s.run(id)
        if (run.status === 'awaiting_approval' && !this.notified.has(run.approval.call_id)) {
          const call_id = run.approval.call_id
          await ch.send(sender, {
            card: {
              elements: [
                {
                  tag: 'div',
                  text: {
                    tag: 'plain_text',
                    content:
                      (run.approval.command || JSON.stringify(run.approval.arguments)).slice(0, 2500) +
                      '\n/approve ' +
                      call_id +
                      ' 或 /deny ' +
                      call_id,
                  },
                },
                {
                  tag: 'action',
                  actions: [true, false].map((approved) => ({
                    tag: 'button',
                    text: { tag: 'plain_text', content: approved ? '同意本次' : '拒绝' },
                    value: { approved, call_id },
                  })),
                },
              ],
            },
          })
          this.notified.add(call_id)
        }
        if (!finalStates.includes(run.status)) continue
        const outputs = run.files.filter((f: Row) => f.source === 'output')
        const parts = [null, ...outputs]
        for (const [index, f] of parts.entries()) {
          const key = 'node-' + index
          if (
            row.scheduled
              ? s.one(
                  'SELECT 1 FROM schedule_feishu_messages WHERE run_id=? AND message_key=? AND sent_at IS NOT NULL',
                  id,
                  key,
                )
              : s.one('SELECT 1 FROM feishu_inbox WHERE run_id=? AND reply_parts>?', id, index)
          )
            continue
          if (ch !== this.channel) return
          await ch.send(
            sender,
            f
              ? { file: { source: s.readFile({ ...f, run_id: id }), fileName: f.name } }
              : { text: run.output || run.error || run.status },
          )
          if (row.scheduled)
            s.exec(
              'INSERT OR REPLACE INTO schedule_feishu_messages(run_id,message_key,sent_at) VALUES(?,?,?)',
              id,
              key,
              stamp(),
            )
          else s.exec('UPDATE feishu_inbox SET reply_parts=? WHERE run_id=?', index + 1, id)
        }
        if (row.scheduled)
          s.exec(
            "UPDATE schedule_feishu_deliveries SET status='delivered',delivered_at=? WHERE run_id=?",
            stamp(),
            id,
          )
        else s.exec('UPDATE feishu_inbox SET finished=1 WHERE run_id=?', id)
      }
    } finally {
      this.sending = false
    }
  }
}
