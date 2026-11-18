"""Binance USDT-M perpetual kline source over async CCXT raw endpoints (ADR-0001 D-A, P-1, P-9).

This is the only module that imports ``ccxt`` (import-linter contract ``ccxt is imported only by the Binance
adapter``). It uses the implicit raw endpoints ``fapiPublicGetKlines`` and ``fapiPublicGetTime``; the unified
``fetch_ohlcv`` is never used, and no value is converted, so decimal text reaches the parser untouched.

Fail closed before any klines request: the ``fapiPublic`` base URL must be exactly the USDT-M endpoint, the
market must be a USDT-margined linear perpetual, and the timeframe must be one ADR-0001 measured.

A ``serverTime`` the domain cannot accept (not an int, or outside the timestamp range) is a failed time request
(``SourceError``), so the loop retries with time untrusted instead of stopping.
"""

from collections.abc import Mapping
from typing import Any, Final
from urllib.parse import urlsplit

import ccxt
import ccxt.async_support as ccxt_async

from quasar_market_data.collector.clock import Clock, SystemClock
from quasar_market_data.collector.kline_source import SourceError, SourceRateLimited
from quasar_market_data.domain.server_time import ServerTimeObservation
from quasar_market_data.domain.timeframe import Timeframe
from quasar_market_data.domain.timestamps import ensure_timestamp_ms

SUPPORTED_TIMEFRAMES: Final = frozenset({"5m"})  # the only timeframe ADR-0001 measured

_FAPI_SCHEME: Final = "https"
_FAPI_HOST: Final = "fapi.binance.com"
_FAPI_PATH: Final = "/fapi/v1"


def _require_fapi_base_url(url: object) -> None:
    if type(url) is not str:
        raise SourceError(f"fapiPublic base URL must be a string, got {type(url).__name__}")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as error:
        raise SourceError(f"fapiPublic base URL {url!r} is malformed") from error
    expected = (_FAPI_SCHEME, _FAPI_HOST, None, None, None, _FAPI_PATH, "", "")
    actual = (
        parts.scheme,
        parts.hostname,
        port,
        parts.username,
        parts.password,
        parts.path,
        parts.query,
        parts.fragment,
    )
    if actual != expected:
        raise SourceError(f"fapiPublic base URL {url!r} is not https://{_FAPI_HOST}{_FAPI_PATH}")


def _retry_after_ms(headers: object) -> int:
    """``Retry-After`` in whole seconds (at most 12 digits), as milliseconds; 0 when absent or not a plain number."""
    if not isinstance(headers, Mapping):
        return 0
    for name, value in headers.items():
        if isinstance(name, str) and name.lower() == "retry-after":
            if type(value) is str and value.isascii() and value.isdigit() and len(value) <= 12:  # int() refuses 4300+
                return int(value) * 1000
            return 0
    return 0


def usdm_market_id(markets: object, symbol: str) -> str:
    market = markets.get(symbol) if isinstance(markets, dict) else None
    if not isinstance(market, dict):
        raise SourceError(f"unknown symbol {symbol!r}")
    checks = {
        "swap": market.get("swap") is True,
        "linear": market.get("linear") is True,
        "settle == USDT": market.get("settle") == "USDT",
        "quote == USDT": market.get("quote") == "USDT",
        "no expiry": market.get("expiry") is None,
    }
    for name, passed in checks.items():
        if not passed:
            raise SourceError(f"{symbol!r} is not a USDT-M perpetual: failed check {name!r}")
    market_id = market.get("id")
    if type(market_id) is not str or not market_id:
        raise SourceError(f"{symbol!r} has no market id")
    return market_id


class BinanceUsdmSource:
    def __init__(self, exchange: Any, clock: Clock) -> None:
        self._exchange = exchange
        self._clock = clock

    @classmethod
    async def open(cls, exchange: Any | None = None, clock: Clock | None = None) -> "BinanceUsdmSource":
        client = ccxt_async.binanceusdm() if exchange is None else exchange
        try:
            try:
                base_url = client.urls["api"]["fapiPublic"]
            except (KeyError, TypeError) as error:
                raise SourceError("the CCXT client has no urls['api']['fapiPublic'] base URL") from error
            _require_fapi_base_url(base_url)
            await client.load_markets()
        except SourceError:
            await client.close()
            raise
        except ccxt.BaseError as error:
            await client.close()
            raise SourceError(f"loading the markets failed: {error}") from error
        except BaseException:
            await client.close()
            raise
        return cls(client, SystemClock() if clock is None else clock)

    def _source_error(self, error: ccxt.BaseError, what: str) -> SourceError:
        """``SourceRateLimited`` for an HTTP 429 or 418 or another rate-limit answer, else a plain ``SourceError``.

        CCXT (4.5.89) raises ``DDoSProtection`` for both statuses with the message ``"<id> <status> <reason> <body>"``;
        ``RateLimitExceeded`` (body code -1003) has no status. ``Retry-After`` is read only for a 429 or a 418; any
        other rate-limit answer counts as rate limited with none (fail closed: stop asking).
        """
        if not isinstance(error, (ccxt.DDoSProtection, ccxt.RateLimitExceeded)):
            return SourceError(f"{what} failed: {error}")
        exchange_id = str(getattr(self._exchange, "id", ""))
        text = str(error)
        banned = text.startswith(f"{exchange_id} 418 ")
        retry_after = 0
        if banned or text.startswith(f"{exchange_id} 429 "):
            retry_after = _retry_after_ms(getattr(self._exchange, "last_response_headers", None))
        return SourceRateLimited(f"{what} failed: {error}", retry_after_ms=retry_after, banned=banned)

    async def fetch_server_time(self) -> ServerTimeObservation:
        sent_ns = self._clock.monotonic_ns()  # the send: after any queue in front of this call, never before it
        try:
            response = await self._exchange.fapiPublicGetTime()
        except ccxt.BaseError as error:
            raise self._source_error(error, "server time request") from error
        received_ns, received_wall_ms = self._clock.monotonic_ns(), self._clock.wall_ms()
        server_time = response.get("serverTime") if isinstance(response, dict) else None
        if type(server_time) is not int:
            raise SourceError(f"serverTime must be an int, got {type(server_time).__name__}")
        try:
            ensure_timestamp_ms(server_time, "serverTime")
        except ValueError as error:
            raise SourceError(f"serverTime {server_time} is outside the accepted range") from error
        return ServerTimeObservation(server_time, sent_ns, received_ns, received_wall_ms)

    async def fetch_klines(
        self,
        symbol: str,
        timeframe: Timeframe,
        limit: int,
        *,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
    ) -> list[object]:
        market_id = usdm_market_id(self._exchange.markets, symbol)
        if timeframe.label not in SUPPORTED_TIMEFRAMES:
            raise SourceError(
                f"timeframe {timeframe.label!r} is not verified (supported: {sorted(SUPPORTED_TIMEFRAMES)})"
            )
        params: dict[str, Any] = {"symbol": market_id, "interval": timeframe.label, "limit": limit}
        if start_time_ms is not None:
            params["startTime"] = start_time_ms
        if end_time_ms is not None:
            params["endTime"] = end_time_ms
        try:
            response = await self._exchange.fapiPublicGetKlines(params)
        except ccxt.BaseError as error:
            raise self._source_error(error, f"klines request for {symbol!r}") from error
        if type(response) is not list:
            raise SourceError(f"klines response must be a list, got {type(response).__name__}")
        return response

    async def close(self) -> None:
        await self._exchange.close()
