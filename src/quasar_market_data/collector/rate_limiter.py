"""Spacing of calls to a ``KlineSource``.

``RateLimiter`` makes consecutive grants at least ``min_interval_ms`` apart on the monotonic clock. It does not
reserve future times: one waiter at a time (an ``asyncio.Lock``, FIFO) sleeps the remaining time, rounded up to
a whole millisecond, then re-reads the clock and checks again, so an early or a delayed wake-up is corrected
and cannot let calls bunch up. The start of a call is the grant, which ``RateLimitedSource`` follows at once
with the inner call (no ``await`` in between). A cancelled waiter, queued or sleeping, consumes nothing.

What this guarantees: the *adapter calls* begin at least ``min_interval_ms`` apart, all symbols together. It does
not guarantee spacing of network requests: the CCXT client has its own throttle that may delay a call after the
grant, and nothing here knows Binance's request-weight limits.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Final

from quasar_market_data.collector.clock import Clock, Sleep
from quasar_market_data.collector.kline_source import KlineSource, SourcePaused, SourceRateLimited
from quasar_market_data.domain.server_time import ServerTimeObservation
from quasar_market_data.domain.timeframe import Timeframe

_NS_PER_MS = 1_000_000
_BASE_429_MS: Final = 60_000
_BASE_418_MS: Final = (
    300_000  # a ban lasts at least two minutes and its Retry-After may be missing or another request's
)
_MAX_DOUBLED_MS: Final = 3_600_000
_MAX_RETRY_AFTER_MS: Final = (
    3 * 24 * 3_600_000
)  # Binance bans last up to three days; a larger value is a corrupt header
_MAX_DOUBLINGS: Final = 10  # 60 s * 2^10 is far above the cap; bounds the integer


class RateLimiter:
    def __init__(self, min_interval_ms: int, clock: Clock, sleep: Sleep) -> None:
        if type(min_interval_ms) is not int:
            raise TypeError(f"min_interval_ms must be int, got {type(min_interval_ms).__name__}")
        if min_interval_ms < 0:
            raise ValueError(f"min_interval_ms must be >= 0, got {min_interval_ms}")
        self._interval_ns = min_interval_ms * _NS_PER_MS
        self._clock = clock
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._last_start_ns: int | None = None

    async def acquire(self) -> None:
        async with self._lock:
            while True:
                now = self._clock.monotonic_ns()
                if self._last_start_ns is None:
                    remaining_ns = 0
                else:
                    remaining_ns = self._last_start_ns + self._interval_ns - now
                if remaining_ns <= 0:
                    self._last_start_ns = now
                    return
                await self._sleep(-(-remaining_ns // _NS_PER_MS))


class RateLimitPause:
    """The stop of candle requests after Binance answered 429 or 418 (plan CR-3, follow-up F-8).

    One in-process object, consulted before every candle request and set by whoever receives the answer. A new pause
    lasts ``max(Retry-After, min(base * 2^(n-1), 1 h))`` where ``n`` counts consecutive pauses and ``base`` is 60 s for a
    429 and 300 s for a 418; a success of a request that started after the last pause began, once the pause is over,
    resets ``n``. A ``Retry-After`` above one hour is honoured (Binance's answer is the authority) up to three days. It
    never stops the process for good: candles are the core dataset, so a ban is probed again when it should be over,
    by the one request the next round sends first (the server time refresh), and a 418 to that probe pauses again.

    While a pause runs ``check`` raises ``SourcePaused`` at once instead of waiting. It is the counterpart of
    ``ExtensionPause``, which candle collection must not use (import contract), and is not shared with it.
    """

    def __init__(self, clock: Clock, logger: logging.Logger | None = None) -> None:
        self._clock = clock
        self._logger = logger or logging.getLogger(__name__)
        self._pause_until_ns: int | None = None
        self._consecutive = 0
        self._generation = 0

    @property
    def generation(self) -> int:
        """Counts pauses. A request notes it when it starts and passes it to ``record_success``."""
        return self._generation

    def _remaining_ns(self) -> int:
        if self._pause_until_ns is None:
            return 0
        return max(0, self._pause_until_ns - self._clock.monotonic_ns())

    def check(self) -> None:
        remaining_ns = self._remaining_ns()
        if remaining_ns > 0:
            raise SourcePaused(-(-remaining_ns // _NS_PER_MS))

    def record(self, error: SourceRateLimited) -> int:
        """Record an answer and return the pause in force from now, in ms."""
        now = self._clock.monotonic_ns()
        is_new = self._remaining_ns() == 0
        if is_new:  # an answer inside a running pause is the same pause: the doubling advances once
            self._consecutive += 1
            self._generation += 1
        base = _BASE_418_MS if error.banned else _BASE_429_MS
        doubled = min(base * 2 ** min(self._consecutive - 1, _MAX_DOUBLINGS), _MAX_DOUBLED_MS)
        retry_after = min(error.retry_after_ms, _MAX_RETRY_AFTER_MS)
        if retry_after < error.retry_after_ms:
            self._logger.warning(
                "Retry-After %d ms is beyond the cap and is capped at %d ms", error.retry_after_ms, retry_after
            )
        until_ns = now + max(retry_after, doubled) * _NS_PER_MS
        if self._pause_until_ns is None or until_ns > self._pause_until_ns:
            self._pause_until_ns = until_ns
        length_ms = -(-(self._pause_until_ns - now) // _NS_PER_MS)
        if is_new:
            self._logger.warning(
                "candle requests paused for %d ms after a %s (Retry-After %d ms)",
                length_ms,
                "418 ban" if error.banned else "429",
                error.retry_after_ms,
            )
        return length_ms

    def record_success(self, started_generation: int) -> None:
        """Reset the doubling for a success of a request that started after the last pause began."""
        if started_generation == self._generation and self._remaining_ns() == 0:
            self._consecutive = 0


class RateLimitedSource:
    def __init__(self, inner: KlineSource, limiter: RateLimiter, pause: RateLimitPause | None = None) -> None:
        self._inner = inner
        self._limiter = limiter
        self._pause = pause

    async def _call[T](self, call: Callable[[], Awaitable[T]], *, resets_pause: bool = True) -> T:
        pause = self._pause
        if pause is not None:
            pause.check()
        await self._limiter.acquire()
        if pause is None:
            return await call()
        pause.check()  # a call that waited for its slot while another got a 429 sends nothing into the pause
        generation = pause.generation
        try:
            result = await call()
        except SourceRateLimited as error:
            pause.record(error)
            raise
        if resets_pause:  # the cheap server-time probe can succeed while klines are still limited: it resets nothing
            pause.record_success(generation)
        return result

    async def fetch_server_time(self) -> ServerTimeObservation:
        return await self._call(self._inner.fetch_server_time, resets_pause=False)

    async def fetch_klines(
        self,
        symbol: str,
        timeframe: Timeframe,
        limit: int,
        *,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
    ) -> Sequence[object]:
        if start_time_ms is None and end_time_ms is None:
            return await self._call(lambda: self._inner.fetch_klines(symbol, timeframe, limit))
        return await self._call(
            lambda: self._inner.fetch_klines(
                symbol, timeframe, limit, start_time_ms=start_time_ms, end_time_ms=end_time_ms
            )
        )

    async def close(self) -> None:
        await self._inner.close()
