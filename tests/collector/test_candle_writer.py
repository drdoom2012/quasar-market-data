import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import cast

import pytest

from quasar_market_data.collector.candle_writer import (
    CandleConflict,
    CandleWriteBusy,
    CandleWriteError,
    CandleWriteOutcomeUnknown,
    CandleWriter,
    WriteReport,
)
from quasar_market_data.domain.candle import Candle
from quasar_market_data.domain.validation import ValidatedCandle, require_valid
from quasar_market_data.storage.connection import open_reader, open_writer
from quasar_market_data.storage.migrate import migrate
from quasar_market_data.storage.schema import SchemaMismatchError
from tests.collector.faulty_connection import Fault, open_faulty_writer
from tests.domain.test_candle import OPEN_MS, make_candle, make_key
from tests.typing_helpers import untyped

AT = 1_792_677_000_000
SELECT_CONFLICTS = (
    "SELECT venue, symbol, timeframe, open_time_ms, open, high, low, close, volume, turnover, first_seen_at_ms"
    " FROM candle_conflicts ORDER BY conflict_id"
)
SELECT_ROWS = "SELECT open_time_ms, open, high, low, close, volume, turnover, ingested_at_ms FROM candles ORDER BY 1"


def valid(n: int = 0, **fields: str | None) -> ValidatedCandle:
    """A valid 5m candle ``n`` intervals after ``OPEN_MS``; ``fields`` override the default values."""
    return require_valid(make_candle(key=make_key(open_time_ms=OPEN_MS + n * 300_000), **untyped(fields)))


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "market.db"


@pytest.fixture
def writer_conn(db: Path) -> Iterator[sqlite3.Connection]:
    conn = open_writer(db)
    migrate(conn, applied_at_ms=AT - 10)
    yield conn
    conn.close()


@pytest.fixture
def writer(writer_conn: sqlite3.Connection) -> CandleWriter:
    return CandleWriter(writer_conn, wall_ms=lambda: AT)


def stored_rows(conn: sqlite3.Connection) -> list[tuple[object, ...]]:
    return conn.execute(SELECT_ROWS).fetchall()


def conflict_rows(conn: sqlite3.Connection) -> list[tuple[object, ...]]:
    return conn.execute(SELECT_CONFLICTS).fetchall()


def conflict_row(candle: Candle, first_seen_at_ms: int) -> tuple[object, ...]:
    key = candle.key
    return (
        key.venue,
        key.symbol,
        key.timeframe.label,
        key.open_time_ms,
        candle.open,
        candle.high,
        candle.low,
        candle.close,
        candle.volume,
        candle.turnover,
        first_seen_at_ms,
    )


def test_new_candles_are_inserted_with_exact_text(writer: CandleWriter, writer_conn: sqlite3.Connection) -> None:
    report = writer.write([valid(0), valid(1, turnover=None)])
    assert report == WriteReport(inserted=2, duplicates=0, conflicts=())
    assert stored_rows(writer_conn) == [
        (OPEN_MS, "100.5", "101", "99", "100", "12.5", "1250", AT),
        (OPEN_MS + 300_000, "100.5", "101", "99", "100", "12.5", None, AT),
    ]


def test_rewriting_the_same_batch_is_a_no_op(writer: CandleWriter, writer_conn: sqlite3.Connection) -> None:
    batch = [valid(0), valid(1)]
    writer.write(batch)
    before = stored_rows(writer_conn)
    assert writer.write(batch) == WriteReport(inserted=0, duplicates=2, conflicts=())
    assert stored_rows(writer_conn) == before


def test_restart_does_not_duplicate(db: Path) -> None:
    batch = [valid(0), valid(1)]
    first = open_writer(db)
    migrate(first, applied_at_ms=AT - 10)
    CandleWriter(first, wall_ms=lambda: AT).write(batch)
    first.close()

    second = open_writer(db)
    try:
        assert CandleWriter(second, wall_ms=lambda: AT).write(batch) == WriteReport(0, 2, ())
        assert second.execute("SELECT count(*) FROM candles").fetchone() == (2,)
    finally:
        second.close()


DIFFERENCES = {
    "open": ({}, {"open": "100.2"}),
    "high": ({}, {"high": "102"}),
    "low": ({}, {"low": "98"}),
    "close": ({}, {"close": "100.1"}),
    "volume": ({}, {"volume": "13"}),
    "turnover_changed": ({}, {"turnover": "1251"}),
    "turnover_to_none": ({}, {"turnover": None}),
    "turnover_from_none": ({"turnover": None}, {"turnover": "1250"}),
}


@pytest.mark.parametrize(("stored_fields", "incoming_fields"), DIFFERENCES.values(), ids=DIFFERENCES.keys())
def test_differing_duplicate_is_reported_and_never_overwritten(
    writer: CandleWriter,
    writer_conn: sqlite3.Connection,
    stored_fields: dict[str, str | None],
    incoming_fields: dict[str, str | None],
) -> None:
    stored, incoming = valid(0, **stored_fields), valid(0, **incoming_fields)
    writer.write([stored])
    before = stored_rows(writer_conn)

    report = writer.write([incoming])

    assert report == WriteReport(
        inserted=0, duplicates=0, conflicts=(CandleConflict(incoming=incoming, stored=stored),)
    )
    assert stored_rows(writer_conn) == before


def test_conflict_does_not_stop_the_rest_of_the_batch(writer: CandleWriter, writer_conn: sqlite3.Connection) -> None:
    writer.write([valid(1)])
    conflicting = valid(1, close="100.1")
    report = writer.write([valid(0), conflicting, valid(2)])
    assert (report.inserted, report.duplicates, len(report.conflicts)) == (2, 0, 1)
    assert [row[0] for row in stored_rows(writer_conn)] == [OPEN_MS, OPEN_MS + 300_000, OPEN_MS + 600_000]
    assert conflict_rows(writer_conn) == [conflict_row(conflicting, AT + 1)]  # the second transaction's stamp


def test_duplicate_inside_one_batch(writer: CandleWriter) -> None:
    candle, changed = valid(0), valid(0, close="100.1")
    assert writer.write([candle, candle]) == WriteReport(1, 1, ())
    report = writer.write([valid(1), valid(1, close="100.1")])
    assert report.inserted == 1
    assert report.conflicts == (CandleConflict(incoming=valid(1, close="100.1"), stored=valid(1)),)
    assert changed != candle


@pytest.mark.parametrize(("stored_fields", "incoming_fields"), DIFFERENCES.values(), ids=DIFFERENCES.keys())
def test_differing_duplicate_is_recorded_not_overwritten(
    writer: CandleWriter,
    writer_conn: sqlite3.Connection,
    stored_fields: dict[str, str | None],
    incoming_fields: dict[str, str | None],
) -> None:
    stored, incoming = valid(0, **stored_fields), valid(0, **incoming_fields)
    writer.write([stored])
    before = stored_rows(writer_conn)

    writer.write([incoming])

    assert conflict_rows(writer_conn) == [conflict_row(incoming, AT + 1)]
    assert stored_rows(writer_conn) == before


@pytest.mark.parametrize("turnover", [None, "5"])
def test_same_conflict_delivered_again_is_recorded_once(db: Path, turnover: str | None) -> None:
    stored, conflicting = valid(0, turnover=turnover), valid(0, close="100.1", turnover=turnover)
    first = open_writer(db)
    migrate(first, applied_at_ms=AT - 10)
    try:
        writer = CandleWriter(first, wall_ms=lambda: AT)
        writer.write([stored])
        reports = [writer.write([conflicting]) for n in (1, 2)]
    finally:
        first.close()

    second = open_writer(db)  # restart: a new connection and a new writer on the same file
    try:
        reports.append(CandleWriter(second, wall_ms=lambda: AT).write([conflicting]))
        assert conflict_rows(second) == [conflict_row(conflicting, AT + 1)]
    finally:
        second.close()
    assert [report.conflicts for report in reports] == [(CandleConflict(conflicting, stored),)] * 3


def test_each_distinct_wrong_value_is_kept(writer: CandleWriter, writer_conn: sqlite3.Connection) -> None:
    stored, first, second = valid(0), valid(0, close="100.1"), valid(0, close="100.2")
    writer.write([stored])
    before = stored_rows(writer_conn)
    writer.write([first])
    writer.write([second])
    assert conflict_rows(writer_conn) == [conflict_row(first, AT + 1), conflict_row(second, AT + 2)]
    assert stored_rows(writer_conn) == before


def test_original_after_a_conflict_is_a_duplicate_and_records_nothing(
    writer: CandleWriter, writer_conn: sqlite3.Connection
) -> None:
    original = valid(0)
    writer.write([original])
    writer.write([valid(0, close="100.1")])
    assert writer.write([original]) == WriteReport(0, 1, ())
    assert len(conflict_rows(writer_conn)) == 1


def test_conflict_inside_one_batch_is_recorded(writer: CandleWriter, writer_conn: sqlite3.Connection) -> None:
    candle, changed = valid(0), valid(0, close="100.1")
    report = writer.write([candle, changed])
    assert (report.inserted, report.duplicates, report.conflicts) == (1, 0, (CandleConflict(changed, candle),))
    assert conflict_rows(writer_conn) == [conflict_row(changed, AT)]

    report = writer.write([candle, changed, changed])
    assert (report.inserted, report.duplicates, len(report.conflicts)) == (0, 1, 2)
    assert conflict_rows(writer_conn) == [conflict_row(changed, AT)]


def test_writer_never_issues_overwriting_statements(writer: CandleWriter, writer_conn: sqlite3.Connection) -> None:
    writer.write([valid(0)])
    statements: list[str] = []
    writer_conn.set_trace_callback(statements.append)
    writer.write([valid(1), valid(0), valid(0, close="100.1")])
    writer_conn.set_trace_callback(None)

    upper = [statement.upper() for statement in statements]
    assert any(statement.startswith("INSERT INTO CANDLE_CONFLICTS") for statement in upper)
    for statement in upper:
        assert "OR IGNORE" not in statement
        assert "OR REPLACE" not in statement
        assert not statement.startswith(("UPDATE", "DELETE"))
        if statement.startswith("INSERT INTO WRITE_TRANSACTIONS"):
            assert "ON CONFLICT" not in statement  # a reused stamp must fail, never be ignored (ADR-0005 P-2)
        elif statement.startswith("INSERT"):
            assert "ON CONFLICT DO NOTHING" in statement


def test_writer_does_not_check_eligibility(writer: CandleWriter, writer_conn: sqlite3.Connection) -> None:
    # Documents a NON-guarantee: ValidatedCandle proves validity, not that the candle is closed. A candle in
    # the far future is persisted. Selecting only closed candles is S9's job (see the S7 plan, section
    # "What the S7 writer does not guarantee").
    far_future = require_valid(make_candle(key=make_key(open_time_ms=4_000_000_200_000 - 4_000_000_200_000 % 300_000)))
    assert writer.write([far_future]) == WriteReport(1, 0, ())
    assert writer_conn.execute("SELECT count(*) FROM candles").fetchone() == (1,)


def test_empty_batch_is_a_no_op(writer: CandleWriter, writer_conn: sqlite3.Connection) -> None:
    assert writer.write([]) == WriteReport(0, 0, ())
    assert not writer_conn.in_transaction


def _reader(db: Path) -> sqlite3.Connection:
    return open_reader(db)


def _recursive_triggers_off(db: Path) -> sqlite3.Connection:
    conn = open_writer(db)
    conn.execute("PRAGMA recursive_triggers=OFF")
    return conn


def _not_autocommit(db: Path) -> sqlite3.Connection:
    return sqlite3.connect(db)


def _already_in_transaction(db: Path) -> sqlite3.Connection:
    conn = open_writer(db)
    conn.execute("BEGIN")
    return conn


MISCONFIGURED: dict[str, Callable[[Path], sqlite3.Connection]] = {
    "reader": _reader,
    "recursive_triggers_off": _recursive_triggers_off,
    "not_autocommit": _not_autocommit,
    "already_in_transaction": _already_in_transaction,
}


@pytest.mark.parametrize("make_connection", MISCONFIGURED.values(), ids=MISCONFIGURED.keys())
def test_writer_refuses_a_misconfigured_connection(
    db: Path, writer_conn: sqlite3.Connection, make_connection: Callable[[Path], sqlite3.Connection]
) -> None:
    conn = make_connection(db)  # the database is already migrated by writer_conn
    try:
        with pytest.raises(CandleWriteError):
            CandleWriter(conn, wall_ms=lambda: AT)
        if make_connection is _already_in_transaction:
            assert conn.in_transaction  # refused without touching the caller's transaction
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.close()


def test_writer_refuses_an_unmigrated_database(db: Path) -> None:
    conn = open_writer(db)
    try:
        with pytest.raises(SchemaMismatchError):
            CandleWriter(conn, wall_ms=lambda: AT)
    finally:
        conn.close()


def test_argument_validation(writer: CandleWriter, writer_conn: sqlite3.Connection) -> None:
    with pytest.raises(TypeError):
        writer.write([valid(0), untyped("x")])
    assert stored_rows(writer_conn) == []


def test_write_after_close_raises(db: Path) -> None:
    conn = open_writer(db)
    migrate(conn, applied_at_ms=AT - 10)
    writer = CandleWriter(conn, wall_ms=lambda: AT)
    writer.close()
    with pytest.raises(CandleWriteError):
        writer.write([valid(0)])


def _typing_contract(writer: CandleWriter, plain: Candle) -> None:
    """Never called. mypy must reject a plain ``Candle``; an unused ignore fails ``make typecheck``."""
    writer.write([plain])  # type: ignore[list-item]


# --- Task 2: failure semantics -------------------------------------------------------------------------------


def test_candle_cast_to_validated_but_invalid_is_rejected_whole_batch(
    writer: CandleWriter, writer_conn: sqlite3.Connection
) -> None:
    bad = cast(ValidatedCandle, make_candle(key=make_key(open_time_ms=OPEN_MS + 300_000), high="98", low="99"))
    with pytest.raises(CandleWriteError, match=r"candles\[1\]"):
        writer.write([valid(0), bad])
    assert stored_rows(writer_conn) == []
    assert not writer_conn.in_transaction


def test_failure_midway_rolls_back_the_whole_batch(writer: CandleWriter, writer_conn: sqlite3.Connection) -> None:
    writer_conn.execute(
        "CREATE TEMP TRIGGER boom BEFORE INSERT ON main.candles "
        f"WHEN NEW.open_time_ms = {OPEN_MS + 300_000} BEGIN SELECT RAISE(ABORT, 'boom'); END"
    )
    batch = [valid(0), valid(1), valid(2)]
    with pytest.raises(CandleWriteError) as caught:
        writer.write(batch)
    assert isinstance(caught.value.__cause__, sqlite3.Error)
    assert type(caught.value) is CandleWriteError  # certain: COMMIT was never issued and the rollback is confirmed
    assert stored_rows(writer_conn) == []
    assert not writer_conn.in_transaction

    writer_conn.execute("DROP TRIGGER boom")
    assert writer.write(batch) == WriteReport(3, 0, ())


def test_commit_failure_rolls_back_and_the_batch_can_be_retried(db: Path) -> None:
    conn = open_faulty_writer(db, AT - 10)
    try:
        writer = CandleWriter(conn, wall_ms=lambda: AT)
        conn.faults.append(Fault("COMMIT", sqlite3.OperationalError("injected COMMIT failure")))
        batch = [valid(0), valid(1)]
        with pytest.raises(CandleWriteError) as caught:
            writer.write(batch)
        assert isinstance(caught.value.__cause__, sqlite3.OperationalError)
        assert type(caught.value) is CandleWriteError  # the transaction stayed open and the rollback is confirmed
        assert stored_rows(conn) == []
        assert not conn.in_transaction

        assert writer.write(batch) == WriteReport(2, 0, ())
    finally:
        conn.close()


def test_failure_while_recording_a_conflict_rolls_back_the_whole_batch(
    writer: CandleWriter, writer_conn: sqlite3.Connection
) -> None:
    stored, conflicting = valid(1), valid(1, close="100.1")
    writer.write([stored])
    before = stored_rows(writer_conn)
    writer_conn.execute(
        "CREATE TEMP TRIGGER boom BEFORE INSERT ON main.candle_conflicts BEGIN SELECT RAISE(ABORT, 'boom'); END"
    )
    batch = [valid(0), conflicting, valid(2)]
    with pytest.raises(CandleWriteError) as caught:
        writer.write(batch)
    assert isinstance(caught.value.__cause__, sqlite3.Error)
    assert stored_rows(writer_conn) == before
    assert conflict_rows(writer_conn) == []
    assert not writer_conn.in_transaction

    writer_conn.execute("DROP TRIGGER boom")
    report = writer.write(batch)
    assert (report.inserted, report.duplicates, report.conflicts) == (2, 0, (CandleConflict(conflicting, stored),))
    assert conflict_rows(writer_conn) == [conflict_row(conflicting, AT + 1)]


def test_commit_failure_after_a_recorded_conflict_leaves_no_record(db: Path) -> None:
    conn = open_faulty_writer(db, AT - 10)
    try:
        writer = CandleWriter(conn, wall_ms=lambda: AT)
        stored, conflicting = valid(1), valid(1, close="100.1")
        writer.write([stored])
        conn.faults.append(Fault("COMMIT", sqlite3.OperationalError("injected COMMIT failure")))
        batch = [valid(0), conflicting]
        with pytest.raises(CandleWriteError):
            writer.write(batch)
        assert [row[0] for row in stored_rows(conn)] == [OPEN_MS + 300_000]
        assert conflict_rows(conn) == []

        assert writer.write(batch).inserted == 1
        assert conflict_rows(conn) == [conflict_row(conflicting, AT + 1)]
    finally:
        conn.close()


def test_a_real_commit_failure_is_rolled_back_and_certain(
    writer: CandleWriter, writer_conn: sqlite3.Connection
) -> None:
    # A deferred foreign key makes the real COMMIT fail while the transaction stays open (no injected fault).
    writer_conn.execute("PRAGMA foreign_keys=ON")
    writer_conn.execute("CREATE TEMP TABLE parent (id INTEGER PRIMARY KEY)")
    writer_conn.execute("CREATE TEMP TABLE child (pid INTEGER REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED)")
    writer_conn.execute("CREATE TEMP TRIGGER fk AFTER INSERT ON main.candles BEGIN INSERT INTO child VALUES (999); END")
    batch = [valid(0), valid(1)]

    with pytest.raises(CandleWriteError) as caught:
        writer.write(batch)

    assert type(caught.value) is CandleWriteError  # not the unknown-outcome subclass
    assert isinstance(caught.value.__cause__, sqlite3.IntegrityError)
    assert stored_rows(writer_conn) == []
    assert not writer_conn.in_transaction

    writer_conn.execute("DROP TRIGGER fk")
    assert writer.write(batch) == WriteReport(2, 0, ())


def test_a_commit_that_took_effect_but_reported_an_error_is_an_unknown_outcome(db: Path) -> None:
    conn = open_faulty_writer(db, AT - 10)
    try:
        writer = CandleWriter(conn, wall_ms=lambda: AT)
        conn.faults.append(Fault("COMMIT", sqlite3.OperationalError("disk I/O error"), after_execution=True))
        batch = [valid(0), valid(1)]

        with pytest.raises(CandleWriteOutcomeUnknown) as caught:
            writer.write(batch)

        assert len(stored_rows(conn)) == 2  # the batch IS stored: "nothing was written" would have been false
        assert "nothing was written" not in str(caught.value)
        assert "unknown" in str(caught.value)
        assert writer.write(batch) == WriteReport(0, 2, ())  # still usable, re-sending is safe
    finally:
        conn.close()


def test_an_unconfirmed_rollback_before_commit_is_not_committed_but_keeps_the_lock_until_close(db: Path) -> None:
    conn = open_faulty_writer(db, AT - 10)
    try:
        writer = CandleWriter(conn, wall_ms=lambda: AT)
        conn.execute(
            "CREATE TEMP TRIGGER boom BEFORE INSERT ON main.candles "
            f"WHEN NEW.open_time_ms = {OPEN_MS + 300_000} BEGIN SELECT RAISE(ABORT, 'boom'); END"
        )
        conn.faults.append(Fault("ROLLBACK", sqlite3.OperationalError("rollback failed")))

        with pytest.raises(CandleWriteError) as caught:
            writer.write([valid(0), valid(1), valid(2)])

        assert type(caught.value) is CandleWriteError  # persistence is certain: COMMIT was never issued
        assert "COMMIT" not in conn.statements
        assert "not committed" in str(caught.value)
        assert "unusable" in str(caught.value)
        assert "rolled back" not in str(caught.value)
        statements_before = len(conn.statements)
        with pytest.raises(CandleWriteError, match="unusable"):
            writer.write([valid(3)])
        assert len(conn.statements) == statements_before

        other = sqlite3.connect(db, timeout=0, isolation_level=None)
        try:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                other.execute("BEGIN IMMEDIATE")  # the connection state is not clean: it still holds the lock
            writer.close()  # closing the connection discards the open transaction
            other.execute("BEGIN IMMEDIATE")
            assert other.execute("SELECT count(*) FROM candles").fetchone() == (0,)  # and nothing was ever durable
            other.execute("ROLLBACK")
        finally:
            other.close()
    finally:
        conn.close()


def test_failed_rollback_makes_the_writer_unusable(db: Path) -> None:
    conn = open_faulty_writer(db, AT - 10)
    try:
        writer = CandleWriter(conn, wall_ms=lambda: AT)
        conn.faults.append(Fault("COMMIT", sqlite3.OperationalError("injected COMMIT failure")))
        conn.faults.append(Fault("ROLLBACK", sqlite3.OperationalError("injected ROLLBACK failure")))
        with pytest.raises(CandleWriteOutcomeUnknown):
            writer.write([valid(0)])

        statements_before = len(conn.statements)
        with pytest.raises(CandleWriteError, match="unusable"):
            writer.write([valid(1)])
        assert len(conn.statements) == statements_before  # the database was not touched again

        other = sqlite3.connect(db)
        try:
            assert other.execute("SELECT count(*) FROM candles").fetchone() == (0,)
        finally:
            other.close()
        writer.close()  # closing still works
    finally:
        conn.close()


def test_interrupt_midway_rolls_back_and_propagates_unchanged(db: Path) -> None:
    conn = open_faulty_writer(db, AT - 10)
    try:
        writer = CandleWriter(conn, wall_ms=lambda: AT)
        interrupt = KeyboardInterrupt()
        conn.faults.append(Fault("INSERT INTO candles", interrupt, nth=2))
        with pytest.raises(KeyboardInterrupt) as caught:
            writer.write([valid(0), valid(1), valid(2)])
        assert caught.value is interrupt
        assert stored_rows(conn) == []
        assert not conn.in_transaction

        assert writer.write([valid(0)]) == WriteReport(1, 0, ())
    finally:
        conn.close()


def test_busy_database_raises_and_writes_nothing(db: Path, writer_conn: sqlite3.Connection) -> None:
    busy = open_writer(db, busy_timeout_ms=0)
    blocker = sqlite3.connect(db, isolation_level=None)
    try:
        writer = CandleWriter(busy, wall_ms=lambda: AT)
        blocker.execute("BEGIN IMMEDIATE")
        with pytest.raises(CandleWriteBusy) as caught:  # certain: nothing was written, retry later (CR-2)
            writer.write([valid(0), valid(1)])
        assert type(caught.value) is CandleWriteBusy
        assert isinstance(caught.value.__cause__, sqlite3.OperationalError)
        assert not busy.in_transaction
        assert stored_rows(writer_conn) == []

        blocker.execute("ROLLBACK")
        assert writer.write([valid(0), valid(1)]) == WriteReport(2, 0, ())
    finally:
        blocker.close()
        busy.close()


def busy_error(code: int) -> sqlite3.OperationalError:
    error = sqlite3.OperationalError("database is locked")
    error.sqlite_errorcode = code
    return error


@pytest.mark.parametrize("code", [5, 261, 517, 773], ids=["busy", "busy_recovery", "busy_snapshot", "busy_timeout"])
def test_extended_busy_codes_are_busy(db: Path, code: int) -> None:
    conn = open_faulty_writer(db, AT - 10)
    try:
        writer = CandleWriter(conn, wall_ms=lambda: AT)
        conn.faults.append(Fault("BEGIN IMMEDIATE", busy_error(code)))
        with pytest.raises(CandleWriteBusy):
            writer.write([valid(0)])
        assert stored_rows(conn) == []
        assert writer.write([valid(0)]) == WriteReport(1, 0, ())
    finally:
        conn.close()


@pytest.mark.parametrize("code", [1555, 6], ids=["constraint_primarykey", "locked_not_busy"])
def test_a_non_busy_code_is_not_busy(db: Path, code: int) -> None:
    conn = open_faulty_writer(db, AT - 10)
    try:
        writer = CandleWriter(conn, wall_ms=lambda: AT)
        conn.faults.append(Fault("BEGIN IMMEDIATE", busy_error(code)))
        with pytest.raises(CandleWriteError) as caught:
            writer.write([valid(0)])
        assert type(caught.value) is CandleWriteError  # fatal as before: only SQLITE_BUSY is retried
    finally:
        conn.close()


def test_a_busy_error_without_a_code_is_not_busy(db: Path) -> None:
    conn = open_faulty_writer(db, AT - 10)
    try:
        writer = CandleWriter(conn, wall_ms=lambda: AT)
        conn.faults.append(Fault("BEGIN IMMEDIATE", sqlite3.OperationalError("database is locked")))
        with pytest.raises(CandleWriteError) as caught:
            writer.write([valid(0)])
        assert type(caught.value) is CandleWriteError  # no text matching: the code decides
    finally:
        conn.close()


def test_busy_at_commit_is_rolled_back_certain_and_retried(db: Path) -> None:
    conn = open_faulty_writer(db, AT - 10)
    try:
        writer = CandleWriter(conn, wall_ms=lambda: AT)
        conn.faults.append(Fault("COMMIT", busy_error(5)))
        batch = [valid(0), valid(1)]
        with pytest.raises(CandleWriteBusy) as caught:
            writer.write(batch)
        assert "nothing was written" in str(caught.value)
        assert stored_rows(conn) == []
        assert not conn.in_transaction
        assert writer.write(batch) == WriteReport(2, 0, ())
    finally:
        conn.close()


def test_busy_inside_the_transaction_with_an_unconfirmed_rollback_is_not_busy(db: Path) -> None:
    conn = open_faulty_writer(db, AT - 10)
    try:
        writer = CandleWriter(conn, wall_ms=lambda: AT)
        conn.faults.append(Fault("INSERT INTO candles", busy_error(5)))
        conn.faults.append(Fault("ROLLBACK", sqlite3.OperationalError("rollback failed")))
        with pytest.raises(CandleWriteError) as caught:
            writer.write([valid(0)])
        assert type(caught.value) is CandleWriteError  # the writer is unusable: fatal, not a retry
        with pytest.raises(CandleWriteError, match="unusable"):
            writer.write([valid(1)])
    finally:
        conn.close()


def test_busy_at_commit_with_an_unconfirmed_rollback_is_an_unknown_outcome(db: Path) -> None:
    conn = open_faulty_writer(db, AT - 10)
    try:
        writer = CandleWriter(conn, wall_ms=lambda: AT)
        conn.faults.append(Fault("COMMIT", busy_error(5)))
        conn.faults.append(Fault("ROLLBACK", sqlite3.OperationalError("rollback failed")))
        with pytest.raises(CandleWriteOutcomeUnknown):
            writer.write([valid(0)])
    finally:
        conn.close()


def test_writer_is_usable_after_a_failed_batch(writer: CandleWriter, writer_conn: sqlite3.Connection) -> None:
    bad = cast(ValidatedCandle, make_candle(high="98", low="99"))
    with pytest.raises(CandleWriteError):
        writer.write([bad])
    assert writer.write([valid(0)]) == WriteReport(1, 0, ())
