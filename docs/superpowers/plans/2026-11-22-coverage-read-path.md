# Coverage read path under concurrency — implementation plan

- **Date:** 2026-11-22.
- **Request (user, 2026-11-22):** "symbol overview trvá strašně dlouho, analyzuj proč a navrhni co s tím", then "udělej
  všechny kroky" (steps 1, 2 and 4 of the proposal; the batch endpoint, step 3, is **not** part of this plan).
- **Architectural impact:** none. No public contract, no response field, no schema, no migration, no configuration key,
  no accepted ADR changes. The Collector's `reconcile` calls the same domain function and gets the same results.

## Evidence (measured 2026-11-22, local database 730 MB, 522 symbols, 30-day window = 8 640 slots, collector stopped)

| Measurement | Result |
|---|---|
| `GET /v1/coverage`, one at a time | 5 ms |
| The same 522 symbols with 1 / 2 / 4 / 8 requests at once | 2.6 s / 2.9 s / 5.0 s / 26 s |
| In process, no HTTP, 200 symbols, 1 / 2 / 4 / 8 threads | 0.85 s / 1.0 s / 1.7 s / 9.3 s |
| Phases at 8 threads (160 symbols), mean per call | rows query **351 ms** (0.94 ms alone); open 0.5, verify 2.0, min/max 0.4 |
| `sys.setswitchinterval` 0.00005 to 0.05 | no effect |
| Rows read as one `group_concat` value instead of `fetchall()` | 8 threads: 0.19 s instead of 7.1 s |
| Real overview refresh (sentaris-ui `Overviewer`, 4 workers, 1 566 calls) | 9.6 s; with the SQL fix on a scratch copy 4.7 s |
| `cProfile` after the SQL fix | `timed_slot_states` + per-slot `SlotState(...)`: about 5 of 6 ms per call |

Cause 1: `conn.execute(...).fetchall()` of about 8 640 rows takes one `sqlite3_step` per row, and `sqlite3` releases and
re-takes the GIL around every step; with several threads each hand-off waits for another thread. Cause 2 (what remains
after cause 1): the domain functions walk all 8 640 slots in Python and build a `SlotState`/`OpenInterestSlotState` per
slot, although the answer is a handful of counts and runs.

## Scope

Step 1 — **the readers** (`src/quasar_market_data/api/`): a new module `stored_times.py` with one function
`read_time_set(conn, sql, params) -> set[int]` that runs a `SELECT group_concat([DISTINCT] <column>) ...` statement
(one `sqlite3_step`, one row) and returns the set of the integers in the text (`set()` for a `NULL`, which is what an
empty match gives). `group_concat` and not JSON: it needs no SQLite newer than the project's floor (3.37; the JSON
functions are built in from 3.38). The columns are `STRICT INTEGER`, so every value is an integer; a text that is not a
list of integers raises `ValueError` and the request ends as `500` (fail closed, same class as the domain's own `TypeError`
for a wrong member today). The five set reads of `coverage_reader.py` (candles, `DISTINCT` conflicts, unavailable) and
`open_interest_coverage_reader.py` (stored, `DISTINCT` conflicts) use it. The same predicates, the same bound parameters,
the same transaction; a window holds at most 10 000 slots, so the text is at most about 150 KB. Query plans are asserted
(test 5), not assumed.

Step 2 — **the domain** (`timed_coverage.py`, `open_interest_coverage.py`, `span_coverage.py`):
`classify_span_at` and `classify_open_interest_runs` stop iterating over every slot.

- The checks that `timed_slot_states` / `span_slot_states` / `open_interest_slot_states` make before their loop move into
  private functions that both the per-slot function and the new classifier call, **in exactly the current order**
  (candles: first the `timed_slot_states` checks, then the `span_slot_states` checks, so no `% timeframe_ms`, `range` or
  align-up runs before a `timeframe_ms <= 0` is rejected), so the exception types and messages are the same by
  construction. The per-slot functions keep their loops untouched (`indicator_results` uses `timed_slot_states`) and
  become the **reference** of the new tests.
- `classify_open_interest_span` (used by `open_interest_page`) returns `classify_open_interest_runs(...).coverage`: one
  production classifier for both OI endpoints, so INV-095 (the counts of the two endpoints agree) holds by construction
  again, and the per-slot `_count` loop is no longer on a production path (it stays as the oracle in the tests).
- Integer arithmetic only and **no new import** (`tests/test_domain_purity.py` freezes the allowed list): "the first grid
  slot at or after `x`" is `-(-x // step) * step`; no `math`, `bisect` or `itertools`.
- Counts of the stored slots come from set arithmetic (C speed): conflicted `= conflicts | (candles & unavailable)`,
  present `= candles - conflicted`, unavailable `= unavailable - candles - conflicts` (OI: conflicted `= conflicts`,
  present `= stored - conflicts`).
- Slots with no record ("plain": neither stored, conflicted nor unavailable) have a state that depends on the slot time
  only, and that function is piecewise constant. The plain slots are `[t for t in range(start, end, step) if t not in
  occupied]`, grouped into consecutive ranges; every range is cut at the thresholds (aligned up to the slot grid) and the
  state is evaluated **once per piece** with the same expression as the per-slot function (a private `_plain_state(t)`
  shared with it). Thresholds, candles: `newest + tf`, the first grid slot at or after `as_of - tf - delay + 1` and after `as_of - tf - delay - lag`;
  OI: the first grid slot at or after `as_of - expected_after + 1`, after `as_of - horizon`, `newest + step`, and after `as_of - expected_after - lag`.
- Runs: the non-present pieces (plain pieces plus single conflicted/unavailable slots) are sorted by start and merged
  when the state is equal and `previous.end == start`, which is the rule of the per-slot loop.

Step 4 — **measurement** before and after at 1/4/8 concurrent requests, and the sentaris-ui refresh against the new
code, with the collector stopped; with the collector running only if the user starts it (the agent does not start the
collector: it talks to the exchange and writes to the user's database). The numbers go into the PR description, not
into the repository.

Out of scope, reported as remaining risk: `/v1/candles`, `/v1/open-interest`, `/v1/indicators` and `/health/ingest` read
rows too (pages of at most 1 000 rows; `/health/ingest` once per refresh at 48 ms); the batch endpoint; keep-alive and
the concurrency of sentaris-ui (another repository).

## Tests (TDD, written first)

1. `tests/domain/test_timed_coverage_fast.py` and `tests/domain/test_open_interest_runs_fast.py`: the new classifier
   against the reference built from the per-slot function and the old counting/grouping loops (copied into the test as
   the oracle), over seeded random cases: window 1 to 400 slots, random candles/conflicts/unavailable (including a
   candle and an unavailable record on one slot, records after the newest, a conflict before the first candle, no
   records at all, every slot recorded), `newest` before, inside and after the window, `as_of` before the window, on and
   next to every threshold, inside and far after the window, `publication_delay`/`lag` of 0, 1 and large, OI
   `retrieval_horizon` of 0 and large, `expected_after` of 0 and larger than the window, windows at both timestamp
   limits. Equal `TimedCoverage` / `OpenInterestRunCoverage`, field by field (counts, runs, `conflicted_times`,
   `stored_ahead_of_as_of`).
2. Error equality: an input that makes the per-slot function raise makes the classifier raise the same exception type
   and message, on single-offender inputs (misaligned, outside the window, candle newer than `newest`, `newest` inside
   the window but not stored, float member, `end` above the maximum, empty window, `timeframe_ms <= 0`, bad rule).
   (With several offenders the message names the first one in set iteration order; those are `500`s either way.)
3. `tests/api/test_stored_times.py`: an empty match gives an empty set, `DISTINCT` works, values above 2^53 stay exact
   integers, a non-integer text (a non-STRICT scratch table holding a float) raises `ValueError`, and each fact read is
   one statement returning one row (`set_trace_callback`), so the per-row GIL hand-off cannot come back unnoticed.
4. Unchanged tests that must stay green and are named so: `tests/domain/test_timed_coverage.py`,
   `test_span_coverage.py`, `test_open_interest_runs.py`, `test_open_interest_coverage.py`, `test_reconcile.py`,
   `tests/collector/test_reconcile*.py` (the Collector's `reconcile.py` calls `classify_span_at`),
   `tests/domain/test_schedule.py::test_expected_slot_agrees_with_classify_span_at`,
   `tests/domain/test_freshness.py::test_agrees_with_classify_span_at_over_all_slots_after_newest`, the coverage reader
   and endpoint tests, and the full `make check`.
5. `tests/api/test_read_only.py`: add `GET /v1/open-interest/coverage` to `_exercise` (today only candle coverage is
   traced); a query-plan test of the five statements (`SEARCH ... USING PRIMARY KEY` / `COVERING INDEX
   candle_conflicts_slot` / `open_interest_conflicts_slot`, no `SCAN`, no temp B-tree), after
   `tests/api/test_health_reader.py:258`.
6. Counts of `/v1/open-interest/coverage` and `/v1/open-interest` still agree (INV-095), now with one classifier.

No wall-clock test in the default suite (it would be flaky, and a new pytest marker would be a configuration change);
the before/after timings are measured by hand and go into the PR description.

## Risks

- **Equal results are the whole risk.** Mitigation: the oracle tests above, plus a one-off comparison of the old and
  the new function over all 522 series of the real database (not committed; the result goes into the PR description).
- `group_concat` needs nothing beyond the SQLite floor (3.37); no compatibility change.
- Remaining cost after the change (measured by the plan review, 8 640 slots, one thread): validation loops about 0.6 ms,
  plain-slot scan 0.2 ms, set arithmetic 0.03 ms, against 2.2 ms before; the validation is the new floor and is kept
  (fail closed, same errors). It is reported, not hidden.
- A threshold derived wrongly gives a wrong run only near a boundary; the random cases are built to put slots on and
  next to every threshold.

## Plan review ruling (independent review, Opus, 2026-11-22)

Applied: integer align-up and no new import (purity test); `group_concat` instead of JSON (SQLite floor 3.37); one OI
production classifier (INV-095 by construction; INV-095 and INV-045 text and test lists updated); Collector tests named;
`_exercise` and query-plan tests; structural test instead of a wall-clock test; error-order and single-offender notes;
the realistic benefit stated. Not applied: a `bench-coverage` target and a smoke test (more scope than the request; the
numbers are measured by hand).

## Implementation review ruling (independent code review, Opus, 2026-11-22)

No blocker; an independent fuzz against the old code (42 000 cases: timeframes and periods from 1 ms to 1 day, windows at
both timestamp limits, `set`/`frozenset`/`dict.keys()` inputs, 22% invalid inputs) found no difference in counts, runs,
`conflicted_times`, `stored_ahead_of_as_of` or error type and message. Applied: INV-088 and INV-095 text; the clock rule
of a slot without a record is one private function (`_beyond_stored_state`, `_unrecorded_state`) used by the per-slot
function and the classifier, as this plan said; docstrings say "without classifying every slot" (the slots are still
scanned once for membership, about 0.2 ms); the 10 000-times test is renamed and no longer claims to count SQLite steps;
the query-plan tests assert SEARCH and no SCAN only (checked on SQLite 3.53.1); `frozenset` and `dict.keys()` inputs, other
open interest periods and cadences, and a no-mutation test were added. Left as is: `test_counts_equal_classify_open_interest_span_and_the_run_sums`
now compares one classifier with itself; the equivalence it used to check is carried by the `*_fast.py` tests.
