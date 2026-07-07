from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib  # type: ignore

from dotenv import load_dotenv

from bot.types import Asset, RunMode


@dataclass
class BotConfig:
    assets: list[str]
    window_minutes: int
    prefetch_next_window_sec: int
    hot_loop_ms: int


@dataclass
class NearFiftyConfig:
    enabled: bool
    start_sec: int
    center_price: float
    price_band: float
    max_buy_price: float


@dataclass
class StrategyConfig:
    entry_window_start_sec: int
    entry_window_end_sec: int
    min_price: float
    max_price: float
    order_size_shares: float
    near_fifty: NearFiftyConfig


@dataclass
class StopLossConfig:
    enabled: bool
    stop_entry_drop: float
    stop_bid_threshold: float
    book_flip_margin: float
    grace_sec: float


@dataclass
class RiskConfig:
    max_open_positions_per_asset: int
    max_concurrent_positions: int
    balance_fee_buffer: float
    require_live_flag: bool


@dataclass
class ExecutionConfig:
    max_fak_attempts: int
    fak_retry_delay_sec: float
    min_order_usd: float
    stop_sweep_price: float


@dataclass
class Secrets:
    private_key: str
    api_key: str
    api_secret: str
    api_passphrase: str
    address: str
    signature_type: int
    funder_address: str


@dataclass
class StorageConfig:
    bot_id: str
    sqlite_path: str
    journal_path: str


@dataclass
class AppConfig:
    bot: BotConfig
    strategy: StrategyConfig
    stop_loss: StopLossConfig
    risk: RiskConfig
    execution: ExecutionConfig
    storage: StorageConfig
    secrets: Secrets
    gamma_api: str
    clob_api: str
    live_trading: bool
    telegram_token: str
    telegram_chat_id: str
    mode: RunMode
    project_root: Path


def _load_toml(path: Path) -> dict[str, Any]:
    with path.open("rb") as f:
        return tomllib.load(f)


def _resolve_signature_type(private_key: str, funder_address: str) -> int:
    """Use explicit SIGNATURE_TYPE, or infer proxy wallet when MY_ADDRESS != EOA."""
    explicit = os.getenv("SIGNATURE_TYPE")
    if explicit is not None and explicit.strip() != "":
        return int(explicit)
    if not private_key or not funder_address:
        return 0
    try:
        from eth_account import Account

        eoa = Account.from_key(private_key).address
        if eoa.lower() != funder_address.lower():
            # Polymarket proxy wallets (MY_ADDRESS) hold CLOB collateral; type 2 = Gnosis Safe
            return 2
    except Exception:
        pass
    return 0


def load_config(
    config_path: Path | None = None,
    mode: RunMode = RunMode.PAPER,
    assets_override: list[str] | None = None,
) -> AppConfig:
    project_root = Path(__file__).resolve().parent.parent
    load_dotenv(project_root / ".env")

    cfg_path = config_path or project_root / "config.toml"
    raw = _load_toml(cfg_path)

    bot_raw = raw["bot"]
    assets = assets_override or bot_raw["assets"]

    private_key = os.getenv("PRIVATE_KEY", "")
    funder_address = os.getenv("MY_ADDRESS", os.getenv("FUNDER_ADDRESS", ""))
    signature_type = _resolve_signature_type(private_key, funder_address)

    secrets = Secrets(
        private_key=private_key,
        api_key=os.getenv("MY_API_KEY", os.getenv("CLOB_API_KEY", "")),
        api_secret=os.getenv("MY_SECRET", os.getenv("CLOB_SECRET", "")),
        api_passphrase=os.getenv("MY_PASSPHRASE", os.getenv("CLOB_PASS_PHRASE", "")),
        address=funder_address,
        signature_type=signature_type,
        funder_address=funder_address,
    )

    exec_raw = raw.get("execution", {})
    live_trading = os.getenv("LIVE_TRADING", "false").lower() in ("1", "true", "yes")
    strat_raw = raw["strategy"]
    nf_raw = strat_raw.get("near_fifty", {})

    return AppConfig(
        bot=BotConfig(
            assets=[a.lower() for a in assets],
            window_minutes=int(bot_raw.get("window_minutes", 5)),
            prefetch_next_window_sec=int(bot_raw.get("prefetch_next_window_sec", 30)),
            hot_loop_ms=int(bot_raw.get("hot_loop_ms", 100)),
        ),
        strategy=StrategyConfig(
            entry_window_start_sec=int(strat_raw["entry_window_start_sec"]),
            entry_window_end_sec=int(strat_raw["entry_window_end_sec"]),
            min_price=float(strat_raw["min_price"]),
            max_price=float(strat_raw["max_price"]),
            order_size_shares=float(strat_raw["order_size_shares"]),
            near_fifty=NearFiftyConfig(
                enabled=bool(nf_raw.get("enabled", True)),
                start_sec=int(nf_raw.get("start_sec", 5)),
                center_price=float(nf_raw.get("center_price", 0.50)),
                price_band=float(nf_raw.get("price_band", 0.08)),
                max_buy_price=float(nf_raw.get("max_buy_price", 0.55)),
            ),
        ),
        stop_loss=StopLossConfig(
            enabled=bool(raw["stop_loss"]["enabled"]),
            stop_entry_drop=float(raw["stop_loss"]["stop_entry_drop"]),
            stop_bid_threshold=float(raw["stop_loss"]["stop_bid_threshold"]),
            book_flip_margin=float(raw["stop_loss"]["book_flip_margin"]),
            grace_sec=float(raw["stop_loss"].get("grace_sec", 5)),
        ),
        risk=RiskConfig(
            max_open_positions_per_asset=int(raw["risk"]["max_open_positions_per_asset"]),
            max_concurrent_positions=int(raw["risk"].get("max_concurrent_positions", 2)),
            balance_fee_buffer=float(raw["risk"].get("balance_fee_buffer", 0.25)),
            require_live_flag=bool(raw["risk"]["require_live_flag"]),
        ),
        execution=ExecutionConfig(
            max_fak_attempts=int(exec_raw.get("max_fak_attempts", 3)),
            fak_retry_delay_sec=float(exec_raw.get("fak_retry_delay_sec", 0.3)),
            min_order_usd=float(exec_raw.get("min_order_usd", 1.0)),
            stop_sweep_price=float(exec_raw.get("stop_sweep_price", 0.01)),
        ),
        storage=StorageConfig(
            bot_id=str(raw.get("storage", {}).get("bot_id", "lastminute-py")),
            sqlite_path=str(raw.get("storage", {}).get("sqlite_path", "data/trades.db")),
            journal_path=str(raw.get("storage", {}).get("journal_path", "data/trades.jsonl")),
        ),
        secrets=secrets,
        gamma_api=os.getenv("POLY_GAMMA_API", "https://gamma-api.polymarket.com"),
        clob_api=os.getenv("POLY_CLOB_API", "https://clob.polymarket.com"),
        live_trading=live_trading,
        telegram_token=os.getenv("BOT_TOKEN", ""),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", ""),
        mode=mode,
        project_root=project_root,
    )


def parse_assets(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    return [a.strip().lower() for a in raw.split(",") if a.strip()]


def validate_live(config: AppConfig) -> None:
    if config.mode != RunMode.LIVE:
        return
    if config.risk.require_live_flag and not config.live_trading:
        print("ERROR: --live requires LIVE_TRADING=true in .env", file=sys.stderr)
        sys.exit(1)
    if not config.secrets.private_key:
        print("ERROR: PRIVATE_KEY missing from .env", file=sys.stderr)
        sys.exit(1)


def config_assets(config: AppConfig) -> list[Asset]:
    return [Asset.from_str(a) for a in config.bot.assets]
