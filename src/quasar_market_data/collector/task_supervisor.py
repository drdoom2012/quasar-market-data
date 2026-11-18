"""``supervise``: run a long-lived task again after it stopped on an exception, with a backoff (ADR-0003 A-8).

A generic leaf: it knows nothing about open interest, funding or exchanges. The caller injects what is specific: which
exceptions are a designed, permanent end (``designed_ends``), a state that ends the supervision whatever the exception
was (``ended_by_state``: a 418 stopped every extension request for this run), the time a running pause still forbids
requests (``extra_wait_ms``), and the wait that ends early on ``stop`` (``wait``).

What it does: ``run_once`` returns normally: the supervision ends (reported if ``stop`` was not set). An exception in
``designed_ends``: reported once and ended, never restarted. Any other ``Exception``: reported with its traceback and
the task starts again after ``min(60 s x 2^(k-1), 30 min)``, ``k`` counting consecutive failures (a run that lasted an
hour resets it), and after the end of a running pause; the pause and the state are checked before every run, the first included. ``stop`` is checked before every run; a failure that arrives after
``stop`` is reported as not restarted. ``CancelledError`` (a ``BaseException``) always passes through untouched.
"""

import asyncio
import traceback
from collections.abc import Awaitable, Callable
from typing import Final

from quasar_market_data.collector.clock import Clock

RESTART_BASE_MS: Final = 60_000
RESTART_MAX_MS: Final = 1_800_000
RESTART_RESET_MS: Final = 3_600_000
_NS_PER_MS: Final = 1_000_000
_MAX_DOUBLINGS: Final = 10  # 60 s * 2^10 is far above the cap; bounds the integer

type Wait = Callable[[int, asyncio.Event], Awaitable[bool]]  # waits ms; True when stop came first


def _describe(error: BaseException) -> str:
    return f"{type(error).__name__}: {error}"


async def supervise(
    name: str,
    run_once: Callable[[], Awaitable[None]],
    *,
    clock: Clock,
    wait: Wait,
    stop: asyncio.Event,
    emit: Callable[[str], None],
    designed_ends: tuple[type[BaseException], ...] = (),
    ended_by_state: Callable[[], bool] = lambda: False,
    extra_wait_ms: Callable[[], int] = lambda: 0,
) -> None:
    restarts = 0  # per process: numbers the lines
    failures = 0  # consecutive: sets the delay
    ran = False
    while True:
        if stop.is_set():
            return
        if ended_by_state():  # before every run, the first included: never start into a ban
            emit(
                f"{name}-error task not {'restarted' if ran else 'started'}: extension requests are stopped for this run"
            )
            return
        remaining_ms = extra_wait_ms()
        if remaining_ms > 0:  # a running pause: wait it out, then check everything again
            if await wait(remaining_ms, stop):
                return
            continue
        ran = True
        started_ns = clock.monotonic_ns()
        try:
            await run_once()
        except designed_ends as error:
            emit(f"{name}-error task stopped: {_describe(error)}")
            return
        except Exception as error:  # noqa: BLE001 - everything that is not a designed end is restarted
            if ended_by_state():  # before the stop check: the cleanup of the failed run awaits, a stop may arrive in it
                emit(
                    f"{name}-error task stopped: {_describe(error)}; not restarted "
                    "(extension requests are stopped for this run)"
                )
                emit(traceback.format_exc())
                return
            if stop.is_set():
                emit(f"{name}-error task stopped: {_describe(error)}; not restarted (stopping)")
                emit(traceback.format_exc())
                return
            ran_ms = (clock.monotonic_ns() - started_ns) // _NS_PER_MS
            failures = 1 if ran_ms >= RESTART_RESET_MS else failures + 1
            restarts += 1
            delay_ms = min(RESTART_BASE_MS * 2 ** min(failures - 1, _MAX_DOUBLINGS), RESTART_MAX_MS)
            emit(f"{name}-error task stopped: {_describe(error)}; restart {restarts} in {-(-delay_ms // 1000)} s")
            emit(traceback.format_exc())
            if await wait(delay_ms, stop):
                return
            continue
        if not stop.is_set():
            emit(f"{name}-error task ended without a stop; not restarted")
        return
