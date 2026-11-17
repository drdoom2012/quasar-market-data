# ADR-0003 Amendment A-7: open interest for every configured symbol at `c = 1`

- **Status:** approved by the user on 2026-11-17, with one addition requested by the user: the overview state `frozen`
  (2.7, D-7). The implementation plan follows.
- **Date:** 2026-11-17.
- **Trigger:** the user's request of 2026-11-17: open interest **and** funding rate for all symbols, for all
  calculations. Found while investigating why `BREV/USDT:USDT` showed no open interest on the overview page.
- **User decisions so far (2026-11-17):** nothing else on the Collector's IP calls `/futures/data/*`; the chosen way
  is option B (raise the budget share) and **both** timing steps, B1 (budget rule) and B2 (four requests in flight).
- **Affects:** ADR-0003 P-10 (`steady(b)`, the allocation table, planned latency, in-flight slots), P-12 (backfill
  share figures), P-13 (budget range, the shipped `symbols` value), O-2 and O-5, P-15 (tests), the revision history
  (A-7); `docs/invariants.md`; README (the operational requirement, the `[open_interest]` example);
  `docs/reference.md` (the budget range); both shipped configuration files; `domain/open_interest_cadence.py` and the
  open interest adapter's `MAX_IN_FLIGHT`; the symbol overview tool (`tools/symbol_overview`, 2.7).
- **Does not affect:** the schema (no migration), the row identity, eligibility, slot states, `readable_by_ms`, the
  endpoints and their fields, the candle path, funding rate (its own budget, limiter and two slots), `ExtensionPause`,
  `R = 50`, `round_offset_ms`, `publication_delay_ms`, `fetch-oi-once`.

## 1. Why

1. **Funding rate already covers all 522 symbols** (`/health/ingest` `funding_rate`: 522 current). Only open
   interest is limited: since A-6 it is collected for 200 symbols, chosen once by 24 h quote volume (D-3 of A-6).
2. **A fixed list goes out of date.** Measured 2026-11-17 from the local database (24 h `turnover` of the stored
   candles): `BREV/USDT:USDT` is **#14** by volume and not in the list; 16 symbols of today's top 200 are not in it
   and 16 listed ones are outside it. The 322 unlisted series have been frozen since about 10:35 UTC (overview shows
   "not collected", `/health/ingest` `open_interest.status` stays `behind` with 322 stale series).
3. **Why not simply `symbols = "all"`.** With 522 symbols at `b = 400` the cadence is `c = 3` today (each symbol asked
   every 15 minutes, planned latency 800 s to 1 100 s); it would also lift the 200 symbols that work now to the same
   cadence. A-6 closed this on purpose, because a consumer (Sentaris Engine `ocb`) tolerates at most 600 s.
4. **What `c = 1` needs for 522.** One round costs `n + min(50, n) + 2 = 574` request starts per 5 minutes.
   Today only `floor(3b / 4)` of the budget is available to rounds, which needs `b ≥ 766` (77 % of the documented
   1 000) and the range stops at 400. If the backfill gets only what the rounds leave (never less than 25), `b ≥ 599`.
5. **The round's own duration matters** (A-6 spec, section 1, point 3). A row published *after* its symbol's request
   is stored by the next round, at `e + 500 s + p + 2 s`, with `p` the symbol's position in the round. At 522 symbols
   and two requests in flight `p` is about 88 s at the rate measured today (200 symbols in 34 s, `request_ok_p50`
   323 ms) and 124 s at the A-6 estimate: `e + 590 s` to `e + 626 s`, on or past the consumer's 600 s. Four requests
   in flight halve `p`.

## 2. Proposal

### 2.1 Budget rule (P-10): `steady(b) = b − 25`

`steady(b) = floor(3b / 4)` becomes `steady(b) = b − 25`. Everything else in P-10 stays: `n = ceil(S / c)`,
`reserve(n) = min(50, n)`, `round_cost = n + reserve(n) + 2`, `c` the smallest with `round_cost ≤ steady(b)`,
`c ≤ 12`. The backfill share is still `b − round_cost` and is **at least `b − steady(b) = 25`**, the same floor as
today. Rounds pre-empt the backfill as today.

`b − 25 ≥ floor(3b / 4)` for every `b ≥ 100`, so the new `c` is never above the old one (the A-6 property "never
worse" holds again) and every configuration accepted today stays accepted.

| `b` | `steady` old → new | largest `S` old → new | `c(522)` old → new | `c = 1` up to `S` old → new |
|---|---|---|---|---|
| 100 | 75 → 75 | 432 → 432 | refused → refused | 36 → 36 |
| 200 | 150 → 175 | 1 176 → 1 476 | 6 → 5 | 98 → 123 |
| 400 | 300 → 375 | 2 976 → 3 876 | 3 → 2 | 248 → 323 |
| 600 | 450 → 575 | 4 776 → 6 276 | 2 → 1 | 398 → 523 |
| **640** | 480 → **615** | 5 136 → 6 756 | 2 → **1** | 428 → **563** |
| 700 | 525 → 675 | 5 676 → 7 476 | 2 → 1 | 473 → 623 |

(Computed from the formulas; the tests re-derive the table.)

### 2.2 Budget range and shipped value

`MAX_BUDGET_PER_5MIN` 400 → **700**; the minimum stays 100. The shipped files set `budget_per_5min = 640`: `c = 1`
for 522 symbols with room for 41 more (up to 563), a backfill share of 66 per 5 minutes at 522, and **64 %** of the
documented 1 000 used, 36 % left. 600 would fit only 523 symbols. 700 leaves 30 %. The README requirement changes from
"nothing else on the IP may call `/futures/data/*` more than 600 times per 5 minutes" to **360**. The user confirmed that
nothing else calls it.

### 2.3 Four requests in flight (P-10 slots)

`MAX_IN_FLIGHT` of the open interest adapter and `ROUND_IN_FLIGHT` of the domain go from 2 to **4** (the existing test
that pins them equal stays). The budget counts request **starts**, so four slots do not change the 640 per 5 minutes;
they shorten the round. Funding keeps its own limiter and its two slots. `PACE_MS_PER_REQUEST` stays 600 ms, so
`pace_limit_ms(n) = ceil(n / 4) × 600 ms`: 78.6 s at 522 and 30 s at 200 (was 60 s).

### 2.4 Shipped `symbols`

Both files set `symbols = "all"` and lose the 200-symbol list and its D-3 comment. `"all"` means the venue symbols
written in the same file (522), so nothing is derived at run time and `S` is the file's count. A symbol added to the
venue list later raises `S`; at 640 the cadence stays 1 up to 563 and then becomes 2, **visibly** in `rule.cadence`.
This supersedes A-6 D-3 (the 200-symbol subset); the key `symbols` and the list syntax stay.

### 2.5 Planned latency at `S = 522`, `b = 640`

`p` is the symbol's position in the round. Measured today (A-6 code, `c = 1`, 200 symbols, two slots): span 33–34 s,
`request_ok_p50` 323 ms, `p99` 615 ms. Estimated by linear extrapolation, **not measured at four slots**:

| Slots | `p` at the measured rate (5.9 symbols/s per two slots) | `p` at the A-6 estimate (4.2/s) | Ideal path `e + 200 s + p + 2 s` | Late path `e + 500 s + p + 2 s` |
|---|---|---|---|---|
| 2 | 88 s | 124 s | e + 290 s / e + 326 s | e + 590 s / **e + 626 s** |
| **4** | **44 s** | **63 s** (`131 × 0.48 s = 62.88 s`) | **e + 246 s / e + 265 s** | **e + 546 s / e + 565 s** |

With four slots the late path stays 35 to 54 s inside 600 s (estimate `e + 546 s` to `e + 565 s`; simulated on the
fake clock `e + 564.88 s`, 35 s inside). The A-6 failure table (fast failures, slow failures of 10 s,
reserve exhausted, late start, `429`, write wait) is recomputed for `n = 522` and four slots; thresholds that move
are pinned by pairs of tests as in A-6. By the A-6 model `p ≈ ((n − F) × 0.48 s + F × f) / slots`, slow failures of
`f = 10 s` give `p' ≈ 63 s + F × 2.4 s` at four slots, so the late path holds (`p' ≤ 98 s`) while `F ≤ 14`
(estimate; A-6 at 200 symbols and two slots: `F ≤ 10`).

Health side effect, as in A-6: `expected_after_ms + lag_threshold_ms = 560 s`. A late-path row readable at
`e + 565 s` (simulated `e + 564.88 s`) shows its series as `stale` in `/health/ingest` for a few seconds. That is a correct reading of the rule
and `lag_threshold_ms` (shared with candles) is not changed.

### 2.6 What happens at the first start

The 322 series retired by A-6 are asked again. Each has a hole of hours (one 500-row page), and the backfill share is
66 per 5 minutes, so about 322 pages take roughly 25 minutes (estimate, valid while each hole is under 500 slots, that
is under about 41 hours; later each series needs up to 5 pages at `backfill_days = 7`, up to about 2 hours, and beyond
7 days the oldest slots stay unrecoverable). The 25 minutes hold only for a start at a round's wake; after a typical
start, between a wake and that round's deadline, the first idle windows start no page and the catch-up takes about
50 minutes (correction of the final review, ADR-0003 A-7 item 7). Until then `open_interest.status` is
`behind`; afterwards the outer object and `collected` agree (all 522 current). Data is never deleted or rewritten.

### 2.7 Overview state `frozen` (symbol overview tool)

**Why.** Since A-6 the overview judges a symbol whose `open_interest_period` is `null` as `not_collected` without
asking the API, so it cannot tell "never collected" from "stopped being collected hours ago, history still stored".
On 2026-11-17 322 series were frozen for about 4.5 hours and the page showed them as fine (`not_collected` counts as
`ok`, ranks last and is left out of the counts). The API already tells the difference: for such a symbol
`GET /v1/open-interest/coverage` answers `200` with `series.newest_time_ms` (A-6, "Symbols that leave the list"),
and for a series with no stored row it answers `unknown_series`.

**Rule.** For an instrument with an explicit `null` period the overview asks the coverage endpoint, as for any other
symbol, over the overview's window (the one the coverage validator accepts; in the symbol detail too, although the
detail reads its rows over its own window):

- `200`: the state is **`frozen`**, with the newest stored row (`series.newest_time_ms`) and its age at the API's
  `as_of_ms`;
- `unknown_series`: `not_collected`, as today (nothing was ever stored);
- any other answer or failure: the existing failure states (`unknown` and the others), never `not_collected`, so the
  tool fails closed.

An absent key (an API older than A-6) is unchanged: asked and judged as before. The API, its contract and its fields
do not change.

**Presentation (my call, D-7).** `frozen` is its own state and its own key `frozen` in the open interest summary
(`total` stays the sum of all keys). It uses the warning level of `behind`, ranks after `behind` and before
`unverified`, and is counted like any collected state. Its one reason reads "not collected any more; stored history
ends at <time>, <age> ago". In the symbol detail the open interest part shows that sentence and draws nothing, as
every part that is not `ok` does. A symbol that is `not_collected` stays as it is today.

**Cost.** One more coverage request per symbol with a `null` period per refresh (322 today, none after A-7 with
`"all"` until a symbol leaves the list), inside the tool's existing concurrency and deadline rules; a symbol not asked
before the deadline is `unknown`, as for the other symbols.

### 2.8 Rollback

Configuration only: `budget_per_5min = 400` and a `symbols` list (for example the A-6 list), then restart both
processes. The A-7 build accepts it; an A-6 build also accepts it. A file with `budget_per_5min` above 400 stops an
A-6 build at start with exit code 2 (fail closed), so **the new build is deployed before the new file**. The
Collector and the API derive `c` from the same file and must run the same build: they are deployed and rolled back
together, and a rollback file keeps a symbol count at which the A-6 and A-7 rules give the same `c` (the A-6
200-symbol list at 400 does: `c = 1` under both). With `"all"` (522) at 400 the rules differ (3 and 2), so an old
Collector with a new API would disagree about `expected_after_ms`.

## 3. Goals, non-goals, anti-goals

- **Goals:** open interest is collected for all configured symbols at `c = 1`; the same function derives `c` in the
  Collector and the API; no row is ever asked more than the budget allows; the latency of the late path stays
  inside 600 s in an ideal run.
- **Non-goals:** raising the funding rate budget (it is not limited); a higher share than 64 %; changing the CCXT
  request timeout (A-6 D-6 stands); dynamic or volume-based symbol selection; a schema or contract change.
- **Anti-goals:** a build that starts with a budget that cannot be honoured; silently longer cadence for symbols that
  worked at `c = 1`; any change to what a stored row means.

## 4. Approaches considered

| | Change | Result | Verdict |
|---|---|---|---|
| A | `symbols = "all"` at `b = 400`, no code change | `c = 3` under today's rule (`c = 2` under 2.1): up to 13 to 18 min, breaks `ocb` for every symbol | rejected |
| B1 | 2.1 and 2.2 (budget only) | `c = 1`; late path `e + 590 s` to `e + 626 s` | **chosen, with B2** |
| B2 | B1 plus four slots (2.3) | late path `e + 546 s` to `e + 565 s` | **chosen** (the user asked for both) |
| C | keep 200 symbols, swap the 16 that changed | no code change; the list ages again | rejected by the user's request for all symbols |

## 5. Decisions

| ID | Question | Decision |
|---|---|---|
| D-1 | Budget share | **approved by the user (2026-11-17):** option B; nothing else uses the IP |
| D-2 | Timing steps | **approved by the user:** B1 and B2 together |
| D-3 | `steady(b)` | my call: `b − 25` (the backfill floor of 25 stays) |
| D-4 | Range and shipped value | my call: maximum 700, shipped 640 (`c = 1` up to 563 symbols, 64 %) |
| D-5 | Slots | my call: four, for the open interest adapter only |
| D-6 | `symbols` | my call: `"all"` in both files; `R = 50`, `round_offset_ms`, `PACE_MS_PER_REQUEST` unchanged |
| D-7 | `frozen` in the overview | **requested by the user (2026-11-17)**; the rule of 2.7 follows from the API as it is; level, rank and wording are my call |

## 6. Tests and invariants

- **Cadence, fixed points:** the table of 2.1 (`c(522, 640) = 1`, `c(563, 640) = 1`, `c(564, 640) = 2`,
  `c(523, 600) = 1`, `c(524, 600) = 2`, `c(522, 400) = 2`; `largest(640) = 6 756`, `largest(400) = 3 876`,
  `largest(200) = 1 476`, `largest(100) = 432`).
- **Cadence, exhaustive:** every integer `b` in `100..700` and every `S` from 1 to `largest(b) + 1`, the properties
  of A-6 (minimal `c`, `1 ≤ c ≤ 12`, `CadenceError` exactly above `largest(b)`, `round_cost + share = b`, monotonic in
  `S` and `b`) plus: the **new `c` is at most the A-6 `c`**, and the backfill share is at least 25. A few million
  integer pairs; if it is slow, the loop is optimised, it is not moved out of the default suite.
- **Slots:** `ROUND_IN_FLIGHT == MAX_IN_FLIGHT == 4` for open interest; funding's `MAX_IN_FLIGHT == 2` unchanged; a
  round never has more than four requests active; `pace_limit_ms(522) = 78 600`, `pace_limit_ms(200) = 30 000`.
- **Limiter:** with four slots and every request class competing, the starts never exceed `b = 640` in any 300 s
  (fake clock).
- **Latency simulation** (`tests/collector/test_open_interest_latency.py`) at `S = 522`, `b = 640`, four slots: the
  ideal and late paths and each failure line, bounds pinned as in A-6.
- **Config:** `budget_per_5min` 99 and 701 refused, 100 and 700 accepted; `"all"` with 522 venue symbols at 640 accepted
  with `c = 1`; at 600 with 524 symbols accepted with `c = 2`; the Collector and the API derive the same `c` and
  `expected_after_ms` from the same file at 640.
- **Overview, `frozen`:** coverage `200` for a symbol with `open_interest_period: null` gives `frozen` with the newest
  row and its age; `unknown_series` gives `not_collected`; a `5xx`, a malformed body, a transport error and the
  deadline give the failure states, never `not_collected`; an absent key is unchanged; a `null` symbol is asked
  once per refresh; the summary has the key `frozen` and its total equals the symbol count; the page ranks `frozen`
  after `behind` and before `unverified`, uses the warning level and shows the sentence; the detail shows it and draws
  no series; the existing `not_collected` tests that asserted "no call is made" are changed to the new rule.
- **Re-run, not new:** `make bench-oi-write` and `make bench-health-oi` at 522 series and four slots.
- **`docs/invariants.md`:** INV-087 and INV-090 (validation and the derived cadence) extended to the new range and
  formula; new: the backfill share is at least 25 and `steady(b) = b − 25`; new: the open interest adapter and the
  domain agree on four slots.
- **Soak after deployment:** `readable_by_ms − time_ms` per row over 24 h and per round the first and last stamp after
  the wake, recorded as evidence **E-8** (E-7 is the open A-6 soak). Measured at four slots, not an estimate. It is
  not a release gate (no latency is guaranteed).

## 7. Risks

1. **Binance may rate-limit differently from the ADR's assumption.** A round of 522 requests lasts about 44 s, a burst
   of half of the documented 5-minute allowance within a minute. No per-minute limit is documented. A `429` pauses all
   open interest and funding requests for at least 300 s (`ExtensionPause`); a `418` stops the task. Whether a `418` of
   this endpoint would also affect klines is unknown (P-10, point 3). Mitigation: the soak, the pause rules, the
   rollback of 2.8.
2. **Four slots are not measured.** The 44 to 63 s is linear extrapolation. If Binance's answers slow with concurrency,
   the late path moves toward 600 s; the soak decides, the knob is the slot constant.
3. **Margin for new symbols.** At 640 the cadence holds up to 563 symbols; the file's 522 leave 41.
4. **The writer.** 522 stores per round share SQLite's single writer with the candle writes (P-9); the bench re-run
   covers it.
5. **`frozen` adds requests.** Until the first A-7 start 322 symbols are `frozen` and each costs one coverage request
   per refresh; they go away once the series are collected again. The tool's concurrency and deadline bound the
   load, and the API reads only the database.

## 8. Left to the builder

The exact wording of the ADR changes, the recomputed failure table, the test code, and whether to add a short notice to
Sentaris Engine (`docs/requests/`) that all configured symbols are now at `c = 1`. Not part of this change: the
uncommitted tuning in `tools/symbol_overview/refresh.py`.
