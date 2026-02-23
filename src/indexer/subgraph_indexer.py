"""
Historical trade indexing via Polymarket's orderbook subgraph (hosted on Goldsky).

Why subgraph instead of eth_getLogs:
  - No block-range limits (fetches years of data without RPC errors)
  - Cursor-based pagination — reliable, resumable, fast (~1000 trades/request)
  - Already indexed: 234M+ trades, $54B+ volume
  - Minutes instead of hours for full historical backfill

Endpoint:
  https://api.goldsky.com/api/public/project_cl6mb8i9h0003e201j6li0diw/
    subgraphs/orderbook-subgraph/0.0.1/gn

Entity: OrderFilledEvent {
    id                  # transactionHash_orderHash (unique cursor)
    transactionHash     # 0x-prefixed Bytes
    timestamp           # BigInt (Unix seconds)
    orderHash           # 0x-prefixed Bytes32
    maker               # address string
    taker               # address string
    makerAssetId        # BigInt string; "0" = USDC collateral
    takerAssetId        # BigInt string
    makerAmountFilled   # BigInt string (6-decimal USDC or shares)
    takerAmountFilled   # BigInt string
    fee                 # BigInt string
}
"""
import logging
import time
from typing import Optional

import httpx
from web3 import Web3

import config
from src.db.database import Database

logger = logging.getLogger(__name__)


class SubgraphIndexer:
    """
    Fetches OrderFilledEvent records from the Polymarket Goldsky subgraph
    and stores them in the local database.

    Uses cursor-based pagination (id_gt) so it can resume after a crash
    without re-fetching already-processed records.
    """

    ENDPOINT         = config.SUBGRAPH_ENDPOINT
    PAGE_SIZE        = config.SUBGRAPH_PAGE_SIZE
    STATE_KEY        = "subgraph_last_id"          # general time-window checkpoint
    WALLETS_STATE_KEY = "subgraph_wallets_last_id" # wallet-specific checkpoint

    def __init__(self, db: Database, market_fetcher=None):
        self.db = db
        self.market_fetcher = market_fetcher
        self._market_cache: dict[str, object] = {}  # token_id → market dict (or None sentinel)

    # ─── Public API ────────────────────────────────────────────────────────────

    def index_historical(self, wallets: list[str] = None) -> int:
        """
        Fetch OrderFilledEvents from the subgraph.

        If `wallets` is provided, fetches ONLY trades by those addresses (no time limit).
        Otherwise fetches all trades since config.START_TIMESTAMP.

        Pagination: cursor-based (id_gt) — safe for 100M+ records.
        Checkpoint: saved after every page so crashes are recoverable.
        Returns total number of trade rows processed (duplicates silently skipped).
        """
        state_key = self.WALLETS_STATE_KEY if wallets else self.STATE_KEY
        last_id   = self.db.get_state(state_key) or ""
        start_ts  = config.START_TIMESTAMP if not wallets else None
        total     = 0
        page_num  = 0

        if wallets:
            logger.info(
                "Subgraph wallet index: fetching all trades for %d specific wallets",
                len(wallets),
            )
        else:
            days_back = (time.time() - start_ts) / 86400
            logger.info(
                "Subgraph historical index: start_ts=%d (%.0f days ago), cursor=%s",
                start_ts,
                days_back,
                (last_id[:24] + "...") if last_id else "beginning",
            )

        while True:
            try:
                events = self._fetch_page(last_id, start_ts, wallets=wallets)
            except Exception as exc:
                logger.error("Subgraph fetch failed: %s — retrying in 15s...", exc)
                time.sleep(15)
                continue

            if not events:
                logger.info("Subgraph indexing complete. Total trades processed: %d", total)
                break

            trades = []
            for event in events:
                try:
                    trades.append(self._to_trade(event))
                except Exception as exc:
                    logger.warning("Skipping malformed event %s: %s", event.get("id", "?"), exc)

            if trades:
                inserted = self.db.bulk_insert_trades(trades)
                total += inserted

            # Advance cursor and save checkpoint (separate key per query type)
            last_id = events[-1]["id"]
            self.db.set_state(state_key, last_id)
            page_num += 1

            if page_num % 100 == 0:
                logger.info(
                    "Subgraph: page %d | %d trades so far | cursor %s...",
                    page_num, total, last_id[:20],
                )

            if len(events) < self.PAGE_SIZE:
                logger.info(
                    "Subgraph indexing complete (last page). Total trades processed: %d", total
                )
                break

        return total

    # ─── GraphQL ───────────────────────────────────────────────────────────────

    def _fetch_page(self, last_id: str, start_ts: Optional[int], wallets: list[str] = None) -> list[dict]:
        """
        Fetch one page of OrderFilledEvents.

        Filters:
          maker_in      — if wallets provided, only fetch those addresses (no time limit)
          timestamp_gte — if no wallets, keeps us within the configured time window
          id_gt         — cursor for resume; omitted on the first page
        Ordered by id ASC for stable cursor pagination.
        """
        if wallets:
            # Fetch trades where wallet is MAKER or TAKER (covers limit + market orders).
            # id_gt cursor must live inside each OR branch — cannot be at the top level.
            wallet_list = ", ".join(f'"{w.lower()}"' for w in wallets)
            cursor = f'id_gt: "{last_id}", ' if last_id else ""
            where = (
                f"or: ["
                f"  {{ {cursor}maker_in: [{wallet_list}] }}, "
                f"  {{ {cursor}taker_in: [{wallet_list}] }}"
                f"]"
            )
        else:
            where_parts = []
            if start_ts:
                where_parts.append(f"timestamp_gte: {start_ts}")
            if last_id:
                where_parts.append(f'id_gt: "{last_id}"')
            where = ", ".join(where_parts)

        query = f"""
        {{
          orderFilledEvents(
            first: {self.PAGE_SIZE}
            orderBy: id
            orderDirection: asc
            where: {{ {where} }}
          ) {{
            id
            transactionHash
            timestamp
            orderHash
            maker
            taker
            makerAssetId
            takerAssetId
            makerAmountFilled
            takerAmountFilled
            fee
          }}
        }}
        """
        resp = httpx.post(
            self.ENDPOINT,
            json={"query": query},
            headers={"Content-Type": "application/json"},
            timeout=60,
        )
        resp.raise_for_status()
        body = resp.json()
        if "errors" in body:
            raise RuntimeError(f"GraphQL errors: {body['errors']}")
        return body.get("data", {}).get("orderFilledEvents", [])

    # ─── Data Conversion ───────────────────────────────────────────────────────

    def _to_trade(self, event: dict) -> dict:
        """
        Convert a subgraph OrderFilledEvent to a DB-ready trade dict.

        Format notes:
          transactionHash / orderHash — returned as 0x-prefixed hex strings (Bytes type)
          makerAssetId / takerAssetId — decimal BigInt strings; "0" means USDC
          makerAmountFilled etc.      — decimal BigInt strings (6-decimal raw units)

        DB storage conventions (must match eth_getLogs path):
          tx_hash    — stored WITHOUT 0x prefix (matches HexBytes.hex() behaviour)
          order_hash — stored WITH    0x prefix
          addresses  — checksummed
        """
        # ── tx_hash: strip 0x to match eth_getLogs storage format
        tx_raw = event["transactionHash"].lower()
        tx_hash = tx_raw[2:] if tx_raw.startswith("0x") else tx_raw

        # ── order_hash: keep 0x
        oh_raw = event["orderHash"].lower()
        order_hash = oh_raw if oh_raw.startswith("0x") else "0x" + oh_raw

        maker = Web3.to_checksum_address(event["maker"])
        taker = Web3.to_checksum_address(event["taker"])

        maker_asset_id = event["makerAssetId"]   # decimal string; "0" = USDC
        taker_asset_id = event["takerAssetId"]
        making_amount  = event["makerAmountFilled"]
        taking_amount  = event["takerAmountFilled"]
        fee            = event["fee"]

        is_buy      = maker_asset_id == "0"   # maker paying USDC = buying tokens
        position_id = taker_asset_id if is_buy else maker_asset_id

        # Market metadata: in-memory cache → DB → Gamma API
        market = None
        if position_id and position_id != "0":
            if position_id in self._market_cache:
                market = self._market_cache[position_id]
            else:
                market = self.db.get_market_by_token(position_id)
                if market is None and self.market_fetcher:
                    market = self.market_fetcher.fetch_market_by_token(position_id)
                self._market_cache[position_id] = market  # cache hit or None

        return {
            "tx_hash":          tx_hash,
            "log_index":        0,      # not available from subgraph
            "block_number":     0,      # not available from subgraph
            "block_timestamp":  int(event["timestamp"]),
            "exchange_address": "",     # not available from subgraph
            "order_hash":       order_hash,
            "maker":            maker,
            "taker":            taker,
            "maker_asset_id":   maker_asset_id,
            "taker_asset_id":   taker_asset_id,
            "making_amount":    making_amount,
            "taking_amount":    taking_amount,
            "fee":              fee,
            "is_buy":           is_buy,
            "usdc_amount":      making_amount if is_buy else taking_amount,
            "token_amount":     taking_amount if is_buy else making_amount,
            "condition_id":     market["condition_id"] if market else None,
            "market_slug":      market.get("slug") if market else None,
        }
