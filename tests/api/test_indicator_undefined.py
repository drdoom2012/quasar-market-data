"""Where an indicator is undefined (0/0), the adapter says so (follow-up F-20, plan CR-1).

TA-Lib renders those slots as exactly ``0.0``. ``undefined_function`` flags them so that the API serves
``reason: "undefined"`` instead of a zero that a consumer would read as a market statement. These tests observe the locked
build (ta-lib 0.8.2, C library 0.8.1): the detection relies on the raw ``0.0``, so an upgrade that changes it fails
``test_r5_constant_closes`` and the raw assertions here on purpose.
"""

import random
from collections.abc import Sequence

import numpy
import pytest
import talib

from quasar_market_data.api.indicator_engine import compute_function, undefined_function
from quasar_market_data.domain.indicator_series import SegmentPrices
from quasar_market_data.domain.indicators import IndicatorSpec
from tests.indicator_data import shaped_bars

MOVE = 100  # moving slots before a flat run


def _spec(name: str, **params: int) -> IndicatorSpec:
    return IndicatorSpec(name, tuple(params.items()))


def _flags(spec: IndicatorSpec, segment: SegmentPrices) -> list[bool]:
    flag = undefined_function(spec)
    assert flag is not None
    result = flag(segment)
    assert all(type(value) is bool for value in result)
    return list(result)


def _bars(highs: Sequence[float], lows: Sequence[float], closes: Sequence[float]) -> SegmentPrices:
    return SegmentPrices(tuple(highs), tuple(lows), tuple(closes))


def _closes_only(closes: Sequence[float]) -> SegmentPrices:
    return _bars(closes, closes, closes)


def _up_then_flat(flat: int) -> list[float]:
    """MOVE closes rising by 1, then ``flat`` closes equal to the last one."""
    return [float(100 + i) for i in range(MOVE)] + [float(100 + MOVE - 1)] * flat


def _flat_bars_after_move(flat: int) -> SegmentPrices:
    moving = _up_then_flat(0)
    return _bars(
        [c + 0.5 for c in moving] + [moving[-1]] * flat,
        [c - 0.5 for c in moving] + [moving[-1]] * flat,
        moving + [moving[-1]] * flat,
    )


@pytest.mark.parametrize("name", ["atr", "ema", "macd", "bbands"])
def test_indicators_without_an_undefined_case_have_no_flag_function(name: str) -> None:
    params = {"atr": {"period": 14}, "ema": {"period": 14}}.get(name)
    if params is None:
        params = {"macd": {"fast": 12, "slow": 26, "signal": 9}, "bbands": {"period": 20, "stddev": 2}}[name]
    assert undefined_function(_spec(name, **params)) is None


# --- rsi ---------------------------------------------------------------------------------------------------------------


def test_rsi_of_constant_closes_is_undefined_from_its_lookback_on() -> None:
    flags = _flags(_spec("rsi", period=14), _closes_only([42.5] * 300))
    assert flags[14:] == [True] * 286
    assert not any(flags[:14])  # NaN in the lookback: never flagged


def test_rsi_that_really_is_zero_or_a_hundred_is_not_undefined() -> None:
    spec = _spec("rsi", period=14)
    falling = _closes_only([1000.0 - i for i in range(300)])
    rising = _closes_only([1000.0 + i for i in range(300)])
    assert compute_function(spec)(falling)[0][-1] == 0.0  # a true zero: no gain at all
    assert compute_function(spec)(rising)[0][-1] == 100.0
    assert not any(_flags(spec, falling))
    assert not any(_flags(spec, rising))


def test_rsi_flat_run_after_a_move_is_undefined_only_when_anchored_inside_the_run() -> None:
    spec = _spec("rsi", period=2)
    closes = _up_then_flat(200)
    anchored_before = _flags(spec, _closes_only(closes))
    anchored_inside = _flags(spec, _closes_only(closes[MOVE + 10 :]))
    assert not any(anchored_before)  # the frozen ratio is a value
    assert anchored_inside[2:] == [True] * (len(anchored_inside) - 2)
    anchored_at_last_move = _flags(spec, _closes_only(closes[MOVE - 1 :]))  # every close of that range is equal
    assert all(anchored_at_last_move[2:])


def test_rsi_period_2_underflow_is_flagged_only_from_the_slot_where_both_averages_are_zero() -> None:
    """OBSERVED on the locked build: after a move and 1300 flat slots both averages are exactly 0 from index 1174.

    Before that index the averages underflow one after the other: RSI reads 0 (or 100) while the other average is
    still positive, which the detection cannot tell from a true 0 (plan CR-1, residual risk; period 2 only).
    """
    closes = _up_then_flat(1300)
    flags = _flags(_spec("rsi", period=2), _closes_only(closes))
    assert not any(flags[:1174])
    assert all(flags[1174:])


# --- adx ---------------------------------------------------------------------------------------------------------------


def test_adx_of_flat_bars_is_undefined_from_its_lookback_on() -> None:
    flags = _flags(_spec("adx", period=14), _bars([10.0] * 300, [10.0] * 300, [10.0] * 300))
    assert flags[27:] == [True] * 273
    assert not any(flags[:14])


def test_adx_with_a_range_but_no_directional_movement_is_undefined() -> None:
    """Constant high and low with varying closes: the true range is above 0, but +DI, -DI and ADX are all 0 (DX is 0/0)."""
    closes = [9.5 if i % 2 == 0 else 10.5 for i in range(300)]
    segment = _bars([11.0] * 300, [9.0] * 300, closes)
    spec = _spec("adx", period=14)
    raw = compute_function(spec)(segment)
    assert raw[0][-1] == raw[1][-1] == raw[2][-1] == 0.0
    high, low, close = (numpy.asarray(values) for values in (segment.high, segment.low, segment.close))
    assert talib.ATR(high, low, close, timeperiod=14)[-1] > 0.0
    assert all(_flags(spec, segment)[27:])


def test_adx_whose_first_bar_has_a_range_that_contains_the_later_flat_price_is_undefined() -> None:
    segment = _bars([60.0] + [50.0] * 299, [40.0] + [50.0] * 299, [55.0] + [50.0] * 299)
    spec = _spec("adx", period=14)
    raw = compute_function(spec)(segment)
    assert raw[0][-1] == raw[1][-1] == raw[2][-1] == 0.0
    assert all(_flags(spec, segment)[27:])


def test_adx_of_moving_bars_is_never_undefined() -> None:
    for shape in ("walk", "tiny_tr", "trend_reversal", "volatility_collapse"):
        assert not any(_flags(_spec("adx", period=14), shaped_bars(shape, 1000, 1))), shape


def test_adx_flat_run_after_a_move_is_undefined_only_when_anchored_inside_the_run() -> None:
    spec = _spec("adx", period=14)
    bars = shaped_bars("flat_after_move", 300, 1)  # moves up to slot 99, high = low = close from slot 100
    assert not any(_flags(spec, bars)[-1:])  # anchored before the run: the frozen values are values
    inside = SegmentPrices(bars.high[120:], bars.low[120:], bars.close[120:])
    assert all(_flags(spec, inside)[27:])


def test_adx_period_2_collapse_of_a_long_flat_run_is_flagged() -> None:
    """OBSERVED on the locked build: ATR(2) turns subnormal from index 1122 and the DI read 100 from there."""
    flags = _flags(_spec("adx", period=2), _flat_bars_after_move(1300))
    assert not any(flags[:1122])
    assert all(flags[1122:])


def _flat_then_walk(flat: int, total: int) -> SegmentPrices:
    """``flat`` equal bars from the anchor, then a seeded random walk with a range of 0.6 per bar."""
    rng = random.Random(1)
    close = 100.0
    closes = [close] * flat
    for _ in range(total - flat):
        close += rng.uniform(-1.0, 1.0)
        closes.append(close)
    highs = [value + (0.3 if i >= flat else 0.0) for i, value in enumerate(closes)]
    lows = [value - (0.3 if i >= flat else 0.0) for i, value in enumerate(closes)]
    return _bars(highs, lows, closes)


def test_adx_after_a_run_that_is_flat_from_the_anchor_is_withheld_until_its_warmup_has_passed() -> None:
    """Review of CR-1: TA-Lib feeds the 0/0 of the flat run into ADX's smoothing as DX = 0, so the ADX of the first
    slots after the run is built on fabricated terms (8.8 at a slot where a computation from the walk's own start has no
    ADX yet). The warm-up restarts at the first slot where +DI or -DI is not zero; ADX is withheld until it has passed."""
    spec = _spec("adx", period=14)
    segment = _flat_then_walk(flat=100, total=600)
    raw = compute_function(spec)(segment)
    first_defined = next(i for i in range(len(raw[1])) if raw[1][i] > 0.0 or raw[2][i] > 0.0)
    flags = _flags(spec, segment)
    warmup = spec.warmup_slots
    assert all(flags[27:first_defined])
    assert all(flags[first_defined : first_defined + warmup])
    assert not any(flags[first_defined + warmup :])
    # after the warm-up the value has converged to the computation that starts at the walk itself (observed: equal)
    walk = _bars(segment.high[100:], segment.low[100:], segment.close[100:])
    clean = compute_function(spec)(walk)
    assert raw[0][-1] == pytest.approx(clean[0][-1], rel=1e-6)


def test_adx_that_starts_with_movement_is_not_withheld_after_a_later_flat_run() -> None:
    """The restart applies only to a run that is flat from the anchor; the frozen values of a run that turned flat
    after a move are values (their DX is defined)."""
    spec = _spec("adx", period=14)
    bars = shaped_bars("flat_after_move", 300, 1)
    flags = _flags(spec, bars)
    assert not any(flags[27:])
