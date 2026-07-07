from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from bot.config import AppConfig
from bot.types import (
    EntryDecision,
    MarketBookSnapshot,
    MarketContext,
    OutcomeSide,
    PositionRecord,
    StopDecision,
)


def _price_in_band(price: Optional[float], min_price: float, max_price: float) -> bool:
    if price is None:
        return False
    return min_price <= price <= max_price


def _book_for_side(book: MarketBookSnapshot, side: OutcomeSide):
    return book.up if side == OutcomeSide.UP else book.down


def _token_for_side(ctx: MarketContext, side: OutcomeSide) -> str:
    return ctx.market.up_token_id if side == OutcomeSide.UP else ctx.market.down_token_id


def pick_entry_side(
    book: MarketBookSnapshot,
    min_price: float,
    max_price: float,
) -> Optional[tuple[OutcomeSide, float]]:
    """Pick side where best ask is in the premium band (must cross ask to fill)."""
    candidates: list[tuple[OutcomeSide, float, float]] = []

    for side in (OutcomeSide.UP, OutcomeSide.DOWN):
        token_book = _book_for_side(book, side)
        ask = token_book.best_ask
        if not _price_in_band(ask, min_price, max_price):
            continue
        bid = token_book.best_bid or 0.0
        candidates.append((side, ask, bid))

    if not candidates:
        return None

    best = max(candidates, key=lambda c: c[2])
    return best[0], best[1]


def in_entry_window(ctx: MarketContext, cfg: AppConfig) -> bool:
    sec = ctx.seconds_to_close
    return (
        cfg.strategy.entry_window_end_sec < sec <= cfg.strategy.entry_window_start_sec
    )


def heavy_side_from_book(book: MarketBookSnapshot) -> Optional[OutcomeSide]:
    up_bid = book.up.best_bid or 0.0
    down_bid = book.down.best_bid or 0.0
    if up_bid > down_bid:
        return OutcomeSide.UP
    if down_bid > up_bid:
        return OutcomeSide.DOWN
    if book.up.best_ask is not None:
        return OutcomeSide.UP
    if book.down.best_ask is not None:
        return OutcomeSide.DOWN
    return None


def _side_price_near(
    token_book,
    center: float,
    band: float,
) -> bool:
    low = center - band
    high = center + band
    for price in (token_book.best_bid, token_book.best_ask):
        if price is not None and low <= price <= high:
            return True
    return False


def in_near_fifty_window(ctx: MarketContext, cfg: AppConfig) -> bool:
    nf = cfg.strategy.near_fifty
    if not nf.enabled:
        return False
    sec = ctx.seconds_to_close
    return cfg.strategy.entry_window_end_sec < sec <= nf.start_sec


def evaluate_near_fifty_entry(ctx: MarketContext, cfg: AppConfig) -> Optional[EntryDecision]:
    """Last ~5s: if heavy-side book is near 50¢, buy the heavy side."""
    if not in_near_fifty_window(ctx, cfg):
        return None

    nf = cfg.strategy.near_fifty
    side = heavy_side_from_book(ctx.book)
    if side is None:
        return None

    token_book = _book_for_side(ctx.book, side)
    if not _side_price_near(token_book, nf.center_price, nf.price_band):
        return None

    if pick_entry_side(ctx.book, cfg.strategy.min_price, cfg.strategy.max_price):
        return None

    ask = token_book.best_ask
    if ask is None:
        return None
    price = min(ask, nf.max_buy_price)

    size = max(cfg.strategy.order_size_shares, ctx.market.min_order_size)
    return EntryDecision(
        side=side,
        price=round(price, 2),
        size=size,
        token_id=_token_for_side(ctx, side),
        price_cap=nf.max_buy_price,
    )


def evaluate_entry(ctx: MarketContext, cfg: AppConfig) -> Optional[EntryDecision]:
    if not in_entry_window(ctx, cfg):
        return None

    picked = pick_entry_side(
        ctx.book,
        cfg.strategy.min_price,
        cfg.strategy.max_price,
    )
    if picked is None:
        return None

    side, ask = picked
    price = round(min(ask, cfg.strategy.max_price), 2)

    size = max(cfg.strategy.order_size_shares, ctx.market.min_order_size)
    return EntryDecision(
        side=side,
        price=price,
        size=size,
        token_id=_token_for_side(ctx, side),
        price_cap=cfg.strategy.max_price,
    )


def pick_any_entry(ctx: MarketContext, cfg: AppConfig) -> Optional[EntryDecision]:
    """Premium 95–99¢ band first, then near-50¢ heavy side in last 5 seconds."""
    entry = evaluate_entry(ctx, cfg)
    if entry is not None:
        return entry
    return evaluate_near_fifty_entry(ctx, cfg)


def stop_sell_price(ctx: MarketContext, position: PositionRecord) -> float:
    """FAK sell limit: current bid minus one tick, floored at 1¢."""
    book = _book_for_side(ctx.book, position.side)
    bid = book.best_bid
    tick = ctx.market.tick_size
    if bid is not None:
        return round(max(bid - tick, 0.01), 2)
    return 0.01


def _effective_grace_sec(ctx: MarketContext, cfg: AppConfig) -> float:
    """Cap grace so stop-loss can still fire in the final seconds of a window."""
    max_grace = max(
        0.0,
        float(ctx.seconds_to_close - cfg.strategy.entry_window_end_sec),
    )
    return min(cfg.stop_loss.grace_sec, max_grace)


def evaluate_stop(
    ctx: MarketContext,
    position: PositionRecord,
    cfg: AppConfig,
) -> Optional[StopDecision]:
    if not cfg.stop_loss.enabled:
        return None

    if position.opened_at:
        held = (datetime.now(timezone.utc) - position.opened_at).total_seconds()
        in_grace = held < _effective_grace_sec(ctx, cfg)
    else:
        in_grace = False

    our_book = _book_for_side(ctx.book, position.side)
    other_side = OutcomeSide.DOWN if position.side == OutcomeSide.UP else OutcomeSide.UP
    other_book = _book_for_side(ctx.book, other_side)

    bid = our_book.best_bid
    entry_stop = position.entry_price - cfg.stop_loss.stop_entry_drop
    floor = cfg.stop_loss.stop_bid_threshold
    # Tighter of entry-based stop vs absolute floor (higher threshold = exit sooner)
    stop_level = max(entry_stop, floor)

    token_stop = bid is not None and bid < stop_level

    our_bid = our_book.best_bid or 0.0
    other_bid = other_book.best_bid or 0.0
    book_flip = other_bid > our_bid + cfg.stop_loss.book_flip_margin

    if in_grace:
        token_stop = False
        book_flip = False

    if not token_stop and not book_flip:
        return None

    if book_flip:
        reason = f"book flip: other bid {other_bid:.2f} > our bid {our_bid:.2f}"
    else:
        reason = (
            f"token bid {bid:.2f} below stop ${stop_level:.2f} "
            f"(entry {position.entry_price:.2f}, floor {floor:.2f})"
        )

    return StopDecision(
        min_price=stop_sell_price(ctx, position),
        reason=reason,
        size=position.size,
        token_id=position.token_id,
    )
