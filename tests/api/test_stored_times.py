"""``read_time_set``: the facts of a coverage window as one ``SELECT``, one row, one step of SQLite.

The coverage readers used to ``fetchall()`` every open time of a 30-day window. SQLite's Python binding releases and
retakes the GIL at every row, so with several requests at once the readers waited for each other (measured 2026-11-22:
0.9 ms alone, 350 ms at 8 requests at once). One aggregated value is one step.
"""

import sqlite3
from pathlib import Path

import pytest

from quasar_market_data.api.coverage_reader import read_coverage_report
from quasar_market_data.api.open_interest_coverage_reader import read_open_interest_coverage_report
from quasar_market_data.api.params import CoverageRequest, OpenInterestCoverageRequest
from quasar_market_data.api.stored_times import read_time_set
from quasar_market_data.domain.open_interest_coverage import OpenInterestRule
from quasar_market_data.domain.timed_coverage import ExpectationRule
from quasar_market_data.domain.timeframe import Timeframe
from quasar_market_data.storage.connection import open_reader
from tests.api.seed import make_database

TF = 300_000
S = 1792643400000
SQL = "SELECT group_concat(open_time_ms) FROM candles WHERE open_time_ms >= ? AND open_time_ms < ?"


def _conn_with(values: list[object], column_type: str = "") -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")  # a plain table: the real ones are STRICT INTEGER, which cannot hold these
    conn.execute(f"CREATE TABLE candles (open_time_ms {column_type})")
    conn.executemany("INSERT INTO candles VALUES (?)", [(v,) for v in values])
    return conn


def test_an_empty_match_is_an_empty_set() -> None:
    assert read_time_set(_conn_with([]), SQL, (0, 10)) == set()
    assert read_time_set(_conn_with([5]), SQL, (6, 10)) == set()


def test_the_values_are_the_exact_integers_of_the_rows() -> None:
    big = 9_007_199_254_740_993  # 2**53 + 1: a float would round it
    conn = _conn_with([1, 2, big, S], "INTEGER")
    assert read_time_set(conn, SQL, (0, big + 1)) == {1, 2, big, S}


def test_distinct_is_kept() -> None:
    conn = _conn_with([3, 3, 4, 4, 4], "INTEGER")
    sql = "SELECT group_concat(DISTINCT open_time_ms) FROM candles"
    assert read_time_set(conn, sql, ()) == {3, 4}


def test_a_value_that_is_not_an_integer_is_refused_never_rounded() -> None:
    conn = _conn_with([1, 2.5])
    with pytest.raises(ValueError):
        read_time_set(conn, SQL, (0, 10))


def test_a_full_window_of_10_000_times_comes_back_whole() -> None:
    conn = _conn_with(list(range(10_000)), "INTEGER")
    assert read_time_set(conn, SQL, (0, 10_000)) == set(range(10_000))
    assert len(conn.execute(SQL, (0, 10_000)).fetchall()) == 1  # the statement returns one row, whatever the window


def _rows_statements(path: Path, call: object) -> list[str]:
    log: list[str] = []
    conn = open_reader(path)
    conn.set_trace_callback(log.append)
    try:
        call(conn)  # type: ignore[operator]
    finally:
        conn.close()
    return [s for s in log if s.lstrip().upper().startswith("SELECT")]


def test_the_candle_coverage_reads_each_fact_with_one_aggregate(tmp_path: Path) -> None:
    path = make_database(tmp_path / "m.db", candles=[S + i * TF for i in range(50)], conflicts=[S + TF])
    request = CoverageRequest("binance-usdm", "BTC/USDT:USDT", Timeframe("5m"), S, S + 60 * TF)

    def call(conn: sqlite3.Connection) -> None:
        read_coverage_report(conn, request, as_of_ms=S + 100 * TF, rule=ExpectationRule(15_000))

    selects = [s for s in _rows_statements(path, call) if "FROM candles" in s or "FROM candle_conflicts" in s]
    window_reads = [s for s in selects if "open_time_ms >=" in s.replace("\n", " ")]
    assert window_reads, selects
    assert all("group_concat" in s.lower() for s in window_reads), window_reads


def test_the_open_interest_coverage_reads_each_fact_with_one_aggregate(tmp_path: Path) -> None:
    path = make_database(tmp_path / "m.db", open_interest=[S + i * TF for i in range(50)], open_interest_conflicts=[S])
    request = OpenInterestCoverageRequest("binance-usdm", "BTC/USDT:USDT", Timeframe("5m"), S, S + 60 * TF)
    rule = OpenInterestRule(1, 500_000, 60_000, Timeframe("5m"))

    def call(conn: sqlite3.Connection) -> None:
        read_open_interest_coverage_report(conn, request, as_of_ms=S + 100 * TF, rule=rule)

    selects = [s for s in _rows_statements(path, call) if "FROM open_interest" in s]
    window_reads = [s for s in selects if "time_ms >=" in s.replace("\n", " ")]
    assert window_reads, selects
    assert all("group_concat" in s.lower() for s in window_reads), window_reads


# Checked on SQLite 3.53.1: every plan is a SEARCH of the primary key or of a covering index, with no temporary B-tree.
# Only SEARCH versus SCAN is asserted, so an older SQLite that sorts for ``DISTINCT`` does not fail the test.
def _plans_of_window_reads(path: Path, call: object, tables: tuple[str, ...]) -> list[str]:
    """The query plan of every window read ``call`` issues, taken from the statements the reader really ran."""
    statements = [
        s for s in _rows_statements(path, call) if any(f"FROM {table}" in s for table in tables) and "group_concat" in s
    ]
    conn = open_reader(path)
    try:
        return [
            " | ".join(row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {statement}").fetchall())
            for statement in statements
        ]
    finally:
        conn.close()


def test_the_candle_window_reads_seek_an_index_and_never_scan(tmp_path: Path) -> None:
    path = make_database(tmp_path / "m.db", candles=[S, S + TF], conflicts=[S + TF], unavailable=[S + 2 * TF])
    request = CoverageRequest("binance-usdm", "BTC/USDT:USDT", Timeframe("5m"), S, S + 5 * TF)

    def call(conn: sqlite3.Connection) -> None:
        read_coverage_report(conn, request, as_of_ms=S + 9 * TF, rule=ExpectationRule(15_000))

    plans = _plans_of_window_reads(path, call, ("candles", "candle_conflicts", "unavailable_candles"))
    assert len(plans) == 3, plans
    for plan in plans:
        assert "SEARCH" in plan and "SCAN" not in plan, plan


def test_the_open_interest_window_reads_seek_an_index_and_never_scan(tmp_path: Path) -> None:
    path = make_database(tmp_path / "m.db", open_interest=[S, S + TF], open_interest_conflicts=[S + TF])
    request = OpenInterestCoverageRequest("binance-usdm", "BTC/USDT:USDT", Timeframe("5m"), S, S + 5 * TF)
    rule = OpenInterestRule(1, 500_000, 60_000, Timeframe("5m"))

    def call(conn: sqlite3.Connection) -> None:
        read_open_interest_coverage_report(conn, request, as_of_ms=S + 9 * TF, rule=rule)

    plans = _plans_of_window_reads(path, call, ("open_interest", "open_interest_conflicts"))
    assert len(plans) == 2, plans
    for plan in plans:
        assert "SEARCH" in plan and "SCAN" not in plan, plan
