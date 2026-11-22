"""``classify_open_interest_runs`` counts and groups without visiting every slot; it must equal the per-slot reference.

The reference is the former body of ``classify_open_interest_runs``: ``open_interest_slot_states`` (the per-slot
function, unchanged) with its counting and grouping loops. ``classify_open_interest_span`` must return the same counts
(INV-095: one classifier behind both open interest endpoints).
"""

import random
from collections.abc import Set as AbstractSet
from typing import Any

import pytest

from quasar_market_data.domain.open_interest_coverage import (
    OpenInterestCoverage,
    OpenInterestRule,
    OpenInterestRun,
    OpenInterestRunCoverage,
    OpenInterestSlotState,
    classify_open_interest_runs,
    classify_open_interest_span,
    open_interest_slot_states,
)
from quasar_market_data.domain.timeframe import Timeframe
from quasar_market_data.domain.timestamps import MAX_TIMESTAMP_MS, MIN_TIMESTAMP_MS

P5 = Timeframe("5m")
STEP = 300_000
CASES = 4000
S = OpenInterestSlotState


def reference(
    *,
    start: int,
    end: int,
    stored: AbstractSet[int],
    conflicts: AbstractSet[int],
    newest_time_ms: int,
    as_of_ms: int,
    rule: OpenInterestRule,
) -> OpenInterestRunCoverage:
    states = open_interest_slot_states(
        start=start,
        end=end,
        stored=stored,
        conflicts=conflicts,
        newest_time_ms=newest_time_ms,
        as_of_ms=as_of_ms,
        rule=rule,
    )
    step = rule.period.milliseconds
    counts: dict[OpenInterestSlotState, int] = dict.fromkeys(OpenInterestSlotState, 0)
    conflicted_times: set[int] = set()
    runs: list[OpenInterestRun] = []
    for time_ms, state in states:
        counts[state] += 1
        if state is S.CONFLICTED:
            conflicted_times.add(time_ms)
        if state is S.PRESENT:
            continue
        if runs and runs[-1].state is state and runs[-1].end_ms == time_ms:
            runs[-1] = OpenInterestRun(state, runs[-1].start_ms, time_ms + step)
        else:
            runs.append(OpenInterestRun(state, time_ms, time_ms + step))
    coverage = OpenInterestCoverage(
        slots=(end - start) // step,
        present=counts[S.PRESENT],
        conflicted=counts[S.CONFLICTED],
        not_yet_expected=counts[S.NOT_YET_EXPECTED],
        no_longer_recoverable=counts[S.NO_LONGER_RECOVERABLE],
        due=counts[S.DUE],
        stale=counts[S.STALE],
        missing=counts[S.MISSING],
        conflicted_times=frozenset(conflicted_times),
    )
    return OpenInterestRunCoverage(coverage, tuple(runs))


def _subset(rng: random.Random, slots: list[int], p: float) -> set[int]:
    return {t for t in slots if rng.random() < p}


def random_case(rng: random.Random) -> dict[str, Any]:
    n = rng.choice([1, 2, 3, 5, 8, 13, 40, 120, rng.randint(1, 400)])
    anchor = rng.choice(
        [
            rng.randint(1_700_000_000_000, 1_800_000_000_000),
            MIN_TIMESTAMP_MS + rng.randint(0, 10) * STEP,
            MAX_TIMESTAMP_MS - rng.randint(n + 1, n + 10) * STEP,
        ]
    )
    start = anchor - anchor % STEP
    if start < MIN_TIMESTAMP_MS:
        start += -(-(MIN_TIMESTAMP_MS - start) // STEP) * STEP
    end = start + n * STEP
    if end > MAX_TIMESTAMP_MS + STEP:
        start -= (end - MAX_TIMESTAMP_MS - STEP) // STEP * STEP + STEP
        end = start + n * STEP
    slots = list(range(start, end, STEP))

    where = rng.choice(["before", "inside", "inside", "after", "last", "first"])
    if where == "before":
        newest = start - rng.randint(1, 5) * STEP
        if newest < MIN_TIMESTAMP_MS:
            where = "inside"
    if where == "after":
        newest = end + rng.randint(0, 5) * STEP
        if newest > MAX_TIMESTAMP_MS:
            where = "inside"
    if where == "inside":
        newest = rng.choice(slots)
    elif where == "last":
        newest = slots[-1]
    elif where == "first":
        newest = slots[0]
    assert newest % STEP == 0
    stored = _subset(rng, [t for t in slots if t <= newest], rng.choice([0.0, 0.3, 0.9, 1.0]))
    if start <= newest < end:
        stored.add(newest)
    conflicts = _subset(rng, slots, rng.choice([0.0, 0.0, 0.05, 0.3]))

    expected_after = rng.choice([0, 1, 200_000, 500_000, STEP, STEP + 1, 5 * STEP, 10**9])
    lag = rng.choice([0, 1, 60_000, STEP, 3 * STEP, 10**9])
    horizon = rng.choice([0, 1, STEP, 7 * STEP, 30 * 86_400_000, 10**12])
    reference_slot = rng.choice(slots + [newest, end])
    offset = rng.choice([0, lag, -lag, lag + 1, 1, -1, 2 * STEP, horizon, -horizon])
    as_of = reference_slot + expected_after + offset + rng.choice([-1, 0, 1])
    if rng.random() < 0.1:
        as_of = rng.choice([MIN_TIMESTAMP_MS, MAX_TIMESTAMP_MS, start, end])
    as_of = min(max(as_of, MIN_TIMESTAMP_MS), MAX_TIMESTAMP_MS)
    return {
        "start": start,
        "end": end,
        "stored": stored,
        "conflicts": conflicts,
        "newest_time_ms": newest,
        "as_of_ms": as_of,
        "rule": OpenInterestRule(1, expected_after, lag, P5, horizon),
    }


def test_equals_the_per_slot_reference_over_random_cases() -> None:
    rng = random.Random(20261122)
    for case_number in range(CASES):
        case = random_case(rng)
        expected = reference(**case)
        assert classify_open_interest_runs(**case) == expected, f"case {case_number}: {case}"
        assert classify_open_interest_span(**case) == expected.coverage, f"case {case_number}: {case}"


def test_frozen_and_view_inputs_give_the_same_result() -> None:
    rng = random.Random(11)
    for _ in range(300):
        case = random_case(rng)
        frozen: dict[str, Any] = {k: frozenset(v) if isinstance(v, set) else v for k, v in case.items()}
        views: dict[str, Any] = {k: dict.fromkeys(v).keys() if isinstance(v, set) else v for k, v in case.items()}
        assert classify_open_interest_runs(**frozen) == reference(**case)
        assert classify_open_interest_runs(**views) == reference(**case)


def test_the_inputs_are_not_modified() -> None:
    case = random_case(random.Random(7))
    before = {k: set(v) for k, v in case.items() if isinstance(v, set)}
    classify_open_interest_runs(**case)
    classify_open_interest_span(**case)
    assert {k: v for k, v in case.items() if isinstance(v, set)} == before


def test_the_period_and_the_cadence_do_not_change_the_result() -> None:
    """Other periods than 5m (the slot grid is the period's): equal to the reference."""
    rng = random.Random(23)
    for label in ("15m", "1h", "4h"):
        period = Timeframe(label)
        step = period.milliseconds
        for _ in range(300):
            start = 1_792_000_000_000 - 1_792_000_000_000 % step + rng.randint(0, 50) * step
            n = rng.randint(1, 60)
            slots = list(range(start, start + n * step, step))
            newest = rng.choice([start - step, rng.choice(slots), slots[-1] + step * rng.randint(0, 3)])
            stored = {t for t in slots if t <= newest and rng.random() < 0.6}
            if start <= newest < start + n * step:
                stored.add(newest)
            conflicts = {t for t in slots if rng.random() < 0.1}
            rule = OpenInterestRule(
                rng.randint(1, 12),
                rng.choice([0, 1, step, 3 * step + 7]),
                rng.choice([0, 60_000, step]),
                period,
                7 * step,
            )
            as_of = start + rng.randint(-2, n + 6) * step + rng.choice([-1, 0, 1, rule.expected_after_ms])
            case: dict[str, Any] = {
                "start": start,
                "end": start + n * step,
                "stored": stored,
                "conflicts": conflicts,
                "newest_time_ms": newest,
                "as_of_ms": as_of,
                "rule": rule,
            }
            assert classify_open_interest_runs(**case) == reference(**case)


def test_a_present_slot_between_two_runs_of_one_state_keeps_them_apart() -> None:
    start = 1_792_672_500_000
    case: dict[str, Any] = {
        "start": start,
        "end": start + 5 * STEP,
        "stored": {start + 2 * STEP, start + 4 * STEP},
        "conflicts": set(),
        "newest_time_ms": start + 4 * STEP,
        "as_of_ms": start + 20 * STEP,
        "rule": OpenInterestRule(1, 0, 0, P5),
    }
    result = classify_open_interest_runs(**case)
    assert [(r.state, r.start_ms, r.end_ms) for r in result.runs] == [
        (S.MISSING, start, start + 2 * STEP),
        (S.MISSING, start + 3 * STEP, start + 4 * STEP),
    ]
    assert result == reference(**case)


def test_a_conflict_on_a_stored_slot_is_conflicted_not_present() -> None:
    start = 1_792_672_500_000
    case: dict[str, Any] = {
        "start": start,
        "end": start + 3 * STEP,
        "stored": {start, start + STEP, start + 2 * STEP},
        "conflicts": {start + STEP},
        "newest_time_ms": start + 2 * STEP,
        "as_of_ms": start + 10 * STEP,
        "rule": OpenInterestRule(1, 0, 0, P5),
    }
    result = classify_open_interest_runs(**case)
    assert (result.coverage.present, result.coverage.conflicted) == (2, 1)
    assert result.coverage.conflicted_times == frozenset({start + STEP})
    assert result == reference(**case)


def _valid() -> dict[str, Any]:
    start = 1_792_672_500_000
    return {
        "start": start,
        "end": start + 4 * STEP,
        "stored": {start, start + STEP},
        "conflicts": {start + 2 * STEP},
        "newest_time_ms": start + STEP,
        "as_of_ms": start + 10 * STEP,
        "rule": OpenInterestRule(1, 500_000, 60_000, P5),
    }


def _bad_inputs() -> dict[str, dict[str, Any]]:
    v = _valid()
    s = v["start"]
    return {
        "unaligned_start": {**v, "start": s + 1},
        "unaligned_end": {**v, "end": v["end"] + 1},
        "empty_span": {**v, "end": s},
        "reversed_span": {**v, "end": s - STEP},
        "float_end": {**v, "end": float(v["end"])},
        "float_start": {**v, "start": float(s)},
        "float_as_of": {**v, "as_of_ms": float(v["as_of_ms"])},
        "as_of_out_of_range": {**v, "as_of_ms": MAX_TIMESTAMP_MS + 1},
        "end_above_the_maximum": {**v, "end": MAX_TIMESTAMP_MS + 2 * STEP - (MAX_TIMESTAMP_MS % STEP)},
        "unaligned_newest": {**v, "newest_time_ms": s + 1},
        "newest_inside_but_not_stored": {**v, "newest_time_ms": s + 2 * STEP},
        "stored_newer_than_newest": {**v, "stored": {s, s + STEP, s + 2 * STEP}},
        "float_stored": {**v, "stored": {s, float(s + STEP)}},
        "unaligned_conflict": {**v, "conflicts": {s + 5}},
        "conflict_outside": {**v, "conflicts": {s + 9 * STEP}},
        "unaligned_stored": {**v, "stored": {s + 7}, "newest_time_ms": s + STEP * 2},
        "stored_outside": {**v, "stored": {s - STEP}, "newest_time_ms": s},
        "rule_is_not_a_rule": {**v, "rule": (1, 500_000, 60_000, P5)},
    }


@pytest.mark.parametrize("name", sorted(_bad_inputs()))
def test_an_input_the_per_slot_function_refuses_is_refused_the_same_way(name: str) -> None:
    case = _bad_inputs()[name]
    with pytest.raises((TypeError, ValueError)) as expected:
        reference(**case)
    with pytest.raises(type(expected.value)) as raised:
        classify_open_interest_runs(**case)
    assert str(raised.value) == str(expected.value)
    with pytest.raises(type(expected.value)) as raised_span:
        classify_open_interest_span(**case)
    assert str(raised_span.value) == str(expected.value)
