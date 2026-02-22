-- Polymarket Insider Trading Detection — Supabase (PostgreSQL) Schema
-- Run this once in the Supabase SQL Editor before using the system.

-- ─── markets ───────────────────────────────────────────────────────────────────
-- Populated from Polymarket Gamma API.
-- One row per market (binary outcome question).
CREATE TABLE IF NOT EXISTS markets (
    condition_id    TEXT PRIMARY KEY,       -- 0x-prefixed hex conditionId
    question        TEXT NOT NULL,
    slug            TEXT,
    end_date        BIGINT,                 -- Unix timestamp of market resolution
    liquidity_usd   DOUBLE PRECISION DEFAULT 0,
    num_traders     INTEGER DEFAULT 0,
    is_resolved     BOOLEAN DEFAULT FALSE,
    created_at      BIGINT,                 -- Unix timestamp
    updated_at      BIGINT
);

-- ─── market_tokens ─────────────────────────────────────────────────────────────
-- Maps each ERC1155 position/token ID to its parent market.
-- Each binary market has exactly 2 token IDs (Yes, No).
CREATE TABLE IF NOT EXISTS market_tokens (
    token_id        TEXT PRIMARY KEY,       -- ERC1155 position ID as decimal string
    condition_id    TEXT NOT NULL REFERENCES markets(condition_id),
    outcome         TEXT,                   -- "Yes" or "No"
    outcome_index   INTEGER                 -- 0 or 1
);

CREATE INDEX IF NOT EXISTS idx_market_tokens_condition ON market_tokens(condition_id);

-- ─── trades ────────────────────────────────────────────────────────────────────
-- One row per OrderFilled fill.
-- Sources:
--   • Historical: Polymarket subgraph (Goldsky) — block_number/log_index/exchange_address
--     are unavailable from the subgraph and default to 0 / ''.
--   • Live: Alchemy WebSocket eth_subscribe — all fields populated.
-- Deduplication via UNIQUE(tx_hash, order_hash) which works for both sources.
CREATE TABLE IF NOT EXISTS trades (
    id               BIGSERIAL PRIMARY KEY,
    tx_hash          TEXT NOT NULL,
    log_index        INTEGER NOT NULL DEFAULT 0,     -- 0 for subgraph-sourced rows
    block_number     BIGINT  NOT NULL DEFAULT 0,     -- 0 for subgraph-sourced rows
    block_timestamp  BIGINT  NOT NULL,               -- Unix timestamp (always present)
    exchange_address TEXT    NOT NULL DEFAULT '',    -- '' for subgraph-sourced rows
    order_hash       TEXT    NOT NULL,
    maker            TEXT    NOT NULL,               -- checksummed address
    taker            TEXT    NOT NULL,               -- checksummed address
    maker_asset_id   TEXT    NOT NULL,               -- uint256 decimal string; "0" = USDC
    taker_asset_id   TEXT    NOT NULL,
    making_amount    TEXT    NOT NULL,               -- uint256 decimal string (6 decimals USDC)
    taking_amount    TEXT    NOT NULL,
    fee              TEXT    NOT NULL,
    is_buy           BOOLEAN,                        -- TRUE = maker buying tokens
    usdc_amount      TEXT,                           -- USDC leg (raw uint256 string)
    token_amount     TEXT,                           -- Token leg (raw uint256 string)
    condition_id     TEXT    REFERENCES markets(condition_id),
    market_slug      TEXT,
    UNIQUE(tx_hash, order_hash)
);

CREATE INDEX IF NOT EXISTS idx_trades_maker       ON trades(maker);
CREATE INDEX IF NOT EXISTS idx_trades_taker       ON trades(taker);
CREATE INDEX IF NOT EXISTS idx_trades_block       ON trades(block_number);
CREATE INDEX IF NOT EXISTS idx_trades_condition   ON trades(condition_id);
CREATE INDEX IF NOT EXISTS idx_trades_timestamp   ON trades(block_timestamp);

-- ─── wallet_deposits ───────────────────────────────────────────────────────────
-- One row per wallet: only the FIRST USDC.e Transfer to that wallet ever.
-- Upserting keeps the earliest known deposit (logic enforced in application layer).
CREATE TABLE IF NOT EXISTS wallet_deposits (
    wallet_address          TEXT PRIMARY KEY,
    first_deposit_tx        TEXT NOT NULL,
    first_deposit_block     BIGINT NOT NULL,
    first_deposit_timestamp BIGINT NOT NULL,    -- Unix timestamp
    deposit_amount          TEXT NOT NULL        -- Raw uint256 string (6 decimals)
);

CREATE INDEX IF NOT EXISTS idx_deposits_timestamp ON wallet_deposits(first_deposit_timestamp);

-- ─── insider_scores ────────────────────────────────────────────────────────────
-- One row per wallet (upserted on each analysis run — latest score wins).
CREATE TABLE IF NOT EXISTS insider_scores (
    id                  BIGSERIAL,
    wallet_address      TEXT PRIMARY KEY,
    computed_at         BIGINT NOT NULL,        -- Unix timestamp
    total_score         DOUBLE PRECISION NOT NULL,
    wallet_age_score    DOUBLE PRECISION NOT NULL,
    concentration_score DOUBLE PRECISION NOT NULL,
    timing_score        DOUBLE PRECISION NOT NULL,
    size_score          DOUBLE PRECISION NOT NULL,
    manipulability_score DOUBLE PRECISION NOT NULL,
    velocity_score      DOUBLE PRECISION NOT NULL,
    is_flagged          BOOLEAN NOT NULL DEFAULT FALSE,
    num_trades          INTEGER DEFAULT 0,
    num_markets         INTEGER DEFAULT 0,
    first_trade_ts      BIGINT,
    last_trade_ts       BIGINT,
    total_usdc_volume   DOUBLE PRECISION DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_scores_flagged  ON insider_scores(is_flagged, total_score DESC);
CREATE INDEX IF NOT EXISTS idx_scores_computed ON insider_scores(computed_at DESC);

-- ─── indexer_state ─────────────────────────────────────────────────────────────
-- Key/value checkpoint table for resume-on-crash.
-- Keys used:
--   "subgraph_last_id"  -> cursor (id) of last OrderFilledEvent fetched from subgraph
--   "trades_last_block" -> last block processed by live WebSocket / RPC fallback
--   "deposits_last_block" -> last block scanned for Transfer events (legacy)
CREATE TABLE IF NOT EXISTS indexer_state (
    key     TEXT PRIMARY KEY,
    value   TEXT NOT NULL
);

-- ─── Disable RLS for all tables (appropriate for assignment / internal tool) ───
ALTER TABLE markets          DISABLE ROW LEVEL SECURITY;
ALTER TABLE market_tokens    DISABLE ROW LEVEL SECURITY;
ALTER TABLE trades           DISABLE ROW LEVEL SECURITY;
ALTER TABLE wallet_deposits  DISABLE ROW LEVEL SECURITY;
ALTER TABLE insider_scores   DISABLE ROW LEVEL SECURITY;
ALTER TABLE indexer_state    DISABLE ROW LEVEL SECURITY;
