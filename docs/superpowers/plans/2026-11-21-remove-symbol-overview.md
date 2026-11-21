# Removal of the symbol overview (UI and its BFF) — implementation plan

- **Date:** 2026-11-21.
- **Request (user, 2026-11-21):** "z toho projektu chci bez náhrady odstranit UI a jeho veškerou podporu i z konfigurace".
  Decisions the user took the same day: the design specs and plans that are only about the overview are **deleted**;
  the uncommitted change of `tools/symbol_overview/refresh.py` is backed up outside the repository before deletion;
  the branch `chore/remove-symbol-overview` starts at local `main` (`6c99185`); no pull request until the user asks.
- **Architectural impact:** `docs/architecture.md` describes the overview as a third service. The user's request is the
  explicit approval to remove it. The data core (Collector, API, SQLite, the contracts) is not changed.

## Scope

Removed, with no replacement:

- the tool `tools/symbol_overview/` (stdlib HTTP server that pages the API = the BFF; `page.html`, `detail.js`, the
  vendored `lightweight-charts`) and its tests `tests/tools/symbol_overview/`;
- the overview benchmark: `tests/api/bench_overview_refresh.py`, `tests/api/bench_server.py`,
  `tests/api/test_overview_bench_{smoke,model,funding}.py`, Makefile target `bench-overview` and its variables;
- the `overview` image and service: `Dockerfile` stage `overview`, `compose.yaml` and `compose.build.yaml` service
  `overview`, `.github/workflows/images.yml` (`for name in collector api overview`), `make images` overview line;
- local development support: Makefile targets `overview`, `wait-api`, `dev-api`, variables `API_URL`, `UI_PORT`;
  the `ui` process of `mprocs.yaml` (the `dev` target and `mprocs.yaml` stay, with the Collector and the API);
- the deploy tests of the overview: `tests/deploy/test_overview_image.py`, the overview parts of
  `tests/deploy/docker_cli.py`, `test_compose_file.py`, `test_isolation.py`, `test_workflow.py` (external base image
  count 4 → 3), `tests/config/test_compose_pin.py` (`SERVICES`);
- live documentation: README (sections "Symbol overview (tool)", "Overview refresh benchmark", the tunnels and every
  "three services/images" sentence, the `make` table rows, the `tools/` rows of the tool-scope table),
  `docs/architecture.md` (deployment row and the third-service bullets);
- design documents only about the overview (user's decision): specs `2026-11-01-symbol-overview-design.md`,
  `2026-11-04-fr-6-funding-overview-design.md`, `2026-11-05-overview-service-design.md`,
  `2026-11-06-symbol-detail-design.md`; plans `2026-11-01-symbol-overview.md`,
  `2026-11-03-oi-6b-overview-open-interest-page.md`, `2026-11-04-fr-6-funding-overview.md`,
  `2026-11-05-overview-service.md`, `2026-11-06-overview-redesign.md`, `2026-11-06-symbol-detail.md`.

Kept:

- every API endpoint, including `GET /v1/coverage` and `GET /v1/open-interest/coverage` (public contract,
  `docs/contracts/api-v1.md` unchanged; the rationale cell of OB6 that mentions the page is a historical decision
  record and stays);
- `docs/superpowers/specs/2026-11-03-oi-6-open-interest-overview-design.md` and the OI-6a plan: they are the design of
  the coverage endpoint (OI-6a), cited by the contract (section 6.6 status line) and ADR-0003. A note at its top says
  that the page part (OI-6b) was removed on 2026-11-21. The A-6, A-7 and code review specs/plans are mixed and stay;
- `tools/__init__.py`, `tools/bench_open_interest_write.py`, `tests/tools/test_bench_open_interest_write.py`, the
  `tools` entries of `pyproject.toml` and of `make lint`;
- ADR text of accepted decisions: ADR-0003 gets a revision-history entry (the A-7 overview state `frozen` and the
  OI-6b page no longer exist; the Collector and API parts of A-6/A-7 are unchanged), no rewrite;
- `docs/follow-ups.md` F-24 is closed history; it gets one line that the overview was removed on 2026-11-21 and the
  links to the deleted symbol-detail spec are replaced by that note.

## Invariant register

- INV-139 (overview container isolation) and INV-154 (overview `frozen` judgement): IDs are not reused, so the rows
  stay and become `NOT_APPLICABLE` with the reason "the symbol overview was removed on 2026-11-21 (plan
  `2026-11-21-remove-symbol-overview.md`)"; their evidence references to deleted tests are removed.
- INV-069: the "Not covered" clause about the `overview` container on `internal` is removed.
- Any other row that references `tools/symbol_overview` or `tests/tools/symbol_overview` is checked by grep and fixed.
- `tests/test_invariant_register.py` must stay green (it checks that ENFORCED evidence points at existing tests).

## Tasks

1. Back up `git diff tools/symbol_overview/refresh.py` to the session scratchpad and restore the file (done before the
   branch was created).
2. `git rm -r tools/symbol_overview tests/tools/symbol_overview` and the four benchmark files; delete the overview-only
   specs and plans listed above.
3. Dockerfile, compose files, images workflow, Makefile, mprocs.yaml.
4. Deploy and config tests: drop the overview, update the total memory sum (1 088 → 960 MiB) and the base image count.
5. README, architecture, ADR-0003 revision entry, follow-ups, invariants, OI-6 design note.
6. Final grep: `grep -rniE 'symbol.overview|symbol_overview|overview|8765|172\.31\.250\.11|lightweight-charts'`
   over the tracked files must leave only the intended historical mentions (ADR history, kept specs/plans, the
   contract rationale, this plan, the revision notes).
7. Verification: `make check` (ruff, format, mypy, lint-imports, pytest), `docker compose -f compose.yaml config` and
   `-f compose.yaml -f compose.build.yaml config` parse; `make images` and `make compose-test` only if Docker is
   available (they need a stock Linux engine; otherwise reported as not run).

## Risks

- **VPS deployment:** the running `overview` container is orphaned after the next `docker compose up -d`; the release
  notes / README must say `docker compose up -d --remove-orphans`. The GHCR image `quasar-market-data-overview` stays
  (not deleted from here).
- **Data integrity:** none; no writer, schema, contract or validation changes.
- **Hidden coupling:** tests elsewhere that import from `tests.tools.symbol_overview` or `tests.api.bench_server`
  (checked by grep and by the full test run).

## Plan review (independent, Opus, 2026-11-21) and how each finding is applied

No blockers. All findings are applied:

1. `tests/deploy/test_images.py:3-4` docstring: reworded to "the two images".
2. Comments and lines named explicitly: `compose.yaml` header, `images.yml:3`, `Dockerfile:1-2`, Makefile `.PHONY`,
   comments and the `bench-overview` variables `SERIES`, `OVERVIEW_PROFILE`, `OI_MODE`, `FUNDING_MODE`, `ARGS`
   (`PROFILE` stays), `mprocs.yaml:2`.
3. README: every listed line (6, 19-27, 36, 38, 47, 50, 66, 68, 151, 159-171, 179, 203-231, 238-240) is edited; the
   OI write benchmark block (193-201) stays byte-exact (`test_readme_runs_the_benchmark_in_the_dockerfile_runtime_image`).
   The upgrade paragraph says `docker compose up -d --remove-orphans` and `docker compose ps -a` (finding 17).
4. `test_compose_pins_exactly_the_three_images_...` is renamed to `..._the_two_images_...`.
5. `tests/deploy/test_isolation.py`: docstring, `get_overview`, the wait loop, `"overview"` in `up`, the three
   overview tests and the then unused imports go; `test_api_stops_on_sigterm` stays last.
6. Nothing to do (checked clean).
7. The ADR-0003 amendment records that the A-2 refresh benchmark harness (OI-6a) is removed, so the OB1 gate of the
   contract has no harness any more: a future batch-endpoint decision needs new measurements. OB1 text unchanged.
8. The backup is also at `/Users/martincizek/Dev/github/symbol_overview-refresh-uncommitted-2026-11-21.diff`.
9. ADR-0003 gets **Amendment A-9** (2026-11-21, by the user's instruction) in the Status paragraph and in the revision
   history, listing what it supersedes: A-7 item 6 / D-7 (`frozen`), the P-15 rows "Overview (A-6)" and
   "Overview (A-7)", the P-16 row OI-6b, the P-13 sentence on the tool, the Consequences on the `frozen` state, the
   A-2 harness and INV-154. The rule text itself is not edited.
10. `docs/invariants.md` Statuses gets the sentence "a row whose subject was removed is `NOT_APPLICABLE` with the
    removal as its reason; its ID is not reused"; INV-139 and INV-154 get rewritten Mechanism and reason cells.
11. INV-069: the "31 passed" observation is marked as the 2026-10-29 run, which included the overview checks.
12. OI-6 design: the top note says S§ and the OI-6b plan exist only in git history (readable at `6c99185`).
13. `docs/follow-ups.md` F-24: a note that the overview was removed on 2026-11-21 and the paths below exist only in
    git history (`6c99185`).
14. README links vanish with the sections.
15. Final grep allowlist (Task 6): ADR-0003, ADR history in other ADRs, `docs/contracts/api-v1.md` (OB1/OB6, 6.6
    status line), `docs/invariants.md` (INV-139, INV-154), `docs/follow-ups.md` F-24, the kept specs/plans (OI-6
    design, OI-6a plan, OI-5 and FR-5 plans (their "Out of scope" lines), A-6 and A-7 specs and plans, code review
    fixes plan), this plan.
16. Verification adds `uv run pytest -m compose tests/deploy/test_compose_file.py` (needs only the Docker CLI).
17. See 3.
18. The GHCR package `quasar-market-data-overview` keeps its old images; it can be deleted by hand in GHCR. No version
    bump or tag here.

## Code review (independent, Opus, 2026-11-21) and how each finding is applied

No correctness bugs in the modified files. Applied:

1. README: "Release `v0.2.0` ran a third service" (v0.1.0 had no overview).
2. README: every upgrade command says `docker compose up -d --remove-orphans`, and the A-9 paragraph says it applies to
   every `up -d` of an upgrade from `v0.2.0` (the next release carries A-6, A-7 and A-9 together).
3. README release rule: "today `v0.2.0`" (pre-existing staleness on a rewritten line).
4. ADR-0003 Status paragraph: the missing A-8 sentence is added before A-9 (pre-existing gap).
5. Allowlist: the OI-5 and FR-5 plans are named.
