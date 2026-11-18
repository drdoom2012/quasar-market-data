"""TA-Lib adapter: the only module that imports talib and numpy (design S18 section 5.6).

TA-Lib global state (unstable period, compatibility) is never touched; defaults apply.
"""

import sys
from collections.abc import Sequence

import numpy
import talib

from quasar_market_data.domain.indicator_series import Compute, SegmentPrices, Undefined
from quasar_market_data.domain.indicators import IndicatorSpec


def _floats(values: Sequence[float]) -> numpy.ndarray:
    return numpy.asarray(values, dtype=numpy.float64)


def _flags(mask: numpy.ndarray) -> list[bool]:
    return [bool(flag) for flag in mask]


def compute_function(spec: IndicatorSpec) -> Compute:
    """The float64 compute function of ``spec``; one output sequence per indicator output."""
    name = spec.name
    if name == "rsi":
        period = spec.param("period")

        def rsi(segment: SegmentPrices) -> Sequence[Sequence[float]]:
            return (talib.RSI(_floats(segment.close), timeperiod=period).tolist(),)

        return rsi
    if name == "ema":
        period = spec.param("period")

        def ema(segment: SegmentPrices) -> Sequence[Sequence[float]]:
            return (talib.EMA(_floats(segment.close), timeperiod=period).tolist(),)

        return ema
    if name == "macd":
        fast, slow, signal = spec.param("fast"), spec.param("slow"), spec.param("signal")

        def macd(segment: SegmentPrices) -> Sequence[Sequence[float]]:
            line, signal_line, histogram = talib.MACD(
                _floats(segment.close), fastperiod=fast, slowperiod=slow, signalperiod=signal
            )
            return (line.tolist(), signal_line.tolist(), histogram.tolist())

        return macd
    if name == "atr":
        period = spec.param("period")

        def atr(segment: SegmentPrices) -> Sequence[Sequence[float]]:
            result = talib.ATR(_floats(segment.high), _floats(segment.low), _floats(segment.close), timeperiod=period)
            return (result.tolist(),)

        return atr
    if name == "adx":
        period = spec.param("period")

        def adx(segment: SegmentPrices) -> Sequence[Sequence[float]]:
            high, low, close = _floats(segment.high), _floats(segment.low), _floats(segment.close)
            return (
                talib.ADX(high, low, close, timeperiod=period).tolist(),
                talib.PLUS_DI(high, low, close, timeperiod=period).tolist(),
                talib.MINUS_DI(high, low, close, timeperiod=period).tolist(),
            )

        return adx
    if name == "bbands":
        period, stddev = spec.param("period"), spec.param("stddev")

        def bbands(segment: SegmentPrices) -> Sequence[Sequence[float]]:
            # talib.MA_Type exists at runtime but is missing from the stubs.
            sma = talib.MA_Type.SMA  # type: ignore[attr-defined]
            upper, middle, lower = talib.BBANDS(
                _floats(segment.close), timeperiod=period, nbdevup=stddev, nbdevdn=stddev, matype=sma
            )
            return (upper.tolist(), middle.tolist(), lower.tolist())

        return bbands
    raise ValueError(f"no engine function for indicator {name!r}")


def undefined_function(spec: IndicatorSpec) -> Undefined | None:
    """Flags the slots where ``spec`` is undefined (0/0) although TA-Lib renders them as exactly ``0.0``; ``None`` if never.

    TA-Lib itself is the oracle, nothing is re-implemented. ``rsi``: the closes negated swap gains and losses exactly, so
    ``RSI(-close) = 100 * avg_loss / (avg_gain + avg_loss)``; both are 0 only when both averages are 0, whereas a true
    RSI of 0 has ``RSI(-close) == 100``. ``adx``: +DI and -DI both exactly 0 (no range, or a range without directional
    movement, since the anchor) leaves DX 0/0, so ADX, +DI and -DI of that slot are withheld together; a true range that is
    subnormal is flagged too (period 2 after a very long flat run, where the DI collapse to 100). Both rely on the raw
    ``0.0`` pinned by ``tests/api/test_indicator_engine.py::test_r5_constant_closes``. A flag can be true where the
    indicator is still NaN; the warm-up of every indicator is longer than its lookback, so ``evaluate`` never shows it.
    """
    name = spec.name
    if name == "rsi":
        period = spec.param("period")

        def rsi_undefined(segment: SegmentPrices) -> Sequence[bool]:
            closes = _floats(segment.close)
            positive = talib.RSI(closes, timeperiod=period) == 0.0
            if positive.any():
                positive = positive & (talib.RSI(-closes, timeperiod=period) == 0.0)
            return _flags(positive)

        return rsi_undefined
    if name == "adx":
        period = spec.param("period")
        warmup = spec.warmup_slots

        def adx_undefined(segment: SegmentPrices) -> Sequence[bool]:
            high, low, close = _floats(segment.high), _floats(segment.low), _floats(segment.close)
            plus_di = talib.PLUS_DI(high, low, close, timeperiod=period)
            no_direction = (plus_di == 0.0) & (talib.MINUS_DI(high, low, close, timeperiod=period) == 0.0)
            collapsed = talib.ATR(high, low, close, timeperiod=period) < sys.float_info.min
            flags = no_direction | collapsed
            # TA-Lib feeds the 0/0 of a run that is flat from the anchor into the smoothing of ADX as DX = 0, so ADX
            # stays built on those terms for a warm-up after the run. The warm-up restarts at the first slot where
            # +DI or -DI is not zero. A run that turned flat after a move is not leading: its DX is defined.
            first = int(numpy.argmax(~numpy.isnan(plus_di))) if not numpy.isnan(plus_di).all() else None
            if first is not None and flags[first]:
                defined = ~flags & ~numpy.isnan(plus_di)
                if defined.any():
                    restart = int(numpy.argmax(defined))
                    flags[restart : restart + warmup] = True
            return _flags(flags)

        return adx_undefined
    return None
