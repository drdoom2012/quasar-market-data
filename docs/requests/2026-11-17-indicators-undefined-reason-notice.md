# Notice: `GET /v1/indicators` gets the point reason `undefined`

- **To:** Sentaris Engine
- **From:** Quasar Market Data
- **Date:** 2026-11-17
- **Status:** approved and implemented (contract api-v1 decision CR-1, follow-up F-20), **not yet released**. We will send a separate notice when it is.

## What changes

- A point of `GET /v1/indicators` where the indicator is mathematically undefined (0/0) now has `values: null` and
  `reason: "undefined"`. Before, it read `"0"` (in rare collapses `"100"` for the DI).
- This affects `rsi` (average gain and average loss both zero: every close from the computation start to the slot is
  equal) and `adx`, `plus_di`, `minus_di` (+DI and -DI both zero, or a zero or subnormal true range; all three outputs of the point
  are withheld together, and also for the warm-up after a run that is flat from the computation start). `atr`, `ema`, `macd` and `bbands` are unchanged.
- It does not say the market is flat. A request with an earlier `start` can still give a number for the same slot (the
  frozen value of an earlier move); that is the warm-up approximation of contract 6.3.6.

## What a consumer must do

- Treat `reason: "undefined"` as "no value", like `warmup`. The `reason` list is open within `/v1` (contract section 1,
  Compatibility): a consumer treats a `reason` it does not know as "no value".
- Do not read the old `"0"` of RSI as oversold. It never was a market statement.

## Residual limit

For RSI with `period` 2 or 3 only, after a move and a very long run of equal closes (about 1050 or 1790 slots, 3.6 or 6.2
days of `5m`) the value can be an arbitrary number before it becomes `undefined` (period 2) or ends at `50` (period 3);
this is not detected.
