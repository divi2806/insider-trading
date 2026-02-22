"""
Indexes Polymarket OrderFilled events.

Historical mode: Polymarket subgraph (Goldsky GraphQL)
  → No block-range limits, years of data in minutes, cursor-based resume.

Live mode: Alchemy WebSocket subscription (eth_subscribe logs)
  → Real-time push, no polling delay, automatic reconnect on disconnect.
  → Falls back to HTTP polling if WebSocket is unavailable.
"""
import asyncio
import logging
import time

from web3 import AsyncWeb3

import config
from src.db.database import Database
from src.indexer.subgraph_indexer import SubgraphIndexer
from src.utils.web3_helpers import (
    decode_order_filled_log,
    fetch_logs,
    get_block_timestamp,
    get_w3,
    retry_sync,
)

logger = logging.getLogger(__name__)

# 0x-prefixed hex topic strings for WebSocket subscription filters
_ORDER_FILLED_HEX = "0x" + config.ORDER_FILLED_TOPIC.hex()


class TradesIndexer:
    """
    Orchestrates trade indexing from both subgraph (historical) and
    live WebSocket (real-time) sources.

    Contracts watched:
      CTF Exchange:          0x4bfb41d5b3570defd03c39a9a4d8de6bd8b8982e
      Neg Risk CTF Exchange: 0xc5d563a36ae78145c45a50134d48a1215220f80a
    """

    EXCHANGE_ADDRESSES = [config.CTF_EXCHANGE, config.NEG_RISK_CTF_EXCHANGE]
    STATE_KEY = "trades_last_block"   # live-polling / WS fallback checkpoint

    def __init__(self, db: Database, market_fetcher=None):
        self.db = db
        self.market_fetcher = market_fetcher
        self._subgraph = SubgraphIndexer(db, market_fetcher)
        self._w3 = None   # lazy-initialised Web3 HTTP client (used for block timestamps)

    # ─── Historical (Subgraph) ─────────────────────────────────────────────────

    def index_historical(self) -> int:
        """
        Backfill historical trades via Polymarket subgraph (Goldsky).

        Replaces the old eth_getLogs approach:
          OLD: chunked eth_getLogs over millions of blocks → slow, 400 errors
          NEW: GraphQL cursor pagination → fast, no RPC limits, crash-resumable
        """
        return self._subgraph.index_historical()

    # ─── Live (Alchemy WebSocket) ──────────────────────────────────────────────

    def poll_live(self, poll_interval_sec: int = 12) -> None:
        """
        Start the live monitor.  Tries Alchemy WebSocket first; falls back to
        HTTP polling if the WebSocket connection cannot be established.

        Run this from a foreground thread — it loops forever until Ctrl-C.
        """
        logger.info("Starting live monitor (WebSocket → %s)…", config.POLYGON_RPC_WSS[:50])
        try:
            asyncio.run(self._ws_loop())
        except KeyboardInterrupt:
            logger.info("Live monitor stopped.")
        except Exception as exc:
            logger.error("WebSocket loop terminated: %s — falling back to HTTP polling.", exc)
            self._poll_http(poll_interval_sec)

    # ─── WebSocket async loop ──────────────────────────────────────────────────

    async def _ws_loop(self) -> None:
        """
        Async event loop: subscribes to OrderFilled logs via Alchemy WebSocket.
        Reconnects with exponential back-off on disconnect/error.
        """
        wss_url = config.POLYGON_RPC_WSS
        backoff  = 5       # seconds before first reconnect attempt
        attempt  = 0

        while True:
            try:
                logger.info("WebSocket connecting (attempt %d)…", attempt + 1)
                async with AsyncWeb3(AsyncWeb3.WebSocketProvider(wss_url)) as w3:
                    attempt = 0   # reset on successful connect
                    backoff = 5

                    await w3.eth.subscribe(
                        "logs",
                        {
                            "address": self.EXCHANGE_ADDRESSES,
                            "topics":  [_ORDER_FILLED_HEX],
                        },
                    )
                    logger.info("WebSocket subscribed to OrderFilled events on both exchanges.")

                    async for payload in w3.socket.process_subscriptions():
                        try:
                            raw_log = payload.get("result") if isinstance(payload, dict) else payload
                            if raw_log:
                                self._handle_ws_log(raw_log)
                        except Exception as exc:
                            logger.warning("Error processing WS log: %s", exc)

            except KeyboardInterrupt:
                logger.info("Live monitoring stopped by user.")
                return
            except Exception as exc:
                attempt += 1
                wait = min(backoff * attempt, 120)
                logger.error(
                    "WebSocket error (attempt %d): %s — reconnecting in %ds…",
                    attempt, exc, wait,
                )
                await asyncio.sleep(wait)

    def _handle_ws_log(self, raw_log: dict) -> None:
        """
        Decode and persist a single OrderFilled log received via WebSocket.

        WebSocket logs arrive as JSON with hex-string fields (not HexBytes).
        decode_order_filled_log() handles both formats transparently.
        """
        decoded    = decode_order_filled_log(raw_log)
        block_num  = self._parse_hex_int(raw_log.get("blockNumber", "0x0"))
        log_index  = self._parse_hex_int(raw_log.get("logIndex", "0x0"))

        # tx_hash: stored without 0x to match eth_getLogs convention
        tx_raw  = raw_log.get("transactionHash", "0x")
        tx_raw  = tx_raw if isinstance(tx_raw, str) else tx_raw.hex()
        tx_hash = tx_raw[2:] if tx_raw.startswith("0x") else tx_raw

        # Block timestamp (cached by block number)
        if self._w3 is None:
            self._w3 = get_w3()
        try:
            ts = get_block_timestamp(self._w3, block_num)
        except Exception:
            ts = int(time.time())   # graceful fallback

        # Market metadata
        market      = None
        position_id = decoded["position_id"]
        if position_id and position_id != "0":
            market = self.db.get_market_by_token(position_id)
            if market is None and self.market_fetcher:
                market = self.market_fetcher.fetch_market_by_token(position_id)

        trade = {
            "tx_hash":          tx_hash,
            "log_index":        log_index,
            "block_number":     block_num,
            "block_timestamp":  ts,
            "exchange_address": raw_log.get("address", ""),
            "order_hash":       decoded["order_hash"],
            "maker":            decoded["maker"],
            "taker":            decoded["taker"],
            "maker_asset_id":   decoded["maker_asset_id"],
            "taker_asset_id":   decoded["taker_asset_id"],
            "making_amount":    decoded["making_amount"],
            "taking_amount":    decoded["taking_amount"],
            "fee":              decoded["fee"],
            "is_buy":           decoded["is_buy"],
            "usdc_amount":      decoded["usdc_amount"],
            "token_amount":     decoded["token_amount"],
            "condition_id":     market["condition_id"] if market else None,
            "market_slug":      market.get("slug") if market else None,
        }

        self.db.bulk_insert_trades([trade])
        self.db.set_state(self.STATE_KEY, str(block_num))
        logger.info(
            "Live trade | maker=%s… | block=%d | %s",
            decoded["maker"][:10],
            block_num,
            "BUY" if decoded["is_buy"] else "SELL",
        )

    # ─── HTTP polling fallback ─────────────────────────────────────────────────

    def get_resume_block(self) -> int:
        """Block to resume HTTP-polling live monitor from."""
        saved = self.db.get_state(self.STATE_KEY)
        return int(saved) + 1 if saved else config.START_BLOCK

    def _poll_http(self, interval: int = 12) -> None:
        """HTTP polling fallback — used when WebSocket is unavailable."""
        logger.info("HTTP polling fallback: every %ds", interval)
        if self._w3 is None:
            self._w3 = get_w3()
        while True:
            try:
                resume = self.get_resume_block()
                latest = retry_sync(self._w3.eth.get_block_number)
                if latest >= resume:
                    self.index_range(resume, latest)
            except KeyboardInterrupt:
                break
            except Exception as exc:
                logger.error("Poll error: %s", exc)
            time.sleep(interval)

    def index_range(self, from_block: int, to_block: int) -> int:
        """Index a specific block range via eth_getLogs (used by HTTP fallback)."""
        if self._w3 is None:
            self._w3 = get_w3()
        raw_logs = fetch_logs(
            w3=self._w3,
            from_block=from_block,
            to_block=to_block,
            addresses=self.EXCHANGE_ADDRESSES,
            topics=[config.ORDER_FILLED_TOPIC],
        )
        if not raw_logs:
            return 0
        trades   = self._parse_rpc_logs(raw_logs)
        inserted = self.db.bulk_insert_trades(trades)
        if inserted:
            logger.info("Blocks %d-%d: %d new trades (HTTP)", from_block, to_block, inserted)
        self.db.set_state(self.STATE_KEY, str(to_block))
        return inserted

    def _parse_rpc_logs(self, raw_logs: list) -> list[dict]:
        """Decode raw eth_getLogs results into DB-ready trade dicts."""
        trades: list[dict]     = []
        block_ts: dict[int, int] = {}

        for log in raw_logs:
            try:
                decoded   = decode_order_filled_log(log)
                block_num = log["blockNumber"]
                tx_hash   = log["transactionHash"].hex()
                if tx_hash.startswith("0x"):
                    tx_hash = tx_hash[2:]
                log_index = log["logIndex"]

                if block_num not in block_ts:
                    block_ts[block_num] = get_block_timestamp(self._w3, block_num)
                ts = block_ts[block_num]

                market      = None
                position_id = decoded["position_id"]
                if position_id and position_id != "0":
                    market = self.db.get_market_by_token(position_id)
                    if market is None and self.market_fetcher:
                        market = self.market_fetcher.fetch_market_by_token(position_id)

                trades.append({
                    "tx_hash":          tx_hash,
                    "log_index":        log_index,
                    "block_number":     block_num,
                    "block_timestamp":  ts,
                    "exchange_address": log["address"],
                    "order_hash":       decoded["order_hash"],
                    "maker":            decoded["maker"],
                    "taker":            decoded["taker"],
                    "maker_asset_id":   decoded["maker_asset_id"],
                    "taker_asset_id":   decoded["taker_asset_id"],
                    "making_amount":    decoded["making_amount"],
                    "taking_amount":    decoded["taking_amount"],
                    "fee":              decoded["fee"],
                    "is_buy":           decoded["is_buy"],
                    "usdc_amount":      decoded["usdc_amount"],
                    "token_amount":     decoded["token_amount"],
                    "condition_id":     market["condition_id"] if market else None,
                    "market_slug":      market.get("slug") if market else None,
                })
            except Exception as exc:
                logger.warning("Failed to parse RPC log: %s", exc)

        return trades

    # ─── Utility ───────────────────────────────────────────────────────────────

    @staticmethod
    def _parse_hex_int(value) -> int:
        """Parse a hex string or int to Python int."""
        if isinstance(value, int):
            return value
        if isinstance(value, str):
            return int(value, 16)
        return 0
