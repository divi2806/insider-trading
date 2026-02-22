"""
Web3/RPC utilities: connection management, retry logic, ABI decoding,
block timestamp caching, and eth_getLogs helper.
"""
import logging
import time
from typing import Any, Callable, TypeVar

from eth_abi import decode as abi_decode
from web3 import Web3
from web3.middleware import ExtraDataToPOAMiddleware

import config

logger = logging.getLogger(__name__)
T = TypeVar("T")

# Module-level block timestamp cache to avoid redundant RPC calls within a run
_block_timestamp_cache: dict[int, int] = {}


# ─── Web3 Connection ───────────────────────────────────────────────────────────

def get_w3() -> Web3:
    """
    Return a synchronous Web3 instance connected to Polygon via HTTP.
    Injects ExtraDataToPOAMiddleware required for Polygon (PoA chain).
    """
    w3 = Web3(
        Web3.HTTPProvider(
            config.POLYGON_RPC_HTTP,
            request_kwargs={"timeout": 60},
        )
    )
    w3.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)
    return w3


# ─── Retry Logic ───────────────────────────────────────────────────────────────

def retry_sync(
    fn: Callable[..., Any],
    *args,
    max_retries: int = config.MAX_RETRIES,
    backoff_base: float = config.RETRY_BACKOFF_BASE,
    **kwargs,
) -> Any:
    """
    Call fn(*args, **kwargs) with exponential backoff on failure.
    Wait = backoff_base^attempt seconds between retries.
    """
    last_exc: Exception = RuntimeError("No attempts made")
    for attempt in range(max_retries):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            last_exc = exc
            if attempt == max_retries - 1:
                raise
            wait = backoff_base ** attempt
            logger.warning(
                "Attempt %d/%d failed (%s). Retrying in %.1fs...",
                attempt + 1, max_retries, exc, wait,
            )
            time.sleep(wait)
    raise last_exc


# ─── Block Utilities ───────────────────────────────────────────────────────────

def get_block_timestamp(w3: Web3, block_number: int) -> int:
    """
    Return Unix timestamp for a given block.
    Results are cached in _block_timestamp_cache.
    """
    if block_number in _block_timestamp_cache:
        return _block_timestamp_cache[block_number]
    block = retry_sync(w3.eth.get_block, block_number)
    ts = block["timestamp"]
    _block_timestamp_cache[block_number] = ts
    return ts


def chunk_block_range(
    from_block: int,
    to_block: int,
    chunk_size: int = config.CHUNK_SIZE,
) -> list[tuple[int, int]]:
    """Split [from_block, to_block] into sub-ranges of at most chunk_size blocks."""
    chunks = []
    start = from_block
    while start <= to_block:
        end = min(start + chunk_size - 1, to_block)
        chunks.append((start, end))
        start = end + 1
    return chunks


# ─── eth_getLogs Helpers ───────────────────────────────────────────────────────

def fetch_logs(
    w3: Web3,
    from_block: int,
    to_block: int,
    addresses: list[str],
    topics: list,
    chunk_size: int = config.CHUNK_SIZE,
) -> list:
    """
    Fetch event logs for [from_block, to_block] in chunks.
    Automatically halves chunk_size on "response size exceeded" errors.
    Returns a flat list of raw log dicts.
    """
    all_logs = []
    chunks = chunk_block_range(from_block, to_block, chunk_size)

    for chunk_start, chunk_end in chunks:
        logs = _fetch_chunk(w3, chunk_start, chunk_end, addresses, topics, chunk_size)
        all_logs.extend(logs)

    return all_logs


def _fetch_chunk(
    w3: Web3,
    from_block: int,
    to_block: int,
    addresses: list[str],
    topics: list,
    chunk_size: int,
) -> list:
    """Fetch a single chunk, halving chunk_size recursively on size errors."""
    filter_params = {
        "fromBlock": hex(from_block),
        "toBlock":   hex(to_block),
        "address":   addresses,
        "topics":    topics,
    }
    try:
        return retry_sync(w3.eth.get_logs, filter_params)
    except ValueError as exc:
        err_msg = str(exc).lower()
        if ("size" in err_msg or "limit" in err_msg or "exceed" in err_msg) and chunk_size > 50:
            new_chunk = chunk_size // 2
            logger.warning(
                "RPC size limit hit for blocks %d-%d. Halving chunk to %d blocks.",
                from_block, to_block, new_chunk,
            )
            # Re-split this range with smaller chunks
            logs = []
            for start, end in chunk_block_range(from_block, to_block, new_chunk):
                logs.extend(
                    _fetch_chunk(w3, start, end, addresses, topics, new_chunk)
                )
            return logs
        raise


# ─── ABI Decoding ──────────────────────────────────────────────────────────────

def _to_bytes(value) -> bytes:
    """Normalize a topic/data value to bytes — handles HexBytes, bytes, or '0x...' strings."""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, str):
        hex_val = value[2:] if value.startswith("0x") else value
        return bytes.fromhex(hex_val)
    raise TypeError(f"Cannot convert {type(value)} to bytes")


def decode_order_filled_log(raw_log: dict) -> dict:
    """
    Decode an OrderFilled event log from either eth_getLogs (HexBytes) or
    WebSocket subscription (hex strings). Both formats are normalized internally.

    Event layout:
      topic[0] = ORDER_FILLED_TOPIC (signature hash)
      topic[1] = orderHash  (bytes32, padded to 32 bytes)
      topic[2] = maker      (address, left-padded with zeros to 32 bytes)
      topic[3] = taker      (address, left-padded with zeros to 32 bytes)
      data     = ABI-encoded [uint256 makerAssetId, uint256 takerAssetId,
                               uint256 makingAmount, uint256 takingAmount, uint256 fee]

    Trade direction:
      makerAssetId == 0  →  maker is spending USDC (buying outcome tokens)
      makerAssetId != 0  →  maker holds tokens (selling for USDC)
    """
    topics = [_to_bytes(t) for t in raw_log["topics"]]

    # Indexed fields from topics (bytes32 and address are right-aligned in 32-byte topics)
    order_hash = "0x" + topics[1].hex()
    maker = Web3.to_checksum_address("0x" + topics[2].hex()[-40:])
    taker = Web3.to_checksum_address("0x" + topics[3].hex()[-40:])

    # Non-indexed fields from data (5 concatenated 32-byte slots)
    data_bytes = _to_bytes(raw_log["data"])
    maker_asset_id, taker_asset_id, making_amount, taking_amount, fee = abi_decode(
        ["uint256", "uint256", "uint256", "uint256", "uint256"],
        data_bytes,
    )

    is_buy = maker_asset_id == 0  # maker spending USDC = buying tokens
    position_id = str(taker_asset_id) if is_buy else str(maker_asset_id)

    return {
        "order_hash":     order_hash,
        "maker":          maker,
        "taker":          taker,
        "maker_asset_id": str(maker_asset_id),
        "taker_asset_id": str(taker_asset_id),
        "making_amount":  str(making_amount),
        "taking_amount":  str(taking_amount),
        "fee":            str(fee),
        "is_buy":         is_buy,
        "usdc_amount":    str(making_amount) if is_buy else str(taking_amount),
        "token_amount":   str(taking_amount) if is_buy else str(making_amount),
        "position_id":    position_id,  # ERC1155 token ID for market lookup
    }


def decode_transfer_log(raw_log: dict) -> dict:
    """
    Decode a raw ERC20 Transfer event log.

    Event layout:
      topic[0] = TRANSFER_TOPIC
      topic[1] = from  (address, left-padded)
      topic[2] = to    (address, left-padded)
      data     = ABI-encoded [uint256 value]
    """
    topics = raw_log["topics"]
    from_addr = Web3.to_checksum_address("0x" + topics[1].hex()[-40:])
    to_addr   = Web3.to_checksum_address("0x" + topics[2].hex()[-40:])
    (value,) = abi_decode(["uint256"], bytes(raw_log["data"]))
    return {
        "from_address": from_addr,
        "to_address":   to_addr,
        "value":        str(value),
    }


def pad_address_for_topic(address: str) -> str:
    """
    Pad an Ethereum address to 32-byte (64-hex-char) topic format.
    e.g. '0xAbCd...' → '0x000000000000000000000000abcd...'
    """
    addr_no_prefix = address.lower().replace("0x", "")
    return "0x" + "0" * 24 + addr_no_prefix
