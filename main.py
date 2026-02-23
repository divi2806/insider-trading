"""
Polymarket Insider Trading Detection System — CLI Entry Point

Commands:
  index     Backfill historical trades (Polymarket subgraph) + USDC.e deposits
  monitor   Live monitoring via Alchemy WebSocket (real-time OrderFilled events)
  analyze   Score specific wallet address(es)
  report    Display flagged wallets from the database
  validate  Run against 4 known insider wallets to verify algorithm

Usage:
  python main.py index
  python main.py monitor
  python main.py analyze 0xABC... [0xDEF...]
  python main.py report [--limit 50] [--all]
  python main.py validate
"""
import argparse
import logging
import sys
import threading
import time
from datetime import datetime, timezone

from rich.console import Console
from rich.table import Table
from rich import box
from rich.panel import Panel
from rich.text import Text

import config
from src.db.database import Database
from src.indexer.market_fetcher import MarketFetcher
from src.indexer.trades_indexer import TradesIndexer
from src.indexer.deposits_indexer import DepositsIndexer
from src.detection.scorer import InsiderScorer

# Configure logging
logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)
console = Console()


# ─── Score Display Helpers ──────────────────────────────────────────────────────

def _score_color(score: float) -> str:
    if score >= 80:
        return "red bold"
    if score >= 70:
        return "red"
    if score >= 50:
        return "yellow"
    return "green"


def _fmt_ts(ts: int | None) -> str:
    if not ts:
        return "N/A"
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def _print_scores_table(scores: list[dict], title: str = "Insider Trading Detection Report") -> None:
    if not scores:
        console.print("[yellow]No scores to display.[/]")
        return

    table = Table(
        title=title,
        box=box.ROUNDED,
        show_header=True,
        header_style="bold magenta",
        border_style="bright_black",
    )
    table.add_column("Wallet", style="cyan", no_wrap=True)
    table.add_column("Score", justify="right", min_width=6)
    table.add_column("Age", justify="right", min_width=5)
    table.add_column("Conc.", justify="right", min_width=5)
    table.add_column("Timing", justify="right", min_width=6)
    table.add_column("Size", justify="right", min_width=5)
    table.add_column("Manip.", justify="right", min_width=6)
    table.add_column("Vel.", justify="right", min_width=5)
    table.add_column("Flagged", justify="center", min_width=7)
    table.add_column("Trades", justify="right", min_width=6)
    table.add_column("Markets", justify="right", min_width=7)
    table.add_column("Volume (USDC)", justify="right", min_width=12)

    for s in scores:
        score_val = s["total_score"]
        color = _score_color(score_val)
        flagged_str = "[red bold]YES[/]" if s.get("is_flagged") else "[green]no[/]"
        short_wallet = s["wallet_address"][:8] + "..." + s["wallet_address"][-6:]

        table.add_row(
            short_wallet,
            f"[{color}]{score_val:.1f}[/]",
            f"{s['wallet_age_score']:.0f}",
            f"{s['concentration_score']:.0f}",
            f"{s['timing_score']:.0f}",
            f"{s['size_score']:.0f}",
            f"{s['manipulability_score']:.0f}",
            f"{s['velocity_score']:.0f}",
            flagged_str,
            str(s.get("num_trades", 0)),
            str(s.get("num_markets", 0)),
            f"${s.get('total_usdc_volume', 0):,.0f}",
        )

    console.print(table)
    flagged_count = sum(1 for s in scores if s.get("is_flagged"))
    console.print(
        f"\nShowing [bold]{len(scores)}[/] wallet(s), "
        f"[red bold]{flagged_count}[/] flagged "
        f"(threshold: {config.SUSPICIOUS_SCORE_THRESHOLD:.0f}/100)\n"
    )


def _print_wallet_detail(wallet: str, score: dict) -> None:
    color = _score_color(score["total_score"])
    flagged = score.get("is_flagged", False)

    title_text = Text(f" Wallet: {wallet} ", style="bold white")
    panel_style = "red" if flagged else "green"

    console.print(Panel(title_text, style=panel_style))
    console.print(f"  Total Score:     [{color}]{score['total_score']:.1f} / 100[/{color}]")
    console.print(
        "  Status:          [red bold]INSIDER FLAGGED[/]"
        if flagged else
        "  Status:          [green]Not flagged[/]"
    )
    console.print(f"  Trades:          {score.get('num_trades', 0)}")
    console.print(f"  Unique Markets:  {score.get('num_markets', 0)}")
    console.print(f"  USDC Volume:     ${score.get('total_usdc_volume', 0):,.2f}")
    console.print(f"  First Trade:     {_fmt_ts(score.get('first_trade_ts'))}")
    console.print(f"  Last Trade:      {_fmt_ts(score.get('last_trade_ts'))}")
    console.print()
    console.print("  [bold]Factor Breakdown[/] (higher = more suspicious):")

    factors = [
        ("Concentration  ", "concentration_score",   "0.35", "How few markets traded"),
        ("Position Size  ", "size_score",             "0.20", "Total position / market liquidity"),
        ("Wallet Age     ", "wallet_age_score",       "0.15", "Time from deposit to first trade"),
        ("Entry Timing   ", "timing_score",           "0.15", "Closeness to market resolution"),
        ("Manipulability ", "manipulability_score",   "0.10", "Market liquidity susceptibility"),
        ("Velocity       ", "velocity_score",         "0.05", "Speed of first trade after deposit"),
    ]

    for label, key, weight, description in factors:
        val = score.get(key, 0)
        bar_len = int(val / 5)  # max 20 chars bar
        bar = "█" * bar_len + "░" * (20 - bar_len)
        score_color = _score_color(val)
        console.print(
            f"    {label} (w={weight}): [{score_color}]{val:>5.1f}[/] [{bar}]  {description}"
        )

    console.print()


# ─── Command Handlers ──────────────────────────────────────────────────────────

def cmd_index(args) -> None:
    from datetime import datetime as _dt
    db = Database()
    fetcher = MarketFetcher(db)
    indexer = TradesIndexer(db, market_fetcher=fetcher)
    deposit_indexer = DepositsIndexer(db)
    scorer = InsiderScorer(db)

    start_date = _dt.utcfromtimestamp(config.START_TIMESTAMP).strftime("%Y-%m-%d")

    console.rule(f"[bold cyan]Step 1/4: Indexing OrderFilled events (subgraph, since {start_date})[/]")
    console.print("  1a) General market — all trades since start date…")
    indexer.index_historical()
    console.print(f"  1b) Known insider wallets — all-time trades for {len(config.KNOWN_INSIDER_WALLETS)} wallets…")
    indexer.index_historical(wallets=config.KNOWN_INSIDER_WALLETS)
    console.print()

    console.rule("[bold cyan]Step 2/4: Enriching trades with market metadata[/]")
    console.print("  Fetching market data on-demand for each unique token ID in trades…")
    fetcher.enrich_trades_with_markets()
    console.print()

    console.rule("[bold cyan]Step 3/4: Pre-scoring all wallets (without deposit data)[/]")
    console.print("  Scoring on 4 factors to find suspicious wallets before fetching deposits…")
    pre_results = scorer.score_all_wallets()
    pre_flagged = [r["wallet_address"] for r in pre_results if r.get("is_flagged")]
    console.print(
        f"  [green]✓[/] {len(pre_results)} wallets scored, "
        f"[red bold]{len(pre_flagged)}[/] flagged — fetching deposits only for flagged wallets\n"
    )

    console.rule(f"[bold cyan]Step 4/4: Indexing USDC.e deposits ({len(pre_flagged)} flagged wallets only)[/]")
    console.print(f"  Skipping {len(pre_results) - len(pre_flagged)} non-suspicious wallets")
    for i, wallet in enumerate(pre_flagged):
        deposit_indexer.index_wallet(wallet)
        if (i + 1) % 50 == 0:
            console.print(f"  Deposits: {i + 1}/{len(pre_flagged)} done")

    # Re-score flagged wallets now that deposits are available
    if pre_flagged:
        console.print("  Re-scoring flagged wallets with deposit data…")
        for wallet in pre_flagged:
            scorer.score_wallet(wallet)
    console.print()

    console.print("[bold green]✓ Indexing complete![/]")
    console.print("  Run [cyan]python main.py report[/] to see flagged wallets.")


def cmd_monitor(args) -> None:
    db = Database()
    fetcher = MarketFetcher(db)
    indexer = TradesIndexer(db, market_fetcher=fetcher)
    deposit_indexer = DepositsIndexer(db)
    scorer = InsiderScorer(db)

    console.print(
        Panel(
            f"[bold cyan]Live Monitor[/] — Alchemy WebSocket subscription\n"
            f"Real-time [bold]OrderFilled[/] events from both CTF Exchange contracts\n"
            f"Background deposit indexing + scoring every [bold]60s[/]\n"
            f"Press [bold]Ctrl-C[/] to stop",
            title="Polymarket Insider Detection",
            border_style="cyan",
        )
    )

    def _background_loop():
        while True:
            try:
                deposit_indexer.index_all_wallets()
                results = scorer.score_all_wallets()
                flagged = [r for r in results if r.get("is_flagged")]
                if flagged:
                    console.print(
                        f"\n[red bold]⚠  {len(flagged)} wallet(s) flagged![/]"
                    )
                    _print_scores_table(flagged, title="Newly Flagged Wallets")
            except Exception as exc:
                logger.error("Background loop error: %s", exc)
            time.sleep(60)

    bg = threading.Thread(target=_background_loop, daemon=True)
    bg.start()

    indexer.poll_live()


def cmd_analyze(args) -> None:
    db = Database()
    fetcher = MarketFetcher(db)
    indexer = TradesIndexer(db, market_fetcher=fetcher)
    deposit_indexer = DepositsIndexer(db)
    scorer = InsiderScorer(db)

    wallets = args.wallets
    console.print(f"\n[bold cyan]Analyzing {len(wallets)} wallet(s)...[/]\n")

    # Fetch trades for these specific wallets from subgraph (all time, no window limit)
    console.print(f"  [dim]→ Fetching trades from subgraph for {len(wallets)} wallet(s)…[/]")
    indexer.index_historical(wallets=wallets)

    console.print(f"  [dim]→ Enriching market data...[/]")
    fetcher.enrich_trades_with_markets()

    for wallet in wallets:
        console.print(f"  [dim]→ Fetching deposit for {wallet}[/]")
        deposit_indexer.index_wallet(wallet)

        console.print(f"  [dim]→ Computing score...[/]")
        result = scorer.score_wallet(wallet)

        if not result:
            console.print(f"  [yellow]No trade data found for {wallet}[/]\n")
            continue

        _print_wallet_detail(wallet, result)


def cmd_report(args) -> None:
    db = Database()
    scores = db.get_latest_scores(
        flagged_only=not args.all,
        limit=args.limit,
    )
    if not scores:
        console.print(
            "[yellow]No scores found.[/] Run [cyan]python main.py index[/] "
            "then [cyan]python main.py analyze[/] or [cyan]python main.py validate[/]."
        )
        return
    title = "All Wallets" if args.all else "Flagged Insider Wallets"
    _print_scores_table(scores, title=title)


def cmd_validate(args) -> None:
    """
    Analyze all 4 documented insider wallets.
    These wallets should all score > 70 to validate algorithm correctness.
    """
    console.print(
        Panel(
            "[bold]Validating algorithm against 4 known insider wallets[/]\n\n"
            "All wallets should score [red bold]> 70[/] and be flagged.",
            title="Algorithm Validation",
            border_style="yellow",
        )
    )

    wallets = config.KNOWN_INSIDER_WALLETS
    labels = {
        "0xee50a31c3f5a7c77824b12a941a54388a2827ed6": "Google d4vd market",
        "0x6baf05d193692bb208d616709e27442c910a94c5": "Maduro out / SBet365",
        "0x0afc7ce56285bde1fbe3a75efaffdfc86d6530b2": "Israel Iran ricosuave",
        "0x7f1329ade2ec162c6f8791dad99125e0dc49801c": "Trump pardon CZ gj1",
    }

    db = Database()
    fetcher = MarketFetcher(db)
    indexer = TradesIndexer(db, market_fetcher=fetcher)
    deposit_indexer = DepositsIndexer(db)
    scorer = InsiderScorer(db)

    # Step 1: Index ONLY these 4 wallets' trades (no time limit, fast)
    console.rule("[bold cyan]Step 1/3: Fetching trades for 4 known insider wallets[/]")
    console.print("  Querying Polymarket subgraph with maker_in filter — no time limit…")
    n = indexer.index_historical(wallets=wallets)
    console.print(f"  [green]✓[/] {n} trade(s) indexed\n")

    # Step 2: Enrich with market metadata
    console.rule("[bold cyan]Step 2/3: Enriching market metadata[/]")
    fetcher.enrich_trades_with_markets()
    console.print()

    # Step 3: Deposits + score each wallet
    console.rule("[bold cyan]Step 3/3: Indexing deposits & scoring[/]")
    results = []
    for wallet in wallets:
        label = labels.get(wallet.lower(), "Unknown")
        console.print(f"\n[bold]▶ {label}[/]")
        console.print(f"  [dim]{wallet}[/]")

        deposit_indexer.index_wallet(wallet)
        result = scorer.score_wallet(wallet)

        if result:
            results.append(result)
            _print_wallet_detail(wallet, result)
        else:
            console.print(
                "  [yellow]No trade data found.[/] "
                "This wallet may not be in the subgraph yet.\n"
            )

    # Summary
    if results:
        console.rule("[bold]Validation Summary[/]")
        _print_scores_table(results, title="Known Insider Wallet Scores")
        passed = sum(1 for r in results if r.get("is_flagged"))
        console.print(
            f"[bold]Result: {passed}/{len(results)} known insiders correctly flagged[/]"
        )
        if passed == len(results):
            console.print("[green bold]✓ All known insiders detected![/]")
        else:
            console.print(
                f"[yellow]⚠ {len(results)-passed} missed. "
                "Consider indexing more historical blocks or adjusting thresholds.[/]"
            )


# ─── Argument Parser ───────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        prog="polymarket-insider",
        description="Polymarket Insider Trading Detection System",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # index
    p_index = sub.add_parser(
        "index",
        help="Backfill historical trades (subgraph) + USDC.e deposits",
    )
    p_index.set_defaults(func=cmd_index)

    # monitor
    p_monitor = sub.add_parser("monitor", help="Live monitoring via Alchemy WebSocket")
    p_monitor.set_defaults(func=cmd_monitor)

    # analyze
    p_analyze = sub.add_parser("analyze", help="Score specific wallet address(es)")
    p_analyze.add_argument("wallets", nargs="+", help="Wallet address(es) to analyze")
    p_analyze.set_defaults(func=cmd_analyze)

    # report
    p_report = sub.add_parser("report", help="Display scored wallets from the database")
    p_report.add_argument("--limit", type=int, default=50, help="Max wallets to show")
    p_report.add_argument("--all", action="store_true", help="Include non-flagged wallets")
    p_report.set_defaults(func=cmd_report)

    # validate
    p_validate = sub.add_parser(
        "validate",
        help="Test algorithm against 4 documented insider wallets",
    )
    p_validate.set_defaults(func=cmd_validate)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
