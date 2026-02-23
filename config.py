"""
Central configuration for the Polymarket Insider Trading Detection System.
All constants, contract addresses, event topic hashes, and scoring weights live here.
"""
import os
import time
from dotenv import load_dotenv
from web3 import Web3

load_dotenv()

# ─── Polygon Contract Addresses ────────────────────────────────────────────────
CTF_EXCHANGE = Web3.to_checksum_address("0x4bfb41d5b3570defd03c39a9a4d8de6bd8b8982e")
NEG_RISK_CTF_EXCHANGE = Web3.to_checksum_address("0xc5d563a36ae78145c45a50134d48a1215220f80a")
USDC_E_TOKEN = Web3.to_checksum_address("0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174")

# ─── Event Topic Hashes (computed at import time, never hardcoded) ─────────────
# Stored as HexBytes — web3.py's eth_getLogs accepts these natively in topic filters.
# Do NOT call .hex() here; HexBytes are the correct type for filter_params["topics"].

# OrderFilled(bytes32 indexed, address indexed, address indexed, uint256, uint256, uint256, uint256, uint256)
ORDER_FILLED_TOPIC = Web3.keccak(
    text="OrderFilled(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)"
)

# Transfer(address indexed, address indexed, uint256)
TRANSFER_TOPIC = Web3.keccak(
    text="Transfer(address,address,uint256)"
)

# ─── RPC Configuration ─────────────────────────────────────────────────────────
POLYGON_RPC_HTTP = os.getenv("POLYGON_RPC_HTTP", "https://polygon-rpc.com")

# Historical indexing: default to ~last 4 months on Polygon (~2s/block, 60M = ~Feb 2024)
START_BLOCK = int(os.getenv("START_BLOCK", "60000000"))
CHUNK_SIZE = int(os.getenv("CHUNK_SIZE", "2000"))
MAX_RETRIES = int(os.getenv("MAX_RETRIES", "5"))
RETRY_BACKOFF_BASE = float(os.getenv("RETRY_BACKOFF_BASE", "2.0"))

# ─── Supabase ──────────────────────────────────────────────────────────────────
SUPABASE_URL = os.getenv("SUPABASE_URL", "")
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "")

# ─── Polymarket APIs ───────────────────────────────────────────────────────────
GAMMA_API_BASE = "https://gamma-api.polymarket.com"
DATA_API_BASE  = "https://data-api.polymarket.com"

# ─── Polymarket Subgraph (Goldsky) — for historical trade indexing ─────────────
# Official endpoint from https://docs.polymarket.com/developers/subgraph/overview
SUBGRAPH_ENDPOINT = os.getenv(
    "SUBGRAPH_ENDPOINT",
    "https://api.goldsky.com/api/public/project_cl6mb8i9h0003e201j6li0diw/subgraphs/orderbook-subgraph/0.0.1/gn",
)
SUBGRAPH_PAGE_SIZE = int(os.getenv("SUBGRAPH_PAGE_SIZE", "1000"))

# Unix timestamp to start historical indexing from (default: ~3 weeks ago).
# 3 weeks is enough to demonstrate the system working without hours of indexing.
# Override via env: START_TIMESTAMP=1735689600 (Jan 1 2025) for broader coverage.
START_TIMESTAMP = int(os.getenv("START_TIMESTAMP", str(int(time.time()) - 21 * 24 * 3600)))

# ─── Alchemy WebSocket — for live monitoring ────────────────────────────────────
# Derived from the HTTP RPC URL by swapping the scheme.
POLYGON_RPC_WSS = os.getenv(
    "POLYGON_RPC_WSS",
    POLYGON_RPC_HTTP.replace("https://", "wss://").replace("http://", "ws://"),
)

# ─── Detection ─────────────────────────────────────────────────────────────────
SUSPICIOUS_SCORE_THRESHOLD = float(os.getenv("SUSPICIOUS_SCORE_THRESHOLD", "70.0"))

# Factor weights — must sum to 1.0
# Rationale for distribution:
#   concentration 0.35 — trading in very few markets is the strongest signal
#   position_size 0.20 — large total exposure in one market is highly suspicious
#   timing        0.15 — some insiders position late (close to resolution)
#   wallet_age    0.15 — new wallet opened specifically for one market
#   manipulability0.10 — illiquid markets easier for insiders to exploit
#   velocity      0.05 — fast deposit→trade is a minor corroborating signal
WEIGHTS = {
    "wallet_age":    0.15,
    "concentration": 0.35,
    "entry_timing":  0.15,
    "position_size": 0.20,
    "manipulability":0.10,
    "velocity":      0.05,
}

# ─── Known Insider Wallets (for validation) ────────────────────────────────────
KNOWN_INSIDER_WALLETS = [
    "0xee50a31c3f5a7c77824b12a941a54388a2827ed6",  # Google d4vd market
    "0x6baf05d193692bb208d616709e27442c910a94c5",  # Maduro out / SBet365
    "0x0afc7ce56285bde1fbe3a75efaffdfc86d6530b2",  # Israel Iran ricosuave
    "0x7f1329ade2ec162c6f8791dad99125e0dc49801c",  # Trump pardon CZ gj1
]

# ─── Logging ───────────────────────────────────────────────────────────────────
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")

# ─── Misc ──────────────────────────────────────────────────────────────────────
# USDC.e has 6 decimal places
USDC_DECIMALS = 6
USDC_SCALE = 10 ** USDC_DECIMALS

# Earliest block to search for USDC.e deposits (USDC.e deploy block on Polygon)
USDC_DEPLOY_BLOCK = 6_000_000
