import shutil
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from quasar_market_data.api.database import read_ingest as read_ingest_with_readability
from quasar_market_data.api.database import read_ready
from quasar_market_data.api.errors import ApiError
from quasar_market_data.api.health_reader import (
    _CANDLE_CONFLICT_PROBE,
    _NEWEST,
    _NEXT_SERIES,
    StoredSeries,
    read_stored_series,
)
from quasar_market_data.storage.connection import open_reader, open_writer
from quasar_market_data.storage.migrate import migrate
from quasar_market_data.storage.schema import SCHEMA_VERSION
from tests.api.seed import AT, MIGRATED_AT, SYMBOL, VENUE, insert_candle, insert_conflict, make_database, register

TF = 300_000
S = 1792643400000
CUTOFF = S + 40 * TF  # a conflict counts when its slot is newer than this


def read_ingest(path: Path, **kwargs: Any) -> tuple[StoredSeries, ...]:
    """The series part of ``database.read_ingest`` (its readability facts are tested in test_readability_rows)."""
    kwargs.setdefault("candle_conflicts_after_ms", CUTOFF)
    return read_ingest_with_readability(path, as_of_ms=AT, **kwargs)[0]


def slot(n: int) -> int:
    return S + n * TF


def not_ready(call: Callable[[], Any]) -> ApiError:
    with pytest.raises(ApiError) as caught:
        call()
    assert caught.value.status == 503
    assert caught.value.code == "not_ready"
    return caught.value


def foreign_sqlite(path: Path) -> Path:
    raw = sqlite3.connect(path)
    raw.execute("PRAGMA application_id = 1")
    raw.execute("CREATE TABLE t (x)")
    raw.commit()
    raw.close()
    return path


def newer_schema(path: Path) -> Path:
    make_database(path, candles=[slot(0)])
    raw = sqlite3.connect(path)
    raw.execute("INSERT INTO schema_migrations VALUES (?, 'x', 'x', 0)", (SCHEMA_VERSION + 1,))
    raw.commit()
    raw.close()
    return path


def text_file(path: Path) -> Path:
    path.write_text("hello")
    return path


def empty_file(path: Path) -> Path:
    path.touch()
    return path


@pytest.mark.parametrize("reader", [read_ready, read_ingest])
@pytest.mark.parametrize(
    ("make", "reason"),
    [
        (lambda p: p, "database_missing"),
        (empty_file, "database_unreadable"),
        (foreign_sqlite, "schema_mismatch"),
        (newer_schema, "schema_mismatch"),
        (text_file, "schema_mismatch"),
    ],
)
def test_missing_empty_foreign_newer_and_corrupt_database_map_to_the_503_reasons(
    tmp_path: Path, reader: Callable[[Path], Any], make: Callable[[Path], Path], reason: str
) -> None:
    path = make(tmp_path / "market.db")

    error = not_ready(lambda: reader(path))

    assert error.details == {"reason": reason}
    assert error.headers == ({} if reason == "schema_mismatch" else {"Retry-After": "5"})


def test_ready_returns_the_schema_version(tmp_path: Path) -> None:
    assert read_ready(make_database(tmp_path / "market.db")) == SCHEMA_VERSION == 4


@pytest.mark.parametrize("reader", [read_ready, read_ingest])
def test_readiness_is_checked_on_every_call(tmp_path: Path, reader: Callable[[Path], Any]) -> None:
    path = make_database(tmp_path / "market.db", candles=[slot(0)])
    reader(path)

    path.unlink()
    assert not_ready(lambda: reader(path)).details == {"reason": "database_missing"}

    shutil.copy(foreign_sqlite(tmp_path / "other.db"), path)
    assert not_ready(lambda: reader(path)).details == {"reason": "schema_mismatch"}

    path.unlink()
    make_database(path, candles=[slot(0)])
    reader(path)  # a good file at the same path is served again


def test_no_series_gives_an_empty_tuple(tmp_path: Path) -> None:
    assert read_ingest(make_database(tmp_path / "market.db")) == ()


def test_rows_in_other_tables_do_not_create_a_series(tmp_path: Path) -> None:
    path = make_database(tmp_path / "market.db", unavailable=[slot(0), slot(1)])

    assert read_ingest(path) == ()


def test_the_series_list_describes_only_what_is_stored(tmp_path: Path) -> None:
    path = make_database(tmp_path / "market.db", candles=[slot(0)])  # a symbol configured elsewhere never wrote

    assert [s.symbol for s in read_ingest(path)] == [SYMBOL]


def test_series_and_newest_open_time_across_venues_symbols_and_timeframes(tmp_path: Path) -> None:
    path = make_database(tmp_path / "market.db")
    conn = open_writer(path)
    keys = [(VENUE, SYMBOL, "5m"), (VENUE, SYMBOL, "15m"), (VENUE, "ETH/USDT:USDT", "5m"), ("bybit", SYMBOL, "5m")]
    for i, (venue, symbol, timeframe) in enumerate(keys):
        for n in range(i + 1):
            insert_candle(conn, slot(3 * n), symbol=symbol, venue=venue, timeframe=timeframe)
    conn.close()

    assert read_ingest(path) == (
        StoredSeries("binance-usdm", "BTC/USDT:USDT", "15m", slot(3)),
        StoredSeries("binance-usdm", "BTC/USDT:USDT", "5m", slot(0)),
        StoredSeries("binance-usdm", "ETH/USDT:USDT", "5m", slot(6)),
        StoredSeries("bybit", "BTC/USDT:USDT", "5m", slot(9)),
    )


def test_symbol_with_non_ascii_characters_round_trips(tmp_path: Path) -> None:
    symbol = "测试/USDT:USDT"
    path = make_database(tmp_path / "market.db", candles=[slot(0), slot(4)], symbol=symbol)

    assert read_ingest(path) == (StoredSeries(VENUE, symbol, "5m", slot(4)),)


def _oracle(conn: sqlite3.Connection) -> tuple[StoredSeries, ...]:
    rows = conn.execute(
        "SELECT venue, symbol, timeframe, MAX(open_time_ms) FROM candles"
        " GROUP BY venue, symbol, timeframe ORDER BY venue, symbol, timeframe"
    ).fetchall()
    return tuple(StoredSeries(*row) for row in rows)


def test_cursor_handles_prefix_colliding_and_unicode_keys(tmp_path: Path) -> None:
    path = make_database(tmp_path / "market.db")
    conn = open_writer(path)
    n = 0
    for venue in ("v", "v2", "vé", "w"):
        for symbol in ("A", "A/B", "AB", "Aé", "A\x7f", "a"):
            for timeframe in ("5m", "15m", "1h"):
                for k in range(1 + (n % 3)):
                    insert_candle(conn, slot(k), symbol=symbol, venue=venue, timeframe=timeframe)
                n += 1
    conn.close()
    reader = open_reader(path)
    try:
        expected = _oracle(reader)
        assert len(expected) == 4 * 6 * 3  # no series was skipped or repeated by the cursor
        assert read_stored_series(reader, CUTOFF) == expected
    finally:
        reader.close()


def test_a_series_at_the_ends_of_the_valid_time_range_is_read(tmp_path: Path) -> None:
    path = make_database(tmp_path / "market.db")
    conn = open_writer(path)
    insert_candle(conn, 946_684_800_000, symbol="FIRST")
    insert_candle(conn, 4_102_444_800_000, symbol="LAST")
    conn.close()

    assert read_ingest(path) == (
        StoredSeries(VENUE, "FIRST", "5m", 946_684_800_000),
        StoredSeries(VENUE, "LAST", "5m", 4_102_444_800_000),
    )


def _bulk(path: Path, rows_per_series: list[int]) -> None:
    conn = open_writer(path)
    migrate(conn, applied_at_ms=MIGRATED_AT)
    conn.execute("BEGIN")
    register(conn, "candles")
    for i, count in enumerate(rows_per_series):
        conn.executemany(
            "INSERT INTO candles (venue, symbol, timeframe, open_time_ms, open, high, low, close, volume, turnover,"
            " ingested_at_ms) VALUES (?, ?, ?, ?, '1', '2', '1', '1', '1', NULL, ?)",
            [(VENUE, f"S{i:04d}/USDT:USDT", "5m", slot(k), AT) for k in range(count)],
        )
    conn.execute("COMMIT")
    conn.close()


def _steps(path: Path, read: Callable[[sqlite3.Connection], Any]) -> int:
    conn = open_reader(path)
    count = 0

    def tick() -> int:
        nonlocal count
        count += 1
        return 0

    conn.set_progress_handler(tick, 1)
    try:
        read(conn)
    finally:
        conn.set_progress_handler(None, 1)
        conn.close()
    return count


def _group_by_reader(conn: sqlite3.Connection) -> tuple[StoredSeries, ...]:
    conn.execute("BEGIN")
    try:
        return _oracle(conn)
    finally:
        conn.execute("ROLLBACK")


def test_work_depends_on_series_not_on_rows(tmp_path: Path) -> None:
    few = tmp_path / "few.db"  # 600 series x 3 rows
    uneven = tmp_path / "uneven.db"  # one series with 200 000 rows, 200 with 1 row, 399 with 300
    _bulk(few, [3] * 600)
    _bulk(uneven, [200_000] + [1] * 200 + [300] * 399)

    few_steps = _steps(few, lambda conn: read_stored_series(conn, CUTOFF))
    uneven_steps = _steps(uneven, lambda conn: read_stored_series(conn, CUTOFF))

    assert uneven_steps < 2 * few_steps
    # the test can fail: a reader that scans every row is far outside the bound on the same databases
    assert _steps(uneven, _group_by_reader) > 2 * _steps(few, _group_by_reader)


def test_discovery_statement_plan_has_no_table_scan(tmp_path: Path) -> None:
    path = make_database(tmp_path / "market.db", candles=[slot(0)])
    conn = open_reader(path)
    try:
        plans = [
            " ".join(row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}", args).fetchall())
            for sql, args in (
                (_NEXT_SERIES, ("", "", "", -1)),
                (_NEWEST, ("a", "b", "c")),
                (_CANDLE_CONFLICT_PROBE, ("a", "b", "c", 0)),
            )
        ]
    finally:
        conn.close()

    for plan in plans[:2]:
        assert "SEARCH candles USING PRIMARY KEY" in plan or "SEARCH candles USING COVERING INDEX" in plan, plan
        assert "SCAN candles" not in plan, plan
    assert "SEARCH candle_conflicts USING COVERING INDEX candle_conflicts_slot" in plans[2], plans[2]
    assert "SCAN" not in plans[2], plans[2]  # the probe seeks the conflict index, whatever the number of old conflicts


class WriterAfterNthSeries:
    """A connection proxy: after the n-th next-series read, a second writer connection commits new data."""

    def __init__(self, real: sqlite3.Connection, writer_path: Path, after: int) -> None:
        self.real = real
        self.writer_path = writer_path
        self.after = after
        self.next_reads = 0

    def execute(self, sql: str, params: Any = ()) -> sqlite3.Cursor:
        cursor = self.real.execute(sql, params)
        if "ORDER BY venue" in sql:
            self.next_reads += 1
            if self.next_reads == self.after:
                writer = open_writer(self.writer_path)
                insert_candle(
                    writer, slot(50), symbol="ZNEWSERIES"
                )  # a series that did not exist, sorting after the cursor
                insert_candle(writer, slot(60), symbol="S0000/USDT:USDT")  # newer data, series already read
                insert_candle(writer, slot(70), symbol="S0009/USDT:USDT")  # newer data, series not yet read
                insert_conflict(writer, slot(60), 0, symbol="S0000/USDT:USDT")  # a conflict on a series already read
                insert_conflict(writer, slot(70), 0, symbol="S0009/USDT:USDT")  # a conflict on one not yet read
                writer.close()
        return cursor


def test_snapshot_is_consistent_while_a_writer_commits(tmp_path: Path) -> None:
    path = tmp_path / "market.db"
    _bulk(path, [2] * 10)
    expected = tuple(StoredSeries(VENUE, f"S{i:04d}/USDT:USDT", "5m", slot(1)) for i in range(10))
    reader = open_reader(path)
    try:
        seen = read_stored_series(WriterAfterNthSeries(reader, path, after=3), CUTOFF)  # type: ignore[arg-type]
    finally:
        reader.close()

    assert seen == expected  # no new series, no newer newest_open_time_ms, from the first or the last series
    after = read_ingest(path)
    assert len(after) == 11
    assert StoredSeries(VENUE, "S0009/USDT:USDT", "5m", slot(70), conflicted=True) in after
    assert (
        StoredSeries(VENUE, "S0000/USDT:USDT", "5m", slot(60), conflicted=True) in after
    )  # visible to a new read only


def _conflicted(path: Path, **kwargs: Any) -> dict[str, bool]:
    return {series.symbol: series.conflicted for series in read_ingest(path, **kwargs)}


def test_a_series_is_conflicted_only_by_a_conflict_newer_than_the_cut_off(tmp_path: Path) -> None:
    path = make_database(tmp_path / "market.db")
    writer = open_writer(path)
    try:
        for symbol in ("NONE", "OLD", "AT", "NEW", "ONEMS"):
            insert_candle(writer, slot(100), symbol=symbol)
        for variant in range(30):  # many old conflicts: they must not count and must not slow the probe
            insert_conflict(writer, slot(10), variant, symbol="OLD")  # older than the cut-off (slot 40)
        insert_conflict(writer, slot(40), 0, symbol="AT")  # exactly at the cut-off: not newer
        insert_conflict(writer, slot(41), 0, symbol="NEW")
        insert_conflict(writer, CUTOFF + 1, 0, symbol="ONEMS")  # one millisecond after it counts
    finally:
        writer.close()

    assert _conflicted(path) == {"AT": False, "NEW": True, "NONE": False, "OLD": False, "ONEMS": True}


def test_a_conflict_counts_for_a_retired_stale_and_other_timeframe_series(tmp_path: Path) -> None:
    path = make_database(tmp_path / "market.db")
    writer = open_writer(path)
    try:
        insert_candle(writer, slot(1), symbol="STALE")  # the newest candle is far behind the conflict's slot
        insert_candle(writer, slot(100), symbol="ONEMIN", timeframe="1m")
        insert_conflict(writer, slot(50), 0, symbol="STALE")
        insert_conflict(writer, slot(60), 0, symbol="ONEMIN", timeframe="1m")
    finally:
        writer.close()

    assert _conflicted(path) == {"ONEMIN": True, "STALE": True}


def test_a_conflict_of_another_series_does_not_leak_into_a_neighbour(tmp_path: Path) -> None:
    path = make_database(tmp_path / "market.db")
    writer = open_writer(path)
    try:
        for symbol in ("A", "AB", "B"):  # prefix-colliding names
            insert_candle(writer, slot(100), symbol=symbol)
        insert_conflict(writer, slot(60), 0, symbol="AB")
    finally:
        writer.close()

    assert _conflicted(path) == {"A": False, "AB": True, "B": False}
