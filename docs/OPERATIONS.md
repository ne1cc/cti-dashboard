# Operating the dashboard container (refresh, retention, history)

> **Hosting note (2026-10-31):** the Fly.io deployment (`cti-dashboard.fly.dev`)
> is retired; `fly.toml`, the CI deploy job and the Fly runbook were removed.
> The live demo is at [cti-trials.duckdns.org](https://cti-trials.duckdns.org).
> This document keeps what does not depend on the host: how the container
> refreshes the warehouse, retention sizing, and what production taught us.
> Figures that mention a "1 GB volume" or Fly's `kill_timeout` are dated
> measurements from the Fly era, kept as history.

The dashboard reads a local DuckDB warehouse built by the pipeline. Unlike
Streamlit Community Cloud (see `docs/DEPLOY_STREAMLIT.md`), the container keeps
the pipeline running: it bootstraps the warehouse on first boot and then
refreshes it every 7 days on its own, matching this project's weekly-snapshot
design (`config/project_config.yml`'s `scope.refresh_cadence: weekly`). A
refresh briefly stops the dashboard, because DuckDB will not let a writer run
while a reader holds the file — see "What the first week in production caught"
for the failure that forced this shape.

## What's in the repo

- `Dockerfile` — builds the app image (Python 3.12, `uv`, dbt deps).
- `entrypoint.sh` — a supervisor, not just a launcher: it runs `make pipeline`
  once if no warehouse exists yet, then owns the Streamlit child process and,
  on schedule, stops that process, reruns the pipeline, and starts it again.
- `.github/workflows/ci.yml` — `lint-and-test` only; CI does not deploy.

## Measured footprint of `/app/data` (Fly era, 1 GB volume)

The volume then reported 1 GB (`cti_data`, region iad, 2026-09-06). The
measurements are of the data, so they hold on any host.

```text

Measured footprint of /app/data in this image on 2026-09-07 (commit 78c2050,
linux/arm64, fresh named volume, both refreshable profiles — 78.8 MB of ADRD
bronze and 253.1 MB of NSCLC bronze per ingestion run, so one retained bronze
run per profile is 331.9 MB (the whole bronze directory walks 332.0 MB; the
0.1 MB is per-directory rounding), 34.9 MB of silver per retained weekly
snapshot, DuckDB 44.6 MB at one snapshot and 63.2 MB at three):

  steady state, 3 retained snapshots  499.7 MB  -> 2.0x headroom
    (walked 332.0 bronze + 104.6 silver + 63.2 DuckDB; per-directory 1-dp MB
     sum to 499.8, so the byte total 499,714,216 is authoritative — reproduced
     to 14 bytes across two independent rounds)
  worst instant of a refresh, same horizon  866.5 MB  -> 1.15x headroom
    (walked 663.9 bronze + 139.4 silver + 63.2 DuckDB, taken after the new
     fetch and before `prune-data` trims it; the same fetch-time construction
     walked at one and two retained snapshots measured 778.1 MB (411,344,692
     steady / 778,098,816 peak) and 824.2 MB)
  `make prune-data` at the shipped horizon then took the volume from 866.5 MB
  back to 499.7 MB (4 runs removed across both profiles, 2026-09-07).

Why the horizon is 3 and not the 6 it shipped with. The plan's rule of record
is "headroom >= 2.5 keeps 6", but at 1 GB that is unsatisfiable for any horizon
(2.5x needs a steady state <= 400 MB, and a single retained snapshot already
walks 411.3 MB). The criterion actually applied is the deepest horizon whose
worst refresh instant leaves more than a chosen 100 MB free of the 1,000 MB
ceiling — 3, at 866.5 MB walked (133.5 free). Beyond the walked points the peak
is a prediction of one two-point fit through the walked peaks peak(1)=778.1 and
peak(3)=866.5 (44.2 MB per extra snapshot): peak(6) ~= 999 MB (ESTIMATE), at or
over the ceiling. The hazard there is the fetch/transform writes, not the DuckDB
build — `make pipeline` runs `prune-data` before `dbt-run`, so the transient
second bronze run is reclaimed before the warehouse is written. extending the volume to 2 GB restores the rule's premise; at 2 GB the same fit puts
steady(6) ~= 632 MB, ~= 3.2x headroom (ESTIMATE — no 2 GB volume has been
walked, re-measure after extending). Horizon 3 also gives up the guaranteed
monthly trend series; see "What to expect" for that mechanism and number.
```

## Adding indication profiles

`make pipeline` refreshes every non-ingest-only profile found in
`config/profiles/`. The 1 GB volume measurements above cover only ADRD and
NSCLC. Adding condition profiles increases raw bronze, retained silver snapshots,
warehouse size, and refresh time; the existing measurements do not establish
capacity for a larger profile set. Before deploying added profiles, run complete
profile snapshots in a measured environment, record peak and steady data size
and pipeline duration, then set a volume size and retention horizon with safe
headroom. A first deployment of new profiles also rebuilds the shared warehouse.

A profile YAML declares only its bronze and quarantine paths. Silver, gold and the
DuckDB file are the same for every profile (`SHARED_SILVER`, `SHARED_GOLD`,
`SHARED_DUCKDB` in `src/profiles.py`, not a config file), so adding a profile
never creates a second warehouse. Moving those paths out of YAML changes no path
and no column: an existing warehouse needs no rebuild.

Local measurement on 2026-10-04 for complete snapshots of ten added profiles:
50,795 studies produced 1.4 GB of bronze and 161 MB of silver. The warehouse
models other than trial similarity occupied 272 MB. Building
`mart_trial_similarity` over all twelve profiles used 28 GB of temporary DuckDB
storage after about 14 minutes without completing; the run was stopped and its
temporary files were removed. This run does not establish a final warehouse
size or refresh time. The 1 GB Fly-era volume cannot hold even the ten new raw
snapshots, before retaining the existing profiles, silver data, or the
warehouse. Do not deploy the expanded profile set until storage has been sized
from a completed full build and the similarity mart's runtime and peak storage
have been addressed.

### 2026-10-07 outage: the precondition above was not met, and production went down

Release v26 (2026-10-05) deployed the twelve-profile set onto the 2 GB volume.
The set's own bronze exceeded the volume's steady budget, the volume reached
100%, and the machine entered a crash loop: `entrypoint.sh`'s `log()` helper
failed its first append with ENOSPC and `set -euo pipefail` killed the
container within seconds of boot, before anything could be logged. With
`auto_start_machines` off, the stopped machine stayed dark until 2026-10-15.
Remediation in PR `fix/production-volume-and-profile-scope`:

- The Fly config set `CTI_REFRESHABLE_PROFILES = 'adrd,oncology_nsclc'`; the
  deployed refresh was the measured-passing two-profile configuration again.
  The image does not default this variable, so any host must set it to keep
  the refresh at two profiles; unset, `make pipeline` refreshes every
  non-ingest-only profile (twelve, with the sizing below).
  `src/profiles.py` `refreshable()` enforces the variable and fails loudly on
  unknown names. Remove the variable only after the paragraph above is
  satisfied: the similarity mart bounded, and storage sized from a completed
  local full build.
  Update 2026-10-15: the first half is now done — `mart_trial_similarity`
  discovers pairs through `int_similarity_candidates` (shared condition-group
  tokens, capped by `var('similarity_max_token_df')`) instead of an unbounded
  pairwise self-join, and `tests/test_similarity_candidates.py` pins the new
  output to the old logic restricted to candidates. Trials sharing no
  surviving token now get zero neighbors instead of 25 minimum-score rows.
  The sizing half still stands: no production re-expansion until a completed
  twelve-profile local build has recorded pairs, temp peak, warehouse size,
  and refresh duration.
  Update 2026-10-19: that build is done. It first found that
  `int_similarity_candidates` never joined on the token, so every trial with
  any surviving token paired with every other one, and that group-only tokens
  gave oncology_colorectal and type2_diabetes zero pairs (2 of 72
  reconciliation checks failed). Tokens are now (condition group, phase) and
  the join requires a shared token. Measured in this image (Docker 29.4.0,
  linux/arm64, `--memory=1g --cpus=1`, empty named volume, real pulls):
  - Ingest + transform, 12 profiles, 60,134 studies: ~260 s; 1.7 GB bronze,
    195 MB silver.
  - DuckDB defaults (80% of RAM, 4 threads): `dbt-run` OOM-killed (exit 137).
  - With `threads: 1`, `memory_limit: '500MB'`, `preserve_insertion_order:
    false`: prune + dbt-run + dbt-test + quality-report in 332 s
    (`mart_trial_similarity` 196 s), 35 models, 162 tests and 72/72
    reconciliation checks pass; 38.2 M candidate rows; warehouse 1.3 GB.
  - Peak `/app/data` 8.0 GB (DuckDB spill), steady 3.2 GB; a weekly refresh
    also holds the previous bronze run until prune, so budget ~10 GB peak.
  - Similarity coverage: every trial has neighbours in 9 profiles;
    oncology_breast 49%, type2_diabetes 56%, heart_failure 76% (their
    catch-all groups still exceed the cap within one phase).
  Sizing for twelve profiles on any host: >= 2 GB RAM (or 1 GB with the DuckDB
  settings above), >= 15 GB disk, and a ~10-minute weekly refresh outage,
  which exceeded Fly's 300 s `kill_timeout` ceiling. Fly has since been retired;
  size the new host from these figures.
- On Fly the volume was extended 2 GB → 5 GB.
  The stale ten-profile bronze (~1.4 GB) is retained by `prune_all`, which
  intentionally prunes `registry.all()` at `bronze_runs_to_keep: 1`.
- `entrypoint.sh` logging is non-fatal; `auto_start_machines` is on so a
  stopped machine wakes on traffic.

## Secrets and CI environment

- ClinicalTrials.gov's API v2 is public and unauthenticated — the container
  needs no secrets to refresh the warehouse.
- CI holds no deploy credentials; `.github/workflows/ci.yml` only runs
  `lint-and-test`.

## What to expect

- **First boot** takes longer than a normal deploy: the container runs the
  full pipeline (orchestrate → prune-data → dbt-run → dbt-test → quality-report)
  before Streamlit starts serving. Watch progress in the container's stdout.
  Measured on the live app: 59 seconds from `starting make pipeline` to
  `pipeline succeeded` (2026-09-05T02:35:56Z → 02:36:55Z), which includes a
  real 27-page download from ClinicalTrials.gov. That was a *one-profile*
  bootstrap; the refresh is two profiles now. Its successor, measured
  2026-09-07 in this image at commit `78c2050` (Docker 29.4.3, linux/arm64,
  `shared-cpu-1x`, an empty named volume mounted at `/app/data`):
  **130 seconds** for `make pipeline` over both refreshable profiles — a real
  31-page ADRD run (3,037 records) and a real 61-page NSCLC run (6,060
  records), `prune-data` a no-op at 0 runs removed, dbt models and dbt
  tests green, 12 reconciliation checks passing across 2 profiles. Budget
  first boot at about two minutes, not one.
- **Every 7 days**, the entrypoint pauses the dashboard, reruns the pipeline,
  and resumes serving. Budget the outage as one pipeline run plus Streamlit's
  startup. The one-profile figure was 50 seconds, measured on 2026-09-05 in
  this image itself (Docker, linux/arm64, shared CPU) over a reused ingestion
  run — 3,037 trials, with all dbt models and tests passing green.
  Measured for two profiles on 2026-09-07 in the
  same image: **130 s** from an empty volume, **120 s and 118 s** for two
  forced pulls onto a volume that already held a run (each = 47 s/45 s of
  `orchestrate --full-refresh` + 73 s of `prune-data dbt-run dbt-test
  quality-report`), and **67 s** when a same-day `make pipeline` skips the
  fetch because a run for the same query hash is inside the 24-hour
  `ingestion.reuse_window_hours` (`config/project_config.yml`). A weekly
  refresh always lands outside that window, so budget the ~120-130 s figure;
  67 s is what a same-day retry of a failed refresh costs. The same
  one-profile run finished in 19 seconds on an unloaded desktop, so treat the
  container figures as the ones that matter and not a floor.
  A longer refresh means a longer serving outage. The former Fly deployment
  used a 270-second `kill_timeout`; the current host must configure its own
  shutdown grace period. `entrypoint.sh` defers SIGTERM until the in-flight
  `make pipeline` returns.
  It has to pause: DuckDB takes one writer *or* readers, and the dashboard
  caches its read-only connection for the life of the process. While paused,
  the host's proxy sees an unresponsive upstream, but nothing restarts: an
  `on-failure` restart policy keys off the entrypoint process's exit code, and
  the supervisor stays PID 1 through the whole refresh.
  Output goes to stdout/stderr and is also appended best-effort to
  `/app/data/logs/pipeline.log` on the volume. A failed file append cannot
  suppress stdout or change the pipeline exit status. Every
  cadence tick logs its inputs (`refresh check: now=… last=… elapsed=…s
  interval=…s`), so a skipped refresh is visible in stdout rather than merely
  absent. Both intervals are tunable via `CTI_REFRESH_INTERVAL_SECONDS` and
  `CTI_REFRESH_CHECK_SECONDS`.
- **The host cannot scale to zero.** The background refresh loop must keep
  running continuously, so a host that suspends idle containers would skip
  refreshes. On Fly this cost roughly $2-5/month on the smallest shared-CPU
  tier (as of 2026-09).
- **The volume is the constraint, and the horizon is set from it.** `pipeline`
  prunes before it builds, so between refreshes `/app/data` holds exactly one
  raw bronze run per profile plus `retention.snapshot_runs_to_keep` weekly
  silver snapshots — and for the minutes during a refresh, one more of each.
  Walked off the live container volume on 2026-09-07 (commit `78c2050`):
  78.8 MB of ADRD bronze and 253.1 MB of NSCLC bronze per run (the plan's
  "~2x ADRD" for NSCLC was an unmeasured estimate; the measured ratio is 3.2x,
  and ADRD's 78.8 MB lands on the figure the 2026-09-05 desktop walk reported for
  that profile), so **one retained bronze run per profile = 331.9 MB** (the whole
  bronze directory walks 332.0 MB — the 0.1 MB is per-directory rounding);
  34.9 MB of silver per additional retained snapshot across both profiles; DuckDB
  walked at 44.6 MB for one snapshot and 63.2 MB at three — no steady walk
  isolated the 2-snapshot value, so between them it follows the fit's ~9.3
  MB/snapshot; and `data/gold` at 0.0 MB at every walk with no `data/quarantine`
  directory present at all — the mart bytes live in the warehouse file, the term
  that grew. The *walked* instants against the ceiling the deployed volume reports
  (`size_gb: 1` = 1e9 bytes) are: steady 411.3 MB (1 snapshot) and 499.7 MB
  (3 snapshots; byte totals 411,344,692 and 499,714,216 — per-directory figures
  are 1-dp MB, so the terms may sum 0.1 MB off the authoritative byte total), and
  worst refresh instant 778.1 MB (1 snapshot) and 866.5 MB (3, fetched before
  `prune-data` trims it). Headroom at the shipped steady state is 1e9 ÷ 499.7e6 =
  **2.0**; at its worst instant, 1000 ÷ 866.5 = **1.15**. That prune took the
  volume back from 866.5 to 499.7 MB (4 runs removed across both profiles).

  **The rule of record, and why it did not decide the number.** (a) The plan's
  rule is `headroom ≥ 2.5` on the steady state keeps `snapshot_runs_to_keep` at 6.
  (b) At 1 GB that is unsatisfiable for *every* horizon: 2.5× demands a steady
  state ≤ 400 MB, but the single retained bronze run is already 331.9 MB and the
  shallowest legal state — one retained snapshot — walks 411.3 MB, so even `k = 1`
  falls short, and `k < 1` is refused by `prune_profile`'s horizon guard (0 deletes
  every run the profile retains; a negative is refused there too, rather than by
  `runs_to_prune`'s helper check). (c)
  The criterion actually applied is the deepest horizon whose worst refresh
  instant leaves more than a **chosen** 100 MB free of the 1,000 MB ceiling: that
  floor and the 2.0× acceptability are judgment on measured terms, not
  measurements. 3 (peak 866.5, walked, 133.5 free) is where they land. (d)
  Extending the volume to 2 GB was the action that would restore (a)'s
  premise; until then the shipped horizon is 3 (`config/project_config.yml` and
  all three `config/profiles/*.yml`).

  Beyond the walked points the peak is a *prediction* of one two-point model: each
  extra retained snapshot adds 34.9 MB of silver plus the ~9.3 MB of DuckDB growth
  between the two walked steady states — ≈44.2 MB/step, fit through the walked
  peaks `peak(1) = 778.1` and `peak(3) = 866.5`, so `peak(k) ≈ 866.5 + 44.2·(k−3)`:
  `peak(4) ≈ 910.7` (only ~89 MB free, past the 100 MB floor) and `peak(6) ≈ 999.1`
  (ESTIMATE) — at or over the ceiling. Where the model can be checked against a
  walked point between its anchors it is: `peak(2)` predicts 822.3 against the
  824.2 MB walked, 1.9 MB low. The exposure at that peak is the
  **fetch/transform** writes, not the DuckDB build: `make pipeline` runs
  `prune-data` before `dbt-run` (Makefile), so the transient second bronze run is
  reclaimed before the warehouse is written. Decompose the same model at `k = 6`
  and the shape is clear: the DuckDB file predicts ~91 MB (63.2 + 3·9.3) and the
  retained silver ~209 MB (6·34.9) — a ~632 MB steady state, two thirds of the
  ~999 MB peak — while the transient second bronze run is ~332 MB. This is
  arithmetic that rules 6 out; the term the rule was written to bound — retained
  silver — is the *smaller* one (34.9 MB/week against the 331.9 MB single bronze
  run), so lowering the horizon buys volume, not an order of magnitude.

  What depth 3 gives up is trend history, and it is a counted cost: `entrypoint.sh`
  refreshes weekly, so 3 snapshots span 14 days, and a 14-day span sits inside a
  single calendar month on **197 of 365 weekly start dates** (measured 2026-09-07)
  — on those weeks the Geography Trends page's `recruiting_growth_3m` is null,
  because the model reports no 3-month delta until the window's earliest observed
  month sits at least three months back (see `docs/metric_definitions.md`); that
  null is the honest reading of "not enough history" the 0.0 used to disguise.
  The same honesty gates the 90-day recruiting-growth figures on the Competition
  and Registry Segments pages: a 14-day observed history is far under 90 days, so
  `new_recruiting_90d` shows "not enough history" there, with the separately
  labelled `newly_registered_90d` (registry first-post dates) available from the
  first snapshot. At 2 GB, restoring horizon 6 makes the monthly series
  always present; the 6-snapshot steady state there is ≈632 MB (ESTIMATE, the same
  fit: `499.7 + 44.2·3`), ≈3.2x headroom — re-measure after extending, no 2 GB
  volume has been walked.

  Whether Fly's own volume snapshots (`snapshot_retention: 5`,
  `auto_backup_enabled: true`, reported 2026-09-06) consume the 1 GB is not
  settled here and nothing above depends on it: the arithmetic counts only
  bytes visible inside the container at `/app/data`. If they do count, the
  extension stops being a recommendation.

## Local freshness metadata and disk preflight (#88)

The marker and disk guard below feed the external check described in
"Uptime and freshness alerts". The public metadata/API contract in #58 and the
`/v1/meta/freshness` route (#144) are separate. A healthy Streamlit process
alone does not prove fresh data.

Defaults are `CTI_FRESHNESS_MAX_AGE_DAYS=10` and
`CTI_REFRESH_MIN_FREE_BYTES=500000000` (positive integer bytes). Capture age is
stale only when **greater than** the configured number of days; exactly ten
days is acceptable at the default. Nonpositive or malformed thresholds fail
the check. The floor is an interim conservative operating choice based on
previously documented transient growth of roughly 367 MB plus margin, not a
new capacity measurement. Verify actual free bytes and approve the floor
before activation: it can block an already near-full deployment. This does
not authorize adding profiles or increasing the volume.

The supervisor checks available bytes on the configured warehouse filesystem
before initialization writes and before pausing a serving dashboard. A disk
rejection reports `free_bytes` and `min_free_bytes` on stdout, skips the
pipeline, and leaves the existing warehouse and dashboard serving. If no
warehouse exists, it reports that bootstrap is impossible under the floor;
there is no prior data to serve. Scheduled retries retain the existing weekly
epoch cadence and hourly due checks. The legacy `.last_pipeline_run` epoch
advances only after the JSON success marker is published.

The marker is `.freshness.json` under the configured warehouse's grandparent
(normally the data directory). It uses a temporary file on that filesystem
and atomic replace. Schema version 1 records:

- `attempt_at_utc`, `attempt_status` (`running`, `success`, `failed`) and an
  optional verification error;
- `last_success.pipeline_completed_at_utc`, separately from each profile's
  original ingestion-start `captured_at_utc` and accepted `run_id`;
- each profile's warehouse row counts for `dim_trial`, `fct_trial_snapshot`
  (all retained snapshots), and `mart_trial_similarity`, plus reconciliation
  totals (`checks_total`, `checks_failed`);
- `source_api_version: "v2"` and `source_release_at_utc: null`. The source's
  dataset release timestamp is unknown; capture time is not a release version.

Only the registry's configured `refreshable()` set is required. A success
requires a complete successful manifest and an accepted current warehouse run
for every required profile, along with passing existing reconciliation checks.
The supervisor invokes the writer only after the full pipeline, including dbt
tests and the quality-report gate, succeeds. The report also lists registry
reconciliation checks, but they are report-only (logged as a warning, never
failing the gate) until phase 5 retires the profile checks. A failed attempt retains the
previous `last_success`; an interrupted attempt remains `running` and fails
freshness verification. Reusing an old capture may complete the pipeline
successfully but cannot reset capture age. Missing, malformed, future-dated,
incomplete, or unsuccessful metadata never means fresh.

Every dashboard page checks the selected profile and shows its capture time
and last verified pipeline completion. It warns on stale/unknown metadata or
an unsuccessful latest attempt. Decisions use the current UTC clock on each
page render. A stale profile fails the aggregate CLI check even when another
profile is fresh.

Run these commands **only against an explicit disposable local root** for
verification. The fixture runner uses saved synthetic records and performs
a local dbt build; it never refreshes live registry data. Use a new empty
destination (the fixture runner refuses nonempty roots).

```bash
export CTI_PROJECT_ROOT="$(mktemp -d)/freshness-fixture"
export CTI_REFRESHABLE_PROFILES=adrd,oncology_nsclc
export CTI_FRESHNESS_MAX_AGE_DAYS=10
export CTI_REFRESH_MIN_FREE_BYTES=500000000
uv run python -m tests.fixture_warehouse --root "$CTI_PROJECT_ROOT"
uv run python -m src.quality.freshness --preflight
# Only after a completed pipeline/dbt fixture build and all its tests:
uv run python -m src.quality.freshness --record-success
uv run python -m src.quality.freshness --check
```

`--check` prints JSON and exits 1 on unacceptable metadata or low disk, 0
otherwise. Fixed historical fixture captures are expected to be stale; a
recent pipeline completion must not hide that. Without a flag, the CLI prints
metadata/status for inspection without enforcing freshness as an exit code.
`--preflight` is read-only. The supervisor uses `--record-attempt` before the
pipeline and `--record-failure` on failure; these preserve the last success.
If success verification records an error, the subsequent `--record-failure`
preserves it. Status and `--check` expose that reason in `metadata.error` and
`errors`, including when no prior success exists; the dashboard warning uses
the same `errors`. A new `--record-attempt` clears the previous attempt's error.
Use `--record-failure --error "REASON"` to replace an earlier diagnostic for a
different failure. The supervisor records `Disk preflight failed` for a rejected
scheduled refresh; actual free/floor bytes remain on stdout. `--error` requires
`--record-failure`; omitting it keeps an already-recorded verifier reason.
Those writer flags change only the local marker and never run the pipeline.
Do not use `--record-success` to label an unverified warehouse successful.

If a check fails, inspect stdout for the attempt, required profile, and actual
free/floor bytes; inspect the accepted manifests and quality reconciliation
before retrying. Use only approved retention cleanup or capacity changes.
Do not delete the serving warehouse, manually advance the epoch, or rewrite
capture times to silence a warning. A failed atomic marker write preserves
the old marker and cannot advance the epoch; stdout is needed when the disk
cannot persist failure metadata.

Low-space rejection is **not atomic rollback**. Unexpected mid-refresh
ENOSPC/OOM or a partial multi-model dbt build can still leave partial state.
Full atomic publication needs a separate approved design. An outside monitor
still needs a parent-approved metadata/API interpretation, workflow/issue
permissions, app-scoped credentials, activation approval, a verified disk
floor, and a real controlled alert within a check interval. Fixture/stub
evidence here does not satisfy that outside acceptance; #88 stays open.

## What the first week in production caught

The original design — refresh in the background while the dashboard keeps
serving — did not work, and nothing in the deployment looked broken while it
was failing. Two independent defects, both fixed on this branch:

**1. The refresh could never get the DuckDB write lock.** Nine consecutive
scheduled attempts (10:19Z through 18:21Z on 2026-09-05) died at `dbt-seed`:

```
_duckdb.IOException: IO Error: Could not set lock on file
"/app/data/warehouse/clinical_trials.duckdb": Conflicting lock is held in
/usr/local/bin/python3.12 (PID 672)
```

PID 672 was the dashboard: `dashboard/components/data.py` caches a read-only
DuckDB connection with `@st.cache_resource` for the lifetime of the Streamlit
process, and DuckDB permits one read-write connection *or* read-only ones,
never both. Serving had to stop for the writer to run, which is what the
pause-and-resume bullet above describes. `entrypoint.sh` in the running
container was byte-identical to the committed copy (md5
`ccc84f88a22bbe1105884dcb8487a2ae`), so this was not a stale-image artefact.

**2. Even a fully green pipeline run could refresh no data.** `make ingest`
defaults `--profile` to `default`, which resolves through the registry to the
`adrd` profile and writes `data/bronze/adrd/manifests/`. `make transform` takes
no profile at all and reads the global config's legacy
`data/bronze/manifests/`. Reproduced locally on 2026-09-05 in a clean worktree,
where it fails silently:

```
Run 20260905T203954Z_89f2b958 finished: status=success pages=31 records=3037
uv run python -m src.cli transform
No runs to transform (0 manifests inspected).
```

Fourteen seconds after that run started, transform was looking at an
empty directory, and dbt and the quality gate went on to pass against silver
the run had never touched. The live volume shows the same
divorce: `data/bronze/manifests/` holds the 02:36Z bootstrap's manifest while
`data/bronze/adrd/manifests/` holds the 19:19Z run's. Fixed by pointing the
default config's bronze paths at the adrd profile, with tests pinning that the
default config, the adrd profile, and dbt's `ingestion_manifests` source all
name the same directory.

What the log cannot settle: the loop's first attempt came at 10:19:47Z, 7.7
hours after the 02:36:55Z bootstrap, and then retried hourly. Firing at all
requires `elapsed >= 604800`, which means `.last_pipeline_run` was missing or
ancient by 10:19Z — a healthy marker would have made the loop skip silently for
six more days. But the same day's log also holds three pipeline runs (09:07Z,
19:19Z, 19:55Z) with no `[entrypoint]` prefix, started from outside the loop,
and the marker now on the volume carries a 20:02:42Z timestamp that matches no
`[entrypoint]` line at all. That day's `pipeline.log` therefore mixes
loop-driven runs with manually driven ones, so it cannot settle the 10:19Z
trigger. The per-tick `refresh check:` line added here is what makes the next
occurrence answerable.

## The pre-cutover flat bronze tree on the former Fly volume

Item 2 names what the old layout left behind: `data/bronze/manifests/` and
`data/bronze/api_responses/`, flat under `data/bronze/` instead of nested under a
profile id. Those directories were present on the former Fly volume, which has
since been deleted. Other hosts have not been checked.
`dbt_clinical_trials/models/staging/_sources.yml` globs
the per-profile paths, so a flat directory is not a source; `src/utils/retention.py`
prunes only inside roots a profile's config names — its anti-stranding rule, because
a page directory no manifest names is invisible to every later prune — and a flat
tree is exactly that; `init-data-dirs` creates the profile tree and deletes nothing.

**The 499.7 MB steady and 866.5 MB peak figures above therefore exclude them**, and
the margin those figures bought is 133.5 MB. This document has no measurement of the
flat tree's size; what is measured is one ADRD bronze run at 78.8 MB (2026-09-07,
commit `78c2050`), and the flat tree holds the pre-cutover equivalent of one, so
treat that as the order of magnitude and confirm it rather than trusting it:

```bash
# on the host, inside the container:
du -sh /app/data/bronze/manifests /app/data/bronze/api_responses   # if either exists
du -sh /app/data                                                   # the current total
ls /app/data/bronze/    # the live tree is per-profile: adrd/, oncology_nsclc/
```

The old tree could also contain `data/bronze/_schema_baseline.json`, the single
global baseline the per-profile drift check replaced. It is gone from the repository.

Do not assume this historical flat tree exists on another host. Inspect the
current host and confirm the data and retention policy before removing anything.

## Egress from Fly was verified (2026-09)

ClinicalTrials.gov's bot protection blocks `httpx`'s TLS/HTTP handshake
specifically — `curl`, stdlib `urllib`, and `requests` all succeed with
identical requests while `httpx` gets a 403 — which is why this project's
ingestion client uses `requests`. That fix held from a real Fly egress
IP: the container's run `20260905T191901Z_77632421` reported
`status=success pages=27 records=2618 quarantined=0` with no 403.

## Notes

- **The scheduled refresh covers the configured refreshable indications, and
  the dashboard serves one at a time.** `make pipeline` runs `orchestrate`,
  which pulls the registry-wide run once (incrementally after the first
  success), builds the canonical registry silver from it, and derives each
  indication from it as a preset;
  `CTI_REFRESHABLE_PROFILES` limits the presets derived, not the pull. No full
  snapshot is ever scheduled: force one with `make pipeline
  ORCHESTRATE_FLAGS=--full-refresh` (or `make orchestrate-full-refresh`), e.g. after
  editing a preset's `mesh_terms`, since an incremental run cannot see a study that
  stopped matching without the registry reporting a change. A full registry pull
  is about 5 GB of pages; `prune-data` keeps a registry run's pages only until every
  refreshable preset has derived from it (then `bronze_runs_to_keep: 1` applies),
  so a failed preset holds up to `snapshot_runs_to_keep` (3) registry runs,
  about 15 GB, until it derives or the run ages out. A run that ages out before a
  preset derived it is not skipped: that preset's next derivation fails and asks
  for `--full-refresh`. Registry runs written before presets existed lack MeSH
  terms: the first pull after the upgrade is forced to be a full one, and no preset
  is derived from such a run (it fails the same way). The pull is also a full one
  when the newest registry run has no complete registry silver: the first refresh
  after this step was added, or the one after a failed registry transform. That
  failure exits 1 but the presets still derive, and the run stays out of change
  history. Until `prune-data` drops that run (three snapshots), the registry
  reconciliation reports its missing silver and `--record-success` records no
  registry capture; both only warn. Do not transform such a run by hand once a newer run is in the
  warehouse: change events are append-only, so its events would overlap the ones
  already recorded across the gap. `orchestrate --max-pages` exits 1 when the cap
  cuts the pull short. The former Fly
  deployment ran two profiles, `adrd` and `oncology_nsclc` (2026-09-07,
  commit `78c2050`). Time, memory and disk for the registry transform and the
  registry-wide marts have not been measured on the production host; measure a
  full refresh before deploying it. The dashboard does not
  blend the two: `dashboard/app.py` renders a preset selector and every read
  in `dashboard/components/data.py` takes the selected preset and filters on its
  owning profile and `registry_condition_key`s (`src/presets.py`), so trials from both presets in
  the shared `dim_trial` stay distinguishable.
  What is still single-profile by default is the manual entry point:
  `make ingest` sends the Makefile's `CONDITION` (`Alzheimer Disease`, the
  `adrd` profile). Use `make orchestrate` for the configured profiles.
- **Warehouse grain upgrade note (Phase 2):** Live deployments upgrading
  from the single-profile grain to include canonical registry silver and staging
  require a full warehouse rebuild (`make pipeline` or `dbt build --full-refresh`)
  to populate parallel canonical staging models. Existing marts and profile-scoped
  silver streams remain unaffected.
- This app is a **portfolio demonstration**, not clinical decision
  support.

## Uptime and freshness alerts (#88)

**How it works.** `.github/workflows/uptime-freshness.yml` runs every hour
(and on demand from the Actions tab) and calls `scripts/check_deployment.py`
against `https://cti-trials.duckdns.org`. The script reports a problem when:

- `/_stcore/health` does not return 200 (three attempts, 5 s apart); or
- `https://cti-trials.duckdns.org/app/static/freshness.json` is missing, unreadable, not a verified success,
  or any profile's `captured_at_utc` is more than 10 days old.

The FastAPI routes are not reachable on that host, so the marker is served by
Streamlit itself: `enableStaticServing = true` in `.streamlit/config.toml`
exposes `dashboard/static/` at `/app/static/`. `python -m src.quality.freshness`
copies a *verified successful* marker there at the end of every successful
`--record-success` and on every container start (`--publish`; the folder is in
the image, not the data volume, so a redeploy would otherwise lose it). A
failed or interrupted refresh never touches the published copy, so it keeps
describing the last good capture and ages out on its own.
The copy holds only counts, run ids and timestamps, no secrets.

**The issue.** One issue labelled `stale-or-down` is the whole alert. The first
failing check opens it ("Demo is down or its data is stale") listing each
problem; later failing checks rewrite its body (no new notifications); the first
passing check closes it with a "Recovered" comment. The workflow uses only the
default `GITHUB_TOKEN` with `issues: write`. A crashed script (exit code 2, traceback in the run log)
fails the run visibly and leaves the issue as it was. GitHub also disables scheduled
workflows after 60 days without repository activity: re-enable it in the Actions
tab if the alerts stop.

**Reading it.**

| Line in the issue | Meaning | First thing to check |
|---|---|---|
| `/_stcore/health ... unreachable` or `HTTP 5xx` | Container or proxy is down | Host/container status and `docker logs` |
| `/app/static/freshness.json returned HTTP 404` | Streamlit is up but nothing is published. Expected after a restart that follows a *failed* refresh; a successful refresh clears it | `data/.freshness.json` exists and has `attempt_status: success`; run `python -m src.quality.freshness --publish` |
| `Published marker is missing or not served: body is not JSON` | The URL answers with the dashboard's HTML page: static serving is off in the running image (it predates this change, or `enableStaticServing` is missing), or the file is not valid JSON | Redeploy the current image, then `curl -s .../app/static/freshness.json` |
| `<profile>: capture is stale (N days > 10)` | Refresh has not succeeded for over 10 days | `data/logs/pipeline.log` for `pipeline FAILED` or `refresh skipped: disk preflight FAILED` |
| `Published marker is not a verified success` / `is unreadable` | Corrupt or unexpected marker | Compare with `python -m src.quality.freshness` output |

**Recovering.** Fix the cause (free disk, rerun the pipeline: delete
`data/.last_pipeline_run` and wait for the next hourly due-check, or run
`make pipeline` followed by `python -m src.quality.freshness --record-success`
inside the container). Success republishes the marker; the next hourly check
closes the issue. After a container start that follows a *failed* attempt there
is no published copy until the next success, so expect a 404 line in that case.

**Testing the check.** Run it against a sample marker without any network
other than the health URL:

```bash
python3 scripts/check_deployment.py https://cti-trials.duckdns.org --marker-file sample.json
```

It exits 0 with `OK: healthy and fresh`, or 1 with one line per problem.
