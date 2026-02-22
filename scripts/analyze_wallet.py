#!/usr/bin/env python3
"""
Standalone script: analyze specific wallet addresses for insider trading.
If no wallets are specified, uses the 4 known insider wallets for validation.

Run from the project root:
  python scripts/analyze_wallet.py [wallet_address ...]
  python scripts/analyze_wallet.py  # uses known insider wallets
"""
import sys
import logging
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import config
from src.db.database import Database
from src.indexer.market_fetcher import MarketFetcher
from src.indexer.deposits_indexer import DepositsIndexer
from src.detection.scorer import InsiderScorer

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

LABELS = {
    "0xee50a31c3f5a7c77824b12a941a54388a2827ed6": "Google d4vd market",
    "0x6baf05d193692bb208d616709e27442c910a94c5": "Maduro out / SBet365",
    "0x0afc7ce56285bde1fbe3a75efaffdfc86d6530b2": "Israel Iran ricosuave",
    "0x7f1329ade2ec162c6f8791dad99125e0dc49801c": "Trump pardon CZ gj1",
}


def main():
    wallets = sys.argv[1:] if len(sys.argv) > 1 else config.KNOWN_INSIDER_WALLETS

    db = Database()
    fetcher = MarketFetcher(db)
    deposit_indexer = DepositsIndexer(db)
    scorer = InsiderScorer(db)

    for wallet in wallets:
        label = LABELS.get(wallet.lower(), "")
        header = f"{wallet}" + (f"  ({label})" if label else "")
        print(f"\n{'='*80}")
        print(f"Wallet: {header}")
        print('='*80)

        print("  Indexing deposit...")
        deposit_indexer.index_wallet(wallet)

        print("  Enriching market data...")
        fetcher.enrich_trades_with_markets()

        print("  Computing insider score...")
        result = scorer.score_wallet(wallet)

        if not result:
            print("  ✗ No trade data found for this wallet.")
            print("    Tip: Ensure this wallet's trades are within the indexed block range.")
            print(f"    Run: python scripts/index_historical.py --start-block <earlier_block>")
            continue

        flagged = result.get("is_flagged", False)
        print()
        print(f"  Total Score:       {result['total_score']:.1f} / 100")
        print(f"  Status:            {'*** INSIDER FLAGGED ***' if flagged else 'Not flagged'}")
        print(f"  Trades:            {result.get('num_trades', 0)}")
        print(f"  Unique Markets:    {result.get('num_markets', 0)}")
        print(f"  USDC Volume:       ${result.get('total_usdc_volume', 0):,.2f}")
        print()
        print("  Factor Breakdown (0-100, higher = more suspicious):")
        print(f"    Wallet Age     (w=0.25): {result['wallet_age_score']:>5.1f}  [time deposit→first trade]")
        print(f"    Concentration  (w=0.25): {result['concentration_score']:>5.1f}  [unique markets traded]")
        print(f"    Entry Timing   (w=0.20): {result['timing_score']:>5.1f}  [closeness to resolution]")
        print(f"    Position Size  (w=0.15): {result['size_score']:>5.1f}  [trade/liquidity ratio]")
        print(f"    Manipulability (w=0.10): {result['manipulability_score']:>5.1f}  [market liquidity]")
        print(f"    Velocity       (w=0.05): {result['velocity_score']:>5.1f}  [speed of first trade]")

    print()


if __name__ == "__main__":
    main()
