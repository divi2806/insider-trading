#!/usr/bin/env python3
"""
Standalone script: backfill all historical Polymarket trade and deposit data.
Equivalent to: python main.py index

Run from the project root:
  python scripts/index_historical.py [--start-block N]
"""
import argparse
import logging
import sys
from pathlib import Path

# Ensure project root is on the path
sys.path.insert(0, str(Path(__file__).parent.parent))

import config
from src.db.database import Database
from src.indexer.market_fetcher import MarketFetcher
from src.indexer.trades_indexer import TradesIndexer
from src.indexer.deposits_indexer import DepositsIndexer

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)


def main():
    parser = argparse.ArgumentParser(description="Index historical Polymarket data")
    parser.add_argument("--start-block", type=int, default=None,
                        help=f"Override start block (default: {config.START_BLOCK})")
    args = parser.parse_args()

    db = Database()
    fetcher = MarketFetcher(db)
    indexer = TradesIndexer(db, market_fetcher=fetcher)
    deposit_indexer = DepositsIndexer(db)

    print("=== Step 1/4: Fetching market metadata from Gamma API ===")
    total = fetcher.bulk_fetch_markets()
    print(f"Stored {total} markets\n")

    print("=== Step 2/4: Indexing OrderFilled events ===")
    if args.start_block:
        db.set_state(TradesIndexer.STATE_KEY, str(args.start_block - 1))
    indexer.index_historical()
    print()

    print("=== Step 3/4: Enriching trades with market data ===")
    fetcher.enrich_trades_with_markets()
    print()

    print("=== Step 4/4: Indexing first USDC.e deposits ===")
    deposit_indexer.index_all_wallets()
    print()

    print("=== Done! ===")
    print("Run: python scripts/analyze_wallet.py  to score known insider wallets")


if __name__ == "__main__":
    main()
