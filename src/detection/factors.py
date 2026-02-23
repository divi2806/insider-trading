"""
Individual factor calculation functions for the insider trading scoring algorithm.

Each function is stateless: it takes wallet data and returns a float score 0–100.
Higher score = more suspicious.

Factor weights (applied by scorer.py):
  concentration: 0.35  — how few unique markets the wallet trades (strongest signal)
  position_size: 0.20  — total position per market vs liquidity (aggregate, catches DCA)
  wallet_age:    0.15  — time between first deposit and first trade
  entry_timing:  0.15  — how close to market resolution trades are placed
  manipulability:0.10  — susceptibility of traded markets to manipulation
  velocity:      0.05  — time from first deposit to first trade (similar to age)
"""
from typing import Optional

import config


# ─── Factor 1: Wallet Age Score (weight 0.25) ──────────────────────────────────

def wallet_age_score(
    first_deposit_ts: Optional[int],
    first_trade_ts: Optional[int],
) -> float:
    """
    Score how quickly a wallet starts trading after its first USDC.e deposit.
    Fresh wallets that trade immediately are the strongest insider signal.

    Delta = first_trade_ts - first_deposit_ts

    Thresholds:
      < 1 hour   (3 600 s)  → 95
      1h – 1d    (86 400 s) → 85
      1d – 7d    (604 800 s)→ 70
      7d – 30d   (2 592 000)→ 40
      ≥ 30 days             →  0
    """
    if first_deposit_ts is None or first_trade_ts is None:
        # Deposit not found — wallet likely funded via bridge/DEX (not a direct USDC.e
        # transfer). Unknown ≠ innocent; return a moderate suspicion score.
        return 50.0

    delta = first_trade_ts - first_deposit_ts
    if delta < 0:
        # Trade recorded before deposit (data anomaly or cross-chain flow) — suspicious.
        return 70.0
    if delta < 3_600:
        return 95.0
    if delta < 86_400:
        return 85.0
    if delta < 604_800:
        return 70.0
    if delta < 2_592_000:
        return 40.0
    return 0.0


# ─── Factor 2: Trade Concentration Score (weight 0.25) ─────────────────────────

def concentration_score(trades: list[dict]) -> float:
    """
    Score based on how few distinct markets the wallet has ever traded.

    Uses unique market count. For wallets with >50 markets (sophisticated active
    traders), we return a neutral floor (50) rather than 0 — many markets does
    not prove innocence, just that the insider is a heavy trader who hid their
    bet among legitimate activity.

    Thresholds:
      1 market        → 95
      2 – 3           → 85
      4 – 10          → 60
      11 – 50         → 30
      > 50            → 50  (neutral/unknown, not 0)
    """
    if not trades:
        return 0.0

    unique_markets = {t.get("condition_id") for t in trades if t.get("condition_id")}
    n = len(unique_markets) if unique_markets else 1

    if n == 1:   return 95.0
    if n <= 3:   return 85.0
    if n <= 10:  return 60.0
    if n <= 50:  return 30.0
    return 50.0  # Active trader — neutral suspicion, not innocent


# ─── Factor 3: Entry Timing Score (weight 0.20) ────────────────────────────────

def entry_timing_score(trades: list[dict]) -> float:
    """
    Score based on how close to market resolution the wallet's trades are.
    Returns the MAXIMUM score observed across all trades (worst-case timing).

    Each trade dict must contain:
      block_timestamp : int  — Unix timestamp of the trade
      end_date        : int | None — Unix timestamp of market resolution

    Thresholds (seconds before end_date):
      < 6 hours   (21 600)  → 90
      6h – 24h    (86 400)  → 75
      1d – 3d     (259 200) → 60
      3d – 7d     (604 800) → 30
      ≥ 7 days              →  0
    """
    max_score = 0.0

    for trade in trades:
        end_date = trade.get("end_date")
        if not end_date:
            continue

        time_to_close = int(end_date) - int(trade["block_timestamp"])

        if time_to_close < 0:
            # Trade after resolution — ignore (settlement/redemption activity)
            continue

        if time_to_close < 21_600:
            score = 90.0
        elif time_to_close < 86_400:
            score = 75.0
        elif time_to_close < 259_200:
            score = 60.0
        elif time_to_close < 604_800:
            score = 30.0
        else:
            score = 0.0

        max_score = max(max_score, score)

    return max_score


# ─── Factor 4: Position Size Score (weight 0.20) ───────────────────────────────

def position_size_score(trades: list[dict]) -> float:
    """
    Score based on total position built in any single market relative to liquidity.

    Aggregates all trades per market (handles insiders who DCA into a position
    across many small trades rather than one large one).

    Each trade dict must contain:
      usdc_amount   : str — raw USDC.e amount (6 decimal places)
      liquidity_usd : float | None — total market liquidity in USD

    Ratio = total_position_usd / market_liquidity_usd

    Thresholds (ratio-based when liquidity available):
      > 10%  → 95
      5–10%  → 80
      1–5%   → 50
      < 1%   →  0

    Absolute total-position fallback (resolved markets, liquidity withdrawn):
      ≥ $50 K  → 95
      ≥ $10 K  → 80
      ≥ $1 K   → 60
      ≥ $100   → 40
      else     →  0
    """
    from collections import defaultdict

    # Aggregate per-market: total USDC spent, best liquidity + num_traders seen
    market_data: dict = defaultdict(lambda: {"total": 0.0, "liquidity": 0.0, "num_traders": 0})

    for trade in trades:
        # Derive a market key: condition_id preferred, else position token ID
        market_key = trade.get("condition_id") or ""
        if not market_key:
            if trade.get("is_buy"):
                market_key = trade.get("taker_asset_id", "") or ""
            else:
                market_key = trade.get("maker_asset_id", "") or ""
        if not market_key or market_key == "0":
            continue

        try:
            usdc_raw  = int(trade.get("usdc_amount") or "0")
            trade_usd = usdc_raw / config.USDC_SCALE
        except (ValueError, TypeError):
            continue

        if trade_usd <= 0:
            continue

        market_data[market_key]["total"] += trade_usd

        liquidity = float(trade.get("liquidity_usd") or 0)
        if liquidity > market_data[market_key]["liquidity"]:
            market_data[market_key]["liquidity"] = liquidity

        num_traders = int(trade.get("num_traders") or 0)
        if num_traders > market_data[market_key]["num_traders"]:
            market_data[market_key]["num_traders"] = num_traders

    max_score = 0.0

    for mkey, data in market_data.items():
        total_usd = data["total"]
        liquidity = data["liquidity"]

        if liquidity <= 0:
            # Try num_traders proxy (resolved market)
            nt = data["num_traders"]
            liquidity = nt * 1_000 if nt > 0 else 0

        if liquidity <= 0:
            # Absolute total-position fallback
            if total_usd >= 50_000:   score = 95.0
            elif total_usd >= 10_000: score = 80.0
            elif total_usd >= 1_000:  score = 60.0
            elif total_usd >= 100:    score = 40.0
            else:                     score = 0.0
        else:
            ratio = total_usd / liquidity
            if ratio > 0.10:   score = 95.0
            elif ratio > 0.05: score = 80.0
            elif ratio > 0.01: score = 50.0
            else:              score = 0.0

        max_score = max(max_score, score)

    return max_score


# ─── Factor 5: Market Manipulability Score (weight 0.10) ───────────────────────

def manipulability_score(trades: list[dict]) -> float:
    """
    Score based on how manipulable the traded markets are.
    Uses the lowest-liquidity market the wallet touched (worst case).

    Lower liquidity = easier to be an insider without detection = higher score.

    Thresholds (market liquidity in USD):
      < $50 K            → 95
      $50 K – $500 K     → 75
      $500 K – $5 M      → 40
      > $5 M             →  0
    """
    max_score = 0.0
    has_valid = False

    for trade in trades:
        liquidity = trade.get("liquidity_usd")
        if liquidity is None:
            continue

        liquidity = float(liquidity)
        has_valid = True

        if liquidity < 50_000:
            score = 95.0
        elif liquidity < 500_000:
            score = 75.0
        elif liquidity < 5_000_000:
            score = 40.0
        else:
            score = 0.0

        max_score = max(max_score, score)

    # If we have no market data at all, return a moderate default
    return max_score if has_valid else 50.0


# ─── Factor 6: Execution Velocity Score (weight 0.05) ──────────────────────────

def velocity_score(
    first_deposit_ts: Optional[int],
    first_trade_ts: Optional[int],
) -> float:
    """
    Score based on how quickly the wallet's first trade follows its first deposit.
    Very fast execution (< 1 hour) suggests pre-planned insider activity.

    Delta = first_trade_ts - first_deposit_ts

    Thresholds:
      < 1 hour   (3 600 s)  → 80
      1h – 4h    (14 400 s) → 60
      4h – 24h   (86 400 s) → 40
      ≥ 24 hours            →  0
    """
    if first_deposit_ts is None or first_trade_ts is None:
        # Same rationale as wallet_age_score: unknown funding source = moderate suspicion.
        return 40.0

    delta = first_trade_ts - first_deposit_ts
    if delta < 0:
        return 40.0
    if delta < 3_600:
        return 80.0
    if delta < 14_400:
        return 60.0
    if delta < 86_400:
        return 40.0
    return 0.0
