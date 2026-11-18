"""Read-only facts for the health endpoints (contract api-v1 section 6.2).

Same discipline as ``coverage_reader``: ``BEGIN`` makes the schema check and every read see one snapshot, every
statement is bound and consumed before the next. A series is a ``(venue, symbol, timeframe)`` with at least one
row in ``candles``; rows in other tables never create one. The work is one next-series seek and one ``MAX`` seek
per series, both on the primary key ``(venue, symbol, timeframe, open_time_ms)``, so it depends on the number of
series and not on the number of rows in each (a ``GROUP BY`` would scan every row; a recursive-CTE skip scan was
measured as quadratic).

Per candle series one more probe, ``LIMIT 1`` on the conflict index ``candle_conflicts_slot`` ``(venue, symbol, timeframe,
open_time_ms)``: a conflict record whose slot is newer than the cut-off makes the series ``conflicted`` (contract 6.2.3,
CR-6), so the work is still independent of the rows per series.

Open interest (contract 6.5.8) is read in the same snapshot, the same way: a series is a ``(venue, symbol, period)``
with a row in ``open_interest``; per series one next-series seek, one ``MAX`` seek and one ``LIMIT 1`` probe of the
conflict index ``(venue, symbol, period, time_ms)`` for a conflict newer than the cut-off.

Funding rates (contract 6.7.8) are read in the same snapshot the same way: a series is a ``(venue, symbol)`` with a
row in ``funding_rate_verified`` (the span); per series one next-series seek on its primary key, one ``MAX`` seek on
``funding_rates`` and one ``LIMIT 1`` probe of the conflict index for a conflict newer than the cut-off.
"""

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

from quasar_market_data.api.readability import Dataset, read_cutover
from quasar_market_data.domain.readability import READABLE_BOUND_MS
from quasar_market_data.storage.schema import SCHEMA_VERSION, verify_schema

_NEXT_SERIES = (
    "SELECT venue, symbol, timeframe FROM candles"
    " WHERE (venue, symbol, timeframe, open_time_ms) > (?, ?, ?, ?)"
    " ORDER BY venue, symbol, timeframe, open_time_ms LIMIT 1"
)
_NEWEST = "SELECT MAX(open_time_ms) FROM candles WHERE venue = ? AND symbol = ? AND timeframe = ?"
_CANDLE_CONFLICT_PROBE = (
    "SELECT 1 FROM candle_conflicts WHERE venue = ? AND symbol = ? AND timeframe = ? AND open_time_ms > ? LIMIT 1"
)
_BEFORE_ALL_ROWS = ("", "", "", -1)  # sorts before every row: the empty string is the smallest text, -1 below any time
_NEXT_OI_SERIES = (
    "SELECT venue, symbol, period FROM open_interest"
    " WHERE (venue, symbol, period, time_ms) > (?, ?, ?, ?)"
    " ORDER BY venue, symbol, period, time_ms LIMIT 1"
)
_NEWEST_OI = "SELECT MAX(time_ms) FROM open_interest WHERE venue = ? AND symbol = ? AND period = ?"
_CONFLICT_PROBE = (
    "SELECT 1 FROM open_interest_conflicts WHERE venue = ? AND symbol = ? AND period = ? AND time_ms > ? LIMIT 1"
)


_NEXT_FUNDING_SPAN = (
    "SELECT venue, symbol, from_ms, through_ms FROM funding_rate_verified"
    " WHERE (venue, symbol) > (?, ?) ORDER BY venue, symbol LIMIT 1"
)
_NEWEST_FUNDING = "SELECT MAX(funding_time_ms) FROM funding_rates WHERE venue = ? AND symbol = ?"
_FUNDING_CONFLICT_PROBE = (
    "SELECT 1 FROM funding_rate_conflicts WHERE venue = ? AND symbol = ? AND funding_time_ms > ? LIMIT 1"
)


@dataclass(frozen=True)
class StoredSeries:
    venue: str
    symbol: str
    timeframe: str
    newest_open_time_ms: int
    conflicted: bool = False  # a conflict record newer than the cut-off (contract 6.2.3, CR-6)


@dataclass(frozen=True)
class StoredOpenInterestSeries:
    venue: str
    symbol: str
    period: str
    newest_time_ms: int


@dataclass(frozen=True)
class OpenInterestFacts:
    series: tuple[StoredOpenInterestSeries, ...]
    conflicted: frozenset[tuple[str, str, str]]  # series with a conflict record newer than the cut-off


@dataclass(frozen=True)
class StoredFundingSeries:
    venue: str
    symbol: str
    from_ms: int  # the verified span
    through_ms: int
    newest_row_ms: int | None  # the newest stored settlement, None when the series has a span but no row


@dataclass(frozen=True)
class FundingRateFacts:
    series: tuple[StoredFundingSeries, ...]
    conflicted: frozenset[tuple[str, str]]  # series with a conflict record newer than the cut-off


@dataclass(frozen=True)
class IngestSnapshot:
    candles: tuple[StoredSeries, ...]
    open_interest: OpenInterestFacts | None  # None when open interest is not enabled
    funding_rate: FundingRateFacts


READABILITY_WINDOW_MS: Final = 86_400_000  # the window of the readability object (contract 6.2.4); may change
READABILITY_TABLES: Final[tuple[Dataset, ...]] = ("candles", "open_interest", "funding_rates")


@dataclass(frozen=True)
class UnconfirmedTransactions:
    transactions: int
    newest_stamp_ms: int | None


@dataclass(frozen=True)
class ReadabilityFacts:
    """The ``readability`` object of ``/health/ingest`` (contract 6.2.4, ADR-0005 P-5), from the request's snapshot."""

    cutover_ms: int
    unconfirmed: tuple[tuple[Dataset, UnconfirmedTransactions], ...]  # in READABILITY_TABLES order


_UNCONFIRMED: Final = (
    "SELECT count(*), max(t.stamp_ms) FROM write_transactions t"
    " WHERE t.table_name = ? AND t.stamp_ms > ? AND t.stamp_ms <= ?"
    " AND NOT EXISTS (SELECT 1 FROM write_confirmations w WHERE w.table_name = t.table_name AND w.stamp_ms = t.stamp_ms)"
)


def _walk_readability(conn: sqlite3.Connection, as_of_ms: int) -> ReadabilityFacts:
    """Unconfirmed write transactions per table with a stamp in ``(as_of - window, as_of - B]``: a range of the key."""
    unconfirmed = []
    for table in READABILITY_TABLES:
        count, newest = conn.execute(
            _UNCONFIRMED, (table, as_of_ms - READABILITY_WINDOW_MS, as_of_ms - READABLE_BOUND_MS)
        ).fetchone()
        unconfirmed.append((table, UnconfirmedTransactions(count, newest)))
    return ReadabilityFacts(read_cutover(conn), tuple(unconfirmed))


def _with_readability[T](
    conn: sqlite3.Connection, as_of_ms: int, walk: Callable[[sqlite3.Connection], T]
) -> tuple[T, ReadabilityFacts]:
    conn.execute("BEGIN")
    try:
        verify_schema(conn)
        return walk(conn), _walk_readability(conn, as_of_ms)
    finally:
        _rollback(conn)


def read_stored_series_with_readability(
    conn: sqlite3.Connection, as_of_ms: int, candle_conflicts_after_ms: int
) -> tuple[tuple[StoredSeries, ...], ReadabilityFacts]:
    """``read_stored_series`` and the readability facts in ONE snapshot."""
    return _with_readability(conn, as_of_ms, lambda c: _walk_candle_series(c, candle_conflicts_after_ms))


def read_ingest_snapshot_with_readability(
    conn: sqlite3.Connection, conflicts_after_ms: int, as_of_ms: int
) -> tuple[tuple[tuple[StoredSeries, ...], OpenInterestFacts], ReadabilityFacts]:
    """``read_ingest_snapshot`` and the readability facts in ONE snapshot."""
    return _with_readability(
        conn,
        as_of_ms,
        lambda c: (_walk_candle_series(c, conflicts_after_ms), _walk_open_interest_series(c, conflicts_after_ms)),
    )


def read_ingest_extensions_with_readability(
    conn: sqlite3.Connection,
    oi_conflicts_after_ms: int | None,
    funding_conflicts_after_ms: int,
    as_of_ms: int,
    candle_conflicts_after_ms: int,
) -> tuple[IngestSnapshot, ReadabilityFacts]:
    """``read_ingest_extensions`` and the readability facts in ONE snapshot."""

    def walk(c: sqlite3.Connection) -> IngestSnapshot:
        oi = None if oi_conflicts_after_ms is None else _walk_open_interest_series(c, oi_conflicts_after_ms)
        candles = _walk_candle_series(c, candle_conflicts_after_ms)
        return IngestSnapshot(candles, oi, _walk_funding_series(c, funding_conflicts_after_ms))

    return _with_readability(conn, as_of_ms, walk)


def check_ready(conn: sqlite3.Connection) -> int:
    """Raise ``SchemaMismatchError`` (or a subclass) unless the schema is the one this API was built for."""
    conn.execute("BEGIN")
    try:
        verify_schema(conn)
        return SCHEMA_VERSION
    finally:
        _rollback(conn)


def read_stored_series(conn: sqlite3.Connection, candle_conflicts_after_ms: int) -> tuple[StoredSeries, ...]:
    """Every stored series with its newest open time and whether it has a conflict newer than the cut-off, ordered by
    ``(venue, symbol, timeframe)``, in one snapshot."""
    conn.execute("BEGIN")
    try:
        verify_schema(conn)
        return _walk_candle_series(conn, candle_conflicts_after_ms)
    finally:
        _rollback(conn)


def read_ingest_snapshot(
    conn: sqlite3.Connection, conflicts_after_ms: int
) -> tuple[tuple[StoredSeries, ...], OpenInterestFacts]:
    """The candle series and the open interest series, with their conflicts, in ONE snapshot (contract 6.5.8).

    ``conflicts_after_ms`` is the cut-off, the same for candles and open interest: a series counts as conflicted when a
    conflict record has its time strictly greater than it.
    """
    conn.execute("BEGIN")
    try:
        verify_schema(conn)
        candles = _walk_candle_series(conn, conflicts_after_ms)
        return candles, _walk_open_interest_series(conn, conflicts_after_ms)
    finally:
        _rollback(conn)


def read_ingest_extensions(
    conn: sqlite3.Connection,
    oi_conflicts_after_ms: int | None,
    funding_conflicts_after_ms: int,
    candle_conflicts_after_ms: int,
) -> IngestSnapshot:
    """The candle series, the open interest series (when ``oi_conflicts_after_ms`` is given) and the funding series,
    with their conflicts, in ONE snapshot (contract 6.2.3, 6.5.8, 6.7.8). No open interest statement runs without it."""
    conn.execute("BEGIN")
    try:
        verify_schema(conn)
        candles = _walk_candle_series(conn, candle_conflicts_after_ms)
        oi = None if oi_conflicts_after_ms is None else _walk_open_interest_series(conn, oi_conflicts_after_ms)
        return IngestSnapshot(candles, oi, _walk_funding_series(conn, funding_conflicts_after_ms))
    finally:
        _rollback(conn)


def _walk_candle_series(conn: sqlite3.Connection, conflicts_after_ms: int) -> tuple[StoredSeries, ...]:
    series: list[StoredSeries] = []
    cursor: tuple[str, str, str, int] = _BEFORE_ALL_ROWS
    while True:
        row = conn.execute(_NEXT_SERIES, cursor).fetchone()
        if row is None:
            return tuple(series)
        venue, symbol, timeframe = row
        newest = conn.execute(_NEWEST, (venue, symbol, timeframe)).fetchone()[0]
        conflicted = conn.execute(_CANDLE_CONFLICT_PROBE, (venue, symbol, timeframe, conflicts_after_ms)).fetchone()
        series.append(StoredSeries(venue, symbol, timeframe, newest, conflicted is not None))
        cursor = (venue, symbol, timeframe, newest)


def _walk_open_interest_series(conn: sqlite3.Connection, conflicts_after_ms: int) -> OpenInterestFacts:
    series: list[StoredOpenInterestSeries] = []
    conflicted: set[tuple[str, str, str]] = set()
    cursor: tuple[str, str, str, int] = _BEFORE_ALL_ROWS
    while True:
        row = conn.execute(_NEXT_OI_SERIES, cursor).fetchone()
        if row is None:
            return OpenInterestFacts(tuple(series), frozenset(conflicted))
        venue, symbol, period = row
        newest = conn.execute(_NEWEST_OI, (venue, symbol, period)).fetchone()[0]
        series.append(StoredOpenInterestSeries(venue, symbol, period, newest))
        if conn.execute(_CONFLICT_PROBE, (venue, symbol, period, conflicts_after_ms)).fetchone() is not None:
            conflicted.add((venue, symbol, period))
        cursor = (venue, symbol, period, newest)


def _walk_funding_series(conn: sqlite3.Connection, conflicts_after_ms: int) -> FundingRateFacts:
    series: list[StoredFundingSeries] = []
    conflicted: set[tuple[str, str]] = set()
    cursor: tuple[str, str] = ("", "")  # the empty string is the smallest text: sorts before every series
    while True:
        row = conn.execute(_NEXT_FUNDING_SPAN, cursor).fetchone()
        if row is None:
            return FundingRateFacts(tuple(series), frozenset(conflicted))
        venue, symbol, from_ms, through_ms = row
        newest = conn.execute(_NEWEST_FUNDING, (venue, symbol)).fetchone()[0]
        series.append(StoredFundingSeries(venue, symbol, from_ms, through_ms, newest))
        if conn.execute(_FUNDING_CONFLICT_PROBE, (venue, symbol, conflicts_after_ms)).fetchone() is not None:
            conflicted.add((venue, symbol))
        cursor = (venue, symbol)


def _rollback(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error:
        pass  # a broken connection must not mask the original error; the caller closes it
