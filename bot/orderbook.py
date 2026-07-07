from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Optional

from bot.types import MarketBookSnapshot, TokenBook

if TYPE_CHECKING:
    from py_clob_client_v2 import ClobClient

logger = logging.getLogger(__name__)


def _level_price(level: dict) -> Optional[float]:
    try:
        return float(level["price"])
    except (KeyError, TypeError, ValueError):
        return None


def parse_book(raw: dict) -> TokenBook:
    """Parse CLOB book — REST returns unsorted levels; pick true best bid/ask."""
    bid_prices = [_level_price(l) for l in (raw.get("bids") or [])]
    ask_prices = [_level_price(l) for l in (raw.get("asks") or [])]
    bid_prices = [p for p in bid_prices if p is not None]
    ask_prices = [p for p in ask_prices if p is not None]
    return TokenBook(
        best_bid=max(bid_prices) if bid_prices else None,
        best_ask=min(ask_prices) if ask_prices else None,
    )


async def fetch_token_book(
    client: ClobClient,
    token_id: str,
    lock: asyncio.Lock | None = None,
) -> TokenBook:
    async def _fetch() -> dict:
        if lock:
            async with lock:
                return await asyncio.to_thread(client.get_order_book, token_id)
        return await asyncio.to_thread(client.get_order_book, token_id)

    return parse_book(await _fetch())


async def fetch_books(
    client: ClobClient,
    up_token_id: str,
    down_token_id: str,
    lock: asyncio.Lock | None = None,
) -> MarketBookSnapshot:
    async def _fetch(token_id: str) -> dict:
        if lock:
            async with lock:
                return await asyncio.to_thread(client.get_order_book, token_id)
        return await asyncio.to_thread(client.get_order_book, token_id)

    up_raw = await _fetch(up_token_id)
    down_raw = await _fetch(down_token_id)
    return MarketBookSnapshot(
        up=parse_book(up_raw),
        down=parse_book(down_raw),
    )
