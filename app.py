"""
Polymarket Insider Trading Detection — Streamlit App
Run: streamlit run app.py
"""
import os
import sys
import threading
import time
import logging
from datetime import datetime, timezone
from typing import Optional

import streamlit as st
import plotly.graph_objects as go
import pandas as pd

sys.path.insert(0, os.path.dirname(__file__))
import config

# ─── Page config (must be the FIRST Streamlit call) ────────────────────────────
st.set_page_config(
    page_title="Polymarket Insider Detector",
    page_icon="🔍",
    layout="wide",
    initial_sidebar_state="expanded",
)


# ─── Thread-safe task state (module-level, survives reruns) ────────────────────

_task_lock = threading.Lock()
_task: dict = {
    "running": False,
    "label":   "",
    "logs":    [],
}


def _task_log(msg: str) -> None:
    ts = datetime.now().strftime("%H:%M:%S")
    with _task_lock:
        _task["logs"].append(f"`{ts}` {msg}")
        _task["logs"] = _task["logs"][-300:]          # keep last 300 lines


class _LogHandler(logging.Handler):
    def emit(self, record):
        _task_log(self.format(record))


logging.getLogger().addHandler(_LogHandler())
logging.getLogger().setLevel(logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


# ─── CSS ───────────────────────────────────────────────────────────────────────

def _css() -> None:
    st.markdown("""
<style>
/* ── Base ── */
[data-testid="stAppViewContainer"] { background: #0d1117; }
[data-testid="stSidebar"]          { background: #161b22; border-right: 1px solid #30363d; }
[data-testid="stSidebar"] *        { color: #e6edf3 !important; }

/* ── Sidebar nav radio ── */
[data-testid="stSidebar"] label          { font-size: 15px !important; padding: 6px 4px; }
[data-testid="stSidebar"] [role="radio"] { accent-color: #7c6af7; }

/* ── Metric cards ── */
[data-testid="stMetric"]                 { background: #161b22; border: 1px solid #30363d; border-radius: 8px; padding: 14px 20px; }
[data-testid="stMetricLabel"]            { color: #8b949e !important; font-size: 13px; }
[data-testid="stMetricValue"]            { color: #e6edf3 !important; font-size: 28px; font-weight: 700; }
[data-testid="stMetricDelta"]            { font-size: 13px; }

/* ── Buttons ── */
.stButton > button {
    background: #7c6af7; color: white; border: none;
    border-radius: 6px; padding: 8px 20px;
    font-size: 14px; font-weight: 600; cursor: pointer;
    transition: background 0.15s;
}
.stButton > button:hover { background: #6655d4; }

/* ── Inputs ── */
.stTextInput > div > div > input {
    background: #1c2128 !important; color: #e6edf3 !important;
    border: 1px solid #30363d !important; border-radius: 6px;
}
.stNumberInput > div > div > input {
    background: #1c2128 !important; color: #e6edf3 !important;
    border: 1px solid #30363d !important;
}
.stSelectbox > div > div {
    background: #1c2128 !important; color: #e6edf3 !important;
    border: 1px solid #30363d !important;
}

/* ── Dataframe ── */
[data-testid="stDataFrame"] { border: 1px solid #30363d; border-radius: 8px; }

/* ── Info / warning / error boxes ── */
[data-testid="stAlert"]            { border-radius: 6px; }

/* ── Tabs ── */
[data-testid="stTab"]              { background: #161b22; border-radius: 6px 6px 0 0; }

/* ── Code / log ── */
.log-box {
    background: #0a0c12; border: 1px solid #30363d; border-radius: 6px;
    padding: 12px 14px; font-family: 'Consolas', monospace;
    font-size: 12px; color: #8b949e; max-height: 280px;
    overflow-y: auto; white-space: pre-wrap;
}

/* ── Divider ── */
hr { border-color: #30363d; }

/* ── Score badge ── */
.badge-flagged {
    display: inline-block; background: #da3633; color: white;
    border-radius: 4px; padding: 4px 12px; font-weight: 700;
    font-size: 14px; letter-spacing: 0.5px;
}
.badge-ok {
    display: inline-block; background: #238636; color: white;
    border-radius: 4px; padding: 4px 12px; font-weight: 700;
    font-size: 14px;
}
.score-big { font-size: 56px; font-weight: 800; line-height: 1; }

/* ── Section headers ── */
h1, h2, h3 { color: #e6edf3 !important; }
p, li       { color: #8b949e; }
</style>
""", unsafe_allow_html=True)


# ─── Session state defaults ────────────────────────────────────────────────────

def _init() -> None:
    defaults = {
        "analyze_result": None,
        "report_data":    None,
        "validate_data":  None,
    }
    for k, v in defaults.items():
        if k not in st.session_state:
            st.session_state[k] = v


# ─── Helpers ───────────────────────────────────────────────────────────────────

def _score_color(score: float) -> str:
    if score >= 70: return "#f85149"
    if score >= 45: return "#d29922"
    return "#3fb950"


def _fmt_ts(ts) -> str:
    if not ts:
        return "—"
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d  %H:%M UTC")
    except Exception:
        return "—"


def _run_task(fn, label: str) -> None:
    """Start fn() in a daemon thread, guarding against double-starts."""
    if _task["running"]:
        st.warning("⏳ A task is already running. Please wait.")
        return
    _task["running"] = True
    _task["label"]   = label
    _task["logs"]    = []

    def _wrapper():
        try:
            fn()
        except Exception as exc:
            _task_log(f"[ERROR] {exc}")
        finally:
            _task["running"] = False
            _task["label"]   = ""

    threading.Thread(target=_wrapper, daemon=True).start()


def _status_widget() -> None:
    """Sidebar status indicator + log tail."""
    with _task_lock:
        running = _task["running"]
        label   = _task["label"]
        logs    = list(_task["logs"])

    if running:
        st.sidebar.info(f"⏳ **{label}**")
        st.sidebar.caption("Auto-refreshing…")
        time.sleep(1.5)
        st.rerun()
    else:
        st.sidebar.success("● Ready")

    if logs:
        with st.sidebar.expander("Activity log", expanded=False):
            log_text = "\n".join(logs[-40:])
            st.markdown(f'<div class="log-box">{log_text}</div>', unsafe_allow_html=True)


def _factor_chart(result: dict) -> go.Figure:
    """Horizontal bar chart for the 6 scoring factors."""
    factor_defs = [
        ("Velocity (5%)",        "velocity_score"),
        ("Manipulability (10%)", "manipulability_score"),
        ("Position Size (15%)",  "size_score"),
        ("Entry Timing (20%)",   "timing_score"),
        ("Concentration (25%)",  "concentration_score"),
        ("Wallet Age (25%)",     "wallet_age_score"),
    ]
    names  = [f[0] for f in factor_defs]
    scores = [result.get(f[1], 0) for f in factor_defs]
    colors = [_score_color(s) for s in scores]

    fig = go.Figure(go.Bar(
        x=scores,
        y=names,
        orientation="h",
        marker_color=colors,
        text=[f"{s:.0f}" for s in scores],
        textposition="outside",
        textfont=dict(color="#e6edf3", size=13),
        hovertemplate="%{y}: <b>%{x:.1f}</b><extra></extra>",
    ))
    fig.update_layout(
        xaxis=dict(range=[0, 115], gridcolor="#21262d", color="#8b949e",
                   tickfont=dict(color="#8b949e"), title="Score (0 – 100)"),
        yaxis=dict(gridcolor="#21262d", color="#8b949e",
                   tickfont=dict(color="#e6edf3", size=13)),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        height=280,
        margin=dict(l=10, r=60, t=10, b=30),
        font=dict(color="#e6edf3"),
        showlegend=False,
    )
    return fig


# ─── Page: Index ───────────────────────────────────────────────────────────────

def page_index() -> None:
    st.title("🗂  Index Blockchain Data")
    st.caption("Backfill historical trades and deposits, or start a live monitor.")
    st.divider()

    col1, col2 = st.columns([2, 3])

    with col1:
        st.subheader("Configuration")
        from datetime import datetime as _dt
        _ts = config.START_TIMESTAMP
        _dt_str = _dt.utcfromtimestamp(_ts).strftime("%Y-%m-%d")
        st.info(
            f"Historical indexing starts from **{_dt_str}** "
            f"(~{int((time.time()-_ts)/86400)} days ago).\n\n"
            f"Override: set `START_TIMESTAMP` env var.",
            icon="ℹ️"
        )
        st.caption(f"Subgraph page size: **{config.SUBGRAPH_PAGE_SIZE}**  |  "
                   f"Flag threshold: **{config.SUSPICIOUS_SCORE_THRESHOLD:.0f}** / 100")

        st.subheader("Actions")
        c1, c2 = st.columns(2)
        run_historical = c1.button("▶  Index Historical", use_container_width=True)
        run_monitor    = c2.button("◉  Start Monitor",    use_container_width=True)
        stop_monitor   = st.button("■  Stop Monitor", use_container_width=True)

        if stop_monitor:
            st.session_state["stop_monitor"] = True
            st.info("Monitor will stop after the current poll.")

    with col2:
        st.subheader("Pipeline Steps")
        steps = [
            ("1", "Index OrderFilled events (subgraph)",
             "Polymarket Goldsky subgraph — GraphQL cursor pagination, no RPC limits, resumes from checkpoint"),
            ("2", "Enrich trades with market metadata",
             "On-demand Gamma API lookup per unique token ID — only fetches what's needed"),
            ("3", "Index first USDC.e deposit per wallet",
             "Alchemy `getAssetTransfers` (primary) or chunked eth_getLogs (fallback)"),
        ]
        for n, title, desc in steps:
            with st.container():
                cols = st.columns([0.08, 0.92])
                cols[0].markdown(f"**`{n}`**")
                cols[1].markdown(f"**{title}**  \n{desc}")

    # ── Run historical indexing
    if run_historical:
        def _historical():
            from src.db.database import Database
            from src.indexer.market_fetcher import MarketFetcher
            from src.indexer.trades_indexer import TradesIndexer
            from src.indexer.deposits_indexer import DepositsIndexer

            db  = Database()
            fe  = MarketFetcher(db)
            idx = TradesIndexer(db, market_fetcher=fe)
            dep = DepositsIndexer(db)

            from src.detection.scorer import InsiderScorer
            sc = InsiderScorer(db)

            _task_log("Step 1/4 — Indexing OrderFilled events (subgraph)…")
            idx.index_historical()
            _task_log("Step 1/4 ✓")

            _task_log("Step 2/4 — Enriching trades with market metadata…")
            fe.enrich_trades_with_markets()
            _task_log("Step 2/4 ✓")

            _task_log("Step 3/4 — Pre-scoring all wallets (4 factors, no deposit data)…")
            pre_results = sc.score_all_wallets()
            pre_flagged = [r["wallet_address"] for r in pre_results if r.get("is_flagged")]
            _task_log(f"Step 3/4 ✓ — {len(pre_results)} scored, {len(pre_flagged)} flagged")

            _task_log(f"Step 4/4 — Fetching deposits for {len(pre_flagged)} flagged wallets only…")
            for wallet in pre_flagged:
                dep.index_wallet(wallet)
            for wallet in pre_flagged:
                sc.score_wallet(wallet)
            _task_log("Step 4/4 ✓  —  Indexing complete!")

        _run_task(_historical, "Historical Indexing")
        st.rerun()

    # ── Live monitor
    if run_monitor:
        st.session_state["stop_monitor"] = False

        def _monitor():
            from src.db.database import Database
            from src.indexer.market_fetcher import MarketFetcher
            from src.indexer.trades_indexer import TradesIndexer
            from src.indexer.deposits_indexer import DepositsIndexer
            from src.detection.scorer import InsiderScorer
            from src.utils.web3_helpers import get_w3, retry_sync

            db  = Database()
            idx = TradesIndexer(db, market_fetcher=MarketFetcher(db))
            dep = DepositsIndexer(db)
            sc  = InsiderScorer(db)
            w3  = get_w3()
            tick = 0

            _task_log("Live monitor started (polling every 12 s)")
            while not st.session_state.get("stop_monitor", False):
                try:
                    resume = idx.get_resume_block()
                    latest = retry_sync(w3.eth.get_block_number)
                    if latest >= resume:
                        new = idx.index_range(resume, latest)
                        if new:
                            _task_log(f"New trades: {new} (block {latest:,})")
                    tick += 1
                    if tick % 5 == 0:
                        dep.index_all_wallets()
                        results = sc.score_all_wallets()
                        flagged = [r for r in results if r.get("is_flagged")]
                        if flagged:
                            _task_log(f"⚠ {len(flagged)} wallets flagged!")
                except Exception as exc:
                    _task_log(f"[ERROR] {exc}")
                time.sleep(12)
            _task_log("Monitor stopped.")

        _run_task(_monitor, "Live Monitor")
        st.rerun()


# ─── Page: Analyze ─────────────────────────────────────────────────────────────

def page_analyze() -> None:
    st.title("🔍  Analyze Wallet")
    st.caption("Score a single wallet address for insider trading signals.")
    st.divider()

    with st.form("analyze_form"):
        wallet = st.text_input(
            "Wallet Address",
            placeholder="0x…",
            help="Checksummed or lowercase Polygon wallet address",
        )
        submitted = st.form_submit_button("Analyze →", use_container_width=False)

    if submitted and wallet.strip():
        wallet = wallet.strip()
        st.session_state["analyze_result"] = None

        def _analyze():
            from src.db.database import Database
            from src.indexer.market_fetcher import MarketFetcher
            from src.indexer.deposits_indexer import DepositsIndexer
            from src.detection.scorer import InsiderScorer

            db  = Database()
            dep = DepositsIndexer(db)
            fe  = MarketFetcher(db)
            sc  = InsiderScorer(db)

            _task_log(f"Fetching deposit for {wallet[:14]}…")
            dep.index_wallet(wallet)
            fe.enrich_trades_with_markets()
            _task_log("Computing score…")
            result = sc.score_wallet(wallet)
            st.session_state["analyze_result"] = result or "NOT_FOUND"
            _task_log("Done.")

        _run_task(_analyze, f"Analyzing {wallet[:14]}…")
        st.rerun()

    result = st.session_state.get("analyze_result")

    if result is None:
        st.info("Enter a wallet address above and click **Analyze →**")
        return

    if result == "NOT_FOUND":
        st.warning(
            "No trade data found for this wallet in the indexed block range.  \n"
            "Run **Index Historical** first, or try a different start block."
        )
        return

    # ── Score header ──────────────────────────────────────────────────────────
    total   = result["total_score"]
    flagged = result.get("is_flagged", False)
    col     = _score_color(total)

    hdr_l, hdr_r = st.columns([1, 3])

    with hdr_l:
        st.markdown(
            f'<div style="text-align:center">'
            f'<div class="score-big" style="color:{col}">{total:.0f}</div>'
            f'<div style="color:#8b949e;font-size:14px">/ 100</div>'
            f'<br>'
            f'{"<span class=badge-flagged>⚠  INSIDER FLAGGED</span>" if flagged else "<span class=badge-ok>✓  Not Flagged</span>"}'
            f'</div>',
            unsafe_allow_html=True,
        )

    with hdr_r:
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Trades",       result.get("num_trades", 0))
        m2.metric("Markets",      result.get("num_markets", 0))
        m3.metric("USDC Volume",  f"${result.get('total_usdc_volume', 0):,.0f}")
        m4.metric("First Trade",  _fmt_ts(result.get("first_trade_ts")))

    st.divider()

    # ── Factor breakdown chart ────────────────────────────────────────────────
    st.subheader("Factor Breakdown")
    st.caption("Each factor scored 0 – 100.  Weighted total = insider suspicion score.")
    st.plotly_chart(_factor_chart(result), use_container_width=True)

    # ── Factor table ─────────────────────────────────────────────────────────
    factor_rows = [
        ("Wallet Age",     "wallet_age_score",     "25%", "Time from first USDC.e deposit to first trade"),
        ("Concentration",  "concentration_score",   "25%", "How few unique markets the wallet traded"),
        ("Entry Timing",   "timing_score",           "20%", "How close to market resolution trades were placed"),
        ("Position Size",  "size_score",             "15%", "Trade size relative to market liquidity"),
        ("Manipulability", "manipulability_score",   "10%", "How illiquid / manipulation-prone the market is"),
        ("Velocity",       "velocity_score",         " 5%", "Speed of first trade after initial deposit"),
    ]
    df_factors = pd.DataFrame([
        {
            "Factor":  row[0],
            "Weight":  row[2],
            "Score":   result.get(row[1], 0),
            "Description": row[3],
        }
        for row in factor_rows
    ])
    st.dataframe(
        df_factors,
        column_config={
            "Score": st.column_config.ProgressColumn(
                "Score", min_value=0, max_value=100, format="%.0f"
            ),
        },
        hide_index=True,
        use_container_width=True,
    )

    # ── Raw wallet detail ─────────────────────────────────────────────────────
    with st.expander("Raw score data"):
        st.json({k: v for k, v in result.items() if k not in ("computed_at",)})


# ─── Page: Report ──────────────────────────────────────────────────────────────

def page_report() -> None:
    st.title("📊  Insider Report")
    st.caption("All wallets scored in the database, ranked by suspicion score.")
    st.divider()

    ctrl1, ctrl2, ctrl3 = st.columns([1, 1, 4])
    flagged_only = ctrl1.checkbox("Flagged only", value=True)
    refresh      = ctrl2.button("⟳  Refresh", use_container_width=True)
    limit        = ctrl3.slider("Max rows", 20, 500, 100, step=20)

    if refresh or st.session_state["report_data"] is None:
        def _load():
            from src.db.database import Database
            scores = Database().get_latest_scores(
                flagged_only=flagged_only, limit=limit)
            st.session_state["report_data"] = scores
            _task_log(f"Report loaded: {len(scores)} wallets")

        _run_task(_load, "Loading report")
        st.rerun()

    scores = st.session_state["report_data"]
    if not scores:
        st.info("No data yet. Run **Index Historical** then refresh.")
        return

    flagged_n = sum(1 for s in scores if s.get("is_flagged"))

    c1, c2, c3 = st.columns(3)
    c1.metric("Wallets shown",  len(scores))
    c2.metric("Flagged",        flagged_n,
              delta=f"{flagged_n/max(1,len(scores))*100:.1f}%")
    c3.metric("Threshold",      f"{config.SUSPICIOUS_SCORE_THRESHOLD:.0f} / 100")

    st.divider()

    # Build display dataframe
    rows = []
    for s in scores:
        addr = s["wallet_address"]
        rows.append({
            "Wallet":           f"{addr[:10]}…{addr[-6:]}",
            "Full Address":     addr,
            "Score":            round(s.get("total_score", 0), 1),
            "Flagged":          bool(s.get("is_flagged", False)),
            "Age":              round(s.get("wallet_age_score", 0), 0),
            "Concentration":    round(s.get("concentration_score", 0), 0),
            "Timing":           round(s.get("timing_score", 0), 0),
            "Size":             round(s.get("size_score", 0), 0),
            "Manipulability":   round(s.get("manipulability_score", 0), 0),
            "Velocity":         round(s.get("velocity_score", 0), 0),
            "Trades":           s.get("num_trades", 0),
            "Markets":          s.get("num_markets", 0),
            "USDC Volume":      round(s.get("total_usdc_volume", 0), 2),
            "First Trade":      _fmt_ts(s.get("first_trade_ts")),
        })

    df = pd.DataFrame(rows)

    st.dataframe(
        df,
        column_config={
            "Score": st.column_config.ProgressColumn(
                "Score", min_value=0, max_value=100, format="%.1f",
            ),
            "Flagged": st.column_config.CheckboxColumn("Flagged"),
            "Full Address": st.column_config.LinkColumn(
                "Address", display_text=r"0x[0-9a-fA-F]{4}…",
            ),
            "USDC Volume": st.column_config.NumberColumn(
                "USDC Vol", format="$%.0f",
            ),
        },
        hide_index=True,
        use_container_width=True,
        height=500,
    )

    # Download
    csv = df.to_csv(index=False)
    st.download_button(
        "⬇  Export CSV", csv,
        file_name=f"insider_report_{datetime.now().strftime('%Y%m%d_%H%M')}.csv",
        mime="text/csv",
    )


# ─── Page: Validate ────────────────────────────────────────────────────────────

def page_validate() -> None:
    st.title("✅  Validate Algorithm")
    st.caption(
        "Score the 4 publicly documented insider wallets. "
        "All should receive a score ≥ 70 and be flagged."
    )
    st.divider()

    WALLETS = {
        "0xee50a31c3f5a7c77824b12a941a54388a2827ed6": ("Alpha Raccoon", "Google d4vd market"),
        "0x6baf05d193692bb208d616709e27442c910a94c5": ("SBet365",       "Maduro out"),
        "0x0afc7ce56285bde1fbe3a75efaffdfc86d6530b2": ("Ricosuave",     "Israel-Iran strikes"),
        "0x7f1329ade2ec162c6f8791dad99125e0dc49801c": ("gj1",           "Trump pardon CZ"),
    }

    st.subheader("Known Insider Wallets")
    for addr, (alias, case) in WALLETS.items():
        st.markdown(f"- `{addr}` — **{alias}** ({case})")

    st.divider()

    if st.button("▶  Run Validation", use_container_width=False):
        st.session_state["validate_data"] = None

        def _validate():
            from src.db.database import Database
            from src.indexer.market_fetcher import MarketFetcher
            from src.indexer.deposits_indexer import DepositsIndexer
            from src.detection.scorer import InsiderScorer

            db  = Database()
            dep = DepositsIndexer(db)
            fe  = MarketFetcher(db)
            sc  = InsiderScorer(db)
            rows = []

            for addr, (alias, case) in WALLETS.items():
                _task_log(f"Validating {alias} ({addr[:12]}…)")
                dep.index_wallet(addr)
                fe.enrich_trades_with_markets()
                result = sc.score_wallet(addr)
                rows.append({
                    "wallet":  addr,
                    "alias":   alias,
                    "case":    case,
                    "result":  result,
                })

            st.session_state["validate_data"] = rows
            _task_log("Validation complete.")

        _run_task(_validate, "Validating known wallets")
        st.rerun()

    val_data = st.session_state.get("validate_data")
    if val_data is None:
        st.info("Click **Run Validation** to test the algorithm against known insiders.")
        return

    # ── Results ───────────────────────────────────────────────────────────────
    st.subheader("Results")

    passed = 0
    cols = st.columns(len(val_data))

    for i, row in enumerate(val_data):
        result = row["result"]
        alias  = row["alias"]
        case   = row["case"]
        addr   = row["wallet"]

        with cols[i]:
            if result:
                total   = result["total_score"]
                flagged = result.get("is_flagged", False)
                if flagged:
                    passed += 1
                col = _score_color(total)
                st.markdown(
                    f'<div style="text-align:center;background:#161b22;'
                    f'border:1px solid {"#da3633" if flagged else "#238636"};'
                    f'border-radius:8px;padding:16px;">'
                    f'<div style="color:#8b949e;font-size:12px">{alias}</div>'
                    f'<div style="color:#8b949e;font-size:11px;margin-bottom:8px">{case}</div>'
                    f'<div style="font-size:42px;font-weight:800;color:{col}">{total:.0f}</div>'
                    f'<div style="font-size:11px;color:#8b949e">/ 100</div><br>'
                    f'{"<span class=badge-flagged>FLAGGED</span>" if flagged else "<span class=badge-ok>NOT FLAGGED</span>"}'
                    f'<div style="color:#8b949e;font-size:11px;margin-top:8px">'
                    f'{result.get("num_trades",0)} trades · {result.get("num_markets",0)} markets</div>'
                    f'</div>',
                    unsafe_allow_html=True,
                )
            else:
                st.markdown(
                    f'<div style="text-align:center;background:#161b22;'
                    f'border:1px solid #30363d;border-radius:8px;padding:16px;">'
                    f'<div style="color:#8b949e;font-size:12px">{alias}</div>'
                    f'<div style="font-size:28px;color:#30363d">—</div>'
                    f'<div style="color:#8b949e;font-size:12px">No data found</div>'
                    f'</div>',
                    unsafe_allow_html=True,
                )

    st.divider()

    total_wallets = len(val_data)
    if passed == total_wallets:
        st.success(f"✅  {passed}/{total_wallets} known insider wallets correctly detected!")
    elif passed > 0:
        st.warning(
            f"⚠  {passed}/{total_wallets} detected. "
            "Run **Index Historical** with an earlier start block to catch the rest."
        )
    else:
        st.error(
            "✗  0 detected. Index historical data first, then retry validation."
        )

    # Factor chart for each result
    if any(r["result"] for r in val_data):
        st.subheader("Factor Breakdown per Wallet")
        tab_labels = [r["alias"] for r in val_data if r["result"]]
        tabs = st.tabs(tab_labels)
        ti = 0
        for row in val_data:
            if not row["result"]:
                continue
            with tabs[ti]:
                st.caption(f"`{row['wallet']}`  —  {row['case']}")
                st.plotly_chart(_factor_chart(row["result"]), use_container_width=True)
            ti += 1


# ─── Sidebar ───────────────────────────────────────────────────────────────────

def _sidebar() -> str:
    with st.sidebar:
        st.markdown("## 🔍 Polymarket\n**Insider Detector**")
        st.divider()

        page = st.radio(
            "Navigation",
            ["🗂  Index", "🔍  Analyze", "📊  Report", "✅  Validate"],
            label_visibility="collapsed",
        )
        st.divider()

        st.caption("**Contracts (Polygon)**")
        st.code(f"CTF Exchange\n{config.CTF_EXCHANGE[:14]}…\n\n"
                f"USDC.e\n{config.USDC_E_TOKEN[:14]}…", language=None)
        st.divider()

        _status_widget()

    return page.strip().split("  ", 1)[-1]  # strip the emoji prefix


# ─── Main ──────────────────────────────────────────────────────────────────────

def main() -> None:
    _css()
    _init()
    page = _sidebar()

    dispatch = {
        "Index":    page_index,
        "Analyze":  page_analyze,
        "Report":   page_report,
        "Validate": page_validate,
    }
    dispatch.get(page, page_index)()


if __name__ == "__main__":
    main()
