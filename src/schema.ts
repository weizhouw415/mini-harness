// Schema shared with Mini Harness 0.1. Never drop legacy tables during upgrades.
export const schema = `
CREATE TABLE IF NOT EXISTS skill_review_jobs (
    run_id TEXT PRIMARY KEY, status TEXT NOT NULL DEFAULT 'queued',
    lease_until TEXT, attempts INTEGER NOT NULL DEFAULT 0,
    result TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY, created_at TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT 'web' CHECK(channel IN ('web', 'feishu')),
    provider_id TEXT
);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    requested_worker TEXT,
    worker_target TEXT CHECK(worker_target IN ('auto', 'browser', 'desktop')),
    worker_id TEXT,
    desktop_worker_id TEXT,
    route_by_tool INTEGER NOT NULL DEFAULT 0,
    workspace_id TEXT NOT NULL,
    task TEXT NOT NULL,
    status TEXT NOT NULL,
    output TEXT,
    error TEXT,
    approval TEXT,
    approval_mode TEXT NOT NULL DEFAULT 'legacy'
        CHECK(approval_mode IN ('legacy', 'manual', 'auto', 'allow')),
    model_provider_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id),
    type TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS run_events ON events(run_id, seq);
CREATE INDEX IF NOT EXISTS session_runs ON runs(session_id, created_at);
CREATE TABLE IF NOT EXISTS workspace_workers (
    workspace_id TEXT PRIMARY KEY, worker_id TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_session_run ON runs(session_id)
    WHERE status IN ('queued', 'running', 'paused', 'awaiting_approval');
CREATE TABLE IF NOT EXISTS run_files (
    id TEXT PRIMARY KEY,
    run_id TEXT REFERENCES runs(id),
    source TEXT NOT NULL CHECK(source IN ('upload', 'output', 'preview')),
    name TEXT NOT NULL,
    path TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    legacy_name TEXT
);
CREATE INDEX IF NOT EXISTS run_file_paths ON run_files(run_id, source, path, version);

CREATE TABLE IF NOT EXISTS schedules (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, task TEXT NOT NULL,
    schedule_type TEXT NOT NULL, schedule_value TEXT NOT NULL, timezone TEXT NOT NULL,
    status TEXT NOT NULL, session_id TEXT NOT NULL REFERENCES sessions(id),
    source_session_id TEXT, owner_type TEXT NOT NULL, owner_id TEXT NOT NULL,
    worker_id TEXT, approval_mode TEXT NOT NULL, next_run_at TEXT,
    last_run_at TEXT, max_runs INTEGER, run_count INTEGER NOT NULL DEFAULT 0,
    delivery_channel TEXT NOT NULL DEFAULT 'web', delivery_app_id TEXT, delivery_recipient TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS schedules_due ON schedules(status, next_run_at);
CREATE TABLE IF NOT EXISTS schedule_executions (
    id TEXT PRIMARY KEY, schedule_id TEXT NOT NULL REFERENCES schedules(id),
    run_id TEXT REFERENCES runs(id), scheduled_at TEXT, triggered_at TEXT NOT NULL,
    trigger_type TEXT NOT NULL, status TEXT NOT NULL, reason TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS schedule_occurrence ON schedule_executions(schedule_id, scheduled_at)
    WHERE trigger_type IN ('scheduled', 'catchup');
CREATE INDEX IF NOT EXISTS schedule_history ON schedule_executions(schedule_id, triggered_at);
CREATE TABLE IF NOT EXISTS schedule_feishu_deliveries (
    run_id TEXT PRIMARY KEY REFERENCES runs(id), schedule_id TEXT NOT NULL REFERENCES schedules(id),
    app_id TEXT NOT NULL, recipient TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0, next_retry_at TEXT, last_error TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, delivered_at TEXT
);
CREATE INDEX IF NOT EXISTS schedule_feishu_pending ON schedule_feishu_deliveries(app_id, status, next_retry_at);
CREATE TABLE IF NOT EXISTS schedule_feishu_messages (
    run_id TEXT NOT NULL REFERENCES schedule_feishu_deliveries(run_id), message_key TEXT NOT NULL,
    resource_key TEXT, sent_at TEXT, PRIMARY KEY(run_id, message_key)
);

CREATE TABLE IF NOT EXISTS background_tasks (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    worker_id TEXT,
    command TEXT NOT NULL,
    pid INTEGER,
    log_path TEXT,
    is_daemon INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    exit_code INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    ended_at TEXT,
    notified INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS background_tasks_status ON background_tasks(status, created_at);
CREATE INDEX IF NOT EXISTS background_tasks_session ON background_tasks(session_id, created_at);

CREATE TABLE IF NOT EXISTS memory_inputs (
    run_id TEXT PRIMARY KEY REFERENCES runs(id),
    user_input TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_jobs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    run_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    attempts INTEGER NOT NULL DEFAULT 0,
    available_at TEXT NOT NULL,
    lease_token TEXT,
    lease_until TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(kind, run_id)
);
CREATE INDEX IF NOT EXISTS memory_jobs_ready
    ON memory_jobs(status, available_at, lease_until);
CREATE TABLE IF NOT EXISTS memory_merged_versions (
    memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    original_id TEXT NOT NULL,
    original_key TEXT NOT NULL,
    version INTEGER NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(memory_id, original_id, version)
);
CREATE TABLE IF NOT EXISTS memory_expirations (
    memory_id TEXT PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    scope TEXT NOT NULL CHECK(scope IN ('session', 'global')),
    scope_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    memory_key TEXT NOT NULL,
    content TEXT NOT NULL,
    version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(scope, scope_id, kind, memory_key)
);
CREATE INDEX IF NOT EXISTS memories_scope ON memories(scope, scope_id, updated_at);
CREATE TABLE IF NOT EXISTS memory_versions (
    memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(memory_id, version)
);
CREATE TABLE IF NOT EXISTS memory_evidence (
    memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    run_id TEXT NOT NULL REFERENCES runs(id),
    created_at TEXT NOT NULL,
    PRIMARY KEY(memory_id, run_id)
);
CREATE TABLE IF NOT EXISTS memory_events (
    seq INTEGER PRIMARY KEY,
    memory_id TEXT NOT NULL,
    action TEXT NOT NULL,
    version INTEGER,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_selections (
    memory_id TEXT PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_conflicts (
    first_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    first_version INTEGER NOT NULL,
    second_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    second_version INTEGER NOT NULL,
    PRIMARY KEY(first_id,second_id)
);
CREATE TABLE IF NOT EXISTS memory_tombstones (
    scope TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    key_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(scope, scope_id, kind, key_hash)
);

CREATE TABLE IF NOT EXISTS memory_documents (
owner TEXT NOT NULL, name TEXT NOT NULL, version INTEGER NOT NULL,
content TEXT NOT NULL, generated TEXT NOT NULL, suppressed TEXT NOT NULL,
source TEXT NOT NULL, updated_at TEXT NOT NULL,
PRIMARY KEY(owner, name, version));

CREATE TABLE IF NOT EXISTS memory_document_cleanup (
owner TEXT NOT NULL, name TEXT NOT NULL, line_hash TEXT NOT NULL,
PRIMARY KEY(owner, name, line_hash));

CREATE TABLE IF NOT EXISTS memory_embeddings (
memory_id TEXT PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE,
version INTEGER NOT NULL, fingerprint TEXT NOT NULL, vector TEXT NOT NULL
        );

CREATE TABLE IF NOT EXISTS feishu_inbox (
    run_id TEXT PRIMARY KEY,
    app_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    sender TEXT NOT NULL,
    task TEXT NOT NULL,
    reply_key TEXT,
    reply_parts INTEGER NOT NULL DEFAULT 0,
    finished INTEGER NOT NULL DEFAULT 0,
    UNIQUE(app_id, message_id)
);
CREATE INDEX IF NOT EXISTS feishu_inbox_sender ON feishu_inbox(app_id, sender);
CREATE INDEX IF NOT EXISTS feishu_inbox_pending ON feishu_inbox(app_id, sender) WHERE finished = 0;
CREATE TABLE IF NOT EXISTS feishu_approval_cards (
    run_id TEXT NOT NULL REFERENCES runs(id), call_id TEXT NOT NULL,
    app_id TEXT NOT NULL, sender TEXT NOT NULL, message_id TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0, next_retry_at TEXT,
    PRIMARY KEY(run_id, call_id)
);
CREATE TABLE IF NOT EXISTS feishu_active_sessions (
    app_id TEXT NOT NULL,
    sender TEXT NOT NULL,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    PRIMARY KEY (app_id, sender)
);
CREATE TABLE IF NOT EXISTS feishu_resources (
    id TEXT PRIMARY KEY REFERENCES run_files(id),
    resource_key TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    delivered INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS memory_migrations (name TEXT PRIMARY KEY);
`
