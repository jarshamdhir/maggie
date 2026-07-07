from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from bot.config import AppConfig
from bot.types import Asset, OrderResult, OutcomeSide, PositionRecord, WindowId

logger = logging.getLogger(__name__)


@dataclass
class TradeEvent:
    kind: str
    bot_id: str
    asset: str
    slug: str
    boundary_ts: int
    side: str
    token_id: str
    price: float
    size: float
    total_usd: float
    order_id: Optional[str]
    reason: Optional[str]
    entry_price: Optional[float]
    created_at: str


class TradeLog:
    """Persistent journal for THIS bot only — other bots on the same wallet are ignored."""

    def __init__(self, config: AppConfig) -> None:
        self.bot_id = config.storage.bot_id
        self.db_path = config.project_root / config.storage.sqlite_path
        self.journal_path = config.project_root / config.storage.journal_path
        self._init_db()

    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.journal_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.db_path) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS trade_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    bot_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    asset TEXT NOT NULL,
                    slug TEXT NOT NULL,
                    boundary_ts INTEGER NOT NULL,
                    side TEXT,
                    token_id TEXT,
                    price REAL,
                    size REAL,
                    total_usd REAL,
                    order_id TEXT,
                    reason TEXT,
                    entry_price REAL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_events_bot ON trade_events(bot_id, created_at);

                CREATE TABLE IF NOT EXISTS open_positions (
                    bot_id TEXT NOT NULL,
                    asset TEXT NOT NULL,
                    boundary_ts INTEGER NOT NULL,
                    slug TEXT NOT NULL,
                    side TEXT NOT NULL,
                    token_id TEXT NOT NULL,
                    entry_price REAL NOT NULL,
                    size REAL NOT NULL,
                    order_id TEXT,
                    opened_at TEXT NOT NULL,
                    PRIMARY KEY (bot_id, asset)
                );
                """
            )

    async def load_open_positions(self) -> list[PositionRecord]:
        def _load() -> list[PositionRecord]:
            with sqlite3.connect(self.db_path) as conn:
                rows = conn.execute(
                    """
                    SELECT asset, boundary_ts, slug, side, token_id,
                           entry_price, size, order_id, opened_at
                    FROM open_positions WHERE bot_id = ?
                    """,
                    (self.bot_id,),
                ).fetchall()
            positions: list[PositionRecord] = []
            for row in rows:
                asset_s, boundary_ts, slug, side_s, token_id, entry_price, size, order_id, opened_at = row
                opened = datetime.fromisoformat(opened_at)
                positions.append(
                    PositionRecord(
                        window=WindowId(asset=Asset.from_str(asset_s), boundary_ts=boundary_ts),
                        slug=slug,
                        side=OutcomeSide(side_s),
                        token_id=token_id,
                        entry_price=float(entry_price),
                        size=float(size),
                        order_id=order_id,
                        opened_at=opened,
                    )
                )
            return positions

        return await asyncio.to_thread(_load)

    async def record_entry(
        self,
        position: PositionRecord,
        result: OrderResult,
        dry_run: bool,
    ) -> None:
        event = TradeEvent(
            kind="entry",
            bot_id=self.bot_id,
            asset=position.window.asset.value,
            slug=position.slug,
            boundary_ts=position.window.boundary_ts,
            side=position.side.value,
            token_id=position.token_id,
            price=result.filled_price,
            size=position.size,
            total_usd=result.total_usd or position.size * result.filled_price,
            order_id=result.order_id,
            reason=None,
            entry_price=result.filled_price,
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        await asyncio.to_thread(self._persist_entry, position, event, dry_run)

    async def record_stop_loss(
        self,
        position: PositionRecord,
        result: OrderResult,
        reason: str,
        *,
        partial: bool,
        dry_run: bool,
    ) -> None:
        kind = "partial_stop" if partial else "stop_loss"
        event = TradeEvent(
            kind=kind,
            bot_id=self.bot_id,
            asset=position.window.asset.value,
            slug=position.slug,
            boundary_ts=position.window.boundary_ts,
            side=position.side.value,
            token_id=position.token_id,
            price=result.filled_price,
            size=result.filled_size,
            total_usd=result.total_usd or result.filled_size * result.filled_price,
            order_id=result.order_id,
            reason=reason,
            entry_price=position.entry_price,
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        await asyncio.to_thread(self._persist_stop, position, event, partial, dry_run)

    async def record_settled(self, position: PositionRecord) -> None:
        event = TradeEvent(
            kind="settled",
            bot_id=self.bot_id,
            asset=position.window.asset.value,
            slug=position.slug,
            boundary_ts=position.window.boundary_ts,
            side=position.side.value,
            token_id=position.token_id,
            price=position.entry_price,
            size=position.size,
            total_usd=position.size * position.entry_price,
            order_id=position.order_id,
            reason="held to window resolution",
            entry_price=position.entry_price,
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        await asyncio.to_thread(self._persist_settled, position, event)

    async def update_open_size(self, position: PositionRecord) -> None:
        def _update() -> None:
            with sqlite3.connect(self.db_path) as conn:
                conn.execute(
                    """
                    UPDATE open_positions SET size = ?
                    WHERE bot_id = ? AND asset = ?
                    """,
                    (position.size, self.bot_id, position.window.asset.value),
                )

        await asyncio.to_thread(_update)

    def _append_journal(self, event: TradeEvent) -> None:
        with self.journal_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(asdict(event), ensure_ascii=False) + "\n")

    def _insert_event(self, conn: sqlite3.Connection, event: TradeEvent) -> None:
        conn.execute(
            """
            INSERT INTO trade_events
            (bot_id, kind, asset, slug, boundary_ts, side, token_id,
             price, size, total_usd, order_id, reason, entry_price, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event.bot_id,
                event.kind,
                event.asset,
                event.slug,
                event.boundary_ts,
                event.side,
                event.token_id,
                event.price,
                event.size,
                event.total_usd,
                event.order_id,
                event.reason,
                event.entry_price,
                event.created_at,
            ),
        )

    def _persist_entry(self, position: PositionRecord, event: TradeEvent, dry_run: bool) -> None:
        if dry_run:
            self._append_journal(event)
            return
        with sqlite3.connect(self.db_path) as conn:
            self._insert_event(conn, event)
            conn.execute(
                """
                INSERT OR REPLACE INTO open_positions
                (bot_id, asset, boundary_ts, slug, side, token_id,
                 entry_price, size, order_id, opened_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self.bot_id,
                    position.window.asset.value,
                    position.window.boundary_ts,
                    position.slug,
                    position.side.value,
                    position.token_id,
                    position.entry_price,
                    position.size,
                    position.order_id,
                    position.opened_at.isoformat() if position.opened_at else event.created_at,
                ),
            )
        self._append_journal(event)
        logger.info(
            "[trade_log] entry recorded bot=%s %s %s %.2f @ $%.2f",
            self.bot_id,
            event.asset,
            event.side,
            event.size,
            event.price,
        )

    def _persist_stop(
        self,
        position: PositionRecord,
        event: TradeEvent,
        partial: bool,
        dry_run: bool,
    ) -> None:
        if dry_run:
            self._append_journal(event)
            return
        with sqlite3.connect(self.db_path) as conn:
            self._insert_event(conn, event)
            if partial:
                conn.execute(
                    """
                    UPDATE open_positions SET size = ?
                    WHERE bot_id = ? AND asset = ?
                    """,
                    (position.size, self.bot_id, position.window.asset.value),
                )
            else:
                conn.execute(
                    "DELETE FROM open_positions WHERE bot_id = ? AND asset = ?",
                    (self.bot_id, position.window.asset.value),
                )
        self._append_journal(event)
        pnl = (event.price - (event.entry_price or 0)) * event.size
        logger.info(
            "[trade_log] %s recorded bot=%s %s pnl~$%.2f (%s)",
            event.kind,
            self.bot_id,
            event.slug,
            pnl,
            event.reason,
        )

    def _persist_settled(self, position: PositionRecord, event: TradeEvent) -> None:
        with sqlite3.connect(self.db_path) as conn:
            self._insert_event(conn, event)
            conn.execute(
                "DELETE FROM open_positions WHERE bot_id = ? AND asset = ?",
                (self.bot_id, position.window.asset.value),
            )
        self._append_journal(event)
