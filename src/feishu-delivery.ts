import type { LarkChannel } from '@larksuiteoapi/node-sdk'
import { check, digest, stamp, type Row } from './runtime.js'
import { finalStates, type Store } from './store.js'
import { markdownCard, markdownParts, progressCard, approvalCard, approvalText } from './feishu-cards.js'

export function apiCode(err: unknown) {
  const e = err as Row
  return e?.response?.data?.code ?? e?.code ?? e?.response?.status
}

export class Delivery {
  constructor(
    private s: Store,
    private ch: LarkChannel,
    private item: Row,
    private active: () => boolean,
  ) {}

  // LarkChannel.send doesn't accept uuid and may resend a revoked reply as a
  // standalone message. Use the same SDK's IM endpoints for durable messages.
  private async send(key: string, msg_type: string, body: Row) {
    check(this.active(), 'Connection changed')
    const { sender, message_id, run_id } = this.item
    const data = {
      msg_type,
      content: JSON.stringify(body),
      uuid: digest([run_id, key, msg_type].join('/')).slice(0, 32),
    }
    const im = this.ch.rawClient.im.v1.message
    const res = message_id
      ? await im.reply({ path: { message_id }, data })
      : await im.create({ params: { receive_id_type: 'open_id' }, data: { ...data, receive_id: sender } })
    if (res.code) throw Object.assign(new Error('Message rejected'), { code: res.code })
    check(res.data?.message_id, 'Missing reply ID')
    return res.data.message_id
  }

  async reply(key: string, text: string, markdown = false, approvalRun?: Row) {
    const { run_id, scheduled } = this.item
    const parts = markdown ? markdownParts(text) : [text]
    for (const [index, part] of parts.entries()) {
      const partKey = scheduled && key.startsWith('paused:') ? key : key + ':' + index
      if (
        scheduled
          ? this.s.one(
              'SELECT 1 FROM schedule_feishu_messages WHERE run_id=? AND message_key=? AND sent_at IS NOT NULL',
              run_id,
              partKey,
            )
          : this.item.reply_key === key && index < this.item.reply_parts
      )
        continue
      const content = approvalRun
        ? approvalCard(part, approvalRun, index === parts.length - 1)
        : markdown
          ? markdownCard(part)
          : undefined
      let cardId: string | undefined
      if (content) {
        try {
          cardId = await this.send(partKey, 'interactive', content)
        } catch (e) {
          if (![230099, 230001, 230002].includes(apiCode(e))) throw e
          await this.send(partKey, 'text', { text: part })
        }
      } else await this.send(partKey, 'text', { text: part })
      if (cardId && approvalRun && index === parts.length - 1)
        this.s.exec(
          'INSERT OR REPLACE INTO feishu_approval_cards(run_id,call_id,app_id,sender,message_id) VALUES(?,?,?,?,?)',
          run_id,
          approvalRun.approval.call_id,
          this.item.app_id,
          this.item.sender,
          cardId,
        )
      if (scheduled)
        this.s.exec(
          'INSERT OR REPLACE INTO schedule_feishu_messages(run_id,message_key,sent_at) VALUES(?,?,?)',
          run_id,
          partKey,
          stamp(),
        )
      else {
        this.s.exec(
          'UPDATE feishu_inbox SET reply_key=?,reply_parts=? WHERE run_id=?',
          key,
          index + 1,
          run_id,
        )
        Object.assign(this.item, { reply_key: key, reply_parts: index + 1 })
      }
    }
  }

  private async progress(events: Row[], status: string, seq: number, flush: boolean) {
    const item = this.item
    if (
      seq <= item.progress_seq ||
      item.progress_message_id === '' ||
      (!flush && Date.now() / 1000 - item.progress_at < 3)
    )
      return
    const card = progressCard(events, status)
    if (!card) return
    const save = (message: string, at: number) => {
      const now = Date.now() / 1000
      this.s.exec(
        'UPDATE feishu_inbox SET progress_message_id=?,progress_seq=?,progress_at=? WHERE run_id=?',
        message,
        at,
        now,
        item.run_id,
      )
      Object.assign(item, { progress_message_id: message, progress_seq: at, progress_at: now })
    }
    check(this.active(), 'Connection changed')
    try {
      if (item.progress_message_id) await this.ch.updateCard(item.progress_message_id, card)
      else item.progress_message_id = await this.send('progress:' + item.progress_start, 'interactive', card)
      save(item.progress_message_id, seq)
    } catch (err) {
      // A deleted or uneditable progress card must not block the actual answer.
      if ([230011, 230031, 230110, 404, 230099].includes(apiCode(err))) save('', seq)
      else save(item.progress_message_id, flush ? seq : item.progress_seq)
    }
  }

  private async resource(run: Row, id: string) {
    const file = run.files.find((f: Row) => f.id === id && ['output', 'preview'].includes(f.source))
    if (!file) return
    const scheduled = this.item.scheduled
    const saved = scheduled
      ? this.s.one(
          'SELECT * FROM schedule_feishu_messages WHERE run_id=? AND message_key=?',
          run.id,
          'file:' + id,
        )
      : this.s.one('SELECT * FROM feishu_resources WHERE id=?', id)
    if (saved?.delivered || saved?.sent_at) return
    const image =
      file.source === 'preview' &&
      file.size <= 10_000_000 &&
      /^image\/(png|jpeg|webp|gif)$/.test(file.mime_type)
    let key = saved?.resource_key,
      attempts = saved?.attempts ?? 0
    const save = (done: boolean) => {
      if (scheduled)
        return this.s.exec(
          'INSERT OR REPLACE INTO schedule_feishu_messages(run_id,message_key,resource_key,sent_at) VALUES(?,?,?,?)',
          run.id,
          'file:' + id,
          key ?? null,
          done ? stamp() : null,
        )
      this.s.exec(
        'INSERT OR REPLACE INTO feishu_resources(id,resource_key,attempts,delivered) VALUES(?,?,?,?)',
        id,
        key ?? null,
        attempts,
        +done,
      )
    }
    check(this.active(), 'Connection changed')
    if (file.size && (attempts < 3 || this.item.scheduled)) {
      try {
        if (!key) {
          const data = this.s.readFile({ ...file, run_id: run.id })
          const im = this.ch.rawClient.im.v1
          key = image
            ? (await im.image.create({ data: { image_type: 'message', image: data } }))?.image_key
            : (await im.file.create({ data: { file_type: 'stream', file_name: file.name, file: data } }))
                ?.file_key
          check(key, 'Missing resource key')
          save(false)
        }
        await this.send(
          'file:' + id,
          image ? 'image' : 'file',
          image ? { image_key: key } : { file_key: key },
        )
        save(true)
        return
      } catch (err) {
        attempts++
        save(false)
        if (this.item.scheduled || attempts < 3) throw err
      }
    }
    await this.send('missing:' + id, 'text', {
      text: '附件「' + file.name + '」未能发送，请在 Mini Harness 网页下载。',
    })
    save(true)
  }

  private async timeline(run: Row) {
    const item = this.item
    // Rebuild only the current card. Never forward token deltas, reasoning,
    // model input, or stdout/stderr from the event log.
    if (
      !this.s.one(
        "SELECT 1 FROM events WHERE run_id=? AND seq>? AND type IN ('assistant','tool_call','tool_result','status') LIMIT 1",
        run.id,
        Math.min(item.progress_seq, item.timeline_seq),
      )
    )
      return
    const events = this.s.all(
      `SELECT seq,type,CASE type
         WHEN 'assistant' THEN json_object('text',json_extract(data,'$.message.content'))
         WHEN 'tool_result' THEN json_remove(data,'$.result.stdout','$.result.stderr','$.result.state')
         ELSE data END AS data
       FROM events WHERE run_id=? AND seq>? AND (type IN ('tool_call','tool_result','status')
         OR (type='assistant' AND json_array_length(data,'$.calls')>0 AND length(trim(json_extract(data,'$.message.content')))>0))
       ORDER BY seq`,
      run.id,
      item.progress_start,
    )
    let segment: Row[] = [],
      status = 'running'
    for (const e of events) {
      const { type, seq } = e
      const data = JSON.parse(e.data)
      if (type === 'assistant' && data.text?.trim()) {
        await this.progress(segment, 'segment_complete', seq, true)
        await this.reply('update:' + seq, data.text.trim(), true)
        this.s.exec(
          'UPDATE feishu_inbox SET timeline_seq=?,progress_start=?,progress_seq=?,progress_at=0,progress_message_id=NULL WHERE run_id=?',
          seq,
          seq,
          seq,
          run.id,
        )
        Object.assign(item, {
          timeline_seq: seq,
          progress_start: seq,
          progress_seq: seq,
          progress_at: 0,
          progress_message_id: null,
        })
        segment = []
        continue
      }
      if (type === 'status') status = data.status
      if (type === 'tool_call' || type === 'tool_result') segment.push({ type, data })
      if (type === 'tool_result' && seq > item.timeline_seq) {
        const files = (Array.isArray(data.result?.content) ? data.result.content : []).filter(
          (b: Row) => ['image', 'artifact'].includes(b?.type) && b.artifact_id,
        )
        if (files.length) {
          await this.progress(segment, status, seq, true)
          for (const file of files) await this.resource(run, file.artifact_id)
        }
      }
    }
    const end = events.at(-1)?.seq
    if (end) {
      await this.progress(segment, run.status, end, run.status !== 'running')
      if (end > item.timeline_seq)
        this.s.exec('UPDATE feishu_inbox SET timeline_seq=? WHERE run_id=?', end, run.id)
    }
  }

  async deliver(run: Row) {
    const scheduled = this.item.scheduled
    if (!scheduled) await this.timeline(run)
    const prefix = scheduled ? '定时任务 · ' + this.item.name + '\n\n' : ''
    if (run.status === 'awaiting_approval') {
      await this.reply(
        (scheduled ? 'approval:' : 'approval-once:') + run.approval.call_id,
        prefix + approvalText(run),
        true,
        run,
      )
    } else if (run.status === 'paused') {
      await this.reply(
        'paused:' + run.updated_at,
        prefix +
          '任务已暂停。请在网页恢复或取消。' +
          (scheduled ? '' : '也可以发 /stop 取消或 /new 开启新会话。'),
      )
    } else if (finalStates.includes(run.status)) {
      let text = run.output || '任务已完成。'
      if (run.status === 'cancelled') text = '任务已取消。'
      if (run.status === 'failed')
        text = run.model_provider_id?.startsWith('siwc-')
          ? 'ChatGPT 任务失败，请在本机检查授权、用量、模型和飞书绑定。'
          : '任务失败，详情可在 Mini Harness 网页查看。'
      const outputs = run.files.filter((f: Row) => f.source === 'output')
      if (!scheduled) for (const file of outputs) await this.resource(run, file.id)
      await this.reply(
        scheduled ? 'result' : run.status,
        prefix + text,
        scheduled || run.status === 'completed',
      )
      if (scheduled) {
        const latest = new Map<string, Row>()
        for (const f of outputs) if ((latest.get(f.path)?.version ?? 0) < f.version) latest.set(f.path, f)
        for (const f of latest.values()) await this.resource(run, f.id)
      }
      return true
    }
    return false
  }
}
