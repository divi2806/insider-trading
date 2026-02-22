"""
Fetches market metadata from the Polymarket Gamma API and stores it in the database.
Maps ERC1155 token IDs to their parent markets (condition_id, end_date, liquidity, etc.).
"""
import json
import logging
from datetime import datetime
from typing import Optional

import httpx

import config
from src.db.database import Database

logger = logging.getLogger(__name__)


class MarketFetcher:
    """
    Gamma API client for fetching Polymarket market metadata.

    Key endpoint: GET /markets
      - Paginated listing of all markets
      - Filter by token ID: ?clob_token_ids=<token_id>
    """

    BASE_URL = config.GAMMA_API_BASE
    REQUEST_TIMEOUT = 30.0
    PAGE_LIMIT = 100

    def __init__(self, db: Database):
        self.db = db

    def _parse_end_date(self, end_date_str: Optional[str]) -> Optional[int]:
        """Convert ISO 8601 string to Unix timestamp (int)."""
        if not end_date_str:
            return None
        try:
            # Handle both 'Z' suffix and '+00:00' offset
            normalized = end_date_str.replace("Z", "+00:00")
            dt = datetime.fromisoformat(normalized)
            return int(dt.timestamp())
        except (ValueError, TypeError):
            return None

    def _parse_market(self, raw: dict) -> Optional[dict]:
        """
        Convert a raw Gamma API market JSON object into a DB-ready dict.

        The `clobTokenIds` field may be:
          - A JSON string: "[\"123\", \"456\"]"
          - A Python list: ["123", "456"]
        The `outcomes` field has the same possible formats.
        """
        condition_id = raw.get("conditionId")
        if not condition_id:
            return None

        # Parse clobTokenIds
        clob_ids_raw = raw.get("clobTokenIds", "[]")
        if isinstance(clob_ids_raw, str):
            try:
                clob_ids = json.loads(clob_ids_raw)
            except json.JSONDecodeError:
                clob_ids = []
        else:
            clob_ids = list(clob_ids_raw)

        # Parse outcomes ("Yes"/"No" labels)
        outcomes_raw = raw.get("outcomes", '["Yes", "No"]')
        if isinstance(outcomes_raw, str):
            try:
                outcomes = json.loads(outcomes_raw)
            except json.JSONDecodeError:
                outcomes = ["Yes", "No"]
        else:
            outcomes = list(outcomes_raw)

        # Build token_id → market mappings
        token_ids = []
        for i, token_id in enumerate(clob_ids):
            token_ids.append({
                "token_id":      str(token_id),
                "outcome":       outcomes[i] if i < len(outcomes) else None,
                "outcome_index": i,
            })

        # Liquidity is returned as a float-like value already in USD
        liquidity = float(raw.get("liquidityNum") or raw.get("liquidity") or 0)

        # num_traders: try nested events first, then top-level
        num_traders = int(raw.get("numTraders") or 0)
        events = raw.get("events") or []
        if isinstance(events, list):
            for evt in events:
                if isinstance(evt, dict):
                    num_traders = max(num_traders, int(evt.get("participants") or 0))

        return {
            "condition_id":  condition_id,
            "question":      raw.get("question", ""),
            "slug":          raw.get("slug", ""),
            "end_date":      self._parse_end_date(raw.get("endDate")),
            "liquidity_usd": liquidity,
            "num_traders":   num_traders,
            "is_resolved":   bool(raw.get("closed", False)),
            "token_ids":     token_ids,
        }

    def fetch_market_by_token(self, token_id: str) -> Optional[dict]:
        """
        Look up the market for a given ERC1155 token ID via the Gamma API.
        Stores the result in the database and returns the parsed market dict.
        """
        url = f"{self.BASE_URL}/markets"
        params = {"clob_token_ids": token_id}

        try:
            with httpx.Client(timeout=self.REQUEST_TIMEOUT) as client:
                resp = client.get(url, params=params)
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
            logger.warning("Failed to fetch market for token %s: %s", token_id, exc)
            return None

        if not data:
            return None

        market = self._parse_market(data[0])
        if market:
            try:
                self.db.upsert_market(market)
            except Exception as exc:
                logger.warning("Failed to store market %s: %s", market.get("condition_id"), exc)
        return market

    def bulk_fetch_markets(self, max_markets: int = 100_000) -> int:
        """
        Paginate through all markets in the Gamma API and store them.
        Returns the total number of markets fetched and stored.
        """
        fetched = 0
        offset = 0

        with httpx.Client(timeout=self.REQUEST_TIMEOUT) as client:
            while fetched < max_markets:
                params = {
                    "limit":  self.PAGE_LIMIT,
                    "offset": offset,
                    "order":  "startDate",
                    "ascending": "false",
                }
                try:
                    resp = client.get(f"{self.BASE_URL}/markets", params=params)
                    resp.raise_for_status()
                    markets_raw = resp.json()
                except Exception as exc:
                    logger.error("Failed to fetch markets at offset %d: %s", offset, exc)
                    break

                if not markets_raw:
                    break

                for raw in markets_raw:
                    market = self._parse_market(raw)
                    if market:
                        try:
                            self.db.upsert_market(market)
                        except Exception as exc:
                            logger.debug("Skipping market %s: %s", raw.get("conditionId"), exc)

                batch_count = len(markets_raw)
                fetched += batch_count
                logger.info("Bulk fetch progress: %d markets stored", fetched)

                if batch_count < self.PAGE_LIMIT:
                    break  # Last page
                offset += batch_count

        return fetched

    def enrich_trades_with_markets(self) -> None:
        """
        For trades with condition_id = NULL, look up the market via token ID
        and backfill the condition_id + market_slug columns.
        """
        unknown_rows = self.db.get_trades_without_market()
        seen_tokens: set[str] = set()

        for row in unknown_rows:
            for col in ("maker_asset_id", "taker_asset_id"):
                token_id = row.get(col, "0")
                if token_id == "0" or token_id in seen_tokens:
                    continue
                seen_tokens.add(token_id)
                market = self.fetch_market_by_token(token_id)
                if market:
                    try:
                        self.db.backfill_condition_id(
                            token_id,
                            market["condition_id"],
                            market.get("slug"),
                        )
                        logger.debug(
                            "Enriched token %s → market %s",
                            token_id, market["condition_id"],
                        )
                    except Exception as exc:
                        logger.warning("Backfill failed for token %s: %s", token_id, exc)

        logger.info("Enrichment complete. Processed %d unique token IDs.", len(seen_tokens))
