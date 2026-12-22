-- AI filtering
ALTER TABLE categories ADD COLUMN IF NOT EXISTS ai_threshold REAL NOT NULL DEFAULT 0.5;
ALTER TABLE categories ADD COLUMN IF NOT EXISTS ai_fail_mode TEXT NOT NULL DEFAULT 'open'
    CHECK (ai_fail_mode IN ('open', 'hold'));
ALTER TABLE categories ADD COLUMN IF NOT EXISTS ai_notify_important_only BOOLEAN NOT NULL DEFAULT false;

CREATE TABLE article_ai_decisions (
    id BIGSERIAL PRIMARY KEY,
    article_id INTEGER NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
    category_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    prompt_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('match', 'reject', 'unsure', 'pending', 'skipped')),
    probability REAL,
    important REAL,
    clickbait REAL,
    decided_by TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (article_id, category_id)
);
CREATE INDEX idx_ai_decisions_user_status ON article_ai_decisions (user_id, status, updated_at DESC);

CREATE TABLE ai_answer_cache (
    content_hash TEXT NOT NULL,
    question_hash TEXT NOT NULL,
    answer JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (content_hash, question_hash)
);
CREATE INDEX idx_ai_answer_cache_created ON ai_answer_cache (created_at);

CREATE TABLE ai_feedback (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    article_id INTEGER NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
    category_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
    verdict TEXT NOT NULL CHECK (verdict IN ('up', 'down')),
    probability REAL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, article_id, category_id)
);

CREATE TABLE ai_usage (
    id BIGSERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('classify', 'complete')),
    feature TEXT NOT NULL,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX idx_ai_usage_user_created ON ai_usage (user_id, created_at DESC);

-- NULL means "use the server default"
CREATE TABLE user_ai_settings (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    api_key_encrypted TEXT,
    classifier_model TEXT,
    chat_model TEXT,
    daily_token_budget INTEGER CHECK (daily_token_budget >= 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Reports
DROP INDEX IF EXISTS idx_report_schedules_user_category_type;
ALTER TABLE report_schedules ADD COLUMN IF NOT EXISTS name TEXT;
ALTER TABLE report_schedules ADD COLUMN IF NOT EXISTS weekday SMALLINT NOT NULL DEFAULT 0 CHECK (weekday BETWEEN 0 AND 6);
ALTER TABLE report_schedules ADD COLUMN IF NOT EXISTS category_ids INTEGER[] NOT NULL DEFAULT '{}';
ALTER TABLE report_schedules ADD COLUMN IF NOT EXISTS saved_search_ids INTEGER[] NOT NULL DEFAULT '{}';
ALTER TABLE report_schedules ADD COLUMN IF NOT EXISTS ai_briefing BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE report_schedules ADD COLUMN IF NOT EXISTS deliver_telegram BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE report_schedules ADD COLUMN IF NOT EXISTS deliver_push BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE report_schedules ADD COLUMN IF NOT EXISTS next_run_at TIMESTAMPTZ;
ALTER TABLE report_schedules ADD COLUMN IF NOT EXISTS last_period_end TIMESTAMPTZ;
UPDATE report_schedules SET category_ids = ARRAY[category_id]
    WHERE category_id IS NOT NULL AND category_ids = '{}';

CREATE TABLE report_runs (
    id BIGSERIAL PRIMARY KEY,
    schedule_id INTEGER NOT NULL REFERENCES report_schedules(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    scheduled_for TIMESTAMPTZ NOT NULL,
    period_start TIMESTAMPTZ NOT NULL,
    period_end TIMESTAMPTZ NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('running', 'retrying', 'success', 'empty', 'failed')),
    trigger TEXT NOT NULL DEFAULT 'schedule' CHECK (trigger IN ('schedule', 'manual')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_retry_at TIMESTAMPTZ,
    error TEXT,
    article_count INTEGER,
    filename TEXT,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ,
    UNIQUE (schedule_id, scheduled_for)
);
CREATE INDEX idx_report_runs_user ON report_runs (user_id, started_at DESC);
CREATE INDEX idx_report_runs_retry ON report_runs (next_retry_at) WHERE status = 'retrying';

-- Backups (instance-wide, one row)
CREATE TABLE backup_settings (
    id INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    enabled BOOLEAN NOT NULL DEFAULT false,
    hour INTEGER NOT NULL DEFAULT 3 CHECK (hour BETWEEN 0 AND 23),
    minute INTEGER NOT NULL DEFAULT 0 CHECK (minute BETWEEN 0 AND 59),
    timezone TEXT NOT NULL DEFAULT 'UTC',
    retention_count INTEGER NOT NULL DEFAULT 7 CHECK (retention_count BETWEEN 1 AND 365),
    destination TEXT NOT NULL DEFAULT 'local' CHECK (destination IN ('local', 's3', 'webdav')),
    next_run_at TIMESTAMPTZ
);
INSERT INTO backup_settings (id) VALUES (1);

CREATE TABLE backup_runs (
    id BIGSERIAL PRIMARY KEY,
    trigger TEXT NOT NULL DEFAULT 'schedule' CHECK (trigger IN ('schedule', 'manual')),
    status TEXT NOT NULL CHECK (status IN ('running', 'success', 'failed')),
    destination TEXT NOT NULL,
    filename TEXT,
    size_bytes BIGINT,
    error TEXT,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ
);

-- Tags and notes
CREATE TABLE tags (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL CHECK (char_length(name) BETWEEN 1 AND 50),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX idx_tags_user_name ON tags (user_id, LOWER(name));

CREATE TABLE article_tags (
    article_id INTEGER NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
    tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY (article_id, tag_id)
);
CREATE INDEX idx_article_tags_tag ON article_tags (tag_id);

CREATE TABLE article_notes (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    article_id INTEGER NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
    body TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, article_id)
);

-- Newsletters
CREATE TABLE newsletter_inboxes (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    imap_host TEXT NOT NULL,
    imap_port INTEGER NOT NULL DEFAULT 993,
    username TEXT NOT NULL,
    password_encrypted TEXT NOT NULL,
    folder TEXT NOT NULL DEFAULT 'INBOX',
    category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
    enabled BOOLEAN NOT NULL DEFAULT true,
    uid_validity BIGINT,
    last_uid BIGINT NOT NULL DEFAULT 0,
    last_checked_at TIMESTAMPTZ,
    last_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX idx_newsletter_inboxes_user ON newsletter_inboxes (user_id);
