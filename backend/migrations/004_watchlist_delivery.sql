CREATE TABLE IF NOT EXISTS watch_subscription (
    symbol TEXT PRIMARY KEY,
    market TEXT NOT NULL DEFAULT 'us',
    raw_entry TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK (status IN ('active', 'cancelled')),
    followed_at TEXT NOT NULL,
    cancelled_at TEXT NULL,
    rev INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS signal_delivery (
    dedup_key TEXT PRIMARY KEY,
    plan_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    stance_sign INTEGER NOT NULL,
    content_ver TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued', 'sent', 'skipped', 'cancelled')),
    skip_reason TEXT NOT NULL DEFAULT '',
    followed_at TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_signal_delivery_status_sym ON signal_delivery(status, symbol);
CREATE INDEX IF NOT EXISTS idx_signal_delivery_plan ON signal_delivery(plan_id);
