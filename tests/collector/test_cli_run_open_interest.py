"""``run`` starts the open interest task after round one and keeps it from touching the candle path (ADR-0003 P-9).

The task itself is tested in ``test_open_interest_task_*``; here ``run_open_interest_task`` is replaced by a stub so
that only the wiring is under test: when it starts, what it receives, what happens when it fails or hangs.
"""

import asyncio
import json
import signal
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from quasar_market_data.collector import cli
from quasar_market_data.collector.async_candle_writer import AsyncCandleWriter
from quasar_market_data.collector.async_open_interest_writer import AsyncOpenInterestWriter
from quasar_market_data.collector.candle_write_activity import CandleWriteActivity
from quasar_market_data.collector.candle_writer import CandleWriteError
from quasar_market_data.collector.cli import main
from quasar_market_data.collector.clock import Clock
from quasar_market_data.collector.extension_pause import ExtensionPause, ExtensionStopped
from quasar_market_data.collector.fetch_open_interest_once import OpenInterestOnceSource
from quasar_market_data.collector.open_interest_budget import OpenInterestBudget
from quasar_market_data.collector.open_interest_measurements import OpenInterestMeasurements
from quasar_market_data.config.settings import load_settings
from tests.collector.fetch_fakes import SYMBOL, AdvancingSleep, FakeClock, FakeSource, forming_rows
from tests.collector.open_interest_fakes import FakeOiSource
from tests.collector.test_cli_run import candle_count
from tests.config_files import TEN_SYMBOLS, write_config

TABLE = (
    '\n[open_interest]\nenabled = true\nperiod = "5m"\npublication_delay_ms = 15000\n'
    'round_offset_ms = 200000\nbudget_per_5min = 250\nsymbols = "all"\nbackfill_days = 29\n'
)


def config_path(db: Path, table: str | None) -> str:
    path = write_config(db.parent, database_path=db.name, symbols=(SYMBOL,), max_concurrency=1, backfill_enabled=False)
    if table is not None:
        path.write_text(path.read_text(encoding="utf-8") + table, encoding="utf-8")
    return str(path)


class Recorder:
    def __init__(self) -> None:
        self.events: list[str] = []
        self.calls: list[dict[str, Any]] = []
        self.opened: list[FakeOiSource] = []
        self.observers: list[Any] = []
        self.budgets: list[OpenInterestBudget] = []
        self.pauses: list[ExtensionPause] = []


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "market.db"


@pytest.fixture
def rec() -> Recorder:
    return Recorder()


def stub_task(
    monkeypatch: pytest.MonkeyPatch, rec: Recorder, behaviour: Callable[..., Awaitable[None]] | None = None
) -> None:
    async def run_stub(
        source: Any,
        writer: Any,
        db: Path,
        config: Any,
        budget: Any,
        activity: Any,
        clock: Any,
        sleep: Any,
        stop: asyncio.Event,
        emit: Callable[[str], None],
        measurements: Any,
    ) -> None:
        rec.events.append("task")
        rec.calls.append(
            {
                "earlier_writer_states": [call["writer"].state.value for call in rec.calls],  # at this run's start
                "source": source,
                "writer": writer,
                "config": config,
                "budget": budget,
                "activity": activity,
                "emit": emit,
                "measurements": measurements,
            }
        )
        if behaviour is not None:
            await behaviour(stop=stop, emit=emit)
            return
        emit("oi-round stub boundary=1")
        emit("oi-warning stub warning")
        await stop.wait()

    monkeypatch.setattr(cli, "run_open_interest_task", run_stub)


def oi_opener(
    rec: Recorder, clock: FakeClock, error: BaseException | None = None, *, error_times: int | None = None
) -> Callable[..., Awaitable[OpenInterestOnceSource]]:
    async def open_oi(
        budget: OpenInterestBudget, pause: ExtensionPause, received: Clock, *, on_hist_request: Any = None
    ) -> OpenInterestOnceSource:
        rec.events.append("open")
        rec.observers.append(on_hist_request)
        assert isinstance(budget, OpenInterestBudget) and isinstance(pause, ExtensionPause) and received is clock
        rec.budgets.append(budget)
        rec.pauses.append(pause)
        if error is not None and (error_times is None or rec.events.count("open") <= error_times):
            raise error
        source = FakeOiSource(clock)
        rec.opened.append(source)
        return source

    return open_oi


def stop_when_started(clock: FakeClock, rec: Recorder, *, wait: bool) -> AdvancingSleep:
    """SIGTERM on the second sleep, or, with ``wait``, on the first sleep after the open interest task has started.

    The task starts when round one's post-check (a real worker thread) has ended; on a slow machine that is later than
    the loop's second sleep, and a stop before that start is correct behaviour but not what these tests look at.
    """
    sleeps = [0]

    def hook(ms: int) -> None:
        sleeps[0] += 1
        started = any(event in rec.events for event in ("open", "task"))
        if sleeps[0] >= 2 and (not wait or started or sleeps[0] > 20_000):
            signal.raise_signal(signal.SIGTERM)

    return AdvancingSleep(clock, on_sleep=hook)


def run_cli(
    db: Path,
    rec: Recorder,
    table: str | None,
    *,
    error: BaseException | None = None,
    error_times: int | None = None,
    wait: bool = True,
    until: Callable[[], bool] | None = None,
) -> int:
    clock = FakeClock()
    source = FakeSource(clock, forming_rows(), on_klines=lambda: rec.events.append("klines"))

    async def open_source() -> FakeSource:
        return source

    if until is None:
        sleep = stop_when_started(clock, rec, wait=wait and table is not None)
    else:  # SIGTERM on the first sleep after ``until`` holds: a restart needs time that a plain stop would cut short
        sleeps = [0]

        def hook(ms: int) -> None:  # bounded: a regression must fail on its assertions, not spin forever
            sleeps[0] += 1
            if until() or sleeps[0] > 5_000:
                signal.raise_signal(signal.SIGTERM)

        sleep = AdvancingSleep(clock, on_sleep=hook)
    return main(
        ["run", config_path(db, table)],
        open_source=open_source,
        open_oi_source=oi_opener(rec, clock, error, error_times=error_times),
        clock=clock,
        sleep=sleep,
    )


@pytest.mark.parametrize("enabled", ["true", "false"])
def test_a_backfill_depth_above_30_days_stops_the_process_at_start_and_opens_nothing(
    db: Path, rec: Recorder, capsys: pytest.CaptureFixture[str], enabled: str
) -> None:
    table = TABLE.replace("enabled = true", f"enabled = {enabled}").replace("backfill_days = 29", "backfill_days = 31")

    with pytest.raises(SystemExit) as stopped:
        run_cli(db, rec, table, wait=False)

    assert stopped.value.code == 2  # ADR-0003 A-4: a larger depth is a configuration error
    assert "open_interest.backfill_days: must be in 1..30, got 31" in capsys.readouterr().err
    assert rec.events == [] and not db.exists()  # no source, no task and no database


def test_absent_or_disabled_table_creates_nothing_and_prints_nothing_new(
    db: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stub_task(monkeypatch, rec)
    outputs = []
    for index, table in enumerate((None, TABLE.replace("enabled = true", "enabled = false"))):
        folder = db.parent / f"d{index}"
        folder.mkdir()
        assert run_cli(folder / "market.db", rec, table, wait=False) == 0
        captured = capsys.readouterr()
        outputs.append((captured.out, captured.err))
    assert rec.events.count("open") == 0 and rec.events.count("task") == 0
    assert outputs[0][0].splitlines()[1:] == outputs[1][0].splitlines()[1:]  # but for the config line's hash
    assert "oi-" not in outputs[0][0] + outputs[0][1] + outputs[1][0] + outputs[1][1]


def test_enabled_starts_the_task_after_round_one_with_its_own_budget_and_closes_everything(
    db: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stub_task(monkeypatch, rec)
    assert run_cli(db, rec, TABLE) == 0
    assert rec.events.index("klines") < rec.events.index("open") < rec.events.index("task")  # never before round one
    (call,) = rec.calls
    assert call["config"].budget_per_5min == 250 and call["config"].symbols == (SYMBOL,)
    assert call["config"].publication_delay_ms == 15_000 and call["config"].round_offset_ms == 200_000
    assert isinstance(call["writer"], AsyncOpenInterestWriter) and isinstance(call["activity"], CandleWriteActivity)
    assert rec.opened[0].closed  # the source is closed on the way out
    captured = capsys.readouterr()
    assert "oi-round stub boundary=1" in captured.out and "oi-warning stub warning" in captured.err
    assert "oi-warning" not in captured.out and "oi-round" not in captured.err


def test_the_source_reports_its_history_call_durations_to_the_task_measurement_line(
    db: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-0003 A-6 (D-6): ``run`` opens the source with the measurement line's ``record_request`` as its observer."""
    stub_task(monkeypatch, rec)
    assert run_cli(db, rec, TABLE) == 0
    (call,) = rec.calls
    (observer,) = rec.observers
    measurements = call["measurements"]
    assert isinstance(measurements, OpenInterestMeasurements)
    assert observer == measurements.record_request  # the same bound method of the instance the task emits from
    observer(7_000_000, ok=False)
    line = measurements.line(1_000)
    assert line is not None and "request_failed_max_ms=7.0" in line.split()


def test_the_task_gets_the_listed_symbols(db: Path) -> None:
    """INV-147: a venue of 10 symbols with a list of 3 builds the task from the 3 only (ADR-0003 A-6)."""
    path = write_config(db.parent, database_path=db.name, symbols=TEN_SYMBOLS, backfill_enabled=False)
    listed = ["LINK/USDT:USDT", "BTC/USDT:USDT", "SOL/USDT:USDT"]
    table = TABLE.replace('symbols = "all"', f"symbols = {json.dumps(listed)}")
    path.write_text(path.read_text(encoding="utf-8") + table, encoding="utf-8")
    settings = load_settings(path).settings

    async def never_opened(*args: Any, **kwargs: Any) -> OpenInterestOnceSource:
        raise AssertionError("building the run opens no source")

    run = cli._open_interest_run(settings, never_opened)

    assert run is not None
    assert run.config.symbols == tuple(sorted(listed))
    assert not set(run.config.symbols) & (set(TEN_SYMBOLS) - set(listed))  # an unlisted symbol is never requested


def test_the_task_is_not_started_when_round_one_is_fatal(
    db: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub_task(monkeypatch, rec)

    async def refuse(self: AsyncCandleWriter, *args: object, **kwargs: object) -> Any:
        raise CandleWriteError("batch rolled back; nothing was written: refused")

    monkeypatch.setattr(AsyncCandleWriter, "write", refuse)
    assert run_cli(db, rec, TABLE, wait=False) == 1
    assert "open" not in rec.events and "task" not in rec.events


def fake_restart_wait(monkeypatch: pytest.MonkeyPatch, delays: list[int], *, restarts: int = 1) -> None:
    """The supervisor's backoff without time: the first ``restarts`` waits return at once, the next waits for stop."""

    def factory(sleep: Any) -> Callable[[int, asyncio.Event], Awaitable[bool]]:
        async def wait(ms: int, stop: asyncio.Event) -> bool:
            delays.append(ms)
            await asyncio.sleep(0)
            if len(delays) <= restarts:
                return stop.is_set()
            await stop.wait()
            return True

        return wait

    monkeypatch.setattr(cli, "_restart_wait", factory)


def fail_first_run(failures: list[BaseException]) -> Callable[..., Awaitable[None]]:
    """A stub that raises the next of ``failures`` and, when there are none left, runs until stop."""

    async def behaviour(*, stop: asyncio.Event, emit: Callable[[str], None]) -> None:
        if failures:
            raise failures.pop(0)
        await stop.wait()

    return behaviour


def test_a_failing_open_interest_task_is_restarted_with_a_fresh_source_and_writer_and_the_same_budget(
    db: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stub_task(monkeypatch, rec, fail_first_run([RuntimeError("boom")]))
    delays: list[int] = []
    fake_restart_wait(monkeypatch, delays)
    assert run_cli(db, rec, TABLE, until=lambda: rec.events.count("task") >= 2) == 0  # the candle loop's exit status
    err = capsys.readouterr().err
    assert rec.events.count("task") == 2 and rec.events.count("open") == 2
    assert delays == [60_000]
    assert "oi-error task stopped: RuntimeError: boom; restart 1 in 60 s" in err and "Traceback" in err
    assert rec.budgets[0] is rec.budgets[1]  # the starts still inside Binance's window are remembered
    assert rec.opened[0] is not rec.opened[1] and rec.opened[0].closed
    assert rec.calls[0]["writer"] is not rec.calls[1]["writer"]
    assert rec.calls[1]["earlier_writer_states"] == ["closed"]  # the failed run's writer is closed before the next run
    assert candle_count(db) == 1  # candle collection went on


def test_a_failing_client_factory_is_retried(
    db: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stub_task(monkeypatch, rec)
    delays: list[int] = []
    fake_restart_wait(monkeypatch, delays)
    code = run_cli(
        db, rec, TABLE, error=RuntimeError("no client"), error_times=1, until=lambda: rec.events.count("task") >= 1
    )
    assert code == 0 and rec.events.count("open") == 2 and rec.events.count("task") == 1
    assert delays == [60_000]
    assert "oi-error task stopped: RuntimeError: no client; restart 1 in 60 s" in capsys.readouterr().err


def test_a_task_that_keeps_failing_is_restarted_once_per_backoff_not_in_a_loop(
    db: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stub_task(monkeypatch, rec, fail_first_run([RuntimeError("boom")] * 1000))
    delays: list[int] = []
    fake_restart_wait(monkeypatch, delays, restarts=0)  # the first backoff never ends before the stop
    assert run_cli(db, rec, TABLE, until=lambda: len(delays) >= 1) == 0
    err = capsys.readouterr().err
    assert err.count("oi-error task stopped: RuntimeError: boom; restart") == 1  # one line, then the backoff
    assert rec.events.count("task") == 1 and delays == [60_000]


def test_a_ban_ends_the_task_for_good_without_a_restart_or_a_traceback(
    db: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stub_task(monkeypatch, rec, fail_first_run([ExtensionStopped()]))
    delays: list[int] = []
    fake_restart_wait(monkeypatch, delays)
    assert run_cli(db, rec, TABLE) == 0
    err = capsys.readouterr().err
    assert "oi-error task stopped: ExtensionStopped" in err and "restart" not in err and "Traceback" not in err
    assert rec.events.count("task") == 1 and delays == []
    assert candle_count(db) == 1


def test_another_exception_after_a_ban_is_not_restarted_into_it(
    db: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def behaviour(*, stop: asyncio.Event, emit: Callable[[str], None]) -> None:
        rec.pauses[0].record_banned()  # the funding task got the 418; this task fails for another reason
        raise RuntimeError("boom")

    stub_task(monkeypatch, rec, behaviour)
    delays: list[int] = []
    fake_restart_wait(monkeypatch, delays)
    assert run_cli(db, rec, TABLE, until=lambda: bool(rec.pauses) and rec.pauses[0].stopped) == 0
    assert "not restarted (extension requests are stopped for this run)" in capsys.readouterr().err
    assert rec.events.count("task") == 1 and delays == []


def test_a_restart_waits_for_a_running_pause_first(db: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch) -> None:
    async def behaviour(*, stop: asyncio.Event, emit: Callable[[str], None]) -> None:
        rec.pauses[0].record_rate_limited(900_000)
        raise RuntimeError("boom")

    stub_task(monkeypatch, rec, behaviour)
    delays: list[int] = []
    fake_restart_wait(monkeypatch, delays)
    assert run_cli(db, rec, TABLE, until=lambda: len(delays) >= 2) == 0
    assert delays[0] == 60_000 and delays[1] > 60_000  # the pause outlasts the backoff: one more wait before the run
    assert rec.events.count("task") == 1


def test_a_task_that_ignores_stop_is_cancelled_after_the_grace_and_the_run_still_exits(
    db: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    cancelled: list[bool] = []

    async def stubborn(*, stop: asyncio.Event, emit: Callable[[str], None]) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    stub_task(monkeypatch, rec, stubborn)
    monkeypatch.setattr(cli, "OPEN_INTEREST_STOP_GRACE_MS", 20)
    assert run_cli(db, rec, TABLE) == 0
    assert cancelled == [True] and rec.opened[0].closed


def test_every_candle_write_enters_the_activity_when_open_interest_is_enabled(
    db: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub_task(monkeypatch, rec)
    entered = [0]
    writes = [0]
    original_writing = CandleWriteActivity.writing
    original_write = AsyncCandleWriter.write

    def writing(self: CandleWriteActivity) -> Any:
        entered[0] += 1
        return original_writing(self)

    async def write(self: AsyncCandleWriter, *args: Any, **kwargs: Any) -> Any:
        writes[0] += 1
        return await original_write(self, *args, **kwargs)

    monkeypatch.setattr(CandleWriteActivity, "writing", writing)
    monkeypatch.setattr(AsyncCandleWriter, "write", write)
    assert run_cli(db, rec, TABLE) == 0
    assert writes[0] >= 1 and entered[0] == writes[0]


def test_without_the_table_no_candle_write_enters_an_activity(
    db: Path, rec: Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = [0]
    original_writing = CandleWriteActivity.writing

    def writing(self: CandleWriteActivity) -> Any:
        entered[0] += 1
        return original_writing(self)

    monkeypatch.setattr(CandleWriteActivity, "writing", writing)
    assert run_cli(db, rec, None) == 0
    assert entered[0] == 0
