import random
from collections.abc import Callable

import pytest

from quasar_market_data.collector.binance_usdm_open_interest import MAX_IN_FLIGHT
from quasar_market_data.domain.open_interest_cadence import (
    BACKFILL_FLOOR,
    MAX_BUDGET_PER_5MIN,
    MAX_CADENCE,
    MIN_BUDGET_PER_5MIN,
    RETRY_RESERVE,
    ROUND_IN_FLIGHT,
    CadenceError,
    backfill_share,
    largest_symbol_count,
    open_interest_cadence,
    pace_limit_ms,
    retry_reserve,
    round_cost,
    steady_budget,
    symbols_for_round,
)
from quasar_market_data.domain.timeframe import Timeframe
from tests.typing_helpers import untyped

T = 1_793_620_800_000  # (T // 300_000) % 3 == 0 and % 5 == 0
P5 = Timeframe("5m")
FIVE_MIN = 300_000


def test_constants() -> None:
    assert (MIN_BUDGET_PER_5MIN, MAX_BUDGET_PER_5MIN, MAX_CADENCE) == (100, 700, 12)
    assert BACKFILL_FLOOR == 25
    assert steady_budget(100) == 75
    assert steady_budget(400) == 375
    assert steady_budget(640) == 615


def test_steady_is_never_below_the_a6_rule_and_leaves_a_backfill_floor_of_25() -> None:
    for budget in range(MIN_BUDGET_PER_5MIN, MAX_BUDGET_PER_5MIN + 1):
        assert steady_budget(budget) == budget - 25
        assert steady_budget(budget) >= budget * 3 // 4
        assert budget - steady_budget(budget) == 25


def test_constants_of_the_shared_reserve() -> None:
    assert RETRY_RESERVE == 50
    assert ROUND_IN_FLIGHT == 4


def test_the_domain_in_flight_count_equals_the_collectors() -> None:
    # The domain must not import the collector; this pins that the two constants cannot drift apart.
    assert MAX_IN_FLIGHT == ROUND_IN_FLIGHT


@pytest.mark.parametrize(
    ("symbols", "budget", "expected", "share"),
    [
        (10, 100, 1, None),
        (36, 100, 1, None),
        (37, 100, 2, None),
        (432, 100, 12, None),
        (200, 400, 1, 148),
        (248, 400, 1, None),
        (522, 400, 2, 87),
        (600, 400, 2, 48),
        (200, 200, 2, 48),
        (522, 200, 5, 43),
        (600, 200, 5, 28),
        (200, 100, 6, 30),
        (3_876, 400, 12, 25),
        (6_756, 640, 12, 25),
    ],
)
def test_fixed_points(symbols: int, budget: int, expected: int, share: int | None) -> None:
    assert open_interest_cadence(symbols, budget) == expected
    if share is not None:
        assert backfill_share(symbols, budget) == share


@pytest.mark.parametrize(
    ("symbols", "budget", "expected", "share"),
    [
        (522, 640, 1, 66),
        (563, 640, 1, None),
        (564, 640, 2, None),
        (523, 600, 1, None),
        (524, 600, 2, None),
        (249, 400, 1, 99),
        (522, 400, 2, 87),
        (200, 400, 1, 148),
    ],
)
def test_cadence_fixed_points_of_a7(symbols: int, budget: int, expected: int, share: int | None) -> None:
    assert open_interest_cadence(symbols, budget) == expected
    if share is not None:
        assert backfill_share(symbols, budget) == share


def test_433_symbols_at_100_are_refused() -> None:
    with pytest.raises(CadenceError):
        open_interest_cadence(433, 100)


def test_largest_symbol_count() -> None:
    assert largest_symbol_count(640) == 6_756
    assert largest_symbol_count(400) == 3_876
    assert largest_symbol_count(200) == 1_476
    assert largest_symbol_count(100) == 432
    for budget, largest in [(640, 6_756), (400, 3_876), (200, 1_476), (100, 432)]:
        open_interest_cadence(largest, budget)
        with pytest.raises(CadenceError, match=str(largest)):
            open_interest_cadence(largest + 1, budget)


@pytest.mark.parametrize(("round_size", "expected"), [(1, 1), (49, 49), (50, 50), (51, 50), (200, 50)])
def test_retry_reserve(round_size: int, expected: int) -> None:
    assert retry_reserve(round_size) == expected


@pytest.mark.parametrize("round_size", [0, -1])
def test_retry_reserve_refuses_an_empty_round(round_size: int) -> None:
    with pytest.raises(ValueError):
        retry_reserve(round_size)


@pytest.mark.parametrize("round_size", [True, 1.0, "1"])
def test_retry_reserve_refuses_a_wrong_type(round_size: object) -> None:
    with pytest.raises(TypeError):
        retry_reserve(untyped(round_size))


@pytest.mark.parametrize(
    ("round_size", "expected"), [(1, 600), (5, 1_200), (131, 19_800), (200, 30_000), (522, 78_600)]
)
def test_pace_limit(round_size: int, expected: int) -> None:
    assert pace_limit_ms(round_size) == expected


@pytest.mark.parametrize("round_size", [0, -1])
def test_pace_limit_refuses_an_empty_round(round_size: int) -> None:
    with pytest.raises(ValueError):
        pace_limit_ms(round_size)


def test_pace_limit_refuses_a_wrong_type() -> None:
    with pytest.raises(TypeError):
        pace_limit_ms(untyped(True))


def test_round_cost_is_requests_reserve_and_time_calls() -> None:
    assert round_cost(200, 1) == 200 + 50 + 2
    assert round_cost(40, 1) == 40 + 40 + 2
    assert round_cost(522, 3) == 174 + 50 + 2


def _legacy_cadence(symbols: int, budget: int) -> int:
    """The per-symbol reserve of ADR-0003 P-10 before A-6, kept here as the oracle: ``2 * ceil(S / c) + 2``."""
    steady = budget * 3 // 4
    for c in range(1, MAX_CADENCE + 1):
        if 2 * -(-symbols // c) + 2 <= steady:
            return c
    return MAX_CADENCE + 1


def _a6_cadence(symbols: int, budget: int, cost: Callable[[int, int], int], floor: int = 1) -> int:
    """The A-6 rule written out: ``steady = floor(3b / 4)``; ``MAX_CADENCE + 1`` where A-6 refused the count.

    ``floor`` is a cadence the caller knows is not above the result, from the previous (smaller) symbol count of the
    same budget: the A-6 cadence is non-decreasing in the symbol count, so the search may start there. It only saves
    work; ``floor=1`` is the plain rule.
    """
    steady = budget * 3 // 4
    for c in range(floor, MAX_CADENCE + 1):
        if cost(symbols, c) <= steady:
            return c
    return MAX_CADENCE + 1


def test_every_budget_and_symbol_count() -> None:
    """Spec section 5, properties (1) to (6), for every integer budget and every symbol count up to largest + 1."""

    def cost(symbols: int, c: int) -> int:
        """The round cost of ADR-0003 P-10 (A-6) written out, an oracle independent of ``round_cost``."""
        n = -(-symbols // c)
        return n + min(50, n) + 2

    refused = MAX_CADENCE + 1
    previous_budget: list[int] = []
    for budget in range(MIN_BUDGET_PER_5MIN, MAX_BUDGET_PER_5MIN + 1):
        steady = steady_budget(budget)
        largest = largest_symbol_count(budget)
        # the closed form of the spec, written independently of the implementation
        n_at_12 = steady - 52 if steady >= 102 else (steady - 2) // 2
        assert largest == MAX_CADENCE * n_at_12
        current: list[int] = []
        last_c = 1
        a6_c = 1
        for symbols in range(1, largest + 2):
            try:
                c = open_interest_cadence(symbols, budget)
            except CadenceError:
                c = refused
            current.append(c)
            # (2) 1 <= c <= 12 and refused exactly above the closed form
            assert (c == refused) == (symbols > largest)
            if c == refused:
                # nothing up to 12 fits
                assert cost(symbols, MAX_CADENCE) > steady
                continue
            assert 1 <= c <= MAX_CADENCE
            # (1) c fits and is minimal
            assert cost(symbols, c) <= steady
            assert c == 1 or cost(symbols, c - 1) > steady
            # (3) never above the legacy cadence
            assert c <= _legacy_cadence(symbols, budget)
            # (3b) never above the A-6 cadence (steady = floor(3b / 4)); A-7 only lowers c or accepts more symbols
            a6_c = _a6_cadence(symbols, budget, cost, floor=a6_c)
            assert c <= a6_c
            # (4) the backfill keeps at least b - steady(b) = 25; (5) round cost plus share is b
            share = backfill_share(symbols, budget)
            assert share >= budget - steady >= 25
            assert cost(symbols, c) + share == budget
            # (6) non-decreasing in S
            assert c >= last_c
            last_c = c
            # (6) non-increasing in b: the previous (smaller) budget needed at least this cadence
            if symbols <= len(previous_budget):
                assert c <= previous_budget[symbols - 1]
        previous_budget = current


@pytest.mark.parametrize("budget", [100, 101, 199, 200, 300, 399, 400, 640, 700])
def test_backfill_share_is_at_least_the_floor_of_25(budget: int) -> None:
    for symbols in range(1, largest_symbol_count(budget) + 1):
        assert backfill_share(symbols, budget) >= budget - steady_budget(budget)
    with pytest.raises(CadenceError):
        open_interest_cadence(largest_symbol_count(budget) + 1, budget)


@pytest.mark.parametrize(
    ("symbols", "budget", "expected"), [(10, 400, 378), (600, 400, 48), (10, 100, 78), (600, 200, 28)]
)
def test_backfill_share_values(symbols: int, budget: int, expected: int) -> None:
    assert backfill_share(symbols, budget) == expected


@pytest.mark.parametrize("budget", [99, 701, 0, -1])
def test_budget_out_of_range(budget: int) -> None:
    with pytest.raises(ValueError):
        steady_budget(budget)
    with pytest.raises(ValueError):
        open_interest_cadence(10, budget)


@pytest.mark.parametrize("budget", [250.0, "400", True])
def test_budget_wrong_type(budget: object) -> None:
    with pytest.raises(TypeError):
        open_interest_cadence(10, untyped(budget))


def test_symbol_count_checks() -> None:
    with pytest.raises(ValueError) as error:
        open_interest_cadence(0, 400)
    assert type(error.value) is not CadenceError
    with pytest.raises(TypeError):
        open_interest_cadence(untyped(True), 400)


def test_every_symbol_once_per_cadence_rounds() -> None:
    symbols = [f"S{i:04d}/USDT:USDT" for i in range(600)]
    rounds = [symbols_for_round(symbols, T + k * FIVE_MIN, 5, P5) for k in range(5)]
    assert [len(r) for r in rounds] == [120] * 5
    flat = [s for r in rounds for s in r]
    assert sorted(flat) == sorted(symbols)


def test_round_sizes_and_order() -> None:
    symbols = [f"{letter}/USDT:USDT" for letter in "ABCDEFG"]
    rounds = [symbols_for_round(symbols, T + k * FIVE_MIN, 3, P5) for k in range(3)]
    assert [len(r) for r in rounds] == [3, 2, 2]
    assert rounds[0] == (symbols[0], symbols[3], symbols[6])
    assert symbols_for_round(symbols, T + 3 * FIVE_MIN, 3, P5) == rounds[0]


def test_assignment_ignores_input_order() -> None:
    symbols = [f"S{i:02d}/USDT:USDT" for i in range(20)]
    shuffled = symbols[:]
    random.Random(7).shuffle(shuffled)
    for k in range(4):
        assert symbols_for_round(shuffled, T + k * FIVE_MIN, 4, P5) == symbols_for_round(
            symbols, T + k * FIVE_MIN, 4, P5
        )


def test_empty_symbols() -> None:
    assert symbols_for_round([], T, 1, P5) == ()


def test_round_argument_checks() -> None:
    good = ["A/USDT:USDT", "B/USDT:USDT"]
    for args in [
        (good, T + 1, 1),
        (["A/USDT:USDT", "A/USDT:USDT"], T, 1),
        (good, T, 0),
        (good, T, 13),
        (["A/USDT:USDT", ""], T, 1),
    ]:
        with pytest.raises(ValueError):
            symbols_for_round(args[0], args[1], args[2], P5)
    with pytest.raises(TypeError):
        symbols_for_round(good, T, untyped(True), P5)
    with pytest.raises(TypeError):
        symbols_for_round(untyped(["A/USDT:USDT", 1]), T, 1, P5)
