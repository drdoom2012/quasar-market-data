# ADR-0003 A-7: open interest for every configured symbol Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Collect open interest at cadence `c = 1` for all 522 configured symbols (budget rule `b − 25`, maximum 700, shipped 640, four requests in flight, `symbols = "all"`), and show a retired series as `frozen` in the symbol overview.

**Architecture:** The cadence is derived by one pure domain function used by the Collector and the API, so the rule change is one function and its constants. The request budget counts starts, so four slots only shorten a round. The overview tool judges a `null`-period symbol from the API's existing coverage answer: `200` is `frozen`, `unknown_series` is `not_collected`. No schema, contract or API change.

**Tech Stack:** Python, uv, pytest, ruff, mypy, import-linter, TOML configs, the overview tool (`tools/symbol_overview`, Python plus `page.html` / `detail.js`).

**Spec:** `docs/superpowers/specs/2026-11-17-adr-0003-a7-all-symbols-design.md` (approved 2026-11-17). Read it first; read ADR-0003 P-10 and the A-6 spec section 2.6 for the latency model. Revision 2 of this plan applies an independent review (report kept in the SDD workspace): tasks are re-cut so that **every task leaves the whole suite green**, because every `git commit` runs `make check`.

## Global Constraints

- `steady(b) = b − 25`; the backfill share is `b − round_cost(S, c)` and never below `b − steady(b) = 25`.
- `MIN_BUDGET_PER_5MIN = 100`, `MAX_BUDGET_PER_5MIN = 700`; shipped `budget_per_5min = 640` in both files.
- `R = RETRY_RESERVE = 50`, `MAX_CADENCE = 12`, `PACE_MS_PER_REQUEST = 600`, `round_offset_ms = 200000`, `publication_delay_ms = 15000` unchanged.
- `ROUND_IN_FLIGHT == MAX_IN_FLIGHT == 4` for open interest; funding's limiter keeps `MAX_IN_FLIGHT == 2`; `DEFAULT_BUDGET_PER_5MIN = 400` of `fetch-oi-once` is **not** changed (the spec excludes it).
- Both shipped files: `symbols = "all"`; the 200-symbol list and its D-3 comment are removed. The venue list (522) is unchanged.
- No schema change, no migration, no API or contract field change, no change to the candle path or funding rate. `docs/contracts/api-v1.md` is not edited (see Task 6).
- Never delete or rewrite stored rows. Fail closed: a failed overview call is never `not_collected` or `ok`.
- Exact values to pin: `c(522, 640) = 1`, `c(563, 640) = 1`, `c(564, 640) = 2`, `c(523, 600) = 1`, `c(524, 600) = 2`, `c(522, 400) = 2`; `largest(640) = 6756`, `largest(400) = 3876`, `largest(200) = 1476`, `largest(100) = 432`; backfill share at `(522, 640)` is 66; `pace_limit_ms(522) = 78600`, `pace_limit_ms(200) = 30000`.
- Commands are the project's: `make check` (lint, typecheck, imports, test), `uv run pytest <path>::<test>`, `make bench-oi-write`, `make bench-health-oi`. A task is done only when `make check` is green on its commit.
- Work on the branch `feat/oi-a7-all-symbols` in its worktree; one PR, squash-merged (PR title and body are the squash commit message).

## Review Focus

- `symbols = "all"` and the venue list growing past 563 at `b = 640`: the file is still accepted, the cadence becomes 2 and `rule.cadence` shows it (Task 3).
- The overview's coverage call for a `null`-period symbol fails (5xx, malformed body, transport error, deadline): the state is `unknown`, never `not_collected` or `ok` (Tasks 4 and 5).
- A symbol removed from the list a minute ago: `frozen` with an age of minutes, not a false `ok`; and the API's runs of a retired series (`due` / `stale` after the newest row) pass the validator, so a frozen series is not turned into `unknown` (Task 4, checked against the real API).
- The first start after A-7: 322 retired series catch up on the backfill share of 66, with 60 and with 2 016 missing slots each, while rounds never wait more than 5 s in the limiter (Task 2).
- The two in-flight constants drifting apart, or funding's changing with them (Task 2).

---

## Task 0: Branch and working tree (done by the controller)

- [ ] **Step 1:** Verify `git branch --show-current` is `feat/oi-a7-all-symbols` (the worktree already holds it) and the tree is clean apart from this plan and the spec. If `git diff tools/symbol_overview/refresh.py` is non-empty before Task 4 starts, that is somebody's uncommitted work: never stage it, stage only your own hunks by `git apply --cached` of your own patch, or stop and report.
- [ ] **Step 2:** Commit the spec and this plan: `git add docs/superpowers/specs/2026-11-17-adr-0003-a7-all-symbols-design.md docs/superpowers/plans/2026-11-17-adr-0003-a7-all-symbols.md` and `git commit -m "docs: ADR-0003 A-7 design and plan (open interest for every configured symbol)"`.

## Task 1: Budget rule, range, and every test that encodes the rule

**Files:**
- Modify: `src/quasar_market_data/domain/open_interest_cadence.py` (module docstring, `BACKFILL_FLOOR`, `MAX_BUDGET_PER_5MIN`, `steady_budget`)
- Test: `tests/domain/test_open_interest_cadence.py`, `tests/domain/test_open_interest_coverage.py`, `tests/api/test_open_interest_endpoint.py`, `tests/api/test_open_interest_rule.py`, `tests/collector/test_open_interest_task_rounds.py`, `tests/config/test_open_interest.py`

**Interfaces:**
- Produces: `BACKFILL_FLOOR: Final = 25`; `MAX_BUDGET_PER_5MIN: Final = 700`; `steady_budget(budget_per_5min: int) -> int` returning `budget − BACKFILL_FLOOR` for `100 ≤ b ≤ 700` (`ValueError` outside, `TypeError` for a non-int, as today). `open_interest_cadence`, `round_cost`, `largest_symbol_count`, `backfill_share` keep their signatures.

- [ ] **Step 1: Write the failing tests** in `tests/domain/test_open_interest_cadence.py`:
  - `test_constants`: `(MIN_BUDGET_PER_5MIN, MAX_BUDGET_PER_5MIN, MAX_CADENCE) == (100, 700, 12)`; `steady_budget(100) == 75`, `steady_budget(400) == 375`, `steady_budget(640) == 615`.
  - `test_steady_is_never_below_the_a6_rule_and_leaves_a_backfill_floor_of_25`: for every `b` in `100..700`: `steady_budget(b) == b - 25`, `steady_budget(b) >= b * 3 // 4`, `b - steady_budget(b) == 25`.
  - `test_cadence_fixed_points_of_a7` (parametrized `(symbols, budget, cadence, share)`): `(522, 640, 1, 66)`, `(563, 640, 1, None)`, `(564, 640, 2, None)`, `(523, 600, 1, None)`, `(524, 600, 2, None)`, `(249, 400, 1, 99)`, `(522, 400, 2, 87)`, `(200, 400, 1, 148)`.
  - `test_fixed_points` (existing): the row `(249, 400, 2, None)` is removed (now `c = 1`); the edge row `(2_976, 400, 12, 100)` becomes `(3_876, 400, 12, 25)` and `(6_756, 640, 12, 25)` is added; rows that change, recomputed by the file's independent `cost` oracle: `(522, 400)` → 2, share 87; `(600, 400)` → 2, 48; `(200, 200)` → 2, 48; `(522, 200)` → 5, 43; `(600, 200)` → 5, 28. `test_backfill_share_values`: `(600, 400)` → 48, `(600, 200)` → 28.
  - `test_largest_symbol_count`: its loop over `[(400, 2_976), (200, 1_176), (100, 432)]` is replaced by `[(640, 6_756), (400, 3_876), (200, 1_476), (100, 432)]`.
  - The exhaustive test runs `budget in range(MIN_BUDGET_PER_5MIN, MAX_BUDGET_PER_5MIN + 1)`; its closed form `n_at_12 = steady - 52 if steady >= 102 else (steady - 2) // 2` stays; add property (3b): `c <= a6_cadence(symbols, budget)`, where `a6_cadence` is the A-6 rule written in the test (`steady = b * 3 // 4`, same `cost`, and it returns `MAX_CADENCE + 1` for a count above the A-6 largest value, so the property holds for the counts that are now accepted). The existing `_legacy_cadence` check stays. `test_backfill_share_is_at_least_the_floor_of_25` gains budgets 640 and 700; `test_budget_out_of_range` uses `[99, 701, 0, -1]`.
  - Other tests that encode the rule and fail today with the new rule; fix their expected values with the new rule (recompute with an independent oracle, do not copy the implementation): `tests/domain/test_open_interest_coverage.py::test_the_rule_derives_cadence_and_expectation_from_the_collectors_functions` rows `(300, 400)` → `c = 1`, `expected_after_ms = 500 000`; `(600, 400)` → 2, 800 000; `(600, 200)` → 5, 1 700 000. `tests/api/test_open_interest_endpoint.py::test_the_rule_in_the_body_is_the_one_derived_from_the_file` rows `[200-300-4]` → `c = 3` and `[400-300-2]` → `c = 1` (an INV-090 evidence test). `tests/api/test_open_interest_rule.py::test_a_lower_budget_raises_the_cadence_for_the_same_universe`: pick a pair whose cadence still rises under the new rule. `tests/collector/test_open_interest_task_rounds.py::test_c3_every_symbol_is_asked_exactly_once_per_three_rounds`: use `(900, 400)` (`c = 3`, `n = 300`; `c = 2` would need cost 502 > 375); `test_no_five_minute_window_exceeds_the_round_cost_even_when_every_first_attempt_fails` parameters `[400-3]`, `[200-7]` become `[400-2]`, `[200-5]`. `tests/config/test_open_interest.py`: reject list `["99", "701", "0", "-1", "250.0", '"400"', "true"]`, accept list gains `"640"` and `"700"`; `test_the_cadence_limit_is_checked_and_names_the_computed_values` cases `(432, 100, True)`, `(433, 100, False)`, `(3876, 400, True)`, `(3877, 400, False)` and the error names 3 876; `test_the_collector_derives_the_adr_cadence_from_the_parsed_file` rows `[600-400-3]` → 2 and `[600-200-7]` → 5; `test_the_cadence_limit_uses_the_listed_count` uses a venue count above 3 876 at 400, for example 3 900 (an INV-087 evidence test).
- [ ] **Step 2:** `uv run pytest tests/domain tests/config tests/api tests/collector -q`; expect FAIL on the new and changed tests (old rule, old range).
- [ ] **Step 3:** In `open_interest_cadence.py` add `BACKFILL_FLOOR`, raise `MAX_BUDGET_PER_5MIN`, return `budget - BACKFILL_FLOOR` from `steady_budget`; update the module and function docstrings (`steady(b) = b − 25`). The exhaustive test is about 2.3 million integer pairs (a few seconds with the extra oracle); if it takes more than about 10 s, optimise the test loop, do not move it out of the default suite.
- [ ] **Step 4:** `uv run pytest tests -q -x --ignore=tests/live`; expect PASS for the whole suite (this task changes no slot count, so the latency tests stay as they are). Any other test that fails because it encodes the old rule is in scope: fix its expected value and name it in the report.
- [ ] **Step 5:** `git add` the changed files; `git commit -m "feat(domain): open interest steady budget b − 25, range up to 700 (ADR-0003 A-7)"`.

## Task 2: Four requests in flight and the 522-symbol latency simulation

**Files:**
- Modify: `src/quasar_market_data/domain/open_interest_cadence.py` (`ROUND_IN_FLIGHT`), `src/quasar_market_data/collector/binance_usdm_open_interest.py:66` (`MAX_IN_FLIGHT`) and its docstring, `docs/invariants.md` (INV-081 only)
- Test: `tests/domain/test_open_interest_cadence.py`, `tests/collector/test_binance_usdm_open_interest.py`, `tests/collector/test_open_interest_task_rounds.py`, `tests/collector/test_open_interest_task_catchup.py`, `tests/collector/test_open_interest_latency.py`, and the file with the b = 100 limiter tests (`test_b_100_never_exceeded_with_rounds_retries_time_and_backfill_competing`)

**Interfaces:**
- Produces: `ROUND_IN_FLIGHT == MAX_IN_FLIGHT == 4`; `pace_limit_ms(n) = ceil(n / 4) × 600`. Funding's `MAX_IN_FLIGHT` in `funding_rate_limiter.py` is untouched.
- Consumes: `make_rig`, `symbols_of`, `Rig` from `tests/collector/open_interest_task_fakes.py` (budget 640 on the rig; the task's semaphore follows `MAX_IN_FLIGHT`).

This task is one commit because with four slots the 200-symbol simulations, the adapter tests and the pacing tests all change together.

- [ ] **Step 1: Write the failing tests.**
  - Domain: `test_constants_of_the_shared_reserve` asserts `ROUND_IN_FLIGHT == 4`; the equality test `test_the_domain_in_flight_count_equals_the_collectors` stays; the `pace_limit_ms` parametrization is replaced by `(1, 600)`, `(5, 1_200)`, `(131, 19_800)`, `(200, 30_000)`, `(522, 78_600)` (the old `(3, 1_200)` row goes).
  - Adapter (`test_binance_usdm_open_interest.py`): `MAX_IN_FLIGHT == 4` at `:391`; `test_at_most_two_requests_are_in_flight_time_included` is renamed `test_at_most_four_requests_are_in_flight_time_included` (5 calls start, 4 are in flight, `:397` asserts `in_flight == 4`) and **INV-081 in `docs/invariants.md` is updated in this commit** (text "at most 4 requests in flight … a semaphore of 4", new evidence name); `test_a_call_that_waited_for_an_in_flight_slot_sends_nothing_after_a_429_or_418[429|418]` re-derived for four slots. `tests/collector/test_funding_rate_limiter.py:66` (`MAX_IN_FLIGHT == 2`) stays green and unchanged.
  - Rounds: `test_a_round_reaches_four_requests_in_flight_and_never_more` in `test_open_interest_task_rounds.py` replaces the `max_active <= 2` assertion at `:118`; the fake only overlaps calls when `rig.source.round_delay_ms` (for example 480) or `hold` is set, so set it, with at least 8 symbols, and assert `max_active == 4`.
  - Limiter: `test_b_640_never_exceeded_with_four_slots_rounds_retries_time_and_backfill_competing` beside the b = 100 test: at `b = 640` with four slots and rounds, retries, time and backfill all competing (fake clock) no 300 s window holds more than 640 starts; it is added to INV-081's evidence.
  - Pacing (`test_open_interest_task_catchup.py`): `PACE_LIMIT_200_MS` becomes `30_000`; re-derive `test_a_slow_previous_round_is_counted_in_full`, `test_the_round_line_reports_its_span_and_pace`, `test_the_round_line_judges_the_pace_with_the_gates_limit[60000-ok]` (now the gate's limit is 30 000) and `test_a_slow_round_does_not_propagate`. New `test_backfill_of_322_retired_series_does_not_delay_the_round` (parametrized by missing slots 60 and 2 016): backfill saturated at share 66, previous round on schedule and on pace: a round's starts wait at most 5 s in the limiter and the backfill starts at most 66 pages per 5 minutes; a late or slow previous round (span above `pace_limit_ms(522) = 78 600`) starts no page.
  - Latency (`test_open_interest_latency.py`): `SYMBOLS = symbols_of(522)`, `b = 640`, four slots, `ROUND_DELAY_MS = 480` kept (per request), module docstring updated (S = 522, b = 640, slots, the late-path window). Expected values from the model (list scheduling of 522 sorted requests on four slots, last symbol at `p = 131 × 0.48 = 62.88 s`; readable = stamp + 2 s):
    - ideal path readable by `e + 265 s` (model `e + 264.88 s`); late path readable by `e + 565 s` (model `e + 564.88 s`), both below `e + 600 s`; `LATE_PUBLICATION_S = 300` stays, and the late window's lower bound is above `e + 263 s` (the last symbol's request starts at `e + 262.4 s`);
    - fast failures (`f ≈ 0.5 s`) move the late path: `F = 60` gives `e + 565.18 s`, `F = 521` gives `e + 567.48 s`, so their bound is `e + 568 s`, below 600; the parametrization `[60, 200]` becomes `[60, 522]` where "all fail" is the symbol count;
    - slow failures (`f = 10 s`) on the late path: `F = 14` met (`e + 598.16 s`), `F = 15` missed (`e + 600.56 s`);
    - deadline edge: `F = 93` slow failures met (the last symbol's first attempt ends 284.24 s after the wake), `F = 94` missed (286.56 s);
    - late start: 35 s met (`e + 599.88 s`), 36 s missed (`e + 600.88 s`);
    - the remaining A-6 lines (reserve exhausted, server-time failure, `429`, limiter contention) recomputed for `n = 522`; the saturated-backfill test's hard-coded `> 400` becomes `> 640`.
    If a bound cannot hold, stop and report to the user (it changes the design); never widen a bound to make a test pass.
- [ ] **Step 2:** `uv run pytest tests/domain tests/collector -q`; expect FAIL where the numbers differ.
- [ ] **Step 3:** Set both constants to 4; update the comment above `ROUND_IN_FLIGHT`, the `pace_limit_ms` docstring and the adapter docstring (`binance_usdm_open_interest.py:14-19`) wherever they say two; update INV-081.
- [ ] **Step 4:** `uv run pytest tests -q -x --ignore=tests/live`; expect PASS (including `tests/test_invariant_register.py`).
- [ ] **Step 5:** Commit: `feat(collector): four open interest requests in flight, latency at 522 symbols (ADR-0003 A-7)`.

## Task 3: Configuration validation and the shipped files

**Files:**
- Modify: `config/quasar.toml`, `config/quasar.compose.toml` (`[open_interest]`)
- Test: `tests/config/test_open_interest.py`, `tests/config/test_compose_config.py::test_shipped_open_interest_list`, the INV-090 agreement test (`tests/api/test_open_interest_endpoint.py::test_the_rule_in_the_body_is_the_one_derived_from_the_file`)

- [ ] **Step 1: Write the failing tests:**
  - `test_cadence_follows_the_symbol_count_at_the_shipped_budget` in `test_open_interest.py`: at `b = 640` the counts 522 and 563 give `open_interest_cadence == 1`, 564 gives 2 and is still accepted (Review Focus 1); at `b = 600` the count 524 is accepted with `c = 2`.
  - `test_the_shipped_files_switch_open_interest_on` (`test_open_interest.py:167-173`): expects `OpenInterestSettings(True, "5m", 15_000, 200_000, 640, 7, tuple(settings.venues[0].symbols))`, not `tuple(listed)`.
  - Rename `test_shipped_open_interest_list` to `test_shipped_open_interest_covers_every_venue_symbol`: for both files `raw["open_interest"]["symbols"] == "all"`, `settings.open_interest.symbols == tuple(settings.venues[0].symbols)` (if the order differs from the file's, compare as sets and the count), `len(...) == 522`, `budget_per_5min == 640`, `open_interest_cadence(522, 640) == 1`, and both files have the same venue list.
  - The INV-090 agreement test also runs at `budget_per_5min = 640` with `S = 522`: Collector and API derive the same `c` and `expected_after_ms`.
- [ ] **Step 2:** `uv run pytest tests/config tests/api -q`; expect FAIL.
- [ ] **Step 3:** In both files set `budget_per_5min = 640          # 100..700 request starts per 300 s (history and server time together)` and replace the symbol array and its D-3 comment with `symbols = "all"                # every venue symbol of this file; or a non-empty list (ADR-0003 A-6, A-7)`. `config/settings.py` needs no change (the range comes from the domain constant).
- [ ] **Step 4:** `uv run pytest tests -q -x --ignore=tests/live`; expect PASS (other tests that read the shipped files, such as `tests/deploy`, `tests/config/test_load.py`, `tests/collector/test_cli_run.py`, `tests/api/test_cli_serve.py`, are in scope if they fail).
- [ ] **Step 5:** Commit: `feat(config): open interest budget 640 and symbols "all" in both shipped files (ADR-0003 A-7)`.

## Task 4: Overview state `frozen` — the dashboard

**Files:**
- Modify: `tools/symbol_overview/judge.py`, `tools/symbol_overview/refresh.py`, `tools/symbol_overview/page.html`
- Test: `tests/tools/symbol_overview/test_oi_judge.py`, `test_oi_refresh.py`, `test_oi_page.py`, `test_page_dashboard.py`, `test_funding_page.py`, `test_page_ux.py`, `test_oi_against_real_api.py`

**Interfaces:**
- Produces: `judge_open_interest_frozen(coverage: OiCoverage) -> OiReport` in `judge.py` (state `"frozen"`, one reason `Reason("frozen", 0, 0)`, `newest_time_ms` and `as_of_ms` from the coverage, no strip); `OI_STATE_ORDER == ("no_data", "unknown", "stale", "conflict", "holes", "behind", "frozen", "ok", "not_collected")`; the open interest summary gains the key `frozen`.
- Consumes: `open_interest_path`, `open_interest_coverage_result`, `OiCoverage` (existing).

- [ ] **Step 1: Write the failing tests:**
  - `test_oi_judge.py::test_a_frozen_symbol_has_its_own_state_and_the_summary_counts_it` (summary `frozen == 1`, `total` is the sum of all keys, candle `summary` keys unchanged); the `OI_STATE_ORDER` assertion at `:241` becomes the new tuple (two keys differ from the candle order).
  - `test_oi_refresh.py`: replace `test_an_explicit_null_period_is_not_collected_and_gets_no_open_interest_call` with `test_a_null_period_symbol_is_asked_and_a_200_answer_makes_it_frozen`, `test_a_null_period_symbol_with_unknown_series_is_not_collected`, `test_a_null_period_symbol_whose_call_fails_is_unknown_never_not_collected_or_ok` (parametrized: 5xx, malformed body, transport error), and change `test_a_not_collected_symbol_is_not_counted_as_not_asked_after_the_deadline` so a `null` symbol not reached before the deadline is `unknown` and counted as not asked. An absent `open_interest_period` key stays "asked and judged as before".
  - `test_oi_page.py` / `test_page_dashboard.py`: `frozen` ranks after `behind` and before `unverified` (`RANK_ORDER`), has level `warn`, is counted, is not `fine`, its reason text reads "not collected any more; stored history ends at <time>, <age> ago" (a symbol removed a minute ago shows an age of minutes), `stateText('frozen')` is `"frozen"`; `not_collected` tests unchanged; a candle or funding part that reports `frozen` is `unrecognised` (fails closed). `test_funding_page.py::test_the_funding_tiles_keep_their_own_key_list_and_the_others_keep_theirs` (`:264`) expects `RANK_ORDER` to include `frozen`; `test_page_ux.py::test_every_state_has_a_loudness_and_only_ok_is_ok` stays green with `LEVELS.frozen = "warn"`.
  - `test_oi_against_real_api.py::test_a_symbol_the_api_does_not_collect_is_not_collected_and_never_asked` (`:182-207`) is rewritten: the seeded null-period symbols with stored rows are asked and `frozen`, a symbol with no row is `not_collected`, the summary counts them; add the case of a retired series whose runs after the newest row are `due` / `stale`: it must be `frozen`, not `unknown` (the validator's position checks accept it).
- [ ] **Step 2:** `uv run pytest tests/tools/symbol_overview -q`; expect FAIL.
- [ ] **Step 3:** `refresh.py` `one()`: for `instrument.open_interest_not_collected` apply the deadline check and the coverage call like any symbol; map the outcome: `OiCoverage` → `judge_open_interest_frozen`; `Invalid("api_error", "unknown_series")` → `judge_open_interest_not_collected()`; any other `Invalid` → `judge_open_interest`. `judge.py`: add the function and the state order. `page.html`: state text, reason text, `RANK_ORDER`, `OI_ORDER`, `LEVELS`, the `.s-frozen` colour (as `.s-behind`); `fine()` and the `counted` filter need no change.
- [ ] **Step 4:** `uv run pytest tests -q -x --ignore=tests/live`; expect PASS.
- [ ] **Step 5:** Commit: `feat(overview): frozen state for a series that is no longer collected (ADR-0003 A-7)`.

## Task 5: Overview state `frozen` — the symbol detail

**Files:**
- Modify: `tools/symbol_overview/detail_refresh.py` (`_open_interest`, `:259-286`), `tools/symbol_overview/detail.py` (next to `part_not_collected`, `:116`), `tools/symbol_overview/detail.js` (`:34`, `:191`, `:476`), `tools/symbol_overview/detail_validate.py` if it checks part shapes
- Test: `tests/tools/symbol_overview/test_detail_refresh.py`, `test_detail_page.py`

**Interfaces:**
- Produces: `part_frozen(newest_time_ms: int, as_of_ms: int) -> dict[str, object]` returning `{"status": "frozen", "code": "", "detail": "", "newest_ms": <int>, "as_of_ms": <int>}`.
- Consumes: `part_not_collected`, `part_error`, `open_interest_path`, `open_interest_coverage_result`, `open_interest_window` and `window_for` (`tools/symbol_overview/window.py`).

The detail reads row pages over its own window; the coverage validator accepts only the overview's 8 640-slot window (`WINDOW_SLOTS`), so the coverage call for a `null`-period symbol must use **the overview window**, `open_interest_window(window_for(as_of_ms))` with `as_of_ms` of the health the detail already holds, and the `Health` and `OiHealth` objects (thread the candle `Health` through to `_open_interest` if it lacks it).

- [ ] **Step 1: Write the failing tests:** `test_detail_refresh.py`: replace `test_an_explicit_null_period_is_not_collected_and_makes_no_open_interest_call` with three: a `null` period with coverage `200` over the overview window gives `part_frozen(newest, as_of)` (one request, the window has 8 640 slots); `unknown_series` gives the `not_collected` part; a failing call (5xx, malformed body, transport error) gives `part_error`, never `not_collected`. `test_detail_page.py`: beside `test_open_interest_that_is_not_collected_says_so_in_the_cards_the_pane_and_the_quality_row` add the same for `frozen`: the card line "not collected any more; stored history ends at <time>, <age> ago", `paneModel` returns `{"draw": False, "text": <that sentence>}`, the quality row state is `frozen`, `stateText('frozen') == "frozen"`.
- [ ] **Step 2:** Run both files; expect FAIL.
- [ ] **Step 3:** In `_open_interest`, for a `null`-period instrument make one coverage call as described above and map the outcome as in Task 4; add `part_frozen`; `detail.js` gets `DETAIL_TEXT.frozen` and the branch beside `notCollected`; a frozen part draws nothing, like every part that is not `ok`.
- [ ] **Step 4:** `uv run pytest tests -q -x --ignore=tests/live`; expect PASS.
- [ ] **Step 5:** Commit: `feat(overview): frozen open interest in the symbol detail (ADR-0003 A-7)`.

## Task 6: Documents

**Files:**
- Modify: `docs/adr/0003-open-interest.md`, `docs/invariants.md`, `README.md` (`:96`, `:106`, `:113` and the `symbols` paragraph), `docs/reference.md:125`
- Create: `docs/requests/2026-11-17-open-interest-all-symbols-notice.md` (a short notice to Sentaris Engine that every configured symbol is at `c = 1`, with the late-path figure of the spec's 2.5, marked estimated until the soak E-8)
- Test: `uv run pytest tests/test_invariant_register.py -q`

- [ ] **Step 1:** ADR-0003: P-10 (the formula `steady(b) = b − 25`, allowed `100 ≤ b ≤ 700`, four slots, the allocation and capacity tables recomputed from the spec's 2.1, planned latency with `p`), P-12 and P-13 figures and the validation range, O-2 and O-5 (shipped 640, 36 % left), the test-table rows that quote `100..400` or old `c` values, and a new **Amendment A-7** entry in the revision history in the format of A-6 (trigger, user decisions of 2026-11-17, items, unchanged list). Release notes: the Collector and the API are deployed and rolled back **together** (both derive `c` from the same file and must use the same rule); the new build goes before the new file; a rollback file must keep a symbol count where the A-6 and A-7 rules give the same `c` (for example the A-6 200-symbol list at 400, `c = 1` under both). The first-start catch-up estimate is a function of the deployment time: about 25 minutes while each series' hole is under 500 slots (41 hours), up to 5 pages per series (about 2 hours) at `backfill_days = 7`; beyond 7 days the oldest slots are unrecoverable. A line that the soak is evidence **E-8** and E-7 is the open A-6 soak.
- [ ] **Step 2:** `docs/invariants.md`: extend INV-087 and INV-090 (new range, formula, 640); add INV-152 (`steady(b) = b − 25`, the backfill share is at least 25, the new `c` is never above A-6's; evidence `tests/domain/test_open_interest_cadence.py::test_steady_is_never_below_the_a6_rule_and_leaves_a_backfill_floor_of_25`), INV-153 (the domain and the adapter agree on four slots; evidence `tests/domain/test_open_interest_cadence.py::test_the_domain_in_flight_count_equals_the_collectors`), INV-154 (a `null`-period series whose coverage answers `200` is `frozen`, `unknown_series` is `not_collected`, any failure is never `ok` or `not_collected`; evidence `tests/tools/symbol_overview/test_oi_refresh.py::test_a_null_period_symbol_is_asked_and_a_200_answer_makes_it_frozen` and `…::test_a_null_period_symbol_whose_call_fails_is_unknown_never_not_collected_or_ok`), each ENFORCED with exactly those function names. INV-081 was updated in Task 2; INV-151's formula stays.
- [ ] **Step 3:** README: the operational requirement becomes "nothing else on the IP may call `/futures/data/*` more than 360 times per 5 minutes" (budget 640, 64 % of 1 000); the `[open_interest]` example shows `640`, `100..700` and `symbols = "all"`; `:113` (the stale cadence examples) becomes `c = 1` up to 323 symbols at 400, 300 symbols give 1, 600 give 2 at 400 and 5 at 200. `docs/reference.md:125`: range 100..700 and the largest symbol counts 432 at 100, 1 476 at 200, 3 876 at 400, 6 756 at 640, 7 476 at 700.
- [ ] **Step 4:** Do **not** edit `docs/contracts/api-v1.md`: its line 749 ("the shipped subset of 200 symbols, `c = 1`") is now stale wording, but a contract document is not changed without the user's approval; list it in the final report.
- [ ] **Step 5:** `uv run pytest tests/test_invariant_register.py tests/test_domain_purity.py -q`; expect PASS. Commit: `docs: ADR-0003 A-7 (budget b − 25, 640, four slots, all symbols, frozen)`.

## Task 7: Gate and report

- [ ] **Step 1:** `make check`; expect lint, typecheck, imports and the whole suite green. Report the actual output; never claim a check that did not run.
- [ ] **Step 2:** `make bench-oi-write` and `make bench-health-oi`; record the numbers and say what they measure (the first writes open interest transactions, it does not model rounds or slots; the second reads `/health/ingest` over 600 series).
- [ ] **Step 3:** Self-review against the spec: 2.1 and 2.2: Tasks 1 and 3; 2.3 and 2.5: Task 2; 2.4: Task 3; 2.6: Tasks 2 and 6; 2.7: Tasks 4 and 5; 2.8: Task 6; tests and invariants: Tasks 1 to 6.
- [ ] **Step 4:** Report what changed, what was verified, the remaining risks (Binance behaviour at 640 and four slots is unmeasured; the soak E-8 after deployment; the stale wording in `docs/contracts/api-v1.md:749`), and that no tag or deployment was made. The user restarts the Collector and the API together; the new build goes first, then the new files (the old build refuses a budget above 400).
