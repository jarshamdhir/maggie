from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

from bot.config import AppConfig
from bot.balance import BalanceGuard
from bot.discovery import GammaClient
from bot.executor import Executor, floor_size
from bot.notify import TelegramNotifier
from bot.orderbook import fetch_books
from bot.strategy import evaluate_stop, in_entry_window, pick_any_entry
from bot.trade_log import TradeLog
from bot.types import (
    Asset,
    DiscoveredMarket,
    MarketContext,
    PositionRecord,
    WindowPhase,
)

logger = logging.getLogger(__name__)


class PositionTracker:
    """In-memory positions for THIS bot only (loaded from trade_log on startup)."""

    def __init__(self) -> None:
        self._positions: dict[Asset, PositionRecord] = {}
        self._blocked_windows: set[tuple[Asset, int]] = set()

    def load_positions(self, positions: list[PositionRecord]) -> None:
        for pos in positions:
            self._positions[pos.window.asset] = pos
            logger.info(
                "[positions] restored %s %s %.2f @ $%.2f (%s)",
                pos.window.asset.value,
                pos.side.value,
                pos.size,
                pos.entry_price,
                pos.slug,
            )

    def current(self, asset: Asset) -> Optional[PositionRecord]:
        return self._positions.get(asset)

    def set_position(self, position: PositionRecord) -> None:
        self._positions[position.window.asset] = position

    def clear(self, asset: Asset) -> None:
        self._positions.pop(asset, None)

    def block_window(self, asset: Asset, boundary_ts: int) -> None:
        self._blocked_windows.add((asset, boundary_ts))

    def is_blocked(self, asset: Asset, boundary_ts: int) -> bool:
        return (asset, boundary_ts) in self._blocked_windows

    def open_count(self) -> int:
        return len(self._positions)

    def reduce_size(self, asset: Asset, sold: float) -> Optional[PositionRecord]:
        pos = self._positions.get(asset)
        if pos is None:
            return None
        pos.size -= sold
        if pos.size <= 0.01:
            self._positions.pop(asset, None)
            return None
        return pos


class WindowRunner:
    def __init__(
        self,
        asset: Asset,
        config: AppConfig,
        gamma: GammaClient,
        executor: Executor,
        positions: PositionTracker,
        notify: TelegramNotifier,
        market_cache: dict[tuple[Asset, int], DiscoveredMarket],
        balance: BalanceGuard,
        trade_log: TradeLog,
    ) -> None:
        self.asset = asset
        self.config = config
        self.gamma = gamma
        self.executor = executor
        self.positions = positions
        self.notify = notify
        self.market_cache = market_cache
        self.balance = balance
        self.trade_log = trade_log

    def _position_matches_market(self, position: PositionRecord, market: DiscoveredMarket) -> bool:
        return position.token_id in (market.up_token_id, market.down_token_id)

    async def _position_context(
        self,
        position: PositionRecord,
        current_market: DiscoveredMarket,
        current_book: Optional[MarketContext],
    ) -> Optional[tuple[DiscoveredMarket, MarketContext]]:
        now = datetime.now(timezone.utc)
        if current_book and self._position_matches_market(position, current_market):
            return current_market, current_book

        stale_market = await self.gamma.fetch_by_slug(position.slug)
        if stale_market is None:
            logger.warning(
                "[%s] open position market missing: %s",
                self.asset.value,
                position.slug,
            )
            return None

        client = self.executor.get_clob_client()
        book = await fetch_books(
            client,
            stale_market.up_token_id,
            stale_market.down_token_id,
            lock=self.executor.clob_lock,
        )
        seconds_to_close = int((stale_market.end_time - now).total_seconds())
        ctx = MarketContext(
            market=stale_market,
            book=book,
            seconds_to_close=seconds_to_close,
        )
        return stale_market, ctx

    async def run_window(self, market: DiscoveredMarket) -> None:
        hot_loop = self.config.bot.hot_loop_ms / 1000.0
        phase = WindowPhase.IDLE
        entry_attempted = False

        logger.info("[%s] running window %s", self.asset.value, market.slug)

        while True:
            now = datetime.now(timezone.utc)
            seconds_to_close = int((market.end_time - now).total_seconds())

            if seconds_to_close <= -2:
                break

            client = self.executor.get_clob_client()
            current_ctx: Optional[MarketContext] = None
            try:
                book = await fetch_books(
                    client,
                    market.up_token_id,
                    market.down_token_id,
                    lock=self.executor.clob_lock,
                )
                current_ctx = MarketContext(
                    market=market,
                    book=book,
                    seconds_to_close=seconds_to_close,
                )
            except Exception as exc:
                logger.warning("[%s] book fetch failed: %s", self.asset.value, exc)
                await asyncio.sleep(hot_loop)
                continue

            position = self.positions.current(self.asset)

            if position is not None:
                resolved = await self._position_context(position, market, current_ctx)
                if resolved is None:
                    await asyncio.sleep(hot_loop)
                    continue
                pos_market, pos_ctx = resolved

                stop = evaluate_stop(pos_ctx, position, self.config)
                if stop is not None:
                    phase = WindowPhase.STOP_LOSS
                    logger.info(
                        "[%s] stop triggered: %s (sell %.2f @ $%.2f)",
                        self.asset.value,
                        stop.reason,
                        stop.size,
                        stop.min_price,
                    )
                    result = await self.executor.sell_fak(
                        pos_market,
                        stop.token_id,
                        stop.min_price,
                        stop.size,
                        pos_market.slug,
                        is_stop_loss=True,
                    )
                    if result.success and result.filled_size > 0:
                        remaining = stop.size - result.filled_size
                        partial = remaining > 0.01
                        await self.trade_log.record_stop_loss(
                            position,
                            result,
                            stop.reason,
                            partial=partial,
                            dry_run=result.dry_run,
                        )
                        if partial:
                            updated = self.positions.reduce_size(self.asset, result.filled_size)
                            if updated is not None:
                                await self.trade_log.update_open_size(updated)
                            logger.warning(
                                "[%s] partial stop: sold %.2f/%.2f, retrying remainder",
                                self.asset.value,
                                result.filled_size,
                                stop.size,
                            )
                        else:
                            logger.info(
                                "[%s] stop loss complete: sold %.2f @ $%.2f avg",
                                self.asset.value,
                                result.filled_size,
                                result.filled_price,
                            )
                            await self.notify.stop_loss(
                                self.asset.value,
                                pos_market.slug,
                                stop.reason,
                                result.filled_price,
                                result.filled_size,
                            )
                            self.positions.block_window(self.asset, position.window.boundary_ts)
                            self.positions.clear(self.asset)
                    else:
                        logger.warning("[%s] stop sell failed: %s", self.asset.value, result.error)
                        await self.notify.error(self.asset.value, f"Stop sell failed: {result.error}")
                elif pos_ctx.seconds_to_close <= 0:
                    phase = WindowPhase.SETTLED
                    logger.info("[%s] window settled, holding to resolution", self.asset.value)
                    await self.trade_log.record_settled(position)
                    self.positions.clear(self.asset)
            else:
                if in_entry_window(current_ctx, self.config):
                    phase = WindowPhase.WATCHING
                    if (
                        not entry_attempted
                        and not self.positions.is_blocked(self.asset, market.window.boundary_ts)
                    ):
                        entry = pick_any_entry(current_ctx, self.config)
                        if entry is not None:
                            max_pos = self.config.risk.max_concurrent_positions
                            if self.positions.open_count() >= max_pos:
                                logger.info(
                                    "[%s] skip entry: %d/%d positions open",
                                    self.asset.value,
                                    self.positions.open_count(),
                                    max_pos,
                                )
                            else:
                                cost_usd = entry.size * entry.price
                                reserved = await self.balance.try_reserve(cost_usd)
                                if not reserved:
                                    logger.info(
                                        "[%s] skip entry: insufficient free balance for $%.2f",
                                        self.asset.value,
                                        cost_usd,
                                    )
                                else:
                                    phase = WindowPhase.ENTRY_PENDING
                                    entry_attempted = True
                                    result = await self.executor.buy_fak(
                                        market,
                                        entry.token_id,
                                        entry.price,
                                        entry.size,
                                        market.slug,
                                        price_cap=entry.price_cap,
                                    )
                                    if result.success and result.filled_size > 0:
                                        spent = result.total_usd or (result.filled_size * result.filled_price)
                                        self.balance.release(spent)
                                        filled_size = result.filled_size
                                        wallet_size = await self.executor.fetch_token_balance(entry.token_id)
                                        if wallet_size > 0:
                                            filled_size = min(filled_size, wallet_size)
                                        filled_size = floor_size(filled_size)
                                        pos = PositionRecord(
                                            window=market.window,
                                            slug=market.slug,
                                            side=entry.side,
                                            token_id=entry.token_id,
                                            entry_price=result.filled_price,
                                            size=filled_size,
                                            order_id=result.order_id,
                                            opened_at=now,
                                        )
                                        self.positions.set_position(pos)
                                        await self.trade_log.record_entry(pos, result, dry_run=result.dry_run)
                                        phase = WindowPhase.IN_POSITION
                                        logger.info(
                                            "[%s] entry %s %.2f @ $%.2f (sec_left=%d)",
                                            self.asset.value,
                                            entry.side.value,
                                            filled_size,
                                            result.filled_price,
                                            seconds_to_close,
                                        )
                                        await self.notify.entry(
                                            self.asset.value,
                                            market.slug,
                                            entry.side.value,
                                            result.filled_price,
                                            filled_size,
                                        )
                                    else:
                                        self.balance.release(cost_usd)
                                        logger.info(
                                            "[%s] entry failed or no fill: %s",
                                            self.asset.value,
                                            result.error,
                                        )
                elif seconds_to_close > self.config.strategy.entry_window_start_sec:
                    phase = WindowPhase.IDLE
                elif seconds_to_close <= self.config.strategy.entry_window_end_sec:
                    if phase == WindowPhase.WATCHING and not entry_attempted:
                        phase = WindowPhase.SKIPPED
                        logger.debug("[%s] entry window closed without trade", self.asset.value)

            await asyncio.sleep(hot_loop)

        logger.info("[%s] window done %s (phase=%s)", self.asset.value, market.slug, phase.value)
