"""The HTTP application: ``GET /v1/candles``, ``GET /v1/coverage``, ``GET /v1/indicators``, ``GET /v1/instruments``,
``GET /v1/open-interest``, health and the one error body (contract api-v1 sections 1, 2, 5, 6.1 to 6.5).

The handler parses the raw query string by hand so the contract's strictness holds (``400``, not FastAPI's ``422``;
repeated, unknown and empty parameters are visible). Documentation endpoints and redirects are off, so an unknown
path is ``404 not_found`` and a trailing slash is a different path. SQLite runs in a worker thread.
"""

import json
import logging
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from uuid import uuid4

from fastapi import FastAPI
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request
from starlette.responses import Response

from quasar_market_data.api.candle_reader import CandlesPage
from quasar_market_data.api.coverage_reader import CoverageReport
from quasar_market_data.api.database import (
    ConnectionFactory,
    read_candles,
    read_coverage,
    read_funding_rates,
    read_indicators,
    read_ingest,
    read_ingest_open_interest,
    read_ingest_with_funding,
    read_instruments,
    read_open_interest,
    read_open_interest_coverage,
    read_ready,
)
from quasar_market_data.api.errors import (
    ApiError,
    funding_rate_disabled,
    internal_error,
    method_not_allowed,
    not_found,
    open_interest_disabled,
)
from quasar_market_data.api.float_text import float_text
from quasar_market_data.api.funding_rate_page import FundingRatePage
from quasar_market_data.api.health_reader import (
    READABILITY_WINDOW_MS,
    FundingRateFacts,
    OpenInterestFacts,
    ReadabilityFacts,
    StoredOpenInterestSeries,
    StoredSeries,
)
from quasar_market_data.api.indicator_reader import IndicatorInputs
from quasar_market_data.api.indicator_results import indicator_results
from quasar_market_data.api.instrument_reader import InstrumentNewest
from quasar_market_data.api.open_interest_coverage_reader import OpenInterestCoverageReport
from quasar_market_data.api.open_interest_page import OpenInterestPage
from quasar_market_data.api.params import (
    indicators_window_end,
    parse_candles_request,
    parse_coverage_request,
    parse_funding_rates_request,
    parse_indicators_request,
    parse_open_interest_coverage_request,
    parse_open_interest_request,
    require_no_query,
)
from quasar_market_data.api.rule import checked_rule
from quasar_market_data.config.settings import Instrument
from quasar_market_data.domain.freshness import Freshness, series_freshness
from quasar_market_data.domain.funding_rate_coverage import (
    QUIET_AFTER_MS,
    FundingRateRule,
    behind_after_ms,
    defaulted_window_end,
    funding_series_health,
)
from quasar_market_data.domain.funding_rate_span import Interval
from quasar_market_data.domain.indicator_series import IndicatorPoint, IndicatorSeries, read_start_ms
from quasar_market_data.domain.indicators import IndicatorSpec
from quasar_market_data.domain.open_interest_coverage import OpenInterestRule, open_interest_freshness
from quasar_market_data.domain.readability import READABLE_BOUND_MS
from quasar_market_data.domain.timed_coverage import ExpectationRule
from quasar_market_data.domain.timeframe import Timeframe
from quasar_market_data.domain.timestamps import ensure_timestamp_ms
from quasar_market_data.storage.connection import open_reader

logger = logging.getLogger(__name__)

_MEDIA_TYPE = "application/json; charset=utf-8"

HEALTH_BEHIND_MAX: Final = 50  # contract 6.2.3: at most this many non-current series are listed
HEALTH_MISSING_MAX: Final = 50  # contract 6.2.3: at most this many missing configured instruments are listed
CONFLICT_WINDOW_MS: Final = 86_400_000  # contract 6.5.8: a conflict counts when its slot is newer than as_of - 24 h


def system_now_ms() -> int:
    """Epoch milliseconds of the host clock."""
    return time.time_ns() // 1_000_000


def create_app(
    db_path: Path,
    *,
    rule: ExpectationRule,
    universe: Sequence[Instrument],
    open_interest_symbols: frozenset[tuple[str, str]],
    open_interest: OpenInterestRule | None = None,
    funding_rate: FundingRateRule | None = None,
    open_connection: ConnectionFactory = open_reader,
    now_ms: Callable[[], int] = system_now_ms,
) -> FastAPI:
    universe = tuple(sorted(universe))  # the configured instruments, held for the endpoints that report them
    open_interest_symbols = frozenset(open_interest_symbols)  # ADR-0003 A-6: required, empty when not enabled
    rule = checked_rule(rule.publication_delay_ms, rule.lag_threshold_ms)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)

    @app.get("/v1/candles")
    async def candles(request: Request) -> Response:
        parsed = parse_candles_request(request.scope["query_string"])
        page = await run_in_threadpool(read_candles, db_path, parsed, open_connection=open_connection)
        return _json(200, _page_body(page))

    @app.get("/v1/coverage")
    async def coverage(request: Request) -> Response:
        parsed = parse_coverage_request(request.scope["query_string"])
        as_of_ms = ensure_timestamp_ms(now_ms(), "as_of_ms")  # a wrong host clock is a 500, not a 503
        report = await run_in_threadpool(
            read_coverage, db_path, parsed, as_of_ms=as_of_ms, rule=rule, open_connection=open_connection
        )
        return _json(200, _coverage_body(report))

    @app.get("/v1/indicators")
    async def indicators(request: Request) -> Response:
        # contract 6.3.7: parameters -> host clock -> window of a defaulted end -> database -> series
        parsed = parse_indicators_request(request.scope["query_string"])
        as_of_ms = ensure_timestamp_ms(now_ms(), "as_of_ms")  # a wrong host clock is a 500, not a 503
        end = indicators_window_end(parsed, as_of_ms=as_of_ms, publication_delay_ms=rule.publication_delay_ms)
        timeframe_ms = parsed.timeframe.milliseconds
        read_start = min(read_start_ms(parsed.start, spec.warmup_slots, timeframe_ms) for spec in parsed.indicators)
        inputs = await run_in_threadpool(
            read_indicators, db_path, parsed, end=end, read_start=read_start, open_connection=open_connection
        )
        series = await run_in_threadpool(indicator_results, inputs, parsed.indicators, as_of_ms=as_of_ms, rule=rule)
        return await run_in_threadpool(_indicators_response, inputs, parsed.indicators, series, as_of_ms, rule)

    @app.get("/v1/open-interest")
    async def open_interest_endpoint(request: Request) -> Response:
        # contract 6.5.5: parameters -> enabled in the configuration -> host clock -> database -> series
        parsed = parse_open_interest_request(request.scope["query_string"])
        if open_interest is None:
            raise open_interest_disabled()
        as_of_ms = ensure_timestamp_ms(now_ms(), "as_of_ms")  # a wrong host clock is a 500, not a 503
        page = await run_in_threadpool(
            read_open_interest, db_path, parsed, as_of_ms=as_of_ms, rule=open_interest, open_connection=open_connection
        )
        return _json(200, _open_interest_body(page, as_of_ms, open_interest))

    @app.get("/v1/open-interest/coverage")
    async def open_interest_coverage_endpoint(request: Request) -> Response:
        # contract 6.6.5, the order of 6.5.5: parameters -> enabled -> host clock -> database -> series
        parsed = parse_open_interest_coverage_request(request.scope["query_string"])
        if open_interest is None:
            raise open_interest_disabled()
        as_of_ms = ensure_timestamp_ms(now_ms(), "as_of_ms")  # a wrong host clock is a 500, not a 503
        report = await run_in_threadpool(
            read_open_interest_coverage,
            db_path,
            parsed,
            as_of_ms=as_of_ms,
            rule=open_interest,
            open_connection=open_connection,
        )
        return _json(200, _open_interest_coverage_body(report, as_of_ms, open_interest))

    @app.get("/v1/funding-rates")
    async def funding_rates_endpoint(request: Request) -> Response:
        # contract 6.7.6: parameters -> enabled in the configuration -> host clock -> database -> series
        parsed = parse_funding_rates_request(request.scope["query_string"])
        if funding_rate is None:
            raise funding_rate_disabled()
        as_of_ms = ensure_timestamp_ms(now_ms(), "as_of_ms")  # a wrong host clock is a 500, not a 503
        end = parsed.end if parsed.end is not None else defaulted_window_end(parsed.start, as_of_ms)
        page = await run_in_threadpool(read_funding_rates, db_path, parsed, end=end, open_connection=open_connection)
        return _json(200, _funding_rates_body(page, as_of_ms))

    @app.get("/v1/instruments")
    async def instruments(request: Request) -> Response:
        require_no_query(request.scope["query_string"])
        found = await run_in_threadpool(read_instruments, db_path, universe, open_connection=open_connection)
        # ADR-0003 A-6: the period comes from the file read at start (rule and symbols), with no database read
        period = None if open_interest is None else open_interest.period.label
        return _json(
            200,
            {
                "instruments": [
                    _instrument_body(
                        item,
                        period if (item.instrument.venue, item.instrument.symbol) in open_interest_symbols else None,
                    )
                    for item in found
                ]
            },
        )

    @app.get("/health")
    async def liveness(request: Request) -> Response:
        require_no_query(request.scope["query_string"])
        return _json(200, {"status": "alive"})

    @app.get("/health/ready")
    async def readiness(request: Request) -> Response:
        require_no_query(request.scope["query_string"])
        version = await run_in_threadpool(read_ready, db_path, open_connection=open_connection)
        return _json(200, {"status": "ready", "schema_version": version})

    @app.get("/health/ingest")
    async def ingest(request: Request) -> Response:
        require_no_query(request.scope["query_string"])
        as_of_ms = ensure_timestamp_ms(now_ms(), "as_of_ms")  # a wrong host clock is a 500, not a 503
        if funding_rate is not None:
            snapshot, readability = await run_in_threadpool(
                read_ingest_with_funding,
                db_path,
                oi_conflicts_after_ms=None if open_interest is None else as_of_ms - CONFLICT_WINDOW_MS,
                funding_conflicts_after_ms=as_of_ms - CONFLICT_WINDOW_MS,
                candle_conflicts_after_ms=as_of_ms - CONFLICT_WINDOW_MS,
                as_of_ms=as_of_ms,
                open_connection=open_connection,
            )
            return _json(
                200,
                _ingest_body(
                    snapshot.candles,
                    as_of_ms,
                    rule,
                    universe,
                    open_interest_symbols,
                    open_interest,
                    snapshot.open_interest,
                    funding_rate,
                    snapshot.funding_rate,
                    readability=readability,
                ),
            )
        if open_interest is None:
            stored, readability = await run_in_threadpool(
                read_ingest,
                db_path,
                as_of_ms=as_of_ms,
                candle_conflicts_after_ms=as_of_ms - CONFLICT_WINDOW_MS,
                open_connection=open_connection,
            )
            return _json(
                200, _ingest_body(stored, as_of_ms, rule, universe, open_interest_symbols, readability=readability)
            )
        (stored, facts), readability = await run_in_threadpool(
            read_ingest_open_interest,
            db_path,
            conflicts_after_ms=as_of_ms - CONFLICT_WINDOW_MS,
            as_of_ms=as_of_ms,
            open_connection=open_connection,
        )
        return _json(
            200,
            _ingest_body(
                stored, as_of_ms, rule, universe, open_interest_symbols, open_interest, facts, readability=readability
            ),
        )

    @app.exception_handler(ApiError)
    async def api_error(request: Request, exc: ApiError) -> Response:
        return _json(exc.status, exc.body(), exc.headers)

    @app.exception_handler(StarletteHTTPException)
    async def http_exception(request: Request, exc: StarletteHTTPException) -> Response:
        if exc.status_code == 404:
            error = not_found()
        elif exc.status_code == 405:
            error = method_not_allowed(_header(exc.headers, "allow", "GET"))
        else:
            error = internal_error()
        return _json(error.status, error.body(), error.headers)

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception) -> Response:
        correlation_id = uuid4().hex
        logger.error("unhandled error (correlation id %s)", correlation_id, exc_info=exc)
        error = internal_error()
        return _json(error.status, error.body(), error.headers)

    return app


def _header(headers: Mapping[str, str] | None, name: str, default: str) -> str:
    """Starlette keeps the case the raising code used (``Allow``), so look the name up case-insensitively."""
    for key, value in (headers or {}).items():
        if key.lower() == name:
            return value
    return default


def _json(status: int, body: dict[str, object], headers: dict[str, str] | None = None) -> Response:
    content = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return Response(
        content,
        status_code=status,
        media_type=_MEDIA_TYPE,
        headers={"Cache-Control": "no-store", **(headers or {})},
    )


def _page_body(page: CandlesPage) -> dict[str, object]:
    coverage = page.coverage
    return {
        "venue": page.venue,
        "symbol": page.symbol,
        "timeframe": page.timeframe,
        "start": page.start,
        "end": page.end,
        "series": {
            "oldest_open_time_ms": page.oldest_open_time_ms,
            "newest_open_time_ms": page.newest_open_time_ms,
        },
        "candles": [
            {
                "open_time_ms": c.open_time_ms,
                "open": c.open,
                "high": c.high,
                "low": c.low,
                "close": c.close,
                "volume": c.volume,
                "turnover": c.turnover,
                "conflicted": c.conflicted,
                "readable_by_ms": c.readable_by_ms,
                "readable_by_unconfirmed": c.readable_by_unconfirmed,
            }
            for c in page.candles
        ],
        "next": page.next,
        "coverage": {
            "span": {"start": page.span_start, "end": page.span_end},
            "slots": coverage.slots,
            "present_slots": coverage.present,
            "conflicted_slots": coverage.conflicted,
            "unavailable_slots": coverage.unavailable,
            "missing_slots": coverage.missing,
            "beyond_stored_slots": coverage.beyond_stored,
            "gap_free": coverage.gap_free,
        },
    }


def _open_interest_body(page: OpenInterestPage, as_of_ms: int, rule: OpenInterestRule) -> dict[str, object]:
    """Keys in the order of contract 6.5.4."""
    c = page.coverage
    return {
        "venue": page.venue,
        "symbol": page.symbol,
        "period": page.period,
        "time_semantics": "period_end",
        "start": page.start,
        "end": page.end,
        "as_of_ms": as_of_ms,
        "rule": {
            "cadence": rule.cadence,
            "expected_after_ms": rule.expected_after_ms,
            "lag_threshold_ms": rule.lag_threshold_ms,
            "retrieval_horizon_ms": rule.retrieval_horizon_ms,
        },
        "series": {"oldest_time_ms": page.oldest_time_ms, "newest_time_ms": page.newest_time_ms},
        "rows": [
            {
                "time_ms": row.time_ms,
                "open_interest": row.open_interest,
                "open_interest_value": row.open_interest_value,
                "conflicted": row.conflicted,
                "readable_by_ms": row.readable_by_ms,
                "readable_by_unconfirmed": row.readable_by_unconfirmed,
            }
            for row in page.rows
        ],
        "next": page.next,
        "coverage": {
            "span": {"start": page.span_start, "end": page.span_end},
            "slots": c.slots,
            "present_slots": c.present,
            "conflicted_slots": c.conflicted,
            "not_yet_expected_slots": c.not_yet_expected,
            "no_longer_recoverable_slots": c.no_longer_recoverable,
            "due_slots": c.due,
            "stale_slots": c.stale,
            "missing_slots": c.missing,
            "gap_free": c.gap_free,
        },
    }


def _funding_rates_body(page: FundingRatePage, as_of_ms: int) -> dict[str, object]:
    """Keys in the order of contract 6.7.4."""
    span = page.span
    return {
        "venue": page.venue,
        "symbol": page.symbol,
        "time_semantics": "settlement",
        "start": page.start,
        "end": page.end,
        "series": {"oldest_funding_time_ms": page.oldest_ms, "newest_funding_time_ms": page.newest_ms},
        "rows": [
            {
                "funding_time_ms": row.funding_time_ms,
                "rate_type": row.rate_type,
                "funding_rate": row.funding_rate,
                "mark_price": row.mark_price,
                "conflicted": row.conflicted,
                "readable_by_ms": row.readable_by_ms,
                "readable_by_unconfirmed": row.readable_by_unconfirmed,
            }
            for row in page.rows
        ],
        "next": page.next,
        "coverage": {
            "as_of_ms": as_of_ms,
            "verified_from_ms": None if span is None else span.from_ms,
            "verified_through_ms": None if span is None else span.through_ms,
            "verified_at_ms": page.verified_at_ms,
            "window_state": page.window_state.value,
            "events_in_window": page.events_in_window,
            "conflicted_events": page.conflicted_events,
            "complete": page.complete,
        },
    }


def _open_interest_coverage_body(
    report: OpenInterestCoverageReport, as_of_ms: int, rule: OpenInterestRule
) -> dict[str, object]:
    """Keys in the order of contract 6.6.3; the counts and the runs come from one slot sequence."""
    c = report.runs.coverage
    step = rule.period.milliseconds
    return {
        "venue": report.venue,
        "symbol": report.symbol,
        "period": report.period,
        "time_semantics": "period_end",
        "start": report.start,
        "end": report.end,
        "as_of_ms": as_of_ms,
        "rule": {
            "cadence": rule.cadence,
            "expected_after_ms": rule.expected_after_ms,
            "lag_threshold_ms": rule.lag_threshold_ms,
            "retrieval_horizon_ms": rule.retrieval_horizon_ms,
        },
        "series": {"oldest_time_ms": report.oldest_time_ms, "newest_time_ms": report.newest_time_ms},
        "coverage": {
            "slots": c.slots,
            "present_slots": c.present,
            "conflicted_slots": c.conflicted,
            "not_yet_expected_slots": c.not_yet_expected,
            "no_longer_recoverable_slots": c.no_longer_recoverable,
            "due_slots": c.due,
            "stale_slots": c.stale,
            "missing_slots": c.missing,
            "gap_free": c.gap_free,
        },
        "runs": [
            {
                "state": run.state.value,
                "start": run.start_ms,
                "end": run.end_ms,
                "slots": (run.end_ms - run.start_ms) // step,
            }
            for run in report.runs.runs
        ],
    }


def _coverage_body(report: CoverageReport) -> dict[str, object]:
    c = report.coverage
    timeframe_ms = Timeframe(report.timeframe).milliseconds
    return {
        "venue": report.venue,
        "symbol": report.symbol,
        "timeframe": report.timeframe,
        "start": report.start,
        "end": report.end,
        "as_of_ms": c.as_of_ms,
        "rule": {
            "publication_delay_ms": c.rule.publication_delay_ms,
            "lag_threshold_ms": c.rule.lag_threshold_ms,
        },
        "series": {
            "oldest_open_time_ms": report.oldest_open_time_ms,
            "newest_open_time_ms": report.newest_open_time_ms,
        },
        "stored_ahead_of_as_of": c.stored_ahead_of_as_of,
        "coverage": {
            "slots": c.slots,
            "present_slots": c.present,
            "conflicted_slots": c.conflicted,
            "unavailable_slots": c.unavailable,
            "missing_slots": c.missing,
            "not_yet_expected_slots": c.not_yet_expected,
            "due_slots": c.due,
            "stale_slots": c.stale,
            "fully_present": c.fully_present,
        },
        "runs": [
            {
                "state": run.state.value,
                "start": run.start_ms,
                "end": run.end_ms,
                "slots": (run.end_ms - run.start_ms) // timeframe_ms,
            }
            for run in c.runs
        ],
    }


def _indicators_response(
    inputs: IndicatorInputs,
    specs: Sequence[IndicatorSpec],
    series: Sequence[IndicatorSeries],
    as_of_ms: int,
    rule: ExpectationRule,
) -> Response:
    """Build and encode the body in the thread pool: the largest body must not stall the event loop (J7)."""
    return _json(200, _indicators_body(inputs, specs, series, as_of_ms, rule))


def _indicators_body(
    inputs: IndicatorInputs,
    specs: Sequence[IndicatorSpec],
    series: Sequence[IndicatorSeries],
    as_of_ms: int,
    rule: ExpectationRule,
) -> dict[str, object]:
    """Keys in the order of contract 6.3.4; ``float_text`` raises on a non-finite value, which ends as a ``500``."""
    return {
        "venue": inputs.venue,
        "symbol": inputs.symbol,
        "timeframe": inputs.timeframe,
        "start": inputs.start,
        "end": inputs.end,
        "as_of_ms": as_of_ms,
        "rule": {"publication_delay_ms": rule.publication_delay_ms, "lag_threshold_ms": rule.lag_threshold_ms},
        "series": {
            "oldest_open_time_ms": inputs.oldest_open_time_ms,
            "newest_open_time_ms": inputs.newest_open_time_ms,
        },
        "indicators": [_indicator_body(spec, one) for spec, one in zip(specs, series, strict=True)],
    }


def _indicator_body(spec: IndicatorSpec, series: IndicatorSeries) -> dict[str, object]:
    points = [_point_body(spec.outputs, point) for point in series.points]
    return {
        "id": spec.id,
        "name": spec.name,
        "params": dict(spec.params),
        "outputs": list(spec.outputs),
        "warmup_slots": spec.warmup_slots,
        "anchor_open_time_ms": series.anchor_open_time_ms,
        "latest": points[-1],
        "points": points,
    }


def _point_body(outputs: Sequence[str], point: IndicatorPoint) -> dict[str, object]:
    values = (
        None
        if point.values is None
        else {name: float_text(value) for name, value in zip(outputs, point.values, strict=True)}
    )
    return {"open_time_ms": point.open_time_ms, "values": values, "reason": point.reason}


def _ingest_body(
    stored: Sequence[StoredSeries],
    as_of_ms: int,
    rule: ExpectationRule,
    universe: Sequence[Instrument],
    open_interest_symbols: frozenset[tuple[str, str]],
    open_interest: OpenInterestRule | None = None,
    facts: OpenInterestFacts | None = None,
    funding_rate: FundingRateRule | None = None,
    funding_facts: FundingRateFacts | None = None,
    *,
    readability: ReadabilityFacts | None = None,
) -> dict[str, object]:
    """The S17 fields over every stored series, then ``universe``, ``open_interest`` and ``funding_rate`` (last key).

    All come from the one snapshot. ``open_interest`` and ``funding_rate`` are ``None`` (JSON ``null``) when the
    dataset is not enabled (contract 6.2.3).
    """
    configured = {(item.venue, item.symbol, item.timeframe) for item in universe}
    stored_triples = {(series.venue, series.symbol, series.timeframe) for series in stored}
    missing = [item for item in universe if (item.venue, item.symbol, item.timeframe) not in stored_triples]
    configured_stored = len(configured & stored_triples)
    counts = dict.fromkeys(Freshness, 0)
    non_current: list[tuple[StoredSeries, Freshness, int]] = []
    for series in stored:
        judged = series_freshness(series.newest_open_time_ms, as_of_ms, Timeframe(series.timeframe), rule)
        counts[judged.state] += 1
        if judged.state is not Freshness.CURRENT:
            non_current.append((series, judged.state, judged.lag_slots))
    non_current.sort(
        key=lambda item: (
            item[1] is not Freshness.STALE,
            -item[2],
            item[0].venue,
            item[0].symbol,
            item[0].timeframe,
        )
    )
    conflicted_series = sum(1 for series in stored if series.conflicted)
    if not stored:
        status = "no_series"
    elif conflicted_series or missing:
        status = "degraded"  # a candle conflict, or a configured series without a row (contract 6.2.3, CR-6)
    elif counts[Freshness.STALE]:
        status = "behind"
    elif counts[Freshness.DUE]:
        status = "catching_up"
    else:
        status = "current"
    body: dict[str, object] = {
        "as_of_ms": as_of_ms,
        "rule": {"publication_delay_ms": rule.publication_delay_ms, "lag_threshold_ms": rule.lag_threshold_ms},
        "scope": "stored_series",
        "status": status,
        "series_count": len(stored),
        "current": counts[Freshness.CURRENT],
        "due": counts[Freshness.DUE],
        "stale": counts[Freshness.STALE],
        "conflicted_series": conflicted_series,
        "behind": [
            {
                "venue": series.venue,
                "symbol": series.symbol,
                "timeframe": series.timeframe,
                "newest_open_time_ms": series.newest_open_time_ms,
                "lag_slots": lag_slots,
                "state": state.value,
                "configured": (series.venue, series.symbol, series.timeframe) in configured,
            }
            for series, state, lag_slots in non_current[:HEALTH_BEHIND_MAX]
        ],
        "truncated": len(non_current) > HEALTH_BEHIND_MAX,
        "universe": {
            "configured_count": len(configured),
            "configured_stored": configured_stored,
            "unconfigured_stored": len(stored) - configured_stored,
            "missing_count": len(missing),
            "missing": [
                {"venue": item.venue, "symbol": item.symbol, "timeframe": item.timeframe}
                for item in missing[:HEALTH_MISSING_MAX]
            ],
            "missing_truncated": len(missing) > HEALTH_MISSING_MAX,
        },
        "open_interest": None
        if open_interest is None or facts is None
        else _open_interest_health(facts, as_of_ms, open_interest, open_interest_symbols),
        "funding_rate": None
        if funding_rate is None or funding_facts is None
        else _funding_rate_health(funding_facts, as_of_ms, funding_rate),
    }
    if readability is not None:  # every production path passes it; it is the last key (contract 6.2.4)
        body["readability"] = _readability_health(readability)
    return body


def _readability_health(facts: ReadabilityFacts) -> dict[str, object]:
    """The ``readability`` object of contract 6.2.4: information only, it changes no status."""
    return {
        "bound_ms": READABLE_BOUND_MS,
        "cutover_ms": facts.cutover_ms,
        "window_ms": READABILITY_WINDOW_MS,
        "unconfirmed": {
            table: {"transactions": counts.transactions, "newest_stamp_ms": counts.newest_stamp_ms}
            for table, counts in facts.unconfirmed
        },
    }


def _funding_rate_health(facts: FundingRateFacts, as_of_ms: int, rule: FundingRateRule) -> dict[str, object]:
    """The ``funding_rate`` object of contract 6.7.8; the flags are computed by the Collector's own functions."""
    behind = catching_up = quiet = 0
    for series in facts.series:
        flags = funding_series_health(
            Interval(series.from_ms, series.through_ms),
            series.newest_row_ms,
            as_of_ms,
            rule.publication_delay_ms,
            rule.backfill_days,
        )
        behind += flags.behind
        catching_up += flags.catching_up
        quiet += flags.quiet
    conflicted_series = len(facts.conflicted)
    if not facts.series:
        status = "no_series"
    elif conflicted_series or quiet:
        status = "degraded"
    elif behind:
        status = "behind"
    elif catching_up:
        status = "catching_up"
    else:
        status = "current"
    return {
        "as_of_ms": as_of_ms,
        "rule": {
            "publication_delay_ms": rule.publication_delay_ms,
            "behind_after_ms": behind_after_ms(rule.publication_delay_ms),
            "quiet_after_ms": QUIET_AFTER_MS,
            "backfill_days": rule.backfill_days,
        },
        "scope": "stored_series",
        "status": status,
        "series_count": len(facts.series),
        "current": len(facts.series) - behind,
        "behind": behind,
        "catching_up": catching_up,
        "conflicted_series": conflicted_series,
        "quiet_series": quiet,
    }


@dataclass(frozen=True)
class _JudgedOpenInterest:
    """One stored series judged once per answer; ``state`` is ``None`` when it cannot be judged (OA9)."""

    series: StoredOpenInterestSeries
    state: Freshness | None
    lag_slots: int


@dataclass(frozen=True)
class _OpenInterestTally:
    status: str
    series_count: int
    current: int
    due: int
    stale: int
    unjudged_series: int
    conflicted_series: int
    non_current: tuple[_JudgedOpenInterest, ...]  # in the ``behind`` order, complete


def _judge_open_interest(facts: OpenInterestFacts, as_of_ms: int, rule: OpenInterestRule) -> list[_JudgedOpenInterest]:
    step = rule.period.milliseconds
    judged: list[_JudgedOpenInterest] = []
    for series in facts.series:
        if series.period != rule.period.label or series.newest_time_ms % step:
            judged.append(_JudgedOpenInterest(series, None, 0))
            continue
        freshness = open_interest_freshness(series.newest_time_ms, as_of_ms, rule)
        judged.append(_JudgedOpenInterest(series, freshness.state, freshness.lag_slots))
    return judged


def _tally_open_interest(judged: Sequence[_JudgedOpenInterest], conflicted_series: int) -> _OpenInterestTally:
    """The counts, the ``status`` precedence and the ``behind`` order of 6.5.8, shared by the outer object and
    ``collected`` so that the two cannot diverge (ADR-0003 A-6)."""
    counts = dict.fromkeys(Freshness, 0)
    unjudged = 0
    for item in judged:
        if item.state is None:
            unjudged += 1
        else:
            counts[item.state] += 1
    non_current = sorted(
        (item for item in judged if item.state is not None and item.state is not Freshness.CURRENT),
        key=lambda item: (
            item.state is not Freshness.STALE,
            -item.lag_slots,
            item.series.venue,
            item.series.symbol,
            item.series.period,
        ),
    )
    if not judged:
        status = "no_series"
    elif conflicted_series or unjudged:
        status = "degraded"
    elif counts[Freshness.STALE]:
        status = "behind"
    elif counts[Freshness.DUE]:
        status = "catching_up"
    else:
        status = "current"
    return _OpenInterestTally(
        status=status,
        series_count=len(judged),
        current=counts[Freshness.CURRENT],
        due=counts[Freshness.DUE],
        stale=counts[Freshness.STALE],
        unjudged_series=unjudged,
        conflicted_series=conflicted_series,
        non_current=tuple(non_current),
    )


def _open_interest_tally_fields(
    tally: _OpenInterestTally, open_interest_symbols: Collection[tuple[str, str]]
) -> dict[str, object]:
    """``status`` through ``truncated``, in the contract's key order."""
    return {
        "status": tally.status,
        "series_count": tally.series_count,
        "current": tally.current,
        "due": tally.due,
        "stale": tally.stale,
        "unjudged_series": tally.unjudged_series,
        "conflicted_series": tally.conflicted_series,
        "behind": [
            {
                "venue": item.series.venue,
                "symbol": item.series.symbol,
                "period": item.series.period,
                "newest_time_ms": item.series.newest_time_ms,
                "lag_slots": item.lag_slots,
                "state": item.state.value if item.state is not None else None,
                "configured": (item.series.venue, item.series.symbol) in open_interest_symbols,
            }
            for item in tally.non_current[:HEALTH_BEHIND_MAX]
        ],
        "truncated": len(tally.non_current) > HEALTH_BEHIND_MAX,
    }


def _open_interest_health(
    facts: OpenInterestFacts,
    as_of_ms: int,
    rule: OpenInterestRule,
    open_interest_symbols: frozenset[tuple[str, str]],
) -> dict[str, object]:
    """The ``open_interest`` object of contract 6.5.8; a series it cannot judge is counted, never a ``500`` (OA9).

    ``configured`` is membership of ``(venue, symbol)`` in the open interest symbols of the file, with no period
    check: a series of another period is unjudged and never reaches ``behind`` (ADR-0003 A-6, spec section 3).
    """
    judged = _judge_open_interest(facts, as_of_ms, rule)
    return {
        "as_of_ms": as_of_ms,
        "rule": {
            "cadence": rule.cadence,
            "expected_after_ms": rule.expected_after_ms,
            "lag_threshold_ms": rule.lag_threshold_ms,
        },
        "scope": "stored_series",
        **_open_interest_tally_fields(_tally_open_interest(judged, len(facts.conflicted)), open_interest_symbols),
        "collected": _open_interest_collected(judged, facts, rule, open_interest_symbols),  # the last key (A-6)
    }


def _open_interest_collected(
    judged: Sequence[_JudgedOpenInterest],
    facts: OpenInterestFacts,
    rule: OpenInterestRule,
    open_interest_symbols: frozenset[tuple[str, str]],
) -> dict[str, object]:
    """The ``collected`` object of 6.5.8: the same judgment over the series ``(venue, symbol, configured period)``
    of the open interest symbols of the file, from the same facts (no second read)."""
    period = rule.period.label
    listed = [
        item
        for item in judged
        if item.series.period == period and (item.series.venue, item.series.symbol) in open_interest_symbols
    ]
    # A conflict record of a listed series without a stored row is counted too, like the outer object counts it; the
    # Collector cannot produce that state (it records a conflict only against a stored row).
    conflicted = sum(
        1
        for venue, symbol, series_period in facts.conflicted
        if series_period == period and (venue, symbol) in open_interest_symbols
    )
    stored = {(item.series.venue, item.series.symbol) for item in listed}
    return {
        "scope": "open_interest_symbols",
        "symbol_count": len(open_interest_symbols),
        "never_stored": len(open_interest_symbols - stored),
        **_open_interest_tally_fields(_tally_open_interest(listed, conflicted), open_interest_symbols),
    }


def _instrument_body(item: InstrumentNewest, open_interest_period: str | None) -> dict[str, object]:
    """One entry of ``/v1/instruments``; ``open_interest_period`` (A-6) is the last key, ``None`` when not collected."""
    return {
        "venue": item.instrument.venue,
        "symbol": item.instrument.symbol,
        "timeframe": item.instrument.timeframe,
        "newest_open_time_ms": item.newest_open_time_ms,
        "open_interest_period": open_interest_period,
    }
