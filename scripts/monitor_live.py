#!/usr/bin/env python3
"""
Standalone script: live monitoring daemon for Polymarket insider trading.
Polls for new OrderFilled events every 12 seconds.
Background thread runs deposit indexing and scoring every 60 seconds.

Run from the project root:
  python scripts/monitor_live.py [--interval 12]
"""
import argparse
import logging
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import config
from src.db.database import Database
from src.indexer.market_fetcher import MarketFetcher
from src.indexer.trades_indexer import TradesIndexer
from src.indexer.deposits_indexer import DepositsIndexer
from src.detection.scorer import InsiderScorer

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


def main():
    parser = argparse.ArgumentParser(description="Live Polymarket insider trading monitor")
    parser.add_argument("--interval", type=int, default=12,
                        help="Block polling interval in seconds (default: 12)")
    args = parser.parse_args()

    db = Database()
    fetcher = MarketFetcher(db)
    indexer = TradesIndexer(db, market_fetcher=fetcher)
    deposit_indexer = DepositsIndexer(db)
    scorer = InsiderScorer(db)

    def background_scoring():
        while True:
            try:
                logger.info("Background: indexing deposits...")
                deposit_indexer.index_all_wallets()
                logger.info("Background: scoring wallets...")
                results = scorer.score_all_wallets()
                flagged = [r for r in results if r.get("is_flagged")]
                if flagged:
                    logger.warning(
                        "⚠  %d wallet(s) flagged as potential insiders:", len(flagged)
                    )
                    for r in flagged:
                        logger.warning(
                            "  %s  score=%.1f  trades=%d  markets=%d",
                            r["wallet_address"], r["total_score"],
                            r.get("num_trades", 0), r.get("num_markets", 0),
                        )
            except Exception as exc:
                logger.error("Background loop error: %s", exc)
            time.sleep(60)

    print(f"Starting live monitor (poll every {args.interval}s, score every 60s)...")
    print("Press Ctrl-C to stop.\n")

    bg = threading.Thread(target=background_scoring, daemon=True)
    bg.start()

    indexer.poll_live(poll_interval_sec=args.interval)


if __name__ == "__main__":
    main()
