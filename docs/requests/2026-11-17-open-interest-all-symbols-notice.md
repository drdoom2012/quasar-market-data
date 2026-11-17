# Notice: open interest for every configured symbol at `c = 1`

- **To:** Sentaris Engine
- **From:** Quasar Market Data
- **Date:** 2026-11-17
- **Re:** `docs/requests/2026-11-16-quasar-fresh-open-interest.md` (R1, R2)
- **Status:** the change is approved and implemented (ADR-0003 amendment A-7) but **not yet deployed**. We will send a
  separate notice when it is. The timing figures below are simulated or estimated, **not measured**, until the soak
  (ADR-0003 evidence E-8).

## 1. What changes

- **Every configured symbol is asked in every period.** The shipped configuration collects open interest for all 522
  venue symbols (`symbols = "all"`) at cadence `c = 1`. The A-6 subset of 200 symbols is gone. Funding rate already
  covers all 522.
- **The cadence stays visible (R2).** `GET /v1/open-interest/coverage` still reports `rule.cadence` and
  `rule.expected_after_ms`. With the shipped budget `c = 1` holds up to 563 symbols; beyond that `c` becomes 2 and
  `rule.cadence` shows it. No field, endpoint or meaning of a row changes.

## 2. Timing (R1), estimated

For a row of period end `e`, in an ideal run, with four requests in flight:

| Publication | Stored and readable by |
|---|---|
| within about 200 s of `e` | `e + 265 s` (simulated `e + 264.88 s`) |
| later, before the symbol's next request | `e + 565 s` (simulated `e + 564.88 s`), 35 s inside 600 s |

These come from a simulation on a model of the network, not from Binance, and are **estimated until the soak (E-8)**.
No latency is guaranteed. A round that starts more than 35 s late, more than 14 slow failures in the round that serves
the late path, a `429` pause or a long writer wait can miss `e + 600 s`. A row that is not stored in time is simply not
in the response: rows of a late round **fail closed in the consumer as before** (`series_stale`); nothing is
fabricated.

**After a late or slow round, and after every deployment or restart of the Collector, expect 15 to 20 minutes of
later rows.** One round now uses 523 of the 640 requests per 5 minutes, so the round after a late or slow one has to
wait for that round's requests to leave the window, and the next three to four rounds end late too (simulated: after a
round 200 s late they end 249, 235, 221 and 207 s after their wake instead of 63 s). A start of the Collector usually
falls between two rounds (285 of every 300 s), so its first round is late and the same follows. In those rounds the
rows of the symbols at the end of the sorted symbol order are readable around `e + 360 s` to `e + 450 s` when
published early and around `e + 660 s` to `e + 750 s` when published late, past `e + 600 s`; they fail closed as
above. No row is lost or wrong.

## 3. Health

`/health/ingest` `open_interest.status` stays `behind` for the first tens of minutes after the deployment while the
322 series retired in A-6 are caught up (about 25 minutes only if the Collector starts at a round's wake, about 50
minutes after a typical start, up to about 2 hours; older slots are not recoverable), then
all 522 are current. `collected` and the outer object agree afterwards. A late-path row readable after `e + 560 s`
can show its series as `stale` for a few seconds; that is the rule working as written.
