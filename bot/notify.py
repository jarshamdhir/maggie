from __future__ import annotations

import logging
from typing import Optional

import httpx

from bot.config import AppConfig

logger = logging.getLogger(__name__)


class TelegramNotifier:
    def __init__(self, config: AppConfig) -> None:
        self.token = config.telegram_token
        self.chat_id = config.telegram_chat_id
        self.enabled = bool(self.token and self.chat_id)
        self._http: Optional[httpx.AsyncClient] = None

    async def start(self) -> None:
        if self.enabled:
            self._http = httpx.AsyncClient(timeout=10.0)

    async def close(self) -> None:
        if self._http:
            await self._http.aclose()

    async def send(self, message: str) -> None:
        if not self.enabled or not self._http:
            return
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        try:
            await self._http.post(
                url,
                json={"chat_id": self.chat_id, "text": message, "parse_mode": "HTML"},
            )
        except Exception as exc:
            logger.warning("telegram send failed: %s", exc)

    async def entry(self, asset: str, slug: str, side: str, price: float, size: float) -> None:
        await self.send(
            f"🟢 <b>ENTRY</b> {asset.upper()}\n"
            f"{slug}\n"
            f"Side: {side.upper()} @ ${price:.2f} x {size:.1f}"
        )

    async def stop_loss(self, asset: str, slug: str, reason: str, price: float, size: float) -> None:
        await self.send(
            f"🔴 <b>STOP LOSS</b> {asset.upper()}\n"
            f"{slug}\n"
            f"{reason}\n"
            f"Sold @ ${price:.2f} x {size:.1f}"
        )

    async def error(self, asset: str, message: str) -> None:
        await self.send(f"⚠️ <b>ERROR</b> {asset.upper()}\n{message}")

    async def startup(self, mode: str, assets: list[str]) -> None:
        await self.send(
            f"🤖 <b>Last-Minute Bot</b> started\n"
            f"Mode: {mode}\n"
            f"Assets: {', '.join(a.upper() for a in assets)}"
        )
