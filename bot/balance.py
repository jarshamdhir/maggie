from __future__ import annotations

import asyncio
import logging

from bot.config import AppConfig
from bot.executor import Executor

logger = logging.getLogger(__name__)


class BalanceGuard:
    """Track CLOB collateral and reserve USD across parallel asset runners."""

    def __init__(self, executor: Executor, config: AppConfig) -> None:
        self.executor = executor
        self.config = config
        self._lock = asyncio.Lock()
        self._reserved_usd = 0.0

    async def available_usd(self) -> float:
        balance = await self.executor.fetch_collateral_balance()
        return max(0.0, balance - self._reserved_usd)

    async def try_reserve(self, amount_usd: float) -> bool:
        buffer = self.config.risk.balance_fee_buffer
        needed = amount_usd + buffer
        async with self._lock:
            balance = await self.executor.fetch_collateral_balance()
            free = balance - self._reserved_usd
            if free < needed:
                logger.info(
                    "balance skip: need $%.2f (incl buffer), free $%.2f (total $%.2f, reserved $%.2f)",
                    needed,
                    free,
                    balance,
                    self._reserved_usd,
                )
                return False
            self._reserved_usd += needed
            return True

    def release(self, amount_usd: float) -> None:
        buffer = self.config.risk.balance_fee_buffer
        self._reserved_usd = max(0.0, self._reserved_usd - (amount_usd + buffer))

    async def refresh(self) -> float:
        async with self._lock:
            balance = await self.executor.fetch_collateral_balance()
            self._reserved_usd = min(self._reserved_usd, balance)
            return balance
