"""
Main insider trading scoring engine.

Computes a weighted score (0–100) for each wallet based on 6 behavioral factors.
Wallets scoring above SUSPICIOUS_SCORE_THRESHOLD are flagged as potential insiders.

Score formula:
  total = 0.15 × wallet_age
        + 0.35 × concentration
        + 0.15 × entry_timing
        + 0.20 × position_size
        + 0.10 × manipulability
        + 0.05 × velocity
"""
import logging
import time
from typing import Optional

import config
from src.db.database import Database
from src.detection.factors import (
    wallet_age_score,
    concentration_score,
    entry_timing_score,
    position_size_score,
    manipulability_score,
    velocity_score,
)

logger = logging.getLogger(__name__)


class InsiderScorer:
    """
    Computes and stores insider suspicion scores for Polymarket wallets.

    One score row per wallet (upserted on every run — latest score wins).
    Uses data already in the database (trades + deposits + markets).
    """

    def __init__(
        self,
        db: Database,
        weights: Optional[dict] = None,
        threshold: float = config.SUSPICIOUS_SCORE_THRESHOLD,
    ):
        self.db = db
        self.weights = weights or config.WEIGHTS
        self.threshold = threshold
        self._validate_weights()

    def _validate_weights(self) -> None:
        total = sum(self.weights.values())
        if abs(total - 1.0) > 0.001:
            raise ValueError(
                f"Factor weights must sum to 1.0, got {total:.4f}. "
                f"Weights: {self.weights}"
            )

    def _infer_end_dates(self, trades: list[dict]) -> list[dict]:
        """
        Fill in missing end_date for trades so entry_timing_score can work.

        Two passes:
        1. condition_id is set, end_date is null  →  query DB for last trade in market
        2. condition_id is also null              →  group by position token ID
           (same token = same market; last trade in token group = proxy for end_date)

        The proxy is: the last recorded trade in a market cluster happened very close
        to resolution, so it's a reasonable stand-in for the actual market close time.
        """
        result = [dict(t) for t in trades]

        # ── Pass 1: condition_id known, end_date missing ──────────────────────
        missing_cids = list({
            t["condition_id"]
            for t in result
            if t.get("condition_id") and not t.get("end_date")
        })
        if missing_cids:
            inferred = self.db.get_market_last_trade_timestamps(missing_cids)
            for trade in result:
                cid = trade.get("condition_id")
                if cid and not trade.get("end_date") and cid in inferred:
                    trade["end_date"] = inferred[cid]

        # ── Pass 2: condition_id also null — group by position token ID ───────
        # When Gamma API has no data for a market (old/archived), condition_id
        # stays null. We group by the ERC1155 token ID (non-USDC leg of each trade)
        # and use the last trade timestamp per token as the inferred end_date.
        def _position_token(t: dict) -> str:
            """Return the non-USDC token ID for a trade."""
            if t.get("is_buy"):
                return t.get("taker_asset_id", "") or ""
            return t.get("maker_asset_id", "") or ""

        token_last_ts: dict[str, int] = {}
        for t in result:
            if not t.get("condition_id"):
                tok = _position_token(t)
                if tok and tok != "0":
                    ts = int(t.get("block_timestamp") or 0)
                    if ts > token_last_ts.get(tok, 0):
                        token_last_ts[tok] = ts

        if token_last_ts:
            logger.debug("Inferring end_date by token ID for %d token(s)", len(token_last_ts))
            for trade in result:
                if not trade.get("end_date") and not trade.get("condition_id"):
                    tok = _position_token(trade)
                    if tok in token_last_ts:
                        trade["end_date"] = token_last_ts[tok]

        return result

    def score_wallet(self, wallet_address: str) -> Optional[dict]:
        """
        Compute the insider suspicion score for a single wallet.
        Fetches trade data (with market metadata) and deposit data from DB.
        Saves the result and returns the score dict.

        Returns None if the wallet has no trades in the database.
        """
        wallet = wallet_address.lower()
        # Normalise to checksum address for Supabase queries
        from web3 import Web3
        try:
            wallet = Web3.to_checksum_address(wallet_address)
        except Exception:
            wallet = wallet_address

        trades = self.db.get_wallet_trades(wallet)
        if not trades:
            logger.debug("No trades found for wallet %s", wallet)
            return None

        # For markets where Gamma API returned null endDate (resolved markets),
        # infer end_date from the last trade timestamp in that market.
        trades = self._infer_end_dates(trades)

        deposit = self.db.get_wallet_deposit(wallet)

        # ── Aggregate wallet-level metrics ──────────────────────────────────────
        first_trade_ts = min(int(t["block_timestamp"]) for t in trades)
        last_trade_ts  = max(int(t["block_timestamp"]) for t in trades)
        deposit_ts     = int(deposit["first_deposit_timestamp"]) if deposit else None

        # Count unique markets (for reporting — concentration scoring uses volume now)
        unique_markets = {
            t["condition_id"]
            for t in trades
            if t.get("condition_id")
        }
        num_unique_markets = len(unique_markets) if unique_markets else 1

        # Total USDC volume
        total_usdc = sum(
            int(t.get("usdc_amount") or "0") / config.USDC_SCALE
            for t in trades
        )

        # ── Compute individual factor scores ────────────────────────────────────
        f_wallet_age    = wallet_age_score(deposit_ts, first_trade_ts)
        f_concentration = concentration_score(trades)   # volume-weighted now
        f_timing        = entry_timing_score(trades)
        f_size          = position_size_score(trades)
        f_manip         = manipulability_score(trades)
        f_velocity      = velocity_score(deposit_ts, first_trade_ts)

        # ── Weighted total ───────────────────────────────────────────────────────
        w = self.weights
        total = (
            w["wallet_age"]     * f_wallet_age    +
            w["concentration"]  * f_concentration +
            w["entry_timing"]   * f_timing        +
            w["position_size"]  * f_size          +
            w["manipulability"] * f_manip         +
            w["velocity"]       * f_velocity
        )

        is_flagged = total >= self.threshold

        result = {
            "wallet_address":        wallet,
            "computed_at":           int(time.time()),
            "total_score":           round(total, 2),
            "wallet_age_score":      round(f_wallet_age, 2),
            "concentration_score":   round(f_concentration, 2),
            "timing_score":          round(f_timing, 2),
            "size_score":            round(f_size, 2),
            "manipulability_score":  round(f_manip, 2),
            "velocity_score":        round(f_velocity, 2),
            "is_flagged":            is_flagged,
            "num_trades":            len(trades),
            "num_markets":           num_unique_markets,
            "first_trade_ts":        first_trade_ts,
            "last_trade_ts":         last_trade_ts,
            "total_usdc_volume":     round(total_usdc, 2),
        }

        try:
            self.db.save_score(result)
        except Exception as exc:
            logger.warning("Failed to save score for %s: %s", wallet, exc)

        return result

    def score_all_wallets(self) -> list[dict]:
        """
        Score every unique maker in the trades table.
        Returns list of score dicts (only wallets with trades).
        """
        wallets = self.db.get_wallets_to_score()
        logger.info("Scoring %d wallets (threshold=%.1f)...", len(wallets), self.threshold)

        results = []
        for i, wallet in enumerate(wallets):
            if i % 500 == 0 and i > 0:
                logger.info("Scoring progress: %d/%d wallets", i, len(wallets))
            score = self.score_wallet(wallet)
            if score:
                results.append(score)

        flagged = sum(1 for r in results if r.get("is_flagged"))
        logger.info(
            "Scoring complete: %d wallets scored, %d flagged",
            len(results), flagged,
        )
        return results
