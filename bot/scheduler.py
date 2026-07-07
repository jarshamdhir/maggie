from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

from bot.boundaries import (
    WINDOW_SECONDS,
    current_boundary_ts,
    next_boundary_ts,
    seconds_into_window,
)
from bot.balance import BalanceGuard
from bot.config import AppConfig
from bot.discovery import GammaClient
from bot.executor import Executor
from bot.notify import TelegramNotifier
from bot.trade_log import TradeLog
from bot.types import Asset, DiscoveredMarket
from bot.window_runner import PositionTracker, WindowRunner

logger = logging.getLogger(__name__)


class WindowScheduler:
    def __init__(
        self,
        config: AppConfig,
        assets: list[Asset],
        gamma: GammaClient,
        executor: Executor,
        notify: TelegramNotifier,
        trade_log: TradeLog,
    ) -> None:
        self.config = config
        self.assets = assets
        self.gamma = gamma
        self.executor = executor
        self.notify = notify
        self.trade_log = trade_log
        self.positions = PositionTracker()
        self.market_cache: dict[tuple[Asset, int], DiscoveredMarket] = {}
        self.balance = BalanceGuard(executor, config)
        self._shutdown = asyncio.Event()

    def request_shutdown(self) -> None:
        self._shutdown.set()

    async def _restore_positions(self) -> None:
        saved = await self.trade_log.load_open_positions()
        if not saved:
            return
        self.positions.load_positions(saved)
        logger.info(
            "restored %d open position(s) for bot_id=%s (stop-loss applies to these only)",
            len(saved),
            self.trade_log.bot_id,
        )

    async def _prefetch(self, asset: Asset) -> None:
        now = datetime.now(timezone.utc)
        current = current_boundary_ts(now)
        next_b = next_boundary_ts(now)
        sec_into = seconds_into_window(now)
        prefetch_sec = self.config.bot.prefetch_next_window_sec

        boundaries = [current]
        if sec_into >= WINDOW_SECONDS - prefetch_sec:
            boundaries.append(next_b)

        for boundary in boundaries:
            key = (asset, boundary)
            if key in self.market_cache:
                continue
            try:
                market = await self.gamma.fetch_for_boundary(asset, boundary)
                if market:
                    self.market_cache[key] = market
                    logger.debug("[%s] prefetched %s", asset.value, market.slug)
            except Exception as exc:
                logger.warning("[%s] prefetch failed: %s", asset.value, exc)

    async def _get_market(self, asset: Asset, boundary: int) -> Optional[DiscoveredMarket]:
        key = (asset, boundary)
        if key in self.market_cache:
            return self.market_cache[key]
        try:
            market = await self.gamma.fetch_for_boundary(asset, boundary)
            if market:
                self.market_cache[key] = market
            return market
        except Exception as exc:
            logger.warning("[%s] market fetch failed: %s", asset.value, exc)
            return None

    async def _run_asset(self, asset: Asset) -> None:
        runner = WindowRunner(
            asset=asset,
            config=self.config,
            gamma=self.gamma,
            executor=self.executor,
            positions=self.positions,
            notify=self.notify,
            market_cache=self.market_cache,
            balance=self.balance,
            trade_log=self.trade_log,
        )

        while not self._shutdown.is_set():
            now = datetime.now(timezone.utc)
            boundary = current_boundary_ts(now)

            await self._prefetch(asset)
            market = await self._get_market(asset, boundary)

            if market is None:
                logger.debug("[%s] no market for boundary %d, waiting", asset.value, boundary)
                await asyncio.sleep(5)
                continue

            sec_into = int(now.timestamp()) - boundary
            sec_until_next = WINDOW_SECONDS - sec_into
            if sec_into < 10:
                await asyncio.sleep(min(10 - sec_into, sec_until_next))
                continue

            try:
                await runner.run_window(market)
            except Exception as exc:
                logger.exception("[%s] window error: %s", asset.value, exc)
                await self.notify.error(asset.value, str(exc))

            self.market_cache.pop((asset, boundary), None)
            await asyncio.sleep(1)

    async def run(self) -> None:
        await self._restore_positions()
        await self.notify.startup(
            self.config.mode.value,
            [a.value for a in self.assets],
        )
        tasks = [asyncio.create_task(self._run_asset(asset)) for asset in self.assets]
        await self._shutdown.wait()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
