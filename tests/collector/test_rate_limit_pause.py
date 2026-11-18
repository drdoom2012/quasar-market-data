"""The candle-side cool-off after HTTP 429 and 418 (plan CR-3; follow-up F-8)."""

import asyncio
import logging
from collections.abc import Callable, Coroutine, Sequence

import pytest

from quasar_market_data.collector.kline_source import SourcePaused, SourceRateLimited
from quasar_market_data.collector.rate_limiter import RateLimitedSource, RateLimiter, RateLimitPause
from quasar_market_data.domain.server_time import ServerTimeObservation
from quasar_market_data.domain.timeframe import Timeframe
from tests.collector.manual_time import NS_PER_MS, ManualTime

MINUTE = 60_000
HOUR = 3_600_000
DAY = 24 * HOUR


def run(scenario: Callable[[], Coroutine[None, None, None]]) -> None:
    asyncio.run(scenario())


def limited(retry_after_ms: int = 0, *, banned: bool = False) -> SourceRateLimited:
    return SourceRateLimited("429", retry_after_ms=retry_after_ms, banned=banned)


def remaining_ms(pause: RateLimitPause) -> int:
    with pytest.raises(SourcePaused) as caught:
        pause.check()
    return caught.value.remaining_ms


def test_a_429_pauses_for_a_minute_and_check_stops_raising_when_it_ends() -> None:
    async def scenario() -> None:
        t = ManualTime()
        pause = RateLimitPause(t)
        pause.check()  # nothing recorded: no pause
        assert pause.record(limited()) == MINUTE
        assert remaining_ms(pause) == MINUTE
        await t.advance(MINUTE - 1)
        assert remaining_ms(pause) == 1
        await t.advance(1)
        pause.check()

    run(scenario)


def test_the_remaining_time_is_rounded_up() -> None:
    async def scenario() -> None:
        t = ManualTime()
        pause = RateLimitPause(t)
        pause.record(limited())
        await t.advance_ns(MINUTE * NS_PER_MS - 600_000)  # 0.6 ms left
        assert remaining_ms(pause) == 1

    run(scenario)


def test_a_418_pauses_for_at_least_five_minutes() -> None:
    async def scenario() -> None:
        t = ManualTime()
        pause = RateLimitPause(t)
        assert pause.record(limited(banned=True)) == 5 * MINUTE

    run(scenario)


def test_consecutive_pauses_double_up_to_an_hour() -> None:
    async def scenario() -> None:
        t = ManualTime()
        pause = RateLimitPause(t)
        lengths = []
        for _ in range(9):
            lengths.append(pause.record(limited()))
            await t.advance(lengths[-1])
        assert lengths == [MINUTE, 2 * MINUTE, 4 * MINUTE, 8 * MINUTE, 16 * MINUTE, 32 * MINUTE, HOUR, HOUR, HOUR]

    run(scenario)


def test_a_retry_after_above_the_doubling_wins_and_is_honoured_above_an_hour() -> None:
    async def scenario() -> None:
        t = ManualTime()
        pause = RateLimitPause(t)
        assert pause.record(limited(10 * MINUTE)) == 10 * MINUTE
        await t.advance(10 * MINUTE)
        assert pause.record(limited(2 * HOUR)) == 2 * HOUR

    run(scenario)


def test_a_retry_after_beyond_three_days_is_capped() -> None:
    async def scenario() -> None:
        t = ManualTime()
        pause = RateLimitPause(t)
        assert pause.record(limited(30 * DAY)) == 3 * DAY

    run(scenario)


def test_several_answers_inside_one_pause_are_one_pause() -> None:
    async def scenario() -> None:
        t = ManualTime()
        pause = RateLimitPause(t)
        first = pause.record(limited())
        assert pause.record(limited()) == first  # the in-flight requests of the same moment
        assert pause.record(limited()) == first
        await t.advance(first)
        assert pause.record(limited()) == 2 * MINUTE  # the doubling advanced once

    run(scenario)


def test_a_longer_answer_inside_a_pause_extends_it_and_a_shorter_one_does_not_shorten_it() -> None:
    async def scenario() -> None:
        t = ManualTime()
        pause = RateLimitPause(t)
        pause.record(limited())
        assert pause.record(limited(10 * MINUTE)) == 10 * MINUTE
        assert pause.record(limited()) == 10 * MINUTE

    run(scenario)


def test_a_success_started_after_the_pause_resets_the_doubling_one_from_before_does_not() -> None:
    async def scenario() -> None:
        t = ManualTime()
        pause = RateLimitPause(t)
        before = pause.generation
        pause.record(limited())
        await t.advance(MINUTE)
        pause.record_success(before)  # started before the 429: neither resets nor shortens
        assert pause.record(limited()) == 2 * MINUTE
        await t.advance(2 * MINUTE)
        pause.record_success(pause.generation)
        assert pause.record(limited()) == MINUTE  # reset

    run(scenario)


def test_a_success_while_the_pause_runs_does_not_reset_it() -> None:
    async def scenario() -> None:
        t = ManualTime()
        pause = RateLimitPause(t)
        pause.record(limited())
        pause.record_success(pause.generation)
        await t.advance(MINUTE)
        assert pause.record(limited()) == 2 * MINUTE

    run(scenario)


def test_a_new_pause_is_logged_once_with_its_status_and_length(caplog: pytest.LogCaptureFixture) -> None:
    async def scenario() -> None:
        t = ManualTime()
        pause = RateLimitPause(t)
        with caplog.at_level(logging.WARNING):
            pause.record(limited(7000))
            pause.record(limited(7000))  # the same pause
            pause.record(limited(banned=True))  # a longer answer inside it: still one pause, no second line
        lines = [r.getMessage() for r in caplog.records]
        assert len(lines) == 1
        assert "429" in lines[0] and "Retry-After" in lines[0] and "60000" in lines[0]

    run(scenario)


class RecordingSource:
    def __init__(self, t: ManualTime, raises: Sequence[BaseException | None] = ()) -> None:
        self.t = t
        self.raises = list(raises)
        self.calls: list[str] = []

    def _next(self) -> None:
        index = len(self.calls) - 1
        if index < len(self.raises) and self.raises[index] is not None:
            raise self.raises[index]  # type: ignore[misc]

    async def fetch_server_time(self) -> ServerTimeObservation:
        self.calls.append("time")
        self._next()
        return ServerTimeObservation(1_792_677_035_725, 1, 2, 1_792_677_036_000)

    async def fetch_klines(
        self,
        symbol: str,
        timeframe: Timeframe,
        limit: int,
        *,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
    ) -> Sequence[object]:
        self.calls.append("klines")
        self._next()
        return []

    async def close(self) -> None:
        pass


def klines(source: RateLimitedSource) -> Coroutine[None, None, Sequence[object]]:
    return source.fetch_klines("BTC/USDT:USDT", Timeframe("5m"), 10)


def test_a_429_from_the_inner_call_is_recorded_and_reraised_and_the_next_call_sends_nothing() -> None:
    async def scenario() -> None:
        t = ManualTime()
        inner = RecordingSource(t, [limited(5000)])
        pause = RateLimitPause(t)
        source = RateLimitedSource(inner, RateLimiter(0, t, t.sleep), pause)
        with pytest.raises(SourceRateLimited):
            await klines(source)
        with pytest.raises(SourcePaused):
            await klines(source)
        with pytest.raises(SourcePaused):
            await source.fetch_server_time()
        assert inner.calls == ["klines"]
        await t.advance(MINUTE)
        await klines(source)  # the probe after the pause
        assert inner.calls == ["klines", "klines"]

    run(scenario)


def test_a_plain_source_error_is_not_recorded() -> None:
    async def scenario() -> None:
        from quasar_market_data.collector.kline_source import SourceError

        t = ManualTime()
        inner = RecordingSource(t, [SourceError("down")])
        source = RateLimitedSource(inner, RateLimiter(0, t, t.sleep), RateLimitPause(t))
        with pytest.raises(SourceError):
            await klines(source)
        await klines(source)
        assert inner.calls == ["klines", "klines"]

    run(scenario)


def test_a_call_that_waited_for_the_limiter_while_another_got_a_429_sends_nothing() -> None:
    async def scenario() -> None:
        t = ManualTime()
        gate = asyncio.Event()

        class Held(RecordingSource):
            async def fetch_klines(self, *args: object, **kwargs: object) -> Sequence[object]:
                self.calls.append("klines")
                if len(self.calls) == 1:
                    await gate.wait()  # the first request is in flight when the second queues for its slot
                    raise limited()
                return []

        inner = Held(t)
        pause = RateLimitPause(t)
        source = RateLimitedSource(inner, RateLimiter(100, t, t.sleep), pause)
        first = asyncio.create_task(klines(source))
        await t.settle()
        second = asyncio.create_task(klines(source))
        await t.until_waiting(1)  # the second waits for its slot
        gate.set()
        with pytest.raises(SourceRateLimited):
            await first
        await t.advance(100)
        with pytest.raises(SourcePaused):
            await second
        assert inner.calls == ["klines"]

    run(scenario)


def test_without_a_pause_the_source_behaves_as_before() -> None:
    async def scenario() -> None:
        t = ManualTime()
        inner = RecordingSource(t, [limited(), None])
        source = RateLimitedSource(inner, RateLimiter(0, t, t.sleep))
        with pytest.raises(SourceRateLimited):
            await klines(source)
        await klines(source)
        assert inner.calls == ["klines", "klines"]

    run(scenario)


def test_success_after_a_pause_resets_the_doubling_through_the_source() -> None:
    async def scenario() -> None:
        t = ManualTime()
        inner = RecordingSource(t, [limited(), None, limited()])
        pause = RateLimitPause(t)
        source = RateLimitedSource(inner, RateLimiter(0, t, t.sleep), pause)
        with pytest.raises(SourceRateLimited):
            await klines(source)
        await t.advance(MINUTE)
        await klines(source)  # a success after the pause: resets
        with pytest.raises(SourceRateLimited):
            await klines(source)
        assert remaining_ms(pause) == MINUTE  # not 2 minutes

    run(scenario)


def test_a_paused_call_takes_no_limiter_slot_and_does_not_sleep() -> None:
    async def scenario() -> None:
        t = ManualTime()
        inner = RecordingSource(t, [limited()])
        pause = RateLimitPause(t)
        source = RateLimitedSource(inner, RateLimiter(100, t, t.sleep), pause)
        with pytest.raises(SourceRateLimited):
            await klines(source)  # grants a slot at t0 and gets the 429
        with pytest.raises(SourcePaused):
            # it would sleep 100 ms of manual time for its slot if the first check were missing: fail instead of hanging
            await asyncio.wait_for(klines(source), timeout=1)
        assert t.waiting == []
        await t.advance(MINUTE)
        await klines(source)  # the limiter slot after the pause is free: no wait left from the paused calls
        assert t.waiting == []

    run(scenario)


def test_a_successful_time_request_does_not_reset_the_doubling_only_a_klines_success_does() -> None:
    async def scenario() -> None:
        t = ManualTime()
        inner = RecordingSource(t, [limited(), None, limited(), None, limited()])
        pause = RateLimitPause(t)
        source = RateLimitedSource(inner, RateLimiter(0, t, t.sleep), pause)
        with pytest.raises(SourceRateLimited):
            await klines(source)
        await t.advance(MINUTE)
        await source.fetch_server_time()  # the cheap probe succeeds while klines would still be limited
        with pytest.raises(SourceRateLimited):
            await klines(source)
        assert remaining_ms(pause) == 2 * MINUTE  # doubled: the time success did not reset
        await t.advance(2 * MINUTE)
        await klines(source)  # a klines success resets
        with pytest.raises(SourceRateLimited):
            await klines(source)
        assert remaining_ms(pause) == MINUTE

    run(scenario)


def test_a_retry_after_beyond_the_cap_is_logged_as_capped(caplog: pytest.LogCaptureFixture) -> None:
    async def scenario() -> None:
        t = ManualTime()
        pause = RateLimitPause(t)
        with caplog.at_level(logging.WARNING):
            pause.record(limited(30 * DAY))
        assert any("capped" in r.getMessage() for r in caplog.records)

    run(scenario)
