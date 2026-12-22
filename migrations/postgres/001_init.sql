-- ENCREAZE PostgreSQL Schema v1 (t250u)
-- Production-grade partitioned relational schema for horizontal scaling.
-- Strictly noncustodial: stores public addresses, AES-256-GCM encrypted metadata envelopes,
-- node telemetry, testnet transaction receipts, hash-chained ledger events, and externalized sessions.
-- Never stores plaintext passwords, private keys, or seed phrases.

CREATE TABLE IF NOT EXISTS schema_migrations (
    version    INTEGER PRIMARY KEY,
    name       TEXT NOT NULL DEFAULT '',
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    checksum   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS accounts (
    account_id        TEXT PRIMARY KEY,
    email             TEXT NOT NULL UNIQUE,
    password_hash     TEXT NOT NULL,
    role              TEXT NOT NULL DEFAULT 'user',
    wallets_zpe       JSONB NOT NULL DEFAULT '{}'::jsonb,
    account_addresses JSONB NOT NULL DEFAULT '{}'::jsonb,
    account_keys_zpe  JSONB NOT NULL DEFAULT '{}'::jsonb,
    pw_changed        TIMESTAMPTZ,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE accounts ADD COLUMN IF NOT EXISTS account_addresses JSONB NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE accounts ADD COLUMN IF NOT EXISTS account_keys_zpe  JSONB NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE accounts ADD COLUMN IF NOT EXISTS pw_changed        TIMESTAMPTZ;
CREATE INDEX IF NOT EXISTS ix_accounts_email_lower ON accounts (lower(email));
CREATE INDEX IF NOT EXISTS ix_accounts_role ON accounts (role);

CREATE TABLE IF NOT EXISTS msg_senders (
    sender_address     TEXT PRIMARY KEY,
    chain              TEXT NOT NULL,
    account_id         TEXT,
    verified_signature BOOLEAN NOT NULL DEFAULT FALSE,
    nonce              BIGINT NOT NULL DEFAULT 0,
    last_seen_at       TIMESTAMPTZ,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    metadata_json      JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS ix_msg_senders_account ON msg_senders (account_id);
CREATE INDEX IF NOT EXISTS ix_msg_senders_chain ON msg_senders (chain);
CREATE INDEX IF NOT EXISTS ix_msg_senders_addr_lower ON msg_senders (lower(sender_address));

CREATE TABLE IF NOT EXISTS nodes (
    node_id         TEXT PRIMARY KEY,
    chain           TEXT NOT NULL,
    network         TEXT NOT NULL,
    rpc_url         TEXT NOT NULL,
    status          TEXT,
    block_height    BIGINT,
    latency_ms      DOUBLE PRECISION,
    chain_id        TEXT,
    last_checked_at TIMESTAMPTZ,
    last_error      TEXT
);
CREATE INDEX IF NOT EXISTS ix_nodes_chain_network ON nodes (chain, network);

-- RANGE-partitioned by created_at (monthly partitions)
CREATE TABLE IF NOT EXISTS testnet_transactions (
    tx_id            TEXT NOT NULL,
    account_id       TEXT NOT NULL DEFAULT 'testnet-desk',
    chain            TEXT NOT NULL,
    network          TEXT NOT NULL,
    msg_sender       TEXT,
    recipient        TEXT,
    asset            TEXT,
    amount           TEXT,
    tx_hash          TEXT,
    explorer_url     TEXT,
    status           TEXT NOT NULL,
    fee_paid         TEXT,
    block_or_slot    BIGINT,
    quote_id         TEXT,
    kind             TEXT,
    note             TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    raw_receipt_json JSONB,
    PRIMARY KEY (tx_id, created_at)
) PARTITION BY RANGE (created_at);

CREATE INDEX IF NOT EXISTS ix_ttx_account ON testnet_transactions (account_id, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_ttx_chain ON testnet_transactions (chain, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_ttx_sender ON testnet_transactions (msg_sender);
CREATE INDEX IF NOT EXISTS ix_ttx_status ON testnet_transactions (status);
CREATE UNIQUE INDEX IF NOT EXISTS ux_ttx_chain_hash_created
    ON testnet_transactions (chain, tx_hash, created_at)
    WHERE tx_hash IS NOT NULL;

CREATE TABLE IF NOT EXISTS testnet_transactions_default
    PARTITION OF testnet_transactions DEFAULT;

-- RANGE-partitioned by created_at (monthly partitions)
CREATE TABLE IF NOT EXISTS ledger_events (
    event_id     TEXT NOT NULL,
    account_id   TEXT NOT NULL,
    msg_sender   TEXT,
    ledger       TEXT NOT NULL DEFAULT 'paper',
    seq          BIGINT,
    prev_hash    TEXT,
    entry_hash   TEXT NOT NULL,
    event_type   TEXT,
    payload_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (event_id, created_at)
) PARTITION BY RANGE (created_at);

CREATE INDEX IF NOT EXISTS ix_le_account ON ledger_events (account_id, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_le_sender ON ledger_events (msg_sender);
CREATE UNIQUE INDEX IF NOT EXISTS ux_le_acct_ledger_hash_created
    ON ledger_events (account_id, ledger, entry_hash, created_at);

CREATE TABLE IF NOT EXISTS ledger_events_default
    PARTITION OF ledger_events DEFAULT;

-- Externalized sessions table (stateless multi-worker / Redis-swappable interface)
CREATE TABLE IF NOT EXISTS sessions (
    session_id_hash TEXT PRIMARY KEY,
    account_id      TEXT NOT NULL,
    email           TEXT NOT NULL,
    expires_at      TIMESTAMPTZ NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_sessions_account ON sessions (account_id);
CREATE INDEX IF NOT EXISTS ix_sessions_expires ON sessions (expires_at);

-- Safe monthly partition helper (whitelisted parent tables only)
CREATE OR REPLACE FUNCTION encreaze_ensure_monthly_partition(
    p_parent TEXT,
    p_year   INT,
    p_month  INT
) RETURNS TEXT
LANGUAGE plpgsql
AS $$
DECLARE
    v_start TIMESTAMPTZ;
    v_end   TIMESTAMPTZ;
    v_part  TEXT;
BEGIN
    IF p_parent NOT IN ('testnet_transactions', 'ledger_events') THEN
        RAISE EXCEPTION 'unsupported partitioned table: %', p_parent;
    END IF;
    IF p_year < 2020 OR p_year > 2100 OR p_month < 1 OR p_month > 12 THEN
        RAISE EXCEPTION 'invalid partition year/month: %-%', p_year, p_month;
    END IF;

    v_start := make_timestamptz(p_year, p_month, 1, 0, 0, 0, 'UTC');
    v_end   := v_start + INTERVAL '1 month';
    v_part  := format('%s_y%04sm%02s', p_parent, p_year, p_month);

    EXECUTE format(
        'CREATE TABLE IF NOT EXISTS %I PARTITION OF %I FOR VALUES FROM (%L) TO (%L)',
        v_part, p_parent, v_start, v_end
    );
    RETURN v_part;
END;
$$;

-- Multi-tier IPFS + DB content-addressed snapshot mirror (t255u / t256u, no SPOF)
CREATE TABLE IF NOT EXISTS ipfs_snapshots (
    cid            TEXT PRIMARY KEY,
    snapshot_type  TEXT NOT NULL,
    account_id     TEXT NOT NULL,
    encrypted      BOOLEAN NOT NULL DEFAULT FALSE,
    sha256         TEXT NOT NULL,
    size_bytes     BIGINT NOT NULL,
    tiers_json     JSONB NOT NULL DEFAULT '[]'::jsonb,
    payload_mirror TEXT NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_ipfs_account ON ipfs_snapshots (account_id);
CREATE INDEX IF NOT EXISTS ix_ipfs_type ON ipfs_snapshots (snapshot_type);
CREATE INDEX IF NOT EXISTS ix_ipfs_created ON ipfs_snapshots (created_at DESC);
