"""A fresh read-only connection per request, and the mapping of storage failures to the contract's errors.

Readiness is decided by the open and the reads themselves: there is no filesystem check before the open (no
check-then-open race). A failed open is classified afterwards with one ``os.stat``. Only environment failures
become ``503``; programming errors propagate and end as ``500`` (contract section 2: "500 is reserved for bugs").
"""

import logging
import os
import sqlite3
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Final, Literal

from quasar_market_data.api.candle_reader import CandlesPage, UnknownSeries, read_candles_page
from quasar_market_data.api.coverage_reader import CoverageReport, read_coverage_report
from quasar_market_data.api.errors import (
    ApiError,
    NotReadyReason,
    not_ready,
    unknown_funding_rate_series,
    unknown_open_interest_series,
    unknown_series,
)
from quasar_market_data.api.funding_rate_page import FundingRatePage, read_funding_rate_page
from quasar_market_data.api.health_reader import (
    IngestSnapshot,
    OpenInterestFacts,
    ReadabilityFacts,
    StoredSeries,
    check_ready,
    read_ingest_extensions_with_readability,
    read_ingest_snapshot_with_readability,
    read_stored_series_with_readability,
)
from quasar_market_data.api.indicator_reader import IndicatorInputs, read_indicator_inputs
from quasar_market_data.api.instrument_reader import InstrumentNewest, read_instrument_newest
from quasar_market_data.api.open_interest_coverage_reader import (
    OpenInterestCoverageReport,
    read_open_interest_coverage_report,
)
from quasar_market_data.api.open_interest_page import OpenInterestPage, read_open_interest_page
from quasar_market_data.api.params import (
    CandlesRequest,
    CoverageRequest,
    FundingRatesRequest,
    IndicatorsRequest,
    OpenInterestCoverageRequest,
    OpenInterestRequest,
)
from quasar_market_data.config.settings import Instrument
from quasar_market_data.domain.open_interest_coverage import OpenInterestRule
from quasar_market_data.domain.timed_coverage import ExpectationRule
from quasar_market_data.storage.connection import StorageError, open_reader
from quasar_market_data.storage.schema import EmptyDatabaseError, SchemaMismatchError

logger = logging.getLogger(__name__)

type ConnectionFactory = Callable[[Path], sqlite3.Connection]

_SQLITE_NOTADB: Final = 26
_SQLITE_READONLY: Final = 8
# Primary result codes that describe the environment, not the code: PERM, BUSY, LOCKED, NOMEM, INTERRUPT, IOERR,
# CORRUPT, FULL, CANTOPEN, PROTOCOL. SQLITE_ERROR (a bad statement), a plain SQLITE_READONLY (a write attempt),
# MISUSE, RANGE, CONSTRAINT and the rest are bugs once the schema check has passed. The extended READONLY_*
# codes (recovery, cannot lock, directory, ...) are environmental: the database cannot be opened read-only.
_ENVIRONMENT_CODES: Final = frozenset({3, 5, 6, 7, 9, 10, 11, 13, 14, 15})


def read_candles(
    db_path: Path, request: CandlesRequest, *, open_connection: ConnectionFactory = open_reader
) -> CandlesPage:
    # the closure looks `read_candles_page` up at call time: tests monkeypatch it on this module
    return _with_reader(db_path, open_connection, lambda conn: read_candles_page(conn, request), request)


def read_coverage(
    db_path: Path,
    request: CoverageRequest,
    *,
    as_of_ms: int,
    rule: ExpectationRule,
    open_connection: ConnectionFactory = open_reader,
) -> CoverageReport:
    return _with_reader(
        db_path,
        open_connection,
        lambda conn: read_coverage_report(conn, request, as_of_ms=as_of_ms, rule=rule),
        request,
    )


def read_indicators(
    db_path: Path,
    request: IndicatorsRequest,
    *,
    end: int,
    read_start: int,
    open_connection: ConnectionFactory = open_reader,
) -> IndicatorInputs:
    return _with_reader(
        db_path,
        open_connection,
        lambda conn: read_indicator_inputs(conn, request, end=end, read_start=read_start),
        request,
    )


def read_open_interest(
    db_path: Path,
    request: OpenInterestRequest,
    *,
    as_of_ms: int,
    rule: OpenInterestRule,
    open_connection: ConnectionFactory = open_reader,
) -> OpenInterestPage:
    return _with_reader(
        db_path,
        open_connection,
        lambda conn: read_open_interest_page(conn, request, as_of_ms=as_of_ms, rule=rule),
        request,
    )


def read_open_interest_coverage(
    db_path: Path,
    request: OpenInterestCoverageRequest,
    *,
    as_of_ms: int,
    rule: OpenInterestRule,
    open_connection: ConnectionFactory = open_reader,
) -> OpenInterestCoverageReport:
    return _with_reader(
        db_path,
        open_connection,
        lambda conn: read_open_interest_coverage_report(conn, request, as_of_ms=as_of_ms, rule=rule),
        request,
    )


def read_funding_rates(
    db_path: Path,
    request: FundingRatesRequest,
    *,
    end: int,
    open_connection: ConnectionFactory = open_reader,
) -> FundingRatePage:
    return _with_reader(
        db_path,
        open_connection,
        lambda conn: read_funding_rate_page(conn, request, end=end),
        request,
    )


def read_ready(db_path: Path, *, open_connection: ConnectionFactory = open_reader) -> int:
    """The schema version when the database can be served; the contract's ``503`` otherwise."""
    return _with_reader(db_path, open_connection, check_ready, None)


def read_ingest(
    db_path: Path, *, as_of_ms: int, candle_conflicts_after_ms: int, open_connection: ConnectionFactory = open_reader
) -> tuple[tuple[StoredSeries, ...], ReadabilityFacts]:
    """The candle series and the readability facts of ``/health/ingest`` in one read transaction."""
    return _with_reader(
        db_path,
        open_connection,
        lambda conn: read_stored_series_with_readability(conn, as_of_ms, candle_conflicts_after_ms),
        None,
    )


def read_ingest_open_interest(
    db_path: Path, *, conflicts_after_ms: int, as_of_ms: int, open_connection: ConnectionFactory = open_reader
) -> tuple[tuple[tuple[StoredSeries, ...], OpenInterestFacts], ReadabilityFacts]:
    """The candle series, the open interest facts and the readability facts of ``/health/ingest`` in one read."""
    return _with_reader(
        db_path,
        open_connection,
        lambda conn: read_ingest_snapshot_with_readability(conn, conflicts_after_ms, as_of_ms),
        None,
    )


def read_ingest_with_funding(
    db_path: Path,
    *,
    oi_conflicts_after_ms: int | None,
    funding_conflicts_after_ms: int,
    candle_conflicts_after_ms: int,
    as_of_ms: int,
    open_connection: ConnectionFactory = open_reader,
) -> tuple[IngestSnapshot, ReadabilityFacts]:
    """Candle, open interest (when asked), funding and readability facts of ``/health/ingest`` in one read."""
    return _with_reader(
        db_path,
        open_connection,
        lambda conn: read_ingest_extensions_with_readability(
            conn, oi_conflicts_after_ms, funding_conflicts_after_ms, as_of_ms, candle_conflicts_after_ms
        ),
        None,
    )


def read_instruments(
    db_path: Path, universe: Sequence[Instrument], *, open_connection: ConnectionFactory = open_reader
) -> tuple[InstrumentNewest, ...]:
    return _with_reader(db_path, open_connection, lambda conn: read_instrument_newest(conn, universe), None)


def _with_reader[T](
    db_path: Path,
    open_connection: ConnectionFactory,
    read: Callable[[sqlite3.Connection], T],
    request: CandlesRequest
    | CoverageRequest
    | IndicatorsRequest
    | OpenInterestRequest
    | OpenInterestCoverageRequest
    | FundingRatesRequest
    | None,
) -> T:
    try:
        conn = open_connection(db_path)
    except StorageError as error:
        raise _not_ready("database_unreadable", error) from None
    except (sqlite3.Error, OSError) as error:
        raise _not_ready(_classify_open_failure(db_path), error) from None

    try:
        return read(conn)
    except UnknownSeries:
        if request is None:
            raise  # only the series readers raise it: a bug, not a 404
        if isinstance(request, FundingRatesRequest):
            raise unknown_funding_rate_series(request.venue, request.symbol) from None
        if isinstance(request, OpenInterestRequest | OpenInterestCoverageRequest):
            raise unknown_open_interest_series(request.venue, request.symbol, request.period.label) from None
        raise unknown_series(request.venue, request.symbol, request.timeframe.label) from None
    except EmptyDatabaseError as error:  # before its parent: a file the Collector has not initialised yet is a retry
        raise _not_ready("database_unreadable", error) from None
    except SchemaMismatchError as error:
        raise _not_ready("schema_mismatch", error) from None
    except StorageError as error:
        raise _not_ready("database_unreadable", error) from None
    except sqlite3.DatabaseError as error:
        if getattr(error, "sqlite_errorcode", None) == _SQLITE_NOTADB:
            raise _not_ready("schema_mismatch", error) from None
        if _is_environment_failure(error):
            raise _not_ready("database_unreadable", error) from None
        raise
    except OSError as error:
        raise _not_ready("database_unreadable", error) from None
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            logger.warning("closing the read connection failed", exc_info=True)


def _is_environment_failure(error: sqlite3.DatabaseError) -> bool:
    code: int | None = getattr(error, "sqlite_errorcode", None)
    if code is None:  # built in Python, not by SQLite: keep the class-based rule
        return isinstance(error, sqlite3.OperationalError) or type(error) is sqlite3.DatabaseError
    primary = code & 0xFF
    if primary == _SQLITE_READONLY:
        return code != _SQLITE_READONLY
    return primary in _ENVIRONMENT_CODES


def _classify_open_failure(db_path: Path) -> Literal["database_missing", "database_unreadable"]:
    try:
        os.stat(db_path)
    except (FileNotFoundError, NotADirectoryError):
        return "database_missing"
    except OSError:
        return "database_unreadable"  # PermissionError, ELOOP, EIO, ...: the path cannot even be inspected
    return "database_unreadable"  # it exists but could not be opened (or is not a regular file)


def _not_ready(reason: NotReadyReason, cause: BaseException) -> ApiError:
    logger.warning("database not ready (%s)", reason, exc_info=cause)
    return not_ready(reason)
