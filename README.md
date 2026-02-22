# Polymarket Insider Trading Detection System

A system to detect insider trading on Polymarket by indexing Polygon blockchain events and running a multi-factor behavioral scoring algorithm.

## System Architecture

```
┌─────────────────────────────────────────────────────────────┐
│                  DATA SOURCES                                │
│  Polygon RPC (Alchemy) ──► OrderFilled Events               │
│  Polygon RPC (Alchemy) ──► USDC.e Transfer Events           │
│  Polymarket Gamma API  ──► Market Metadata                   │
└──────────────────────────────┬──────────────────────────────┘
                               │
┌──────────────────────────────▼──────────────────────────────┐
│                  INDEXER LAYER                               │
│  trades_indexer.py  ── eth_getLogs (OrderFilled, chunked)   │
│  deposits_indexer.py── eth_getLogs (Transfer, per-wallet)   │
│  market_fetcher.py  ── Gamma API pagination + token lookup  │
└──────────────────────────────┬──────────────────────────────┘
                               │
┌──────────────────────────────▼──────────────────────────────┐
│                  SUPABASE (PostgreSQL)                       │
│  markets · market_tokens · trades                           │
│  wallet_deposits · insider_scores · indexer_state           │
└──────────────────────────────┬──────────────────────────────┘
                               │
┌──────────────────────────────▼──────────────────────────────┐
│                  DETECTION ALGORITHM                         │
│  6-factor weighted score (0–100)                            │
│  Threshold ≥ 70 → FLAGGED as potential insider              │
└──────────────────────────────┬──────────────────────────────┘
                               │
┌──────────────────────────────▼──────────────────────────────┐
│                  CLI / REPORTS                               │
│  Rich terminal tables · Per-wallet detail views             │
└─────────────────────────────────────────────────────────────┘
```

## Detection Algorithm

The insider score is a weighted sum of 6 behavioral factors:

| Factor | Weight | Signal |
|--------|--------|--------|
| Wallet Age | 25% | Time between first USDC.e deposit and first trade |
| Trade Concentration | 25% | How few unique markets the wallet trades |
| Entry Timing | 20% | How close to market resolution trades are placed |
| Position Size | 15% | Trade size relative to market liquidity |
| Market Manipulability | 10% | How illiquid/manipulable the traded markets are |
| Execution Velocity | 5% | Speed of first trade after initial deposit |

**Score ≥ 70 → Flagged as potential insider**

## Setup

### 1. Prerequisites

```bash
python3 -m pip install -r requirements.txt
```

### 2. Supabase Setup

Run `src/db/schema.sql` in the [Supabase SQL Editor](https://app.supabase.com/project/_/sql) to create the tables.

### 3. Environment

```bash
cp .env.example .env
# Edit .env with your Alchemy RPC URL and Supabase credentials
```

### 4. Index Historical Data

```bash
# Full historical backfill (last 4 months by default, ~60M blocks)
python main.py index

# Or specify a custom start block (e.g., last month only)
python main.py index --start-block 66000000
```

### 5. Analyze Wallets

```bash
# Validate against 4 known insider wallets
python main.py validate

# Analyze specific wallets
python main.py analyze 0xee50a31c3f5a7c77824b12a941a54388a2827ed6

# Show all flagged wallets from database
python main.py report

# Show all wallets (including non-flagged)
python main.py report --all --limit 100
```

### 6. Live Monitoring

```bash
python main.py monitor [--interval 12]
```

## Contract Addresses (Polygon)

| Contract | Address |
|----------|---------|
| CTF Exchange | `0x4bfb41d5b3570defd03c39a9a4d8de6bd8b8982e` |
| Neg Risk CTF Exchange | `0xc5d563a36ae78145c45a50134d48a1215220f80a` |
| USDC.e Token | `0x2791bca1f2de4661ed88a30c99a7a9449aa84174` |

## Known Insider Wallets (for Validation)

| Alias | Address | Case |
|-------|---------|------|
| Alpha Raccoon | `0xee50a31c3f5a7c77824b12a941a54388a2827ed6` | Google d4vd market |
| SBet365 | `0x6baf05d193692bb208d616709e27442c910a94c5` | Maduro out |
| Ricosuave | `0x0afc7ce56285bde1fbe3a75efaffdfc86d6530b2` | Israel Iran strikes |
| gj1 | `0x7f1329ade2ec162c6f8791dad99125e0dc49801c` | Trump pardon CZ |

## Key Implementation Details

### Indexing Strategy
- **Historical**: `eth_getLogs` with 2000-block chunks, auto-resizes on RPC errors, checkpointed per chunk
- **USDC.e Deposits**: Per-wallet targeted query using `topics[2]` (the `to` address) filter
- **Live**: 12-second polling loop with background scoring every 60s

### Event Decoding
```
OrderFilled topics:
  [0] = keccak256("OrderFilled(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)")
  [1] = orderHash (bytes32)
  [2] = maker (address, left-padded)
  [3] = taker (address, left-padded)
  data = ABI-encoded [makerAssetId, takerAssetId, makingAmount, takingAmount, fee]

Trade direction: makerAssetId == 0 → maker is buying tokens (spending USDC)
```

### Market Resolution
- `token_id → condition_id` mapping via Gamma API `?clob_token_ids=<id>` endpoint
- Cached in `market_tokens` table for O(1) lookups after initial fetch
