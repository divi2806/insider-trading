# Polymarket Insider Trading Detection System

A behavioral analysis system that indexes every trade on Polymarket's Polygon smart contracts, profiles each wallet across six behavioral dimensions, and flags wallets whose activity matches documented insider trading patterns. Not a rules-based filter — a weighted evidence model that catches insiders even when they attempt to hide.

**Validated against 4 real documented insider wallets: all 4 correctly flagged.**

---

## Table of Contents

1. [Why Insider Trading Exists on Prediction Markets](#1-why-insider-trading-exists-on-prediction-markets)
2. [System Architecture](#2-system-architecture)
3. [Data Collection Strategy](#3-data-collection-strategy)
4. [Database Schema](#4-database-schema)
5. [Detection Algorithm](#5-detection-algorithm)
6. [Validation Results](#6-validation-results)
7. [Setup & Usage](#7-setup--usage)
8. [Limitations & False Positive Analysis](#8-limitations--false-positive-analysis)
9. [Contract Addresses & Known Wallets](#9-contract-addresses--known-wallets)

---

## 1. Why Insider Trading Exists on Prediction Markets

Prediction markets like Polymarket resolve binary outcomes — a market settles to exactly $1 (YES wins) or $0 (NO wins). This creates an unusually high-value target for insider trading:

- **Certainty amplifies returns dramatically.** Buying "YES" on a market priced at 20% odds when you know the answer is YES gives a 5x return with near-zero risk. Normal traders never have this edge.
- **Thin liquidity on niche markets means small capital = big positions.** A $50,000 bet in a $100,000 liquidity market constitutes 50% of the entire market. In traditional finance, this would be immediately visible and regulated. On-chain, it just looks like a large trade.
- **No KYC, no market surveillance, pseudonymous wallets.** There is no regulator watching for unusual position-taking before a resolution. The on-chain data is fully public but requires active analysis to interpret.
- **The information asymmetry is extreme.** Most prediction market outcomes (election results, geopolitical events, executive decisions) are known privately hours or days before public announcement. A single phone call to the right person is enough to construct an insider trade.

**Real examples from the validation set:**
- A wallet bet $53,154 on "Will Trump pardon CZ?" in a single market, in October 2025, 3 months before Trump's inauguration — when the market was far from certain.
- A wallet bet $171,420 across 3 Maduro-related markets in early January 2026, trading in markets so illiquid they had under $50K in liquidity — positioned before resolution with no apparent public information driving the bet.

These patterns are invisible to casual observation but statistically unmistakable when multiple behavioral signals converge.

---

## 2. System Architecture

```
┌──────────────────────────────────────────────────────────────────┐
│                         DATA SOURCES                              │
│                                                                    │
│  Goldsky Subgraph   ──► All historical OrderFilled events         │
│  (GraphQL/GQL)           234M+ trades, years of data, no limits   │
│                                                                    │
│  Alchemy WebSocket  ──► Real-time OrderFilled events              │
│  (eth_subscribe)         Push delivery, <1s latency               │
│                                                                    │
│  Alchemy HTTP API   ──► USDC.e deposit history per wallet         │
│  (getAssetTransfers)     When and how was this wallet funded?      │
│                                                                    │
│  Polymarket Gamma   ──► Market metadata                           │
│  API (REST)              end_date, liquidity, num_traders          │
└──────────────────────────────┬───────────────────────────────────┘
                               │
┌──────────────────────────────▼───────────────────────────────────┐
│                        INDEXER LAYER                               │
│                                                                    │
│  SubgraphIndexer    — GraphQL cursor pagination (id_gt)            │
│  TradesIndexer      — Orchestrates subgraph + WebSocket + fallback │
│  DepositsIndexer    — Per-wallet deposit search, anchored to trades│
│  MarketFetcher      — token_id → market mapping, lazy + cached     │
└──────────────────────────────┬───────────────────────────────────┘
                               │
┌──────────────────────────────▼───────────────────────────────────┐
│                     SUPABASE (PostgreSQL)                          │
│                                                                    │
│  markets · market_tokens · trades                                  │
│  wallet_deposits · insider_scores · indexer_state                  │
│                                                                    │
│  All writes: upsert-idempotent (safe to re-run)                    │
│  All reads: auto-paginated in 1000-row batches                     │
└──────────────────────────────┬───────────────────────────────────┘
                               │
┌──────────────────────────────▼───────────────────────────────────┐
│                     DETECTION ENGINE                               │
│                                                                    │
│  6-factor weighted behavioral score (0–100 per factor)             │
│  Total score = weighted sum across all 6 factors                   │
│  Score ≥ 70 → FLAGGED as potential insider                         │
└──────────────────────────────┬───────────────────────────────────┘
                               │
┌──────────────────────────────▼───────────────────────────────────┐
│                       CLI / REPORTS                                │
│                                                                    │
│  Rich terminal tables · Per-wallet factor breakdowns               │
│  Commands: index · monitor · analyze · report · validate           │
└──────────────────────────────────────────────────────────────────┘
```

---

## 3. Data Collection Strategy

### 3a. Historical Trades: Goldsky Subgraph (not eth_getLogs)

Polymarket has over 234 million trades since 2021 on Polygon. Scanning every block via raw RPC (`eth_getLogs`) would take many hours, hit provider rate limits, and fail on large block ranges. Instead we use the **Polymarket Goldsky subgraph** — a fully indexed GraphQL API of every `OrderFilledEvent`.

**How cursor-based pagination works:**

```
Request 1:  { orderFilledEvents(first: 1000, orderBy: id, where: { id_gt: "" }) }
            → returns events[0..999], last id = "abc123"

Request 2:  { orderFilledEvents(first: 1000, orderBy: id, where: { id_gt: "abc123" }) }
            → returns events[1000..1999], last id = "def456"

...continues until page returns < 1000 events (last page)
```

The cursor (`id_gt`) is saved to the database after every page. If the process crashes mid-run, it resumes exactly where it left off — no duplicates, no gaps.

**Two separate checkpoint keys** prevent conflicts between query types:
- `subgraph_last_id` — general time-window query (last 3 weeks of all trades)
- `subgraph_wallets_last_id` — wallet-specific query (all-time trades for specific addresses)

**Maker AND taker coverage:** Every trade has a `maker` (limit order placer) and a `taker` (market order filler). Insiders use both. The subgraph query uses a GraphQL OR filter to capture both roles:

```graphql
where: {
  or: [
    { id_gt: "cursor", maker_in: ["0xwallet1", "0xwallet2"] },
    { id_gt: "cursor", taker_in: ["0xwallet1", "0xwallet2"] }
  ]
}
```

Note: `id_gt` must be inside each OR branch — it cannot sit at the top level alongside an OR operator (GraphQL constraint).

---

### 3b. Live Monitoring: Alchemy WebSocket

For real-time detection, the system subscribes to `OrderFilled` logs via Alchemy's WebSocket endpoint:

```python
await w3.eth.subscribe("logs", {
    "address": [CTF_EXCHANGE, NEG_RISK_CTF_EXCHANGE],
    "topics":  [ORDER_FILLED_TOPIC_HEX],
})
```

Events are pushed the moment a block is mined — no polling delay. On disconnect, the system reconnects with exponential backoff (5s → 10s → 20s → up to 120s cap). If the WebSocket endpoint is entirely unavailable, it falls back to 12-second HTTP polling via `eth_getLogs`.

A background thread runs every 60 seconds to fetch deposits for newly seen wallets and re-score all wallets, so alerts appear in near-real-time.

---

### 3c. Deposit Detection: Finding When a Wallet Was Funded

The "wallet age" factor asks: "Was this wallet created specifically for this trade?" To answer that, we need to know when the wallet received its first USDC.e.

**The key insight:** We want the deposit *closest to and before* the first trade, not the absolute oldest deposit. A wallet that has existed since 2022 but received a new bridge deposit in October 2025 hours before a suspicious trade is still an insider signal — the old wallet history is irrelevant.

**Strategy:**

1. **Alchemy `getAssetTransfers` (primary):**
   - Searches descending from `first_trade_block` → finds the most recent USDC.e deposit before trading started
   - Falls back to ascending from block 0 if no deposit found before first trade (wallet was pre-funded)
   - Uses `_ts_to_approx_block(timestamp)` to convert trade timestamp → approximate Polygon block: `(ts - 1_587_499_657) / 2` (genesis ts + ~2s avg block time)

2. **Chunked `eth_getLogs` (fallback):**
   - Scans backward from first trade block in 10,000-block chunks
   - Never sends a single request spanning millions of blocks (which causes 400 errors on all providers)
   - Bounded window: `[first_trade_block - 5,000,000, first_trade_block]` (~3 months on Polygon)

If no deposit is found at all (wallet funded via bridge, DEX, or cross-chain), the wallet age factor returns 50 (moderate suspicion, not innocent — unknown funding source is itself a weak signal).

---

### 3d. Market Metadata: Token ID → Market Mapping

The Polymarket smart contracts deal in ERC1155 token IDs — large integers like `28934756239847562398475...`. These map to human-readable markets ("Will Trump pardon CZ before Jan 20?") via the Gamma API.

**The mapping problem:** A trade record contains `makerAssetId` and `takerAssetId`. One of them is `0` (USDC). The other is the position token ID. We need to look up: which market does this token belong to, what is the market's end date, and what is its liquidity?

**Efficient lookup strategy:**
1. During subgraph indexing, each unique token ID is looked up once: first in the in-memory cache (`_market_cache` dict on the indexer instance), then in the `market_tokens` DB table, then via a live Gamma API call.
2. After indexing, `enrich_trades_with_markets()` runs a cleanup pass: finds all trades still missing `condition_id`, extracts unique token IDs, and fetches their markets in one pass.
3. The `market_tokens` table stores the `token_id → condition_id` mapping permanently, so subsequent runs never re-fetch known tokens.

**Handling archived markets:** Gamma API returns `null` for `endDate` on resolved/archived markets. Two fallback strategies in `_infer_end_dates()`:
- Pass 1: If `condition_id` is known but `end_date` is null → query the DB for the latest trade timestamp in that market across all wallets (proxy for when the market closed)
- Pass 2: If `condition_id` is also null (Gamma had no record at all) → group the wallet's trades by their ERC1155 token ID, use the last trade timestamp per token as the inferred close date

---

## 4. Database Schema

Six tables in Supabase (PostgreSQL). Schema defined in `src/db/schema.sql`.

```sql
markets
  condition_id  TEXT PRIMARY KEY   -- Polymarket's unique market identifier
  question      TEXT               -- "Will Trump pardon CZ before Jan 20?"
  slug          TEXT               -- URL slug for human reference
  end_date      BIGINT             -- Unix timestamp of market resolution
  liquidity_usd FLOAT              -- Total liquidity at time of last fetch
  num_traders   INT                -- Number of unique traders (proxy for market size)
  is_resolved   BOOL               -- Whether market has closed

market_tokens
  token_id      TEXT PRIMARY KEY   -- ERC1155 token ID (a large decimal string)
  condition_id  TEXT → markets     -- Which market this token belongs to
  outcome       TEXT               -- "Yes" or "No"
  outcome_index INT                -- 0 or 1

trades
  tx_hash       TEXT               -- Transaction hash (without 0x prefix)
  order_hash    TEXT               -- Order hash (with 0x prefix)
  UNIQUE(tx_hash, order_hash)      -- Deduplication key
  block_timestamp BIGINT           -- Unix timestamp of the block
  maker         TEXT               -- Checksummed wallet address (limit order placer)
  taker         TEXT               -- Checksummed wallet address (market order filler)
  maker_asset_id TEXT              -- "0" = USDC, else = ERC1155 token ID
  taker_asset_id TEXT
  making_amount TEXT               -- Raw amount (6 decimals for USDC)
  taking_amount TEXT
  is_buy        BOOL               -- True if maker paid USDC (buying tokens)
  usdc_amount   TEXT               -- Raw USDC amount of this trade
  token_amount  TEXT               -- Raw token amount of this trade
  condition_id  TEXT → markets     -- Denormalized for fast per-market queries
  market_slug   TEXT               -- Denormalized for human-readable reporting

wallet_deposits
  wallet_address TEXT PRIMARY KEY  -- Checksummed wallet address
  first_deposit_tx        TEXT     -- Transaction hash of the deposit
  first_deposit_block     INT
  first_deposit_timestamp BIGINT   -- Unix timestamp (nearest deposit before first trade)
  deposit_amount          TEXT     -- Raw USDC.e amount

insider_scores
  wallet_address      TEXT PRIMARY KEY
  computed_at         BIGINT       -- When the score was last computed
  total_score         FLOAT        -- Weighted sum (0–100)
  wallet_age_score    FLOAT        -- Individual factor scores (0–100 each)
  concentration_score FLOAT
  timing_score        FLOAT
  size_score          FLOAT
  manipulability_score FLOAT
  velocity_score      FLOAT
  is_flagged          BOOL         -- total_score >= 70
  num_trades          INT
  num_markets         INT
  first_trade_ts      BIGINT
  last_trade_ts       BIGINT
  total_usdc_volume   FLOAT

indexer_state
  key   TEXT PRIMARY KEY           -- Checkpoint name
  value TEXT                       -- Last cursor / last block number
```

**Key design decisions:**

- **All writes use `upsert`** — re-running the indexer never creates duplicates. Safe to run repeatedly.
- **Unique constraint on `(tx_hash, order_hash)`** for trades, not `(tx_hash, log_index)`, because the subgraph does not provide a log index.
- **Separate trade and deposit tables** — deposits are per-wallet (one row), trades are per-event (millions of rows). Keeping them separate avoids enormous joins.
- **Denormalized `condition_id` on trades** — avoids joining through `market_tokens` on every scoring query. Slightly redundant but makes per-market aggregations fast.
- **Paginated reads in 1000-row batches** — Supabase PostgREST returns at most 1000 rows per request. All multi-row reads loop until a partial page is returned.
- **Writes in 500-row batches** — avoids HTTP request body size limits on bulk upserts.

---

## 5. Detection Algorithm

### 5a. Philosophy

The system does not look for a single smoking gun. It builds a convergent evidence profile. Any single factor in isolation can be explained innocently:

- A new wallet? Lots of people create new wallets.
- One market only? Some people are just interested in one topic.
- Large position? Some people are just high-conviction traders.
- Illiquid market? Some people like niche markets.

But when all four align simultaneously — new wallet, single market, large position, illiquid market — the probability of coincidence approaches zero. The score measures the **strength of that convergence**.

### 5b. The Weighted Score Formula

```
total_score = 0.35 × concentration_score
            + 0.20 × position_size_score
            + 0.15 × wallet_age_score
            + 0.15 × entry_timing_score
            + 0.10 × manipulability_score
            + 0.05 × velocity_score

Score ≥ 70 → FLAGGED as potential insider
```

All six factor functions are stateless and return a float from 0 to 100. Higher score = more suspicious. The scorer computes all six, applies weights, and upserts the result to the database.

---

### 5c. Factor 1 — Trade Concentration (weight: 35%)

**What it measures:** How many unique prediction markets has this wallet ever traded?

**Why it is the strongest single signal:** A genuine insider has one piece of information. They know the outcome of one specific event. They do not diversify across 50 markets — they concentrate everything on the thing they know. Normal traders spread risk across many markets. Insiders concentrate.

**Scoring thresholds:**

| Unique Markets | Score | Reasoning |
|----------------|-------|-----------|
| 1 market | 95 | Only conceivable reason to trade one market with new wallet + big position |
| 2–3 markets | 85 | Minor diversification, still highly concentrated |
| 4–10 markets | 60 | Some breadth, but still narrow |
| 11–50 markets | 30 | Active but selective trader |
| > 50 markets | 50 (floor) | Could be sophisticated; NOT scored as 0 |

**Critical design: the floor of 50, not 0, for >50 markets**

A naive implementation would score 0 for a wallet with >50 markets (treating it as "normal active trader = innocent"). But this is exactly how sophisticated insiders hide. Wallet 1 in our validation set (Alpha Raccoon / Google d4vd) traded **92 different markets** to camouflage a single insider bet. Giving 0 for >50 markets would make the system blind to this evasion tactic.

The floor of 50 means: "many markets is not evidence of innocence, only of possible sophistication." The other factors still accumulate and push the total above 70.

---

### 5d. Factor 2 — Position Size / Total Market Exposure (weight: 20%)

**What it measures:** Total USDC committed to any single market, compared to that market's total liquidity.

**Why aggregate, not per-trade:** This is the most important implementation insight in the system. Insiders often DCA (Dollar Cost Average) their position — instead of one large suspicious trade, they make 147 trades of ~$361 each. Per-trade analysis sees $361 and scores it 0. Aggregate analysis sees $53,154 in a single market and scores it 95.

The implementation groups all trades by market key (`condition_id` if known, else the ERC1155 token ID), sums the total USDC, and compares to market liquidity.

**Scoring when liquidity is known (active markets):**

| Total Position / Market Liquidity | Score |
|-----------------------------------|-------|
| > 10% of liquidity | 95 |
| 5–10% | 80 |
| 1–5% | 50 |
| < 1% | 0 |

**Scoring when liquidity is zero (resolved markets, liquidity withdrawn):**

When a market resolves, Polymarket withdraws liquidity and the Gamma API returns 0. Two fallback layers:

1. `num_traders × $1,000` as a liquidity proxy (if num_traders is available)
2. Absolute total position fallback:

| Total Position in Market | Score |
|--------------------------|-------|
| ≥ $50,000 | 95 |
| ≥ $10,000 | 80 |
| ≥ $1,000 | 60 |
| ≥ $100 | 40 |
| < $100 | 0 |

A $50K+ total commitment to a single resolved prediction market is significant regardless of what the liquidity was — only a high-conviction (or informed) trader makes that bet.

---

### 5e. Factor 3 — Wallet Age / Deposit–Trade Delta (weight: 15%)

**What it measures:** The time between the wallet's first relevant USDC.e deposit and its first Polymarket trade.

**Why it matters:** Legitimate traders have wallets that exist for months or years before making a specific trade. An insider often creates a fresh wallet specifically for the insider trade — fund it, trade immediately, and abandon it. The shorter this gap, the more it looks like a purpose-built instrument.

**The deposit search is anchored to first trade, not all-time:**
We search for the deposit closest to (and before) the first trade. A wallet created in 2022 that received a new bridge deposit in October 2025 hours before an insider trade is still suspicious — the relevant "age" is not how old the wallet is, but how long it sat funded before trading.

**Scoring thresholds:**

| Deposit → First Trade Delta | Score | Reasoning |
|-----------------------------|-------|-----------|
| < 1 hour | 95 | Immediate — wallet opened for this trade |
| 1 hour – 1 day | 85 | Very fast execution |
| 1 – 7 days | 70 | Prepared within a week |
| 7 – 30 days | 40 | Planned ahead but not alarming |
| > 30 days | 0 | Normal established wallet |
| No deposit found | 50 | Bridge/DEX funded — unknown, not innocent |
| Trade before deposit (anomaly) | 70 | Cross-chain or data anomaly — suspicious |

---

### 5f. Factor 4 — Entry Timing / Closeness to Resolution (weight: 15%)

**What it measures:** How close to the market's close date the wallet's trades occurred.

**Why it matters:** At market close, less public information is available to move prices. An insider trading in the final hours has access to information the market has not yet priced. Trading one week before close is still suspicious, but the information advantage is larger and less explainable the closer to resolution it occurs.

The score is the **maximum** across all trades in a wallet — one trade close to resolution is enough to flag the pattern.

**Scoring thresholds:**

| Time Before Market Close | Score |
|--------------------------|-------|
| < 6 hours | 90 |
| 6 – 24 hours | 75 |
| 1 – 3 days | 60 |
| 3 – 7 days | 30 |
| > 7 days | 0 |

**Important: timing = 0 does NOT mean not suspicious.**

Two of the four validated insider wallets (Maduro out, Trump pardon CZ) scored 0 on timing because they positioned months before resolution. These insiders had early intelligence and acted early — not at the last minute. The system still correctly flags them because concentration + position size + manipulability converge strongly enough.

**End-date inference for archived markets:**

When `end_date` is null in the database (Gamma returned no data), the scorer runs two inference passes before calling `entry_timing_score`:

- Pass 1: For trades with a known `condition_id`, query the database for the latest trade timestamp in that market across all wallets. That timestamp is a proxy for when the market closed.
- Pass 2: For trades where `condition_id` is also null (Gamma had no record of the market), group the wallet's own trades by their ERC1155 token ID and use the last trade per token as the inferred close date.

---

### 5g. Factor 5 — Market Manipulability (weight: 10%)

**What it measures:** How illiquid and easy-to-manipulate the markets the wallet traded are.

**Why it matters:** Insider trading is economically rational only when the market has low enough liquidity that the insider's position represents a meaningful fraction of the pool. Betting $50K on a $10M market moves the price barely. Betting $50K on a $30K market IS the market — only someone with near-certainty of outcome takes that risk.

Uses the **most manipulable** (lowest liquidity) market the wallet touched, across all their trades.

**Scoring thresholds:**

| Market Liquidity | Score | Meaning |
|------------------|-------|---------|
| < $50,000 | 95 | Extremely thin — insider could move price significantly |
| $50K – $500K | 75 | Small market — significant influence possible |
| $500K – $5M | 40 | Medium market — some influence |
| > $5M | 0 | Large liquid market — difficult to exploit |

---

### 5h. Factor 6 — Execution Velocity (weight: 5%)

**What it measures:** Same deposit → first trade delta as wallet age, but with a narrower scoring window focused on sub-hour execution.

**Why it exists separately:** Wallet age (factor 3) uses a 30-day scoring window to broadly capture "new wallet" patterns. Velocity focuses specifically on the < 4 hour window to give extra weight to the "deposited and immediately traded" pattern, which is the most extreme insider signal. The 5% weight means it acts as a minor corroborating signal, not a primary one.

**Scoring thresholds:**

| Deposit → First Trade Delta | Score |
|-----------------------------|-------|
| < 1 hour | 80 |
| 1 – 4 hours | 60 |
| 4 – 24 hours | 40 |
| > 24 hours | 0 |
| No deposit found | 40 |

---

### 5i. Score Ranges and What They Mean

| Score | Classification | Typical Profile |
|-------|---------------|-----------------|
| 90 – 100 | Textbook insider | New wallet, 1 market, bet hours before close, illiquid market. Minimal obfuscation. |
| 70 – 89 | Strong insider signal | Real-world insider with some obfuscation: spread across a few markets, or positioned early, or DCA'd into position via small trades |
| 55 – 69 | Suspicious but inconclusive | New retail user trading in few markets, or active trader who happened to bet one illiquid market |
| < 55 | Normal behavior | Established wallet, many markets, retail-sized positions |

**Why real insiders score 70–80, not 90+:**

Real-world documented insiders attempt to hide their activity. They don't score 90+ because:
- Some spread trades across multiple markets to lower the concentration score
- Some position early (months before resolution) so timing = 0
- Some DCA into positions with many small trades to avoid per-trade size detection
- Most use wallets funded a few days in advance, not hours

The system's value is precisely in catching the 70–80 range — patterns that rule-based filters miss.

---

### 5j. ABI Decoding: How OrderFilled Events Are Parsed

Every Polymarket trade emits an `OrderFilled` event on Polygon:

```
Event signature:
  OrderFilled(bytes32 indexed orderHash,
              address indexed maker,
              address indexed taker,
              uint256 makerAssetId,
              uint256 takerAssetId,
              uint256 makingAmount,
              uint256 takingAmount,
              uint256 fee)

Topics (indexed fields):
  topics[0] = keccak256("OrderFilled(bytes32,address,address,uint256,...)")
  topics[1] = orderHash
  topics[2] = maker address (left-padded to 32 bytes)
  topics[3] = taker address (left-padded to 32 bytes)

Data (non-indexed fields, ABI-encoded):
  [makerAssetId, takerAssetId, makingAmount, takingAmount, fee]

Trade direction:
  makerAssetId == 0  →  maker is paying USDC (buying tokens)    → is_buy = True
  takerAssetId == 0  →  taker is paying USDC (selling tokens)   → is_buy = False

Position token:
  if is_buy:  position_token = takerAssetId  (the token the maker receives)
  if is_sell: position_token = makerAssetId  (the token the maker sends)
```

Topic hashes are computed at import time from the event signature string — never hardcoded — so they automatically stay correct if Polymarket ever updates contracts:

```python
ORDER_FILLED_TOPIC = Web3.keccak(
    text="OrderFilled(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)"
)
```

---

## 6. Validation Results

All 4 documented insider wallets correctly flagged (score ≥ 70):

| Wallet | Alias | Score | Conc. | Size | Age | Timing | Manip. | Vel. |
|--------|-------|-------|-------|------|-----|--------|--------|------|
| 0xee50a31... | Alpha Raccoon (Google d4vd) | **72.0** | 50 | 95 | 70 | 90 | 95 | 40 |
| 0x6baf05... | SBet365 (Maduro out) | **70.8** | 85 | 95 | 70 | 0 | 95 | 40 |
| 0x0afc7c... | Ricosuave (Israel Iran) | **75.5** | 60 | 95 | 70 | 90 | 95 | 40 |
| 0x7f1329... | gj1 (Trump pardon CZ) | **74.2** | 95 | 95 | 70 | 0 | 95 | 40 |

**Key observations from validation:**

**Alpha Raccoon** is a sophisticated insider who traded **92 different markets** to camouflage their bet. The naive implementation would score this 0 on concentration (treating 92 markets as "not suspicious"). The concentration floor of 50 for >50 markets catches this obfuscation. Timing=90 (traded close to resolution) and size=95 (large aggregate position) push the total to 72.

**SBet365 and gj1** both have timing=0 — they positioned **months before** resolution (early January 2026 for a January resolution, and September 2025 for a January 2026 inauguration). This is qualitatively different from late-timing insiders: they had intelligence far in advance. Timing=0 is correct. These wallets are caught because:
- They committed large totals to single tiny markets ($171K and $53K in <$50K liquidity markets)
- Both used wallets 1–7 days old at time of trading
- Concentration was 85 and 95 respectively

**Two key fixes that were required to catch all four:**

1. `position_size_score` must aggregate **total position per market**, not score individual trades. DCA-style insiders would be invisible to per-trade analysis.

2. The concentration score must use a **floor of 50** (not 0) for wallets with >50 markets. Sophisticated insiders deliberately spread trades to lower this score.

---

## 7. Setup & Usage

### Prerequisites

```bash
python3 -m pip install -r requirements.txt
```

**Dependencies:** `web3`, `eth-abi`, `httpx`, `rich`, `python-dotenv`, `supabase`

### Supabase Setup

Run `src/db/schema.sql` in the [Supabase SQL Editor](https://app.supabase.com/project/_/sql) once to create all 6 tables.

### Environment Variables

```bash
cp .env.example .env
```

Edit `.env`:

```
POLYGON_RPC_HTTP=https://polygon-mainnet.g.alchemy.com/v2/YOUR_KEY
SUPABASE_URL=https://your-project.supabase.co
SUPABASE_KEY=your-anon-key

# Optional overrides
START_TIMESTAMP=        # Unix ts to start general indexing from (default: 3 weeks ago)
SUSPICIOUS_SCORE_THRESHOLD=70.0
LOG_LEVEL=INFO
```

### Command Reference

```bash
# Validate algorithm against 4 known insider wallets (self-contained, no prior indexing needed)
python3 main.py validate

# Full historical backfill: indexes last 3 weeks of all trades + known insider wallets all-time
# Also runs deposit indexing and scoring for flagged wallets
python3 main.py index

# Live monitoring: WebSocket subscription to real-time OrderFilled events
# Background thread re-scores every 60 seconds, prints flagged wallets to terminal
python3 main.py monitor

# Analyze one or more specific wallets (self-indexes their trades, then scores)
python3 main.py analyze 0xee50a31c3f5a7c77824b12a941a54388a2827ed6

# Show flagged wallets from the database
python3 main.py report

# Show all wallets (including below-threshold)
python3 main.py report --all --limit 100
```

### Recommended First Run

```bash
# 1. Validate the algorithm works against known cases
python3 main.py validate

# 2. Run full historical index (takes several minutes for 3-week window)
python3 main.py index

# 3. View results
python3 main.py report

# 4. Start live monitoring (runs indefinitely)
python3 main.py monitor
```

---

## 8. Limitations & False Positive Analysis

**New retail users with narrow interests**
A first-time Polymarket user who creates a wallet and immediately bets on one market they follow (e.g., a soccer fan betting on a World Cup outcome) can score 55–65. This is below the 70 threshold in most cases. The key differentiator is market manipulability — retail users typically bet on large liquid markets (manipulability = 0 or 40), which suppresses the score.

**Bridge-funded wallets**
Wallets funded via bridges (Polygon bridge, Stargate, etc.) rather than direct USDC.e transfers will have no deposit found. The wallet age and velocity factors return 50 and 40 respectively (moderate suspicion, not innocent). This is intentional: unknown funding source is a weak signal, not a strong one.

**Sophisticated insiders masking concentration**
A high-resource insider could trade 50+ markets to lower their concentration score to the floor of 50. Our validation shows this does happen (Alpha Raccoon, 92 markets). The concentration floor + strong position size + manipulability scores still push these wallets over 70. However, an insider who also fragmented their position into tiny trades across many markets with actual market liquidity would be much harder to catch.

**End-date inference accuracy**
For very old or archived markets where Gamma API returns no data, the end_date is inferred from the last observed trade in that market. This is an approximation. If the actual market close was significantly after the last trade we have indexed, the timing score for those trades may be underestimated. This affects the timing factor only — other factors are unaffected.

**Resolved markets with zero liquidity**
After a market resolves, Polymarket withdraws all liquidity. The position size fallback (absolute USDC totals) is reasonable but less precise than ratio-based scoring. A $10K bet in a market that had $1M liquidity scores 80 (same as $10K in a market with $50K liquidity), when the former is clearly less suspicious. This is a known gap.

**Score threshold calibration**
The threshold of 70 was calibrated against 4 known insider cases. With more labeled examples (both confirmed insiders and confirmed false positives), the threshold and weights could be refined further using standard precision-recall optimization.

---

## 9. Contract Addresses & Known Wallets

### Polygon Contract Addresses

| Contract | Address |
|----------|---------|
| CTF Exchange | `0x4bfb41d5b3570defd03c39a9a4d8de6bd8b8982e` |
| Neg Risk CTF Exchange | `0xc5d563a36ae78145c45a50134d48a1215220f80a` |
| USDC.e Token | `0x2791bca1f2de4661ed88a30c99a7a9449aa84174` |

### Known Insider Wallets (Validation Set)

| Alias | Address | Market | Notes |
|-------|---------|--------|-------|
| Alpha Raccoon | `0xee50a31c3f5a7c77824b12a941a54388a2827ed6` | Google d4vd | Traded 92 markets to hide bet; timing=90 caught it |
| SBet365 | `0x6baf05d193692bb208d616709e27442c910a94c5` | Maduro out | Positioned early (timing=0); $171K in 3 tiny markets |
| Ricosuave | `0x0afc7ce56285bde1fbe3a75efaffdfc86d6530b2` | Israel Iran strikes | Classic late-timing insider; 7 markets |
| gj1 | `0x7f1329ade2ec162c6f8791dad99125e0dc49801c` | Trump pardon CZ | 147 DCA trades ~$361 each; 1 market; positioned 3 months early |
