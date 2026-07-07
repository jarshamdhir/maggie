from __future__ import annotations

from datetime import datetime, timezone

from bot.types import Asset, WindowId

WINDOW_SECONDS = 300


def current_boundary_ts(now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    ts = int(now.timestamp())
    return (ts // WINDOW_SECONDS) * WINDOW_SECONDS


def next_boundary_ts(now: datetime | None = None) -> int:
    return current_boundary_ts(now) + WINDOW_SECONDS


def slug_for(asset: Asset, boundary_ts: int) -> str:
    return f"{asset.value}-updown-5m-{boundary_ts}"


def window_id_for_boundary(asset: Asset, boundary_ts: int) -> WindowId:
    return WindowId(asset=asset, boundary_ts=boundary_ts)


def end_time_for_boundary(boundary_ts: int) -> datetime:
    return datetime.fromtimestamp(boundary_ts + WINDOW_SECONDS, tz=timezone.utc)


def seconds_into_window(now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    boundary = current_boundary_ts(now)
    return int(now.timestamp()) - boundary
