"""
Indexes the first USDC.e deposit for each Polymarket wallet.

Root cause of the 400 error:
  The original code sent ONE eth_getLogs call spanning block 6,000,000 → latest
  (~60M blocks). Alchemy (and all RPC providers) reject this with 400 Bad Request.

Fix — two-strategy approach:
  1. PRIMARY: Alchemy's `alchemy_getAssetTransfers` API.
     This is purpose-built for finding transfers by address across all blocks.
     Alchemy handles pagination internally. No block-range limit.

  2. FALLBACK: Chunked eth_getLogs with a smart window.
     Scans [first_trade_block - DEPOSIT_SEARCH_WINDOW, first_trade_block]
     in DEPOSIT_CHUNK_SIZE-block chunks. Bounded, will never hit the 400 error.
"""
import logging
from typing import Optional

import httpx
from web3 import Web3

import config
from src.db.database import Database
from src.utils.web3_helpers import (
    get_w3,
    retry_sync,
    decode_transfer_log,
    get_block_timestamp,
    pad_address_for_topic,
    chunk_block_range,
)

logger = logging.getLogger(__name__)

# Fallback scan: how many blocks before first trade to search for deposits
DEPOSIT_SEARCH_WINDOW = 5_000_000   # ~3 months on Polygon
# Use larger chunks for deposit scan (selective topic filter = smaller response)
DEPOSIT_CHUNK_SIZE = 10_000

# Polygon approximate genesis timestamp and avg block time (used to convert ts → block)
_POLYGON_GENESIS_TS    = 1_587_499_657   # ~2020-04-22 UTC
_POLYGON_AVG_BLOCK_SEC = 2               # ~2 seconds per block


def _ts_to_approx_block(ts: int) -> int:
    """Convert a Unix timestamp to an approximate Polygon block number."""
    return max(0, int((ts - _POLYGON_GENESIS_TS) / _POLYGON_AVG_BLOCK_SEC))


class DepositsIndexer:

    USDC_ADDRESS = config.USDC_E_TOKEN

    def __init__(self, db: Database):
        self.db = db
        self.w3 = get_w3()
        # Detect if running against an Alchemy endpoint
        self._is_alchemy = "alchemy.com" in config.POLYGON_RPC_HTTP.lower()

    # ─── Public API ────────────────────────────────────────────────────────────

    def index_wallet(self, wallet: str) -> Optional[dict]:
        """
        Find and store the most relevant USDC.e deposit for `wallet`.

        For insider detection the relevant deposit is the one CLOSEST TO and
        BEFORE the wallet's first Polymarket trade — not the absolute first-ever
        deposit (which may be years old for active wallets).

        Strategy:
          1. Alchemy getAssetTransfers: search descending from first-trade block
             to find the last deposit before trading started.
          2. Chunked eth_getLogs fallback.

        Idempotent — skips wallets that have already been indexed.
        """
        checksum_wallet = Web3.to_checksum_address(wallet)

        # Skip if already indexed
        existing = self.db.get_wallet_deposit(checksum_wallet)
        if existing:
            return existing

        # Get the first trade timestamp to anchor the deposit search window
        first_trade_ts = self.db.get_wallet_first_trade_timestamp(checksum_wallet)
        first_trade_block = (
            _ts_to_approx_block(first_trade_ts) if first_trade_ts else None
        )

        raw_transfer = None

        # Strategy 1: Alchemy getAssetTransfers (preferred)
        if self._is_alchemy:
            raw_transfer = self._alchemy_get_best_deposit(checksum_wallet, first_trade_block)

        # Strategy 2: chunked eth_getLogs fallback
        if raw_transfer is None:
            raw_transfer = self._chunked_get_first_transfer(checksum_wallet)

        if raw_transfer is None:
            logger.debug("No USDC.e deposit found for %s", checksum_wallet)
            return None

        deposit = self._build_deposit_record(checksum_wallet, raw_transfer)
        if deposit:
            self.db.upsert_deposit(deposit)
            logger.info(
                "Deposit: %s... | block %d",
                checksum_wallet[:12],
                deposit["first_deposit_block"],
            )
        return deposit

    def index_all_wallets(self) -> int:
        """Index deposits for every unique maker in the trades table."""
        wallets = self.db.get_wallets_to_score()
        total = len(wallets)
        logger.info("Indexing deposits for %d wallets...", total)
        indexed = 0
        for i, wallet in enumerate(wallets):
            if i > 0 and i % 100 == 0:
                logger.info("Deposits: %d/%d wallets indexed so far", indexed, total)
            result = self.index_wallet(wallet)
            if result:
                indexed += 1
        logger.info("Deposits done: %d/%d wallets found", indexed, total)
        return indexed

    # ─── Strategy 1: Alchemy getAssetTransfers ─────────────────────────────────

    def _alchemy_get_best_deposit(self, wallet: str, first_trade_block: Optional[int]) -> Optional[dict]:
        """
        Find the most relevant USDC.e deposit using Alchemy's getAssetTransfers.

        Primary:  search descending from first_trade_block → most recent deposit
                  BEFORE trading started. Catches bridge deposits made minutes
                  before the first insider trade on an otherwise old wallet.
        Fallback: search ascending from block 0 → absolute first-ever deposit,
                  used when no deposit is found before the first trade (e.g. wallet
                  was prefunded before its first Polymarket activity).
        """
        to_block = hex(first_trade_block) if first_trade_block else "latest"

        # Primary: most recent deposit at or before first trade
        result = self._alchemy_query_transfers(wallet, from_block="0x0", to_block=to_block, order="desc")
        if result:
            return result

        # Fallback: absolute earliest deposit (covers wallets that funded before we
        # have any trade records, or whose first trade block is unknown)
        return self._alchemy_query_transfers(wallet, from_block="0x0", to_block="latest", order="asc")

    def _alchemy_query_transfers(self, wallet: str, from_block: str, to_block: str, order: str) -> Optional[dict]:
        """Execute one alchemy_getAssetTransfers call and return the first result."""
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "alchemy_getAssetTransfers",
            "params": [{
                "fromBlock":         from_block,
                "toBlock":           to_block,
                "toAddress":         wallet,
                "contractAddresses": [self.USDC_ADDRESS],
                "category":          ["erc20"],
                "withMetadata":      True,
                "excludeZeroValue":  True,
                "maxCount":          "0x1",
                "order":             order,
            }],
        }
        try:
            resp = httpx.post(
                config.POLYGON_RPC_HTTP,
                json=payload,
                headers={"content-type": "application/json", "accept": "application/json"},
                timeout=30,
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            logger.warning("alchemy_getAssetTransfers failed for %s: %s", wallet[:12], exc)
            return None

        transfers = (data.get("result") or {}).get("transfers", [])
        if not transfers:
            return None

        t = transfers[0]
        raw_value = "0"
        rc = t.get("rawContract") or {}
        if rc.get("value"):
            try:
                raw_value = str(int(rc["value"], 16))
            except (ValueError, TypeError):
                raw_value = "0"

        return {
            "tx_hash":   t.get("hash", ""),
            "block_num": int(t.get("blockNum", "0x0"), 16),
            "raw_value": raw_value,
            "source":    "alchemy",
        }

    # ─── Strategy 2: Chunked eth_getLogs ───────────────────────────────────────

    def _chunked_get_first_transfer(self, wallet: str) -> Optional[dict]:
        """
        Scan for the first USDC.e Transfer to `wallet` using bounded, chunked
        eth_getLogs calls. Never sends a single call spanning millions of blocks.

        Search window: [first_trade_block - DEPOSIT_SEARCH_WINDOW, first_trade_block]
        Falls back to [START_BLOCK - DEPOSIT_SEARCH_WINDOW, START_BLOCK] if no trades.
        """
        # Determine search range from the wallet's known first trade block
        first_trade_block = self.db.get_wallet_first_trade_block(wallet)
        if first_trade_block:
            to_block   = first_trade_block
            from_block = max(to_block - DEPOSIT_SEARCH_WINDOW, config.USDC_DEPLOY_BLOCK)
        else:
            # No trades found yet — scan near the configured start block
            to_block   = config.START_BLOCK
            from_block = max(to_block - DEPOSIT_SEARCH_WINDOW, config.USDC_DEPLOY_BLOCK)

        padded_to = pad_address_for_topic(wallet)
        chunks    = chunk_block_range(from_block, to_block, DEPOSIT_CHUNK_SIZE)

        for chunk_start, chunk_end in chunks:
            filter_params = {
                "fromBlock": hex(chunk_start),
                "toBlock":   hex(chunk_end),
                "address":   self.USDC_ADDRESS,
                "topics":    [config.TRANSFER_TOPIC, None, padded_to],
            }
            try:
                logs = retry_sync(self.w3.eth.get_logs, filter_params)
            except Exception as exc:
                logger.debug("eth_getLogs chunk %d-%d failed: %s", chunk_start, chunk_end, exc)
                continue

            if logs:
                # Sort ascending and take the earliest
                logs.sort(key=lambda l: (l["blockNumber"], l["logIndex"]))
                earliest = logs[0]
                try:
                    decoded = decode_transfer_log(earliest)
                    return {
                        "tx_hash":   earliest["transactionHash"].hex(),
                        "block_num": earliest["blockNumber"],
                        "raw_value": decoded["value"],
                        "source":    "eth_getLogs",
                    }
                except Exception as exc:
                    logger.warning("Failed to decode transfer log: %s", exc)

        return None

    # ─── Build deposit record ──────────────────────────────────────────────────

    def _build_deposit_record(self, wallet: str, raw: dict) -> Optional[dict]:
        """Convert a raw transfer dict into a DB-ready deposit record."""
        block_num = raw["block_num"]
        try:
            ts = get_block_timestamp(self.w3, block_num)
        except Exception as exc:
            logger.warning("Could not fetch block timestamp for block %d: %s", block_num, exc)
            return None

        return {
            "wallet_address":          wallet,
            "first_deposit_tx":        raw["tx_hash"],
            "first_deposit_block":     block_num,
            "first_deposit_timestamp": ts,
            "deposit_amount":          raw["raw_value"],
        }
