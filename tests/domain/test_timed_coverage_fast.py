"""``classify_span_at`` counts and groups without visiting every slot; it must equal the per-slot reference.

The reference is the former body of ``classify_span_at``: ``timed_slot_states`` (the per-slot function, unchanged) and a
loop over its states. Equality is checked field by field over seeded random cases that put the clock and the newest
candle on and next to every threshold, and the errors of both are compared on single-offender inputs.
"""

import random
from collections.abc import Set as AbstractSet
from typing import Any

import pytest

from quasar_market_data.domain.timed_coverage import (
    ExpectationRule,
    GapRun,
    SlotState,
    TimedCoverage,
    classify_span_at,
    timed_slot_states,
)
from quasar_market_data.domain.timestamps import MAX_TIMESTAMP_MS, MIN_TIMESTAMP_MS

TF = 300_000
CASES = 4000


def reference(
    *,
    start: int,
    end: int,
    timeframe_ms: int,
    candles: AbstractSet[int],
    conflicts: AbstractSet[int],
    unavailable: AbstractSet[int],
    newest_open_time_ms: int,
    as_of_ms: int,
    rule: ExpectationRule,
) -> TimedCoverage:
    states = timed_slot_states(
        start=start,
        end=end,
        timeframe_ms=timeframe_ms,
        candles=candles,
        conflicts=conflicts,
        unavailable=unavailable,
        newest_open_time_ms=newest_open_time_ms,
        as_of_ms=as_of_ms,
        rule=rule,
    )
    counts: dict[SlotState, int] = dict.fromkeys(SlotState, 0)
    runs: list[GapRun] = []
    for open_time, state in states:
        counts[state] += 1
        if state is SlotState.PRESENT:
            continue
        if runs and runs[-1].state is state and runs[-1].end_ms == open_time:
            runs[-1] = GapRun(state, runs[-1].start_ms, open_time + timeframe_ms)
        else:
            runs.append(GapRun(state, open_time, open_time + timeframe_ms))
    return TimedCoverage(
        as_of_ms=as_of_ms,
        rule=rule,
        slots=(end - start) // timeframe_ms,
        present=counts[SlotState.PRESENT],
        conflicted=counts[SlotState.CONFLICTED],
        unavailable=counts[SlotState.UNAVAILABLE],
        missing=counts[SlotState.MISSING],
        not_yet_expected=counts[SlotState.NOT_YET_EXPECTED],
        due=counts[SlotState.DUE],
        stale=counts[SlotState.STALE],
        stored_ahead_of_as_of=newest_open_time_ms + timeframe_ms + rule.publication_delay_ms > as_of_ms,
        runs=tuple(runs),
    )


def _subset(rng: random.Random, slots: list[int], p: float) -> set[int]:
    return {t for t in slots if rng.random() < p}


def random_case(rng: random.Random) -> dict[str, Any]:
    timeframe_ms = rng.choice([TF, TF, 60_000, 3_600_000])
    n = rng.choice([1, 2, 3, 5, 8, 13, 40, 120, rng.randint(1, 400)])
    anchor = rng.choice(
        [
            rng.randint(1_700_000_000_000, 1_800_000_000_000),
            MIN_TIMESTAMP_MS + rng.randint(0, 10) * timeframe_ms,
            MAX_TIMESTAMP_MS - rng.randint(n + 1, n + 10) * timeframe_ms,
        ]
    )
    start = anchor - anchor % timeframe_ms
    if start < MIN_TIMESTAMP_MS:
        start += -(-(MIN_TIMESTAMP_MS - start) // timeframe_ms) * timeframe_ms
    end = start + n * timeframe_ms
    if end > MAX_TIMESTAMP_MS + timeframe_ms:
        start -= (end - MAX_TIMESTAMP_MS - timeframe_ms) // timeframe_ms * timeframe_ms + timeframe_ms
        end = start + n * timeframe_ms
    slots = list(range(start, end, timeframe_ms))

    where = rng.choice(["before", "inside", "inside", "after", "last", "first"])
    if where == "before":
        newest = start - rng.randint(1, 5) * timeframe_ms
        if newest < MIN_TIMESTAMP_MS:
            where = "inside"
    if where == "after":
        newest = end + rng.randint(0, 5) * timeframe_ms
        if newest > MAX_TIMESTAMP_MS:
            where = "inside"
    if where == "inside":
        newest = rng.choice(slots)
    elif where == "last":
        newest = slots[-1]
    elif where == "first":
        newest = slots[0]
    assert newest % timeframe_ms == 0
    below = [t for t in slots if t <= newest]
    candles = _subset(rng, below, rng.choice([0.0, 0.3, 0.9, 1.0]))
    if start <= newest < end:
        candles.add(newest)
    conflicts = _subset(rng, slots, rng.choice([0.0, 0.0, 0.05, 0.3]))
    unavailable = _subset(rng, slots, rng.choice([0.0, 0.0, 0.05, 0.3]))

    delay = rng.choice([0, 1, 15_000, timeframe_ms - 1, timeframe_ms, 5 * timeframe_ms, 10**9])
    lag = rng.choice([0, 1, 60_000, timeframe_ms, 3 * timeframe_ms, 10**9])
    # the clock on and next to a threshold of the plain slots, or anywhere
    reference_slot = rng.choice(slots + [newest, end])
    anchor_as_of = reference_slot + timeframe_ms + delay + rng.choice([0, lag, -lag, lag + 1, 1, -1, 2 * timeframe_ms])
    as_of = anchor_as_of + rng.choice([-1, 0, 1])
    if rng.random() < 0.1:
        as_of = rng.choice([MIN_TIMESTAMP_MS, MAX_TIMESTAMP_MS, start, end])
    as_of = min(max(as_of, MIN_TIMESTAMP_MS), MAX_TIMESTAMP_MS)
    return {
        "start": start,
        "end": end,
        "timeframe_ms": timeframe_ms,
        "candles": candles,
        "conflicts": conflicts,
        "unavailable": unavailable,
        "newest_open_time_ms": newest,
        "as_of_ms": as_of,
        "rule": ExpectationRule(delay, lag),
    }


def test_equals_the_per_slot_reference_over_random_cases() -> None:
    rng = random.Random(20261122)
    for case_number in range(CASES):
        case = random_case(rng)
        assert classify_span_at(**case) == reference(**case), f"case {case_number}: {case}"


def test_frozen_and_view_inputs_give_the_same_result() -> None:
    """``reconcile`` passes frozensets: the set arithmetic works on any ``collections.abc.Set``."""
    rng = random.Random(11)
    for _ in range(300):
        case = random_case(rng)
        frozen: dict[str, Any] = {k: frozenset(v) if isinstance(v, set) else v for k, v in case.items()}
        views: dict[str, Any] = {k: dict.fromkeys(v).keys() if isinstance(v, set) else v for k, v in case.items()}
        assert classify_span_at(**frozen) == reference(**case)
        assert classify_span_at(**views) == reference(**case)


def test_every_slot_recorded_and_no_slot_recorded() -> None:
    start, n = 1_792_643_400_000, 50
    slots = set(range(start, start + n * TF, TF))
    common: dict[str, Any] = {"start": start, "end": start + n * TF, "timeframe_ms": TF, "rule": ExpectationRule(0, 0)}
    newest = start + (n - 1) * TF
    for candles, conflicts, unavailable in ((slots, set(), set()), (set(), slots, set()), (set(), set(), slots)):
        case = {
            **common,
            "candles": candles,
            "conflicts": conflicts,
            "unavailable": unavailable,
            "newest_open_time_ms": newest if candles else start - TF,
            "as_of_ms": newest + 10 * TF,
        }
        assert classify_span_at(**case) == reference(**case)


def test_a_present_slot_between_two_runs_of_one_state_keeps_them_apart() -> None:
    start = 1_792_643_400_000
    case: dict[str, Any] = {
        "start": start,
        "end": start + 5 * TF,
        "timeframe_ms": TF,
        "candles": {start + 2 * TF, start + 4 * TF},
        "conflicts": set(),
        "unavailable": set(),
        "newest_open_time_ms": start + 4 * TF,
        "as_of_ms": start + 10 * TF,
        "rule": ExpectationRule(0, 0),
    }
    result = classify_span_at(**case)
    assert [(r.state, r.start_ms, r.end_ms) for r in result.runs] == [
        (SlotState.MISSING, start, start + 2 * TF),
        (SlotState.MISSING, start + 3 * TF, start + 4 * TF),
    ]
    assert result == reference(**case)


def test_the_inputs_are_not_modified() -> None:
    rng = random.Random(7)
    case = random_case(rng)
    before = {k: set(v) for k, v in case.items() if isinstance(v, set)}
    classify_span_at(**case)
    assert {k: v for k, v in case.items() if isinstance(v, set)} == before


def _valid() -> dict[str, Any]:
    start = 1_792_643_400_000
    return {
        "start": start,
        "end": start + 4 * TF,
        "timeframe_ms": TF,
        "candles": {start, start + TF},
        "conflicts": {start + 2 * TF},
        "unavailable": {start + 3 * TF},
        "newest_open_time_ms": start + TF,
        "as_of_ms": start + 10 * TF,
        "rule": ExpectationRule(15_000, 60_000),
    }


def _bad_inputs() -> dict[str, dict[str, Any]]:
    v = _valid()
    s = v["start"]
    return {
        "unaligned_start": {**v, "start": s + 1},
        "unaligned_end": {**v, "end": v["end"] + 1},
        "empty_span": {**v, "end": s},
        "reversed_span": {**v, "end": s - TF},
        "zero_timeframe": {**v, "timeframe_ms": 0},
        "negative_timeframe": {**v, "timeframe_ms": -TF},
        "float_timeframe": {**v, "timeframe_ms": float(TF)},
        "float_end": {**v, "end": float(v["end"])},
        "float_start": {**v, "start": float(s)},
        "float_as_of": {**v, "as_of_ms": float(v["as_of_ms"])},
        "as_of_out_of_range": {**v, "as_of_ms": MAX_TIMESTAMP_MS + 1},
        "end_above_the_maximum": {**v, "end": MAX_TIMESTAMP_MS + 2 * TF - (MAX_TIMESTAMP_MS % TF)},
        "unaligned_newest": {**v, "newest_open_time_ms": s + 1},
        "newest_inside_but_not_a_candle": {**v, "newest_open_time_ms": s + 2 * TF},
        "candle_newer_than_newest": {**v, "candles": {s, s + TF, s + 2 * TF}},
        "float_candle": {**v, "candles": {s, float(s + TF)}},
        "unaligned_conflict": {**v, "conflicts": {s + 5}},
        "conflict_outside": {**v, "conflicts": {s + 9 * TF}},
        "unaligned_unavailable": {**v, "unavailable": {s + 7}},
        "unavailable_outside": {**v, "unavailable": {s - TF}},
        "rule_is_not_a_rule": {**v, "rule": (15_000, 60_000)},
    }


@pytest.mark.parametrize("name", sorted(_bad_inputs()))
def test_an_input_the_per_slot_function_refuses_is_refused_the_same_way(name: str) -> None:
    case = _bad_inputs()[name]
    with pytest.raises((TypeError, ValueError)) as expected:
        reference(**case)
    with pytest.raises(type(expected.value)) as raised:
        classify_span_at(**case)
    assert str(raised.value) == str(expected.value)
