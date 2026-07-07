from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Optional

import httpx

from bot.boundaries import end_time_for_boundary, slug_for, window_id_for_boundary
from bot.types import Asset, DiscoveredMarket

logger = logging.getLogger(__name__)


class GammaClient:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        self._http = httpx.AsyncClient(
            timeout=15.0,
            headers={"User-Agent": "python-thelastminute/0.1"},
        )

    async def close(self) -> None:
        await self._http.aclose()

    async def fetch_by_slug(self, slug: str) -> Optional[DiscoveredMarket]:
        url = f"{self.base_url}/markets"
        response = await self._http.get(url, params={"slug": slug, "limit": 1})
        response.raise_for_status()
        markets = response.json()
        if not markets:
            return None
        return _parse_gamma_market(markets[0])

    async def fetch_for_boundary(self, asset: Asset, boundary_ts: int) -> Optional[DiscoveredMarket]:
        slug = slug_for(asset, boundary_ts)
        return await self.fetch_by_slug(slug)


def _parse_gamma_market(raw: dict) -> Optional[DiscoveredMarket]:
    slug = raw.get("slug") or ""
    if not slug:
        return None

    parts = slug.split("-")
    if len(parts) < 4:
        logger.warning("unexpected slug format: %s", slug)
        return None

    try:
        asset = Asset.from_str(parts[0])
        boundary_ts = int(parts[-1])
    except (ValueError, KeyError):
        logger.warning("failed to parse slug: %s", slug)
        return None

    token_ids_raw = raw.get("clobTokenIds") or raw.get("clob_token_ids") or "[]"
    if isinstance(token_ids_raw, str):
        token_ids = json.loads(token_ids_raw)
    else:
        token_ids = token_ids_raw

    if len(token_ids) < 2:
        logger.warning("expected two token ids for %s", slug)
        return None

    end_raw = raw.get("endDate") or raw.get("end_date") or ""
    if end_raw:
        try:
            end_time = datetime.fromisoformat(end_raw.replace("Z", "+00:00"))
        except ValueError:
            end_time = end_time_for_boundary(boundary_ts)
    else:
        end_time = end_time_for_boundary(boundary_ts)

    condition_id = raw.get("conditionId") or raw.get("condition_id") or ""
    min_order_size = float(raw.get("orderMinSize") or raw.get("order_min_size") or 5)
    tick_size = float(raw.get("orderPriceMinTickSize") or raw.get("order_price_min_tick_size") or 0.01)
    neg_risk = bool(raw.get("negRisk") or raw.get("neg_risk") or False)

    return DiscoveredMarket(
        window=window_id_for_boundary(asset, boundary_ts),
        slug=slug,
        condition_id=condition_id,
        up_token_id=str(token_ids[0]),
        down_token_id=str(token_ids[1]),
        end_time=end_time,
        min_order_size=min_order_size,
        tick_size=tick_size,
        neg_risk=neg_risk,
    )
