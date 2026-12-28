import { DatabaseSync, type SQLInputValue } from 'node:sqlite'
import { existsSync, readFileSync, renameSync, statSync } from 'node:fs'
import { getMimeType } from 'hono/utils/mime'
import { z } from 'zod'
import { schema } from './schema.js'
import {
  atomic,
  check,
  digest,
  directory,
  settings,
  stamp,
  safePath,
  uid,
  validId,
  type Row,
} from './runtime.js'

export const mode = z.enum(['auto', 'manual', 'allow'])
export const runInput = z.object({
  task: z.string().max(16000).default(''),
  session_id: z.string().regex(validId).nullish(),
  worker_id: z.string().regex(validId).nullish(),
  worker_target: z.enum(['auto', 'browser', 'desktop']).nullish(),
  route_by_tool: z.boolean().default(false),
  approval_mode: mode.nullish(),
  upload_ids: z
    .array(z.string().regex(/^[0-9a-f]{32}$/))
    .max(8)
    .default([]),
})
export const finalStates = ['completed', 'failed', 'cancelled']
export const metadata = 'id,source,name,path,mime_type,size,sha256,version,created_at'
const columns: Record<string, Record<string, string>> = {
  sessions: { channel: "TEXT NOT NULL DEFAULT 'web'", provider_id: 'TEXT', model_id: 'TEXT' },
  runs: {
    approval_mode: "TEXT NOT NULL DEFAULT 'legacy'",
    worker_target: 'TEXT',
    desktop_worker_id: 'TEXT',
    route_by_tool: 'INTEGER NOT NULL DEFAULT 0',
    model_provider_id: 'TEXT',
    model_id: 'TEXT',
  },
  schedules: {
    delivery_channel: "TEXT NOT NULL DEFAULT 'web'",
    delivery_app_id: 'TEXT',
    delivery_recipient: 'TEXT',
  },
  feishu_inbox: {
    reaction_id: 'TEXT',
    progress_message_id: 'TEXT',
    command_reply: 'TEXT',
    cancel_run_id: 'TEXT',
    attachments: 'TEXT',
    timeline_seq: 'INTEGER NOT NULL DEFAULT 0',
    progress_start: 'INTEGER NOT NULL DEFAULT 0',
    progress_seq: 'INTEGER NOT NULL DEFAULT 0',
    progress_at: 'REAL NOT NULL DEFAULT 0',
  },
}
export class Store {
  db: DatabaseSync
  constructor() {
    const file = settings('runs.sqlite3')
    const existing = existsSync(file) && statSync(file).size > 0
    this.db = new DatabaseSync(file)
    try {
      this.db.exec('PRAGMA busy_timeout=5000; PRAGMA foreign_keys=ON;')
      if (existing && !this.one("SELECT 1 FROM sqlite_master WHERE name='node_schema'")) {
        const backup = settings('backups/pre-node-' + uid() + '.sqlite3')
        directory(settings('backups'))
        this.one('VACUUM INTO ?', backup + '.tmp')
        renameSync(backup + '.tmp', backup)
        console.log('SQLite backup saved at ' + backup)
      }
      this.db.exec('PRAGMA journal_mode=WAL')
      this.transaction(() => {
        this.db.exec(schema)
        if (
          this.one("SELECT sqlite_compileoption_used('ENABLE_FTS5') AS enabled")?.enabled &&
          !this.one("SELECT 1 FROM sqlite_master WHERE name='memory_fts'")
        ) {
          this.db.exec(
            "CREATE VIRTUAL TABLE memory_fts USING fts5(memory_id UNINDEXED, memory_key, content, tokenize='trigram'); INSERT INTO memory_fts SELECT id,memory_key,content FROM memories",
          )
        }
        for (const [table, fields] of Object.entries(columns)) {
          const names = this.all('PRAGMA table_info(' + table + ')').map((c) => c.name)
          for (const [name, type] of Object.entries(fields))
            if (!names.includes(name)) {
              this.db.exec('ALTER TABLE ' + table + ' ADD COLUMN ' + name + ' ' + type)
              if (name === 'channel')
                this.db.exec(
                  "UPDATE sessions SET channel='feishu' WHERE id IN (SELECT r.session_id FROM runs r JOIN feishu_inbox f ON f.run_id=r.id)",
                )
            }
          if (table === 'schedules' && !names.includes('delivery_channel'))
            this.db.exec(
              "UPDATE schedules SET delivery_channel='feishu',delivery_app_id=json_extract(owner_id,'$[0]'),delivery_recipient=json_extract(owner_id,'$[1]') WHERE owner_type='feishu' AND json_valid(owner_id)",
            )
        }
        this.db.exec(
          'CREATE TABLE IF NOT EXISTS node_schema(version INTEGER PRIMARY KEY); INSERT OR IGNORE INTO node_schema VALUES(1)',
        )
        for (const r of this.all("SELECT id FROM runs WHERE status IN ('running','queued')"))
          this.transition(r.id, 'paused', { error: 'Server restarted. Resume explicitly to continue.' })
      })
    } catch (err) {
      this.db.close()
      throw err
    }
  }
  all(sql: string, ...args: SQLInputValue[]): Row[] {
    return this.db.prepare(sql).all(...args)
  }
  one(sql: string, ...args: SQLInputValue[]): Row | undefined {
    return this.db.prepare(sql).get(...args)
  }
  exec(sql: string, ...args: SQLInputValue[]) {
    return this.db.prepare(sql).run(...args)
  }
  transaction<T>(fn: () => T): T {
    this.db.exec('BEGIN IMMEDIATE')
    try {
      const value = fn()
      this.db.exec('COMMIT')
      return value
    } catch (e) {
      this.db.exec('ROLLBACK')
      throw e
    }
  }
  session(channel = 'web') {
    const id = uid()
    this.exec('INSERT INTO sessions(id,created_at,channel) VALUES(?,?,?)', id, stamp(), channel)
    return id
  }
  create(input: unknown, channel = 'web', plan?: { id: string; model: string }, id = uid()) {
    const p = runInput.parse(input)
    check(
      [p.worker_id, p.worker_target, p.route_by_tool].filter(Boolean).length <= 1,
      'Specify only one worker routing method',
    )
    const task = p.task.trim() ? p.task : p.upload_ids.length ? '请查看我上传的附件。' : ''
    check(task, 'A nonempty task is required')
    const sid = p.session_id ?? this.session(channel)
    const session = this.one('SELECT * FROM sessions WHERE id=?', sid)
    check(session, 'Session not found', 404)
    check(session.channel === channel, 'Use the original session channel', 409)
    check(
      !this.one(
        "SELECT 1 FROM runs WHERE session_id=? AND status IN ('queued','running','awaiting_approval','paused')",
        sid,
      ),
      'This session already has an unfinished run.',
      409,
    )
    const now = stamp()
    this.exec(
      `INSERT INTO runs(id,session_id,requested_worker,worker_target,route_by_tool,workspace_id,task,status,approval_mode,model_provider_id,model_id,created_at,updated_at)
   VALUES(?,?,?,?,?,?,?,'queued',?,?,?,?,?)`,
      id,
      sid,
      p.worker_id ?? null,
      p.worker_target ?? null,
      +p.route_by_tool,
      sid,
      task,
      p.approval_mode ?? 'legacy',
      plan?.id ?? session.provider_id,
      plan?.model ?? session.model_id,
      now,
      now,
    )
    let bytes = 0
    for (const upload of p.upload_ids) {
      const row = this.one(
        "UPDATE run_files SET run_id=? WHERE id=? AND source='upload' AND run_id IS NULL RETURNING size",
        id,
        upload,
      )
      check(row, 'Upload unavailable or already attached', 409)
      bytes += row.size
      check(bytes <= 40 * 1024 ** 2, 'Total attachments exceed 40 MiB', 413)
    }
    this.exec('INSERT INTO memory_inputs VALUES(?,?)', id, task)
    return this.run(id)
  }
  run(id: string): Row {
    const r = this.one(
      'SELECT r.*,s.channel FROM runs r JOIN sessions s ON s.id=r.session_id WHERE r.id=?',
      id,
    )
    check(r, 'Run not found', 404)
    return { ...r, route_by_tool: !!r.route_by_tool, approval: JSON.parse(r.approval), files: this.files(id) }
  }
  sessions(channel: string | null) {
    return this.all(
      `SELECT s.id,r.id latest_run_id,r.status,s.channel,
   (SELECT substr(task,1,160) FROM runs WHERE session_id=s.id ORDER BY created_at,id LIMIT 1) title
   FROM sessions s JOIN runs r ON r.id=(SELECT id FROM runs WHERE session_id=s.id ORDER BY created_at DESC,id DESC LIMIT 1)
   WHERE (? IS NULL OR s.channel=?) ORDER BY r.updated_at DESC,r.id DESC LIMIT 100`,
      channel,
      channel,
    )
  }
  events(id: string, after = 0, deltas = true) {
    return this.all(
      "SELECT seq,type,data,created_at FROM events WHERE run_id=? AND seq>? AND (? OR type!='assistant_delta') ORDER BY seq",
      id,
      after,
      +deltas,
    ).map((e) => ({ ...e, data: JSON.parse(e.data), type: String(e.type), seq: Number(e.seq) }))
  }
  event(id: string, type: string, info: Row) {
    this.exec(
      'INSERT INTO events(run_id,type,data,created_at) VALUES(?,?,?,?)',
      id,
      type,
      JSON.stringify(info),
      stamp(),
    )
  }
  transition(id: string, status: string, { error = null, output = null, approval = null }: Row = {}) {
    const result = this.exec(
      "UPDATE runs SET status=?,output=?,error=?,approval=?,updated_at=? WHERE id=? AND status NOT IN ('completed','cancelled','failed')",
      status,
      output,
      error,
      approval && JSON.stringify(approval),
      stamp(),
      id,
    )
    if (result.changes) this.event(id, 'status', { status, error })
  }
  files(id: string) {
    return this.all('SELECT ' + metadata + ' FROM run_files WHERE run_id=? ORDER BY rowid', id)
  }
  filePath(id: string, name: string) {
    check(
      validId.test(id) && /^(?:[a-f0-9]{32}\.(?:png|jpg|webp)|browser\.jpg)$/.test(name),
      'Invalid artifact',
      404,
    )
    return settings('artifacts/' + id + '/' + name)
  }
  readFile(row: Row) {
    check(/^[a-f0-9]{64}$/.test(row.sha256), 'Invalid attachment', 404)
    // Public file metadata deliberately omits legacy_name. Resolve it from the
    // owning run before looking up a screenshot for the next model turn.
    const legacy =
      row.legacy_name ??
      (row.run_id && row.source === 'preview'
        ? this.one('SELECT legacy_name FROM run_files WHERE run_id=? AND id=?', row.run_id, row.id)
            ?.legacy_name
        : null)
    const path = legacy ? this.filePath(row.run_id, legacy) : settings('files/' + row.sha256)
    check(existsSync(path), 'File content not found', 404)
    return readFileSync(path)
  }
  saveFile(
    run: string | null,
    source: 'preview' | 'output' | 'upload',
    path: string,
    content: Buffer,
    legacy: string | null = null,
  ) {
    check(content.length <= 20 * 1024 ** 2, 'File exceeds 20 MiB', 413)
    const id = uid(),
      sha = digest(content),
      name = safePath(path).split('/').at(-1)!
    if (source === 'upload') {
      check(name === path && !/^\.upload-/i.test(name), 'Invalid upload filename')
      path = 'uploads/' + id + '/' + name
    }
    const dest = legacy ? this.filePath(run!, legacy) : settings('files/' + sha)
    if (!existsSync(dest)) atomic(dest, content)
    const old = this.one(
      'SELECT ' +
        metadata +
        ' FROM run_files WHERE run_id=? AND source=? AND path=? ORDER BY version DESC LIMIT 1',
      run,
      source,
      path,
    )
    if (old?.sha256 === sha) return old
    return this.one(
      'INSERT INTO run_files (id,run_id,source,name,path,mime_type,size,sha256,version,created_at,legacy_name) VALUES(?,?,?,?,?,?,?,?,?,?,?) RETURNING ' +
        metadata,
      id,
      run,
      source,
      name,
      path,
      getMimeType(name) || 'application/octet-stream',
      content.length,
      sha,
      (old?.version ?? 0) + 1,
      stamp(),
      legacy,
    )!
  }
}
