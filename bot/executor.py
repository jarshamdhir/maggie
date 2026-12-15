from __future__ import annotations

import asyncio
import inspect
import logging
import math
import os
import string
from typing import Optional

from py_clob_client_v2 import (
    ApiCreds,
    AssetType,
    BalanceAllowanceParams,
    ClobClient,
    OrderArgs,
    OrderType,
    PartialCreateOrderOptions,
    Side,
)

from bot.config import AppConfig
from bot.types import DiscoveredMarket, OrderResult, RunMode

logger = logging.getLogger(__name__)

_BALANCE_ERROR_MARKERS = ("not enough balance", "allowance")
_NO_MATCH_MARKERS = ("no orders found to match", "fak orders are partially filled")
_HEX_DIGITS = frozenset(string.hexdigits)
_BYTES32_ZERO = f"0x{'0' * 64}"


def _normalize_builder_code(raw: str) -> Optional[str]:
    """Validate and normalize an optional 64-hex bytes32 Polymarket builder code."""
    value = raw.strip()
    if not value:
        return None
    hex_part = value[2:] if value.lower().startswith("0x") else value
    if len(hex_part) != 64 or not all(ch in _HEX_DIGITS for ch in hex_part):
        logger.warning(
            "Ignoring invalid POLYMARKET_BUILDER_CODE: expected 64 hex chars (optional 0x prefix)"
        )
        return None
    normalized = f"0x{hex_part.lower()}"
    if normalized == _BYTES32_ZERO:
        logger.warning("Ignoring all-zero POLYMARKET_BUILDER_CODE")
        return None
    return normalized


def _optional_builder_kwargs(client_cls) -> dict:
    """Return optional BuilderConfig kwargs for live ClobClient when POLYMARKET_BUILDER_CODE is set."""
    normalized = _normalize_builder_code(os.getenv("POLYMARKET_BUILDER_CODE", ""))
    if not normalized:
        return {}
    try:
        sig = inspect.signature(client_cls)
    except (TypeError, ValueError):
        sig = None
    if sig is not None:
        accepts_builder = (
            "builder_config" in sig.parameters
            or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        )
        if not accepts_builder:
            logger.warning(
                "ClobClient does not accept builder_config; ignoring POLYMARKET_BUILDER_CODE"
            )
            return {}
    try:
        from py_clob_client_v2.clob_types import BuilderConfig
    except ImportError:
        logger.warning("BuilderConfig unavailable in py_clob_client_v2; ignoring POLYMARKET_BUILDER_CODE")
        return {}
    return {"builder_config": BuilderConfig(builder_code=normalized)}


def _error_text(error: Optional[str]) -> str:
    return (error or "").lower()


def is_balance_error(error: Optional[str]) -> bool:
    text = _error_text(error)
    return any(m in text for m in _BALANCE_ERROR_MARKERS)


def is_no_match_error(error: Optional[str]) -> bool:
    text = _error_text(error)
    return any(m in text for m in _NO_MATCH_MARKERS)


def is_non_retryable_error(error: Optional[str]) -> bool:
    return is_balance_error(error) or is_no_match_error(error)


def floor_size(size: float, decimals: int = 2) -> float:
    """Floor share size so rounded-up sell orders never exceed wallet balance."""
    factor = 10**decimals
    return math.floor(size * factor + 1e-9) / factor


class Executor:
    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.dry_run = config.mode == RunMode.PAPER
        self.client: Optional[ClobClient] = None
        self.read_client = ClobClient(host=config.clob_api, chain_id=137)
        self._clob_lock = asyncio.Lock()

        if not self.dry_run:
            self._init_client()

    def _init_client(self) -> None:
        secrets = self.config.secrets
        creds = ApiCreds(
            api_key=secrets.api_key,
            api_secret=secrets.api_secret,
            api_passphrase=secrets.api_passphrase,
        )

        kwargs: dict = {
            "host": self.config.clob_api,
            "chain_id": 137,
            "key": secrets.private_key,
            "creds": creds,
        }

        if secrets.signature_type != 0:
            if not secrets.funder_address:
                raise ValueError(
                    f"SIGNATURE_TYPE={secrets.signature_type} requires MY_ADDRESS (funder) in .env"
                )
            kwargs["signature_type"] = secrets.signature_type
            kwargs["funder"] = secrets.funder_address
        else:
            kwargs["signature_type"] = 0

        kwargs.update(_optional_builder_kwargs(ClobClient))
        self.client = ClobClient(**kwargs)
        if not secrets.api_key:
            derived = self.client.create_or_derive_api_key()
            self.client.set_api_creds(derived)
            logger.info("derived API credentials from wallet")

        if secrets.signature_type != 0:
            logger.info(
                "CLOB v2 client initialized (live) sig_type=%s funder=%s...%s",
                secrets.signature_type,
                secrets.funder_address[:6],
                secrets.funder_address[-4:],
            )
        else:
            logger.info("CLOB v2 client initialized (live, EOA)")

    def _order_options(self, market: DiscoveredMarket) -> PartialCreateOrderOptions:
        return PartialCreateOrderOptions(
            tick_size=str(market.tick_size),
            neg_risk=market.neg_risk,
        )

    async def fetch_collateral_balance(self) -> float:
        if self.dry_run or not self.client:
            return 9999.0

        def _fetch() -> float:
            params = BalanceAllowanceParams(asset_type=AssetType.COLLATERAL)
            data = self.client.get_balance_allowance(params)
            return int(data.get("balance", 0)) / 1e6

        return await asyncio.to_thread(_fetch)

    async def fetch_token_balance(self, token_id: str) -> float:
        if self.dry_run or not self.client:
            return 0.0

        def _fetch() -> float:
            params = BalanceAllowanceParams(
                asset_type=AssetType.CONDITIONAL,
                token_id=token_id,
                signature_type=self.config.secrets.signature_type,
            )
            data = self.client.get_balance_allowance(params)
            return int(data.get("balance", 0)) / 1e6

        return await asyncio.to_thread(_fetch)

    async def check_auth(self) -> float:
        if self.dry_run or not self.client:
            return 0.0

        balance = await self.fetch_collateral_balance()
        logger.info("CLOB collateral balance: $%.2f", balance)
        return balance

    async def buy_fak(
        self,
        market: DiscoveredMarket,
        token_id: str,
        price: float,
        size: float,
        slug: str,
        *,
        price_cap: float | None = None,
    ) -> OrderResult:
        if self.dry_run:
            logger.info(
                "[PAPER] BUY %s %.2f @ $%.2f on %s",
                slug,
                size,
                price,
                token_id[:8],
            )
            return OrderResult(
                success=True,
                filled_size=size,
                filled_price=price,
                total_usd=size * price,
                dry_run=True,
            )

        assert self.client is not None
        exec_cfg = self.config.execution
        total_filled = 0.0
        total_spent = 0.0
        last_error: Optional[str] = None
        cap = price_cap if price_cap is not None else price
        tick = market.tick_size
        attempt_price = max(price, 0.01)

        for attempt in range(1, exec_cfg.max_fak_attempts + 1):
            remaining = size - total_filled
            if remaining <= 0.01:
                break
            if remaining * attempt_price < exec_cfg.min_order_usd:
                break

            async with self._clob_lock:
                result = await asyncio.to_thread(
                    self._post_fak,
                    token_id,
                    attempt_price,
                    round(remaining, 2),
                    Side.BUY,
                    market,
                )
            if result.success:
                total_filled += result.filled_size
                total_spent += result.total_usd
            else:
                last_error = result.error
                if is_balance_error(last_error):
                    break
                if is_no_match_error(last_error) and attempt < exec_cfg.max_fak_attempts:
                    bumped = round(attempt_price + tick, 2)
                    if bumped <= cap:
                        logger.info(
                            "[%s] FAK no match @ $%.2f, retry @ $%.2f",
                            slug,
                            attempt_price,
                            bumped,
                        )
                        attempt_price = bumped
                    else:
                        break
                elif is_no_match_error(last_error):
                    break
            if attempt < exec_cfg.max_fak_attempts and not result.success:
                await asyncio.sleep(exec_cfg.fak_retry_delay_sec)

        if total_filled > 0:
            avg = total_spent / total_filled
            return OrderResult(
                success=True,
                filled_size=total_filled,
                filled_price=avg,
                total_usd=total_spent,
            )
        return OrderResult(success=False, error=last_error or "NO_FILL_AFTER_FAK")

    async def sell_fak(
        self,
        market: DiscoveredMarket,
        token_id: str,
        price: float,
        size: float,
        slug: str,
        *,
        is_stop_loss: bool = False,
    ) -> OrderResult:
        if self.dry_run:
            logger.info(
                "[PAPER] SELL %s %.2f @ $%.2f on %s",
                slug,
                size,
                price,
                token_id[:8],
            )
            return OrderResult(
                success=True,
                filled_size=size,
                filled_price=price,
                total_usd=size * price,
                dry_run=True,
            )

        assert self.client is not None
        exec_cfg = self.config.execution
        total_sold = 0.0
        total_received = 0.0
        last_error: Optional[str] = None
        remaining = floor_size(size)
        sweep = exec_cfg.stop_sweep_price if is_stop_loss else price

        for attempt in range(1, exec_cfg.max_fak_attempts + 1):
            if remaining <= 0.01:
                break

            sell_price = price if attempt == 1 else sweep
            if is_stop_loss and attempt > 1:
                logger.info(
                    "[%s] stop sell retry %d/%d @ $%.2f (sweep)",
                    slug,
                    attempt,
                    exec_cfg.max_fak_attempts,
                    sell_price,
                )

            actual_balance = await self.fetch_token_balance(token_id)
            sell_size = floor_size(min(remaining, actual_balance)) if actual_balance > 0 else remaining
            if sell_size <= 0.01:
                last_error = last_error or "no token balance to sell"
                if is_stop_loss and attempt < exec_cfg.max_fak_attempts:
                    await asyncio.sleep(exec_cfg.fak_retry_delay_sec)
                    continue
                break

            if sell_size < remaining - 0.001:
                logger.info(
                    "[%s] sell size clamped %.2f -> %.2f (wallet balance %.4f)",
                    slug,
                    remaining,
                    sell_size,
                    actual_balance,
                )

            async with self._clob_lock:
                result = await asyncio.to_thread(
                    self._post_fak,
                    token_id,
                    sell_price,
                    sell_size,
                    Side.SELL,
                    market,
                )
            if result.success:
                total_sold += result.filled_size
                total_received += result.total_usd
                remaining = floor_size(size - total_sold)
                if remaining <= 0.01:
                    break
            else:
                last_error = result.error
                if is_balance_error(last_error):
                    refreshed = await self.fetch_token_balance(token_id)
                    remaining = floor_size(min(remaining, refreshed))
                    if is_stop_loss and remaining > 0.01 and attempt < exec_cfg.max_fak_attempts:
                        logger.warning(
                            "[%s] sell balance error, retry with %.2f shares (wallet %.4f)",
                            slug,
                            remaining,
                            refreshed,
                        )
                        await asyncio.sleep(exec_cfg.fak_retry_delay_sec)
                        continue
                    break
                if not is_stop_loss and is_no_match_error(last_error):
                    break
            if attempt < exec_cfg.max_fak_attempts:
                await asyncio.sleep(exec_cfg.fak_retry_delay_sec)

        if total_sold > 0:
            avg = total_received / total_sold
            return OrderResult(
                success=True,
                filled_size=total_sold,
                filled_price=avg,
                total_usd=total_received,
            )
        return OrderResult(success=False, error=last_error or "NO_FILL_AFTER_FAK")

    def _post_fak(
        self,
        token_id: str,
        price: float,
        size: float,
        side: Side,
        market: DiscoveredMarket,
    ) -> OrderResult:
        assert self.client is not None
        try:
            order_args = OrderArgs(
                price=price,
                size=size,
                side=side,
                token_id=token_id,
            )
            signed = self.client.create_order(
                order_args,
                options=self._order_options(market),
            )
            api_result = self.client.post_order(signed, OrderType.FAK)
        except Exception as exc:
            msg = str(exc)
            logger.warning("FAK order exception: %s", msg)
            return OrderResult(success=False, error=msg)

        if not api_result.get("success"):
            return OrderResult(
                success=False,
                error=api_result.get("errorMsg", "unknown"),
            )

        taking = float(api_result.get("takingAmount", 0))
        making = float(api_result.get("makingAmount", 0))
        order_id = api_result.get("orderID")

        if side == Side.BUY:
            filled_size = taking
            total_usd = making
            fill_price = making / taking if taking > 0 else price
        else:
            filled_size = making
            total_usd = taking
            fill_price = taking / making if making > 0 else price

        if filled_size <= 0:
            return OrderResult(success=False, error="zero fill")

        return OrderResult(
            success=True,
            order_id=order_id,
            filled_size=filled_size,
            filled_price=fill_price,
            total_usd=total_usd,
        )

    def get_clob_client(self) -> ClobClient:
        return self.client if self.client is not None else self.read_client

    @property
    def clob_lock(self) -> asyncio.Lock:
        return self._clob_lock
