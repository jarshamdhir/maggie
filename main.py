#!/usr/bin/env python3
from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sqlite3
import sys
from pathlib import Path

from bot.config import config_assets, load_config, parse_assets, validate_live
from bot.discovery import GammaClient
from bot.executor import Executor
from bot.notify import TelegramNotifier
from bot.scheduler import WindowScheduler
from bot.trade_log import TradeLog
from bot.types import RunMode


def setup_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def print_trades(config_path: Path | None, limit: int) -> int:
    config = load_config(config_path=config_path, mode=RunMode.PAPER)
    db_path = config.project_root / config.storage.sqlite_path
    if not db_path.exists():
        print(f"No trade database yet: {db_path}")
        return 0

    with sqlite3.connect(db_path) as conn:
        open_rows = conn.execute(
            """
            SELECT asset, slug, side, entry_price, size, opened_at
            FROM open_positions WHERE bot_id = ?
            ORDER BY opened_at DESC
            """,
            (config.storage.bot_id,),
        ).fetchall()
        events = conn.execute(
            """
            SELECT kind, asset, slug, side, price, size, total_usd, reason, created_at
            FROM trade_events WHERE bot_id = ?
            ORDER BY id DESC LIMIT ?
            """,
            (config.storage.bot_id, limit),
        ).fetchall()

    print(f"bot_id: {config.storage.bot_id}")
    print(f"database: {db_path}")
    print()
    print("Open positions (stop-loss monitored):")
    if not open_rows:
        print("  (none)")
    for asset, slug, side, entry_price, size, opened_at in open_rows:
        print(f"  {asset} {side} {size:.2f} @ ${entry_price:.2f} — {slug} ({opened_at})")

    print()
    print(f"Recent events (last {limit}):")
    if not events:
        print("  (none)")
    for kind, asset, slug, side, price, size, total_usd, reason, created_at in events:
        extra = f" — {reason}" if reason else ""
        print(
            f"  {created_at} {kind:12} {asset} {side} "
            f"{size:.2f} @ ${price:.2f} (${total_usd:.2f}) {slug}{extra}"
        )
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Polymarket last-minute trading bot")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--live", action="store_true", help="Place real orders")
    mode_group.add_argument("--paper", action="store_true", help="Simulate trades (default)")
    parser.add_argument("--assets", type=str, help="Comma-separated assets: btc,eth,sol,xrp")
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to config.toml (default: ./config.toml)",
    )
    parser.add_argument("--check-auth", action="store_true", help="Verify CLOB auth and exit")
    parser.add_argument("--trades", action="store_true", help="Show this bot's trade log and exit")
    parser.add_argument("--trades-limit", type=int, default=20, help="Rows for --trades (default: 20)")
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser.parse_args()


async def main_async() -> int:
    args = parse_args()
    setup_logging(args.verbose)

    if args.trades:
        return print_trades(args.config, args.trades_limit)

    mode = RunMode.LIVE if args.live else RunMode.PAPER
    assets_override = parse_assets(args.assets)
    config = load_config(config_path=args.config, mode=mode, assets_override=assets_override)
    validate_live(config)

    assets = config_assets(config)
    logger = logging.getLogger("main")
    logger.info(
        "starting bot mode=%s bot_id=%s assets=%s",
        mode.value,
        config.storage.bot_id,
        [a.value for a in assets],
    )

    gamma = GammaClient(config.gamma_api)
    executor = Executor(config)
    notify = TelegramNotifier(config)
    trade_log = TradeLog(config)
    await notify.start()

    if args.check_auth:
        balance = await executor.check_auth()
        await gamma.close()
        await notify.close()
        print(f"CLOB auth OK — collateral balance: ${balance:.2f}")
        return 0

    scheduler = WindowScheduler(config, assets, gamma, executor, notify, trade_log)

    loop = asyncio.get_running_loop()

    def _shutdown() -> None:
        logger.info("shutdown requested")
        scheduler.request_shutdown()

    if sys.platform != "win32":
        loop.add_signal_handler(signal.SIGINT, _shutdown)
        loop.add_signal_handler(signal.SIGTERM, _shutdown)

    try:
        await scheduler.run()
    except KeyboardInterrupt:
        scheduler.request_shutdown()
    finally:
        await gamma.close()
        await notify.close()

    return 0


def main() -> None:
    raise SystemExit(asyncio.run(main_async()))


if __name__ == "__main__":
    main()
