from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Optional


class Asset(str, Enum):
    BTC = "btc"
    ETH = "eth"
    SOL = "sol"
    XRP = "xrp"

    @classmethod
    def from_str(cls, value: str) -> Asset:
        return cls(value.lower())


class OutcomeSide(str, Enum):
    UP = "up"
    DOWN = "down"


class WindowPhase(str, Enum):
    IDLE = "idle"
    WATCHING = "watching"
    ENTRY_PENDING = "entry_pending"
    IN_POSITION = "in_position"
    STOP_LOSS = "stop_loss"
    SETTLED = "settled"
    SKIPPED = "skipped"


class RunMode(str, Enum):
    LIVE = "live"
    PAPER = "paper"


@dataclass
class WindowId:
    asset: Asset
    boundary_ts: int


@dataclass
class TokenBook:
    best_bid: Optional[float] = None
    best_ask: Optional[float] = None


@dataclass
class MarketBookSnapshot:
    up: TokenBook = field(default_factory=TokenBook)
    down: TokenBook = field(default_factory=TokenBook)


@dataclass
class DiscoveredMarket:
    window: WindowId
    slug: str
    condition_id: str
    up_token_id: str
    down_token_id: str
    end_time: datetime
    min_order_size: float
    tick_size: float
    neg_risk: bool = False


@dataclass
class PositionRecord:
    window: WindowId
    slug: str
    side: OutcomeSide
    token_id: str
    entry_price: float
    size: float
    order_id: Optional[str] = None
    opened_at: Optional[datetime] = None


@dataclass
class OrderResult:
    success: bool
    order_id: Optional[str] = None
    filled_size: float = 0.0
    filled_price: float = 0.0
    total_usd: float = 0.0
    error: Optional[str] = None
    dry_run: bool = False


@dataclass
class MarketContext:
    market: DiscoveredMarket
    book: MarketBookSnapshot
    seconds_to_close: int


@dataclass
class EntryDecision:
    side: OutcomeSide
    price: float
    size: float
    token_id: str
    price_cap: float = 0.99


@dataclass
class StopDecision:
    min_price: float
    reason: str
    size: float
    token_id: str
