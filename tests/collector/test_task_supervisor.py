"""``supervise``: restart a task that stopped on an exception, with a backoff (plan CR-4, ADR-0003 A-8)."""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine

import pytest

from quasar_market_data.collector.task_supervisor import RESTART_BASE_MS, RESTART_MAX_MS, RESTART_RESET_MS, supervise
from tests.collector.manual_time import NS_PER_MS, ManualTime, assert_no_leftover_tasks

SECOND = 1000
MINUTE = 60 * SECOND


class Designed(Exception):
    """A stand-in for ``ExtensionStopped``: a designed, permanent end."""


def run(scenario: Callable[[], Coroutine[None, None, None]]) -> None:
    async def bounded() -> None:
        await asyncio.wait_for(scenario(), timeout=5)  # a regression fails here instead of hanging on manual time

    asyncio.run(bounded())


def waiter(t: ManualTime, delays: list[int]) -> Callable[[int, asyncio.Event], Awaitable[bool]]:
    async def wait(ms: int, stop: asyncio.Event) -> bool:
        delays.append(ms)
        if stop.is_set():
            return True
        sleeper = asyncio.ensure_future(t.sleep(ms))
        stopper = asyncio.ensure_future(stop.wait())
        try:
            await asyncio.wait({sleeper, stopper}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (sleeper, stopper):
                task.cancel()
            await asyncio.gather(sleeper, stopper, return_exceptions=True)
        return stop.is_set()

    return wait


def pause_until(t: ManualTime, until_ms: list[int]) -> Callable[[], int]:
    """``extra_wait_ms`` of a pause in force until ``until_ms[0]`` ms after this call (the list may be changed later)."""
    origin_ms = t.monotonic_ns() // NS_PER_MS

    def remaining() -> int:
        return max(0, origin_ms + until_ms[0] - t.monotonic_ns() // NS_PER_MS)

    return remaining


class Rig:
    def __init__(self, behaviours: list[Callable[[], Awaitable[None]]], **kwargs: object) -> None:
        self.t = ManualTime()
        self.stop = asyncio.Event()
        self.delays: list[int] = []
        self.lines: list[str] = []
        self.runs = 0
        self._behaviours = behaviours
        self.kwargs = kwargs

    async def run_once(self) -> None:
        index = self.runs
        self.runs += 1
        behaviour = self._behaviours[min(index, len(self._behaviours) - 1)]
        await behaviour()

    def start(self) -> "asyncio.Task[None]":
        return asyncio.create_task(
            supervise(
                "oi",
                self.run_once,
                clock=self.t,
                wait=waiter(self.t, self.delays),
                stop=self.stop,
                emit=self.lines.append,
                **self.kwargs,  # type: ignore[arg-type]
            )
        )


async def boom() -> None:
    raise RuntimeError("boom")


def test_an_exception_restarts_the_task_after_a_minute_then_doubles_up_to_the_cap() -> None:
    async def scenario() -> None:
        rig = Rig([boom])
        task = rig.start()
        expected = [RESTART_BASE_MS * 2**n for n in range(10)]
        for n, delay in enumerate(expected):
            await rig.t.until_waiting(1)
            assert rig.delays[-1] == min(delay, RESTART_MAX_MS), n
            await rig.t.advance(min(delay, RESTART_MAX_MS))
        assert rig.runs == 11 and rig.delays[:6] == [60_000, 120_000, 240_000, 480_000, 960_000, 1_800_000]
        assert rig.delays[-1] == RESTART_MAX_MS == 30 * MINUTE
        rig.stop.set()
        await task
        await assert_no_leftover_tasks()

    run(scenario)


def test_a_run_of_an_hour_resets_the_delay() -> None:
    async def scenario() -> None:
        t = ManualTime()
        rig = Rig([boom, boom, boom])
        rig.t = t

        async def an_hour_then_boom() -> None:
            await t.sleep(RESTART_RESET_MS)
            raise RuntimeError("late")

        rig._behaviours = [boom, boom, an_hour_then_boom, boom]
        task = rig.start()
        await t.until_waiting(1)
        await t.advance(60_000)  # run 2 fails at once
        await t.until_waiting(1)
        await t.advance(120_000)  # run 3 sleeps an hour and then fails
        await t.until_waiting(1)
        await t.advance(RESTART_RESET_MS)
        await t.until_waiting(1)
        assert rig.delays == [60_000, 120_000, RESTART_BASE_MS]  # not 240 s: the long run reset the backoff
        rig.stop.set()
        await task

    run(scenario)


def test_a_designed_end_is_reported_once_and_never_restarted() -> None:
    async def scenario() -> None:
        async def banned() -> None:
            raise Designed("418")

        rig = Rig([banned], designed_ends=(Designed,))
        await rig.start()
        assert rig.runs == 1 and rig.delays == []
        assert len(rig.lines) == 1 and "oi-error task stopped: Designed: 418" in rig.lines[0]
        assert "restart" not in rig.lines[0] and "Traceback" not in rig.lines[0]

    run(scenario)


def test_the_state_ends_it_even_for_another_exception() -> None:
    async def scenario() -> None:
        banned = [False]

        async def boom_and_ban() -> None:
            banned[0] = True  # a 418 reached the shared pause while this task failed for another reason
            raise RuntimeError("boom")

        rig = Rig([boom_and_ban], ended_by_state=lambda: banned[0])
        await rig.start()
        assert rig.runs == 1 and rig.delays == []
        assert "not restarted" in rig.lines[0] and "RuntimeError: boom" in rig.lines[0]

    run(scenario)


def test_a_ban_that_arrives_during_the_backoff_ends_it_before_the_next_run() -> None:
    async def scenario() -> None:
        banned = [False]
        rig = Rig([boom], ended_by_state=lambda: banned[0])
        task = rig.start()
        await rig.t.until_waiting(1)  # the failure was restartable: the state was clean then
        banned[0] = True  # the other task got a 418 during the backoff
        await rig.t.advance(60_000)
        await task
        assert rig.runs == 1
        assert "not restarted: extension requests are stopped for this run" in rig.lines[-1]

    run(scenario)


def test_a_ban_that_arrives_during_the_pause_wait_ends_it_before_the_next_run() -> None:
    async def scenario() -> None:
        banned = [False]
        until = [0]  # no pause yet
        rig = Rig([boom], ended_by_state=lambda: banned[0])
        rig.kwargs["extra_wait_ms"] = pause_until(rig.t, until)
        task = rig.start()
        await rig.t.until_waiting(1)  # the first run failed at once: the backoff of 60 s
        until[0] = 660_000  # a 429 pause arrives: ten minutes remain when the backoff ends
        await rig.t.advance(60_000)
        await rig.t.until_waiting(1)  # now waiting out the pause
        assert rig.delays == [60_000, 600_000]
        banned[0] = True
        await rig.t.advance(600_000)
        await task
        assert rig.runs == 1 and "not restarted" in rig.lines[-1]

    run(scenario)


def test_the_state_is_checked_before_the_very_first_run_too() -> None:
    async def scenario() -> None:
        rig = Rig([_hang], ended_by_state=lambda: True)
        await rig.start()
        assert rig.runs == 0  # no run into a ban, not even the first
        assert "not started: extension requests are stopped for this run" in rig.lines[0]

    run(scenario)


def test_a_running_pause_is_waited_out_before_the_very_first_run_too() -> None:
    async def scenario() -> None:
        until = [120_000]
        rig = Rig([boom])

        async def until_stop() -> None:
            await rig.stop.wait()

        rig._behaviours = [until_stop]
        rig.kwargs["extra_wait_ms"] = pause_until(rig.t, until)
        task = rig.start()
        await rig.t.until_waiting(1)
        assert rig.runs == 0 and rig.delays == [120_000]
        await rig.t.advance(120_000)
        await rig.t.settle()
        assert rig.runs == 1  # the pause is over: the first run starts
        rig.stop.set()
        await task

    run(scenario)


def test_the_unexpected_exception_keeps_its_traceback_on_the_stop_and_the_state_paths() -> None:
    async def scenario() -> None:
        state = Rig([boom], ended_by_state=lambda: False)
        state_ended = [False]

        async def boom_and_ban() -> None:
            state_ended[0] = True
            raise RuntimeError("boom")

        banned = Rig([boom_and_ban], ended_by_state=lambda: state_ended[0])
        await banned.start()
        assert "not restarted" in banned.lines[0] and "RuntimeError: boom" in banned.lines[1]  # the stack is kept
        assert state.runs == 0

        stopping = Rig([boom])

        async def boom_after_stop() -> None:
            stopping.stop.set()
            raise RuntimeError("late failure")

        stopping._behaviours = [boom_after_stop]
        await stopping.start()
        assert "not restarted (stopping)" in stopping.lines[0] and "RuntimeError: late failure" in stopping.lines[1]

    run(scenario)


def test_a_restart_waits_for_a_running_pause() -> None:
    async def scenario() -> None:
        until = [0]
        rig = Rig([boom])
        rig.kwargs["extra_wait_ms"] = pause_until(rig.t, until)
        task = rig.start()
        await rig.t.until_waiting(1)  # the first run failed at once: the backoff of 60 s
        until[0] = 660_000  # a 429 pause arrives during the backoff
        await rig.t.advance(60_000)
        await rig.t.until_waiting(1)
        assert rig.delays == [60_000, 600_000] and rig.runs == 1  # the pause outlasts the backoff: wait before the run
        await rig.t.advance(600_000)
        await rig.t.until_waiting(1)  # the second run failed at once: the next backoff
        assert rig.runs == 2 and rig.delays[-1] == 120_000
        rig.stop.set()
        await task

    run(scenario)


def test_a_normal_return_ends_it_and_without_a_stop_is_reported() -> None:
    async def scenario() -> None:
        async def returns() -> None:
            return None

        rig = Rig([returns])
        await rig.start()
        assert rig.runs == 1 and rig.delays == []
        assert len(rig.lines) == 1 and "ended without a stop" in rig.lines[0]

        quiet = Rig([returns])
        quiet.stop.set()
        await quiet.start()
        assert quiet.runs == 0 and quiet.lines == []  # stop first: no run at all

    run(scenario)


def test_stop_during_the_backoff_ends_it_without_another_run() -> None:
    async def scenario() -> None:
        rig = Rig([boom])
        task = rig.start()
        await rig.t.until_waiting(1)
        rig.stop.set()
        await task
        assert rig.runs == 1
        await assert_no_leftover_tasks()

    run(scenario)


def test_an_exception_after_stop_is_not_restarted() -> None:
    async def scenario() -> None:
        rig = Rig([boom])

        async def boom_after_stop() -> None:
            rig.stop.set()
            raise RuntimeError("late failure")

        rig._behaviours = [boom_after_stop]
        await rig.start()
        assert rig.runs == 1 and rig.delays == []
        assert "not restarted (stopping)" in rig.lines[0]

    run(scenario)


def test_cancellation_passes_through_and_leaves_nothing_behind() -> None:
    async def scenario() -> None:
        rig = Rig([boom])
        task = rig.start()
        await rig.t.until_waiting(1)  # inside the backoff
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await assert_no_leftover_tasks()

        hang = Rig([_hang])
        task = hang.start()
        await hang.t.settle()
        task.cancel()  # inside a run
        with pytest.raises(asyncio.CancelledError):
            await task
        assert hang.runs == 1 and hang.delays == []

    run(scenario)


async def _hang() -> None:
    await asyncio.Event().wait()


def test_the_lines_name_the_type_the_message_the_restart_and_the_delay_then_the_traceback() -> None:
    async def scenario() -> None:
        rig = Rig([boom])
        task = rig.start()
        await rig.t.until_waiting(1)
        assert rig.lines[0] == "oi-error task stopped: RuntimeError: boom; restart 1 in 60 s"
        assert "Traceback" in rig.lines[1] and "RuntimeError: boom" in rig.lines[1]
        await rig.t.advance(60_000)
        await rig.t.until_waiting(1)
        assert rig.lines[2] == "oi-error task stopped: RuntimeError: boom; restart 2 in 120 s"
        rig.stop.set()
        await task

    run(scenario)
