# Research Artifact Layout

Runtime artifacts are intentionally ignored by git.

| Artifact | Path | Owner |
| --- | --- | --- |
| Family memory | `research/state/family_memory.json` | recorder / researcher |
| Best summary | `research/state/best_alphas.txt` | recorder |
| Portfolio state | `research/state/portfolio.json` | selection / manual review |
| Decisions log | `research/logs/experiment_decisions.jsonl` | recorder |
| Passed alphas | `research/logs/passed_alphas.csv` | recorder |
| Failed alphas | `research/logs/failed_alphas.csv` | recorder |
| Validation reports | `research/logs/validation_reports.*` | validation command |
| Robustness reports | `research/logs/robustness_reports.jsonl` | `robustness-check` command |
| Final selection state | `research/state/latest_final_selection_report.json` | selection finalize |
| Final selection history | `research/logs/final_selection_reports.jsonl` | selection finalize |
| Submission tracker | `research/submissions/submitted_alphas.csv` | manual / submission workflow |
| Correlation cache | `research/state/alpha_correlations.json` | `fetch-correlations` command |
| Working notes | `research/notes/hypotheses.md` | researcher |
| Family hypothesis notes | `research/notes/<family>_hypothesis.md` | researcher (required by the `simulate` research gate before a family's first simulation) |
| Genetic algorithm runs | `research/ga/<run>/` | `ga-run` command |

If a result should be shared, summarize it in `docs/` or place a sanitized miniature example under `research/examples/`.

## Passed / Failed Alpha CSV Columns

`passed_alphas.csv` columns (`PASSED_FIELDS` in `app/research.py`): `recorded_at`, `candidate_id`, `family`, `expression`, `result_id`, `sharpe`, `fitness`, `returns`, `drawdown`, `turnover`, `decision`, `source`. `failed_alphas.csv` adds `dominant_bottleneck`, `error_type`, `error`.

`source` is `live` for results fetched from BRAIN by `simulate`, `ga` for BRAIN results found by `python -m app ga-run` (only in `passed_alphas.csv`; see "Genetic Algorithm Runs") and `mock` for rows written under the `MockBrainClient` (`simulate --allow-mock`, `ga-run --allow-mock`); the `simulate` tag is also stored in every `experiment_decisions.jsonl` row. `select-alphas` skips `source=mock` rows and treats `ga` like `live` and reports how many it skipped as `mock_rows_skipped`. A CSV written before the column existed is upgraded on the next append: the header gains `source` and existing rows keep an empty value, which readers treat as `live` (the file is rewritten through a temporary file in the same directory, given the original's permission bits and swapped in with `os.replace`, so an interrupted upgrade leaves the original intact). Readers open these CSVs as `utf-8-sig`, so a UTF-8 BOM left by Excel is ignored and dropped by the rewrite. A header with columns the code does not know, or with a repeated column name, is kept as is; the new rows are appended with that header, their values for missing columns (including `source`) are dropped, and the recorder logs a WARNING. `record-passed-alpha` always writes `live` because it requires a BRAIN alpha id.

`experiment_decisions.jsonl` rows for simulated results carry `latest_vs_parent`; when the parent was found in the decisions log or in one of the CSVs rather than in `family_memory.json`, that block has `reference_found_in` with the path of the file it came from. This is unrelated to `source`: `found_in` / `reference_found_in` name a file, `source` says `live` or `mock`.

## Genetic Algorithm Runs

`python -m app ga-run --run-name <run>` keeps everything under `research/ga/<run>/`. `results.jsonl` is appended to; the other files are written through a temporary file and `os.replace`.

- `config.json`: `created_at`, `template_file`, `template`, `gene_pool`, `settings` (simulation settings override, may be empty), `params` (`population`, `parents`, `generations`, `mutation_rate`, `patience`, `seed`) and `search_space` (number of distinct genomes). A resumed run uses this file, not the command-line options.
- `generation-<g>.json`: the list of genomes (`{slot: value}`) bred for generation `g`, written before any of them is simulated, so a resumed run simulates the same children.
- `results.jsonl`: one row per child: `recorded_at`, `run`, `generation`, `index`, `genome`, `expression`, `result_id` (md5 of the expression, first 12 hex digits), `dedupe_key` (md5 of the expression together with the effective simulation settings: the `.env` settings with the template's `settings` on top), `settings_key` (md5 of those settings alone) and `template_key` (md5 of the template text together with those settings; both only on rows sent to BRAIN), `score` (Fitness minus 1 per failed check; `null` without a Fitness) and `reused`. A row that was sent to BRAIN adds `candidate_id` (`GA_<run>_g<g>_<index>`); a successful one also `alpha_id`, `metrics` (without BRAIN's `raw` payload for live results) and `passed: true` when it passed the pass-alpha gate, a failed one `error_type`, `error` and, when BRAIN rejected the simulation itself (`app.api.SimulationRejected`: a 400 / 422 submit or a final poll status `ERROR` / `FAIL` / `FAILED`), `rejected: true`. A `reused: true` row copies the score of a row with the same `dedupe_key` from some GA run; it was not sent to BRAIN. A failed row is never reused. A rejected expression is sent again until it has been rejected twice under the same `dedupe_key` (`MAX_ERRORS_PER_KEY` in `app/ga.py`); after that it counts as tried without a score, and later children with that key are `reused` rows with `score: null`. Other errors (login, network, 5xx, poll timeout) never make an expression count as tried.
- `state.json`: `generation` (last finished generation), `mean_scores` (one per generation), `status` (`running`, `finished`, `early_stopped`, `exhausted`) and `updated_at`.

`research/ga/.lock` keeps `ga-run` to one process (POSIX only). `research/ga/STOP` pauses every run (written by hand, or by `ga-run` after 10 consecutive simulation errors with the reason inside; rejections count only while no child of the current `template_key` has succeeded in any GA run). Results that pass the pass-alpha gate are also appended to `research/logs/passed_alphas.csv` (after their `results.jsonl` row) with `family=ga:<run>`, `decision=validate_best_candidate`, the BRAIN alpha id as `result_id`, and `source=ga`. GA never writes `family_memory.json`, `experiment_decisions.jsonl` or `failed_alphas.csv`. `python -m app research-brief` reports the newest runs under `ga` (`run_count`, `runs` with status, generation, simulation / error / passed counts and the three best rows; `status` is `unreadable` when a `state.json` cannot be parsed, and `stop_file`).

## Submit Queue Gates

`python -m app select-alphas` writes `outputs/submit_queue.csv` only after:

1. selecting the best representative inside each high-correlation variant cluster,
2. rejecting winners whose expression fingerprint drifts away from the family/hypothesis economic meaning,
3. rejecting winners that are highly similar to already submitted alphas in `research/submissions/submitted_alphas.csv`,
4. rejecting winners whose newest live `pass` / `fail` report in `research/logs/robustness_reports.jsonl` has `verdict=fail` (`incomplete` reports are skipped) (`reject_reason` is `robustness_failed:<variant>=<sharpe ratio>,...`; an alpha without a report is not blocked).

## Robustness Reports

`python -m app robustness-check --candidate-id <id> [--result-id <alpha id>]` appends one JSON object per run to `research/logs/robustness_reports.jsonl`: `recorded_at`, `candidate_id`, `family`, `result_id`, `alpha_id` (the base alpha; `select-alphas` matches on `alpha_id` and `result_id`), `base_sharpe`, `base_settings` (`universe`, `neutralization`), `base_settings_from` (`brain_result` when taken from `metrics.raw.settings`, else `candidate_metadata`), `min_sharpe_ratio` (0.7, the bar of the `universe` variant), `variants` (per variant `name` — `universe`, or `recent_years` with `settings` `{"testPeriod": "P2Y"}`, judged on the `test` block of the BRAIN result and recording its `period_start`; each variant records its `min_ratio`, 0.7 for `universe` and 0.5 for `recent_years`; reports written before this change have a `neutralization` variant instead — the changed `settings`, then `alpha_id`, `sharpe`, `fitness`, `turnover`, `sharpe_ratio`, or `error_type` / `error` / `rejected_by_brain` when the variant failed), `verdict` (`pass`; `fail` when the base Sharpe is not positive, a variant was rejected by BRAIN or kept less than its `min_ratio` of the Sharpe; `incomplete` when a variant got no BRAIN verdict (including a result without a `test` block with a Sharpe) and nothing failed, which blocks nothing) and `source` (`live` / `mock`). Variant simulations are not written to the decisions log, family memory or the passed / failed CSVs.

## Research Gate Inputs

`simulate` reads, before submitting: the `error` text of non-mock rows in `experiment_decisions.jsonl` and `failed_alphas.csv` (BRAIN-rejected fields and operators, minus any name a non-mock row with a Sharpe or fitness used), the per-family count of live rows BRAIN ran or rejected (budget 8: rows with a Sharpe or fitness, `SimulationRejected`, `Simulation failed with status=error|fail|failed` or `Simulation submit failed: status=400|422`; login, 401 / 403 / 429, connection, 5xx, cancelled and poll-timeout errors do not count) and the first live row with a Sharpe (the family root), `research/notes/<family>_hypothesis.md` for a family with no counted row yet, and `windows` / `decays` in `config/fields.json`. Nothing new is written for the gate; see README "研究守門".

Submitted alpha rows should include at least `alpha_id` and `expression`. When `research/state/alpha_correlations.json` holds a BRAIN self-correlation entry for a candidate, that platform number (threshold 0.7) is checked alongside the structural comparison against this CSV (threshold 0.85); either signal crossing its threshold blocks submission, platform first. The CSV also attaches the local record of the matching submitted alpha.

## Correlation Cache

`python -m app fetch-correlations` stores `{"version": 2, "updated_at": ..., "alphas": {alpha_id: {"self": {...}, "prod": {...}}}}`. Each entry keeps `max_correlation`, `min_correlation`, `record_count`, `records` (schema-zipped rows from BRAIN) and `fetched_at`. Pairwise clustering uses `|correlation|` from the `self` records; the submit gate uses the signed `max_correlation`. An entry whose `max_correlation` is `null` (written by `--allow-mock` smoke runs) is ignored by selection, has no `fetched_at` to report, and is refetched on the next live run. `prod` entries are stored for reference only. `correlation_report.md` prints the oldest `fetched_at` so a stale cache is visible.

A file whose `version` is not the current `CACHE_VERSION` (version 1 files may contain `0.0` values written by an early mock client) or that is not valid JSON loads as an empty cache with a warning in the log. Before the next write it is renamed to `alpha_correlations.json.v<old>` or `alpha_correlations.json.corrupt` (a counter is appended when that name exists) and the `fetch-correlations` report lists it as `previous_cache_backup`; nothing is overwritten.

The file is rewritten after every successful fetch (not only at the end of the run), through a temporary file in the same directory swapped in with `os.replace`, so an interrupted run keeps every entry fetched so far and never leaves a half-written cache. Failed fetches are not written; a re-run fetches them again.

Use `--finalize-run` to write the structured final state. Use `--clear-candidates` only after the current candidate input has already been simulated and selected. `passed_alphas.csv` remains cumulative because removing it would erase the candidate pool needed for future clustering.
