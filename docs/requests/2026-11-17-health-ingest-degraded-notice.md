# Notice: `GET /health/ingest` gets the candle status `degraded` and the field `conflicted_series`

- **To:** Sentaris Engine
- **From:** Quasar Market Data
- **Date:** 2026-11-17
- **Status:** approved and implemented (contract api-v1 decision CR-6), **not yet released**. We will send a separate notice when it is.

## What changes

- The candle `status` of `GET /health/ingest` has a new value, `degraded`, between `no_series` and `behind`. It is set when
  a stored candle series has a conflict (a re-delivered candle that differs from the stored one) whose slot is inside the
  last 24 hours, or when a configured instrument has no row at all (`universe.missing_count > 0`).
- A new field `conflicted_series` (after `stale`, before `behind`) counts the stored series with such a conflict. It has the
  same name and meaning as in the `open_interest` and `funding_rate` objects.
- Every other field, count and list keeps its meaning. `due`, `stale` and `behind[]` stay complete when the status is
  `degraded`; the status hides `behind` only.

## What a consumer must do

- `status == "current"` is stricter now: a database with a candle conflict, or with a configured symbol that has no row,
  is no longer `current`. Treat an unknown `status` as not healthy.
- Alert on freshness with `stale > 0`, not on `status`: `degraded` hides `behind`.
- Open interest `never_stored` does not degrade the open interest status (unchanged).

## What `degraded` can mean for operations

- A configured symbol the exchange does not serve, or an API and a Collector reading different configuration files, keep the
  status `degraded` for good: fix or remove the symbol (the hash both processes print at start shows a mismatch).
- After a deployment or a newly added symbol the status is `degraded` until that symbol's first write; a fresh empty
  database is `no_series`, then `degraded` until every configured series has a row.
- A conflict is never resolved; only the 24 hour window ends the `degraded` it caused.
