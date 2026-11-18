"""The seam between the fetch-once use case and an exchange adapter.

A source returns the exchange's raw kline rows untouched (decimal text stays text) and a server time observation;
it never decides what is closed. It reads a clock for one purpose only: to stamp the server-time request with the
instants it was sent and answered (ADR-0001 P-4). Those must be taken at the network call itself, after any queue
in front of it (the rate limiter), so waiting for a slot is never counted as round-trip time. Every failure to
obtain data is a ``SourceError``.
"""

from collections.abc import Sequence
from typing import Protocol

from quasar_market_data.domain.server_time import ServerTimeObservation
from quasar_market_data.domain.timeframe import Timeframe


class SourceError(Exception):
    """The exchange could not supply the requested data, or the adapter refused the request."""


class SourceRateLimited(SourceError):
    """Binance answered HTTP 429 or 418 (or another rate-limit answer); ``retry_after_ms`` is its ``Retry-After`` or 0.

    ``banned`` is true for a 418 (an IP ban). The loop gives the symbol up at once and ``RateLimitPause`` stops every
    candle request for a while: more requests during a ban can only lengthen it.
    """

    def __init__(self, message: str, *, retry_after_ms: int, banned: bool) -> None:
        super().__init__(message)
        self.retry_after_ms = retry_after_ms
        self.banned = banned


class SourcePaused(SourceError):
    """No request was sent: a pause after a 429 or 418 is running; ``remaining_ms`` is the time left (rounded up)."""

    def __init__(self, remaining_ms: int) -> None:
        super().__init__(f"candle requests are paused after a 429/418 for another {remaining_ms} ms")
        self.remaining_ms = remaining_ms


class KlineSource(Protocol):
    async def fetch_server_time(self) -> ServerTimeObservation: ...

    async def fetch_klines(
        self,
        symbol: str,
        timeframe: Timeframe,
        limit: int,
        *,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
    ) -> Sequence[object]: ...

    async def close(self) -> None: ...
