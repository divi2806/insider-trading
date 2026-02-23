"""
Database access layer using the Supabase Python client.
All CRUD operations for trades, markets, deposits, scores, and indexer state.
"""
import logging
import time
from typing import Optional

from supabase import create_client, Client

import config

logger = logging.getLogger(__name__)

# Maximum rows Supabase REST API returns per request (default PostgREST limit)
PAGE_SIZE = 1000
# Maximum rows per bulk insert request (avoid request body size limits)
INSERT_BATCH_SIZE = 500


class Database:
    """
    Supabase-backed data store for the insider detection system.

    Uses upsert semantics everywhere to make all operations idempotent.
    Large result sets are fetched with automatic pagination.
    """

    def __init__(self):
        if not config.SUPABASE_URL or not config.SUPABASE_KEY:
            raise ValueError(
                "SUPABASE_URL and SUPABASE_KEY must be set in .env"
            )
        self.client: Client = create_client(config.SUPABASE_URL, config.SUPABASE_KEY)

    # ─── Indexer State (Checkpointing) ─────────────────────────────────────────

    def get_state(self, key: str) -> Optional[str]:
        result = (
            self.client.table("indexer_state")
            .select("value")
            .eq("key", key)
            .execute()
        )
        return result.data[0]["value"] if result.data else None

    def set_state(self, key: str, value: str) -> None:
        self.client.table("indexer_state").upsert(
            {"key": key, "value": value},
            on_conflict="key",
        ).execute()

    # ─── Markets ───────────────────────────────────────────────────────────────

    def upsert_market(self, market: dict) -> None:
        """
        Insert or update a market record.
        market dict keys: condition_id, question, slug, end_date,
                          liquidity_usd, num_traders, is_resolved,
                          token_ids: list[{token_id, outcome, outcome_index}]
        """
        now = int(time.time())
        row = {
            "condition_id":  market["condition_id"],
            "question":      market.get("question", ""),
            "slug":          market.get("slug"),
            "end_date":      market.get("end_date"),
            "liquidity_usd": market.get("liquidity_usd", 0),
            "num_traders":   market.get("num_traders", 0),
            "is_resolved":   market.get("is_resolved", False),
            "created_at":    now,
            "updated_at":    now,
        }
        self.client.table("markets").upsert(row, on_conflict="condition_id").execute()

        # Upsert token-to-market mappings
        token_rows = [
            {
                "token_id":      t["token_id"],
                "condition_id":  market["condition_id"],
                "outcome":       t.get("outcome"),
                "outcome_index": t.get("outcome_index"),
            }
            for t in market.get("token_ids", [])
        ]
        if token_rows:
            self.client.table("market_tokens").upsert(
                token_rows, on_conflict="token_id"
            ).execute()

    def get_market_by_token(self, token_id: str) -> Optional[dict]:
        result = (
            self.client.table("market_tokens")
            .select("condition_id, markets(condition_id, question, slug, end_date, liquidity_usd, num_traders, is_resolved)")
            .eq("token_id", token_id)
            .limit(1)
            .execute()
        )
        if not result.data:
            return None
        row = result.data[0]
        # Flatten nested markets object
        market_data = row.get("markets") or {}
        return market_data if market_data else None

    # ─── Trades ────────────────────────────────────────────────────────────────

    def bulk_insert_trades(self, trades: list[dict]) -> int:
        """
        Batch upsert trades. Returns count of rows processed (duplicates are silently skipped).
        """
        if not trades:
            return 0
        inserted = 0
        for i in range(0, len(trades), INSERT_BATCH_SIZE):
            batch = trades[i: i + INSERT_BATCH_SIZE]
            # Remove Python-only 'position_id' key if present
            clean_batch = [{k: v for k, v in t.items() if k != "position_id"} for t in batch]
            self.client.table("trades").upsert(
                clean_batch,
                on_conflict="tx_hash,order_hash",
            ).execute()
            inserted += len(batch)
        return inserted

    def get_wallet_first_trade_block(self, wallet: str) -> Optional[int]:
        """Return the block_number of the wallet's earliest trade, or None."""
        result = (
            self.client.table("trades")
            .select("block_number")
            .eq("maker", wallet)
            .order("block_number", desc=False)
            .limit(1)
            .execute()
        )
        if result.data:
            return result.data[0]["block_number"]
        return None

    def get_wallet_first_trade_timestamp(self, wallet: str) -> Optional[int]:
        """Return the block_timestamp of the wallet's earliest trade, or None."""
        result = (
            self.client.table("trades")
            .select("block_timestamp")
            .eq("maker", wallet)
            .order("block_timestamp", desc=False)
            .limit(1)
            .execute()
        )
        if result.data:
            return result.data[0]["block_timestamp"]
        return None

    def get_wallets_to_score(self) -> list[str]:
        """Return all distinct maker addresses in the trades table."""
        wallets = []
        offset = 0
        while True:
            result = (
                self.client.table("trades")
                .select("maker")
                .range(offset, offset + PAGE_SIZE - 1)
                .execute()
            )
            if not result.data:
                break
            wallets.extend(row["maker"] for row in result.data)
            if len(result.data) < PAGE_SIZE:
                break
            offset += PAGE_SIZE
        return list(set(wallets))  # deduplicate

    def get_wallet_trades(self, wallet: str) -> list[dict]:
        """
        Fetch all trades where wallet is maker OR taker, joined with market metadata.
        Including taker trades captures market orders (which insiders commonly use).
        Handles Supabase's PAGE_SIZE limit via pagination.
        """
        rows = []
        offset = 0
        while True:
            result = (
                self.client.table("trades")
                .select(
                    "id, tx_hash, block_number, block_timestamp, maker, taker,"
                    " maker_asset_id, taker_asset_id, making_amount, taking_amount,"
                    " fee, is_buy, usdc_amount, token_amount, condition_id, market_slug,"
                    " markets(liquidity_usd, num_traders, end_date)"
                )
                .or_(f"maker.eq.{wallet},taker.eq.{wallet}")
                .order("block_timestamp", desc=False)
                .range(offset, offset + PAGE_SIZE - 1)
                .execute()
            )
            if not result.data:
                break
            seen_ids = set()
            for row in result.data:
                if row["id"] in seen_ids:
                    continue
                seen_ids.add(row["id"])
                # Flatten nested markets object into the trade row
                market = row.pop("markets", None) or {}
                row["liquidity_usd"] = market.get("liquidity_usd")
                row["num_traders"]   = market.get("num_traders")
                row["end_date"]      = market.get("end_date")
                rows.append(row)
            if len(result.data) < PAGE_SIZE:
                break
            offset += PAGE_SIZE
        return rows

    def get_market_last_trade_timestamps(self, condition_ids: list[str]) -> dict[str, int]:
        """
        For each condition_id, return the latest block_timestamp of any trade in that market.
        Used to infer end_date for resolved markets where Gamma API returns null endDate.
        """
        result = {}
        for cid in condition_ids:
            res = (
                self.client.table("trades")
                .select("block_timestamp")
                .eq("condition_id", cid)
                .order("block_timestamp", desc=True)
                .limit(1)
                .execute()
            )
            if res.data:
                result[cid] = res.data[0]["block_timestamp"]
        return result

    def get_trades_without_market(self) -> list[dict]:
        """Return distinct asset IDs from trades where condition_id is NULL."""
        result = (
            self.client.table("trades")
            .select("maker_asset_id, taker_asset_id")
            .is_("condition_id", "null")
            .limit(5000)
            .execute()
        )
        return result.data or []

    def backfill_condition_id(self, token_id: str, condition_id: str, slug: Optional[str]) -> None:
        """Set condition_id on all trades that reference a given token_id."""
        # Update trades where maker_asset_id matches
        self.client.table("trades").update(
            {"condition_id": condition_id, "market_slug": slug}
        ).eq("maker_asset_id", token_id).is_("condition_id", "null").execute()
        # Update trades where taker_asset_id matches
        self.client.table("trades").update(
            {"condition_id": condition_id, "market_slug": slug}
        ).eq("taker_asset_id", token_id).is_("condition_id", "null").execute()

    # ─── Wallet Deposits ───────────────────────────────────────────────────────

    def upsert_deposit(self, deposit: dict) -> None:
        """
        Store the first USDC.e deposit for a wallet.
        Application-layer check ensures we only update if the new record is earlier.
        deposit keys: wallet_address, first_deposit_tx, first_deposit_block,
                      first_deposit_timestamp, deposit_amount
        """
        existing = self.get_wallet_deposit(deposit["wallet_address"])
        if existing:
            if existing["first_deposit_timestamp"] <= deposit["first_deposit_timestamp"]:
                return  # Keep the existing earlier record
        self.client.table("wallet_deposits").upsert(
            deposit, on_conflict="wallet_address"
        ).execute()

    def get_wallet_deposit(self, wallet: str) -> Optional[dict]:
        result = (
            self.client.table("wallet_deposits")
            .select("*")
            .eq("wallet_address", wallet)
            .limit(1)
            .execute()
        )
        return result.data[0] if result.data else None

    # ─── Insider Scores ────────────────────────────────────────────────────────

    def save_score(self, score: dict) -> None:
        """Upsert the latest score for a wallet (one row per wallet)."""
        self.client.table("insider_scores").upsert(
            score, on_conflict="wallet_address"
        ).execute()

    def get_latest_scores(self, flagged_only: bool = False, limit: int = 100) -> list[dict]:
        """Return scores ordered by total_score descending."""
        query = (
            self.client.table("insider_scores")
            .select("*")
            .order("total_score", desc=True)
            .limit(limit)
        )
        if flagged_only:
            query = query.eq("is_flagged", True)
        result = query.execute()
        return result.data or []

    def get_score(self, wallet: str) -> Optional[dict]:
        result = (
            self.client.table("insider_scores")
            .select("*")
            .eq("wallet_address", wallet)
            .limit(1)
            .execute()
        )
        return result.data[0] if result.data else None
