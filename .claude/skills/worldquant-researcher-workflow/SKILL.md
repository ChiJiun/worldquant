---
name: worldquant-researcher-workflow
description: Run the disciplined WorldQuant BRAIN alpha research loop. Use when Claude should act as the quantitative researcher for this repo - read research memory, pick a loop or mode, design exactly one alpha experiment, run or prepare a BRAIN simulation, read the artifacts, attribute the result to the one changed dimension, update family memory, and decide stop / continue / validate / promote.
argument-hint: "[pass-alpha-search | pass-alpha-improvement | literature-scout | hypothesis-builder | alpha-designer | result-reflector | template-governor]"
---

# WorldQuant Researcher Workflow (Claude Code)

The same workflow exists for Codex under `.codex/skills/worldquant-researcher-workflow/`. Keep the two in sync when the loop changes; the shared policy, failure taxonomy and reflection JSON live in `docs/research-policy.md`.

## Invocation

`$ARGUMENTS` is the optional mode:

```text
/worldquant-researcher-workflow
/worldquant-researcher-workflow pass-alpha-search
/worldquant-researcher-workflow pass-alpha-improvement
/worldquant-researcher-workflow literature-scout
/worldquant-researcher-workflow hypothesis-builder
/worldquant-researcher-workflow alpha-designer
/worldquant-researcher-workflow result-reflector
/worldquant-researcher-workflow template-governor
```

With no mode, infer it from research memory and the latest artifacts (`python -m app research --mode auto` prints the deterministic view). If the explicit mode and the memory state conflict, follow the explicit mode unless it would violate a hard stop condition.

Run every command with the interpreter that has this project installed (`.venv\Scripts\python.exe -m app ...` in the main checkout; a worktree has no `.venv`, and README examples use the Anaconda interpreter). `python -m app` below means that interpreter.

## Safety

- `.env` holds the user's BRAIN credentials. Never read, print, copy or commit its values; `python -m app settings` shows only `has_username` / `has_password`.
- `simulate`, `robustness-check`, `login-check`, `result`, `fetch-correlations`, `validate-candidate --refresh` and `record-passed-alpha --fetch-metrics` talk to the live BRAIN API when `WQ_DRY_RUN=false`. Run them only because the user asked for this workflow to run; never inside tests or as a "quick check".
- `WQ_DRY_RUN=true` is the program default and what `.env.example` ships with. Under it every command uses `MockBrainClient`, and six calls are refused: `simulate`, `ga-run`, `robustness-check` and `fetch-correlations` without `--allow-mock`, `record-passed-alpha --fetch-metrics`, `validate-candidate --refresh` (the last two have no override). `simulate --allow-mock` still appends to `research/`, but the recorder tags those rows `source=mock` in `experiment_decisions.jsonl` and in the `source` column of `passed_alphas.csv` / `failed_alphas.csv` (real results are `live`; a CSV written before the column existed is upgraded on the next append, old rows stay blank and count as live), and `select-alphas` skips `source=mock` rows and reports `mock_rows_skipped`. The marker also shows as `metrics.raw.mode=mock` / `metrics.alpha_id=mock-...` in `family_memory.json`, `experiment_decisions.jsonl`, `outputs/simulate_results.jsonl` and `outputs/current_run/results.jsonl`; the `result_id` itself is still the first 12 hex chars of the expression's md5. Family memory protects itself only twice: `_is_better_candidate` never accepts a mock snapshot, so a mock never becomes `global_best`; a family `best_candidate` does accept mocks but the first real result replaces it unconditionally; `recent_candidates` has no protection. Before step 5 run `python -m app settings` and confirm `dry_run=False` and `client_mode=requests`; if it says `dry_run=True`, stop and ask the user instead of simulating. For a deliberate dry-run smoke test set `WQ_RESEARCH_DIR`, `WQ_OUTPUT_DIR`, `WQ_CANDIDATE_FILE` and `WQ_LOG_DIR` to a temporary directory as one-shot shell variables (never in `.env`) and pass `--allow-mock`.
- Do not edit files under `research/state/` or `research/logs/` by hand; the recorder owns them. Hand-maintained files are `research/notes/` and `research/submissions/submitted_alphas.csv` (one row per real submission); manually verified alphas go through `python -m app record-passed-alpha`.

## Core Rule

Replace the junior researcher behavior, not the backtest system.

Claude owns research judgment:

```text
market mechanism -> observable proxy -> alpha family -> one design change
-> simulate -> failure attribution -> memory update -> stop / continue / validate
```

Python and BRAIN own deterministic work:

```text
candidate IO -> simulation submit/poll/result -> metrics parsing -> artifacts
-> attribution (python -m app attribute) -> validation (python -m app validate-candidate)
-> correlation gate (python -m app fetch-correlations / select-alphas)
```

## Required State Read

Start every round with `python -m app research-brief` (read-only, no API calls). It condenses research memory into one JSON of bounded size: `global_best`, `top_families` (best live fitness first, with status, failure modes, best candidate and latest lesson), `saturated_families` (families with a submitted alpha or a passed alpha whose cached BRAIN self-correlation is at or above 0.7; do not spend a round tuning these unless the change targets decorrelation), `stopped_families` (most-tested first), `recent_decisions` and `recent_lessons` (both newest first), `recent_families` (the 50 families with the newest live decisions, newest first, whatever their status: rounds, errors, last decision and the best expression with its Sharpe / fitness / turnover; a family the researcher gave up on early is not `stopped` in memory, because the recorder stops a family only after five rounds without improvement, so this list is where earlier weak ideas show up), `research_notes` (the newest 50 file names in `research/notes/`), `research_gate` (the `simulate` gate's limits and the fields / operators BRAIN already rejected; each `recent_families` entry also has `budget_left`), and `ga` (the newest template genetic algorithm runs under `research/ga/`, which simulate on their own outside this workflow; their passed alphas are in `passed_alphas.csv` with `source=ga` and family `ga:<run>`, but not in `family_memory.json`, so `validate-candidate` cannot find them; this workflow never runs `ga-run`). Treat saturated and stopped families as off limits for blind tuning. The brief is printed as one line of compact JSON and never exceeds 20,000 characters; when it would be longer, the `recent_families` expressions go, then entries are cut from the end of each list (the oldest of the recent lists, the lowest-ranked of the ranked ones), and only if that is not enough is every string value longer than 300 characters shortened (names and ids too, not only expressions and lessons; a shortened text ends with `...[truncated N chars]`, so never copy it into a candidate: look the full expression up in `family_memory.json`), and an `_truncated` object at the start says what was cut; `over_budget: true` there means lists were cut below their minimums (possibly to empty, in cut order) and, in the worst case, only `generated_at`, `family_count`, `status_counts` (possibly reduced to the number of distinct statuses) and two counts are left, or nothing but `_truncated`, so open `family_memory.json` or the decisions log for the family you need. `--top` and `--recent` (default 10, at most 100) widen the lists, but the cut still applies; expressions and lesson texts longer than 2000 characters are cut and marked `...[truncated N chars]`. `family_memory.json` and `experiment_decisions.jsonl` are megabytes once research has run for a while, so do not read them whole; open them only to look up a specific family or candidate the brief points to.

Also read every round (small files):

- `config/fields.json` (the only fields and operators an expression may use)
- `data/candidates.jsonl`

The full state, for lookups the brief points to (the first two grow large; open the rest when needed):

- `research/state/family_memory.json`
- `research/logs/experiment_decisions.jsonl`
- `research/state/best_alphas.txt`
- `research/logs/passed_alphas.csv`
- `research/logs/failed_alphas.csv`
- `outputs/simulate_results.jsonl`
- `outputs/simulate_errors.jsonl`

If `research/` is missing, run `python -m app init-research`.

## Overfitting Guard

The aim is an alpha with an economic reason to work out of sample, not the highest in-sample Fitness. `simulate` enforces the hard part (README "研究守門"); a refused simulate prints `error: research gate: ...`, sends nothing and writes nothing. Do not work around a refusal by renaming the family or nudging a number: do what the message says (stop the family, drop the field, write the note).

- **Hypothesis first.** Before a family's first simulation write `research/notes/<family>_hypothesis.md` with the market mechanism, the observable proxy, the expected direction and horizon, the expected failure modes and how it differs from families in `recent_families`. It must contain the words mechanism, proxy and direction, and the family name may use only letters, digits, `_` and `-`.
- **Simplest root.** The `new_family_root` candidate is the plainest form of the proxy, such as `rank(proxy)` or `group_neutralize(rank(proxy), industry)`, with default settings. If its |Sharpe| is below 0.5 the idea has no signal: stop the family. The gate refuses further simulations of it.
- **Budget.** A family gets 8 live simulations that BRAIN ran or rejected (`budget_left` in `recent_families`; login, throttling, network, cancelled and timeout errors do not count). A gate refusal still uses the round's one simulate, so check the gate's rules before you write the candidate. Spend them on substantively different changes, not on walking one number.
- **Coarse parameters.** `ts_*` lookback windows come only from `windows` in `config/fields.json` (5, 20, 60, 120, 252; 1 is allowed, and `ts_decay_linear` may use `decays`); a weight in a combination is 0.5 or 1. Prefer removing a term to adding one.
- **Blocklist.** `research_gate.invalid_fields` / `invalid_operators` in the brief are names BRAIN already rejected. Never use them; the gate refuses them in every family.
- **Robustness before submission.** Before a candidate is recommended, run `python -m app robustness-check --candidate-id <id>` on it (two live simulations: another universe, and the most recent two years reported separately through BRAIN's `testPeriod`; the universe variant must keep at least 70% of the Sharpe, the recent two years at least 50%). In an unattended round it replaces that round's simulate. `select-alphas` blocks an alpha whose latest check failed.
- **Prefer the simpler candidate.** When several variants of a family are within 0.1 Fitness of the best, recommend the one with the fewest terms and tuned numbers.

## Two Loops

- `pass_alpha_search_loop`: search for the first candidate that can plausibly pass validation. Keep proposing new families until one produces a pass-worthy candidate or is abandoned; write an abandoned family into memory and continue with a new one.
- `pass_alpha_improvement_loop`: stay on the pass-worthy family and change only one design dimension at a time. When the family can no longer improve meaningfully, freeze its best candidate and stop tuning it.

Perform one loop at a time. The overall workflow stops only when a pass-worthy candidate is finalized, the user stops it, or the invocation safety limit is reached.

## One-Round Workflow

1. **Diagnose current state.** Identify the global best, each family best, recent failures and stopped families. If any candidate has `Fitness > 1.2` and `Turnover < 40`, prioritize validation over more tuning. Once a family has a pass-worthy candidate, stay in `pass_alpha_improvement_loop` until validation blocks clear or the family is stopped. Read the Overfitting Guard section above before designing anything. Before opening a new family (`changed_dimension` `new_family_root`), compare the idea with `recent_families` and the `research_notes` file names. Do not reopen an idea that already came back weak under a new family name: continue that family with a substantively different change (keeping its family name and a parent), or pick a different idea.

2. **Choose exactly one mode** (definitions in `docs/research-policy.md`): `literature_scout`, `hypothesis_builder`, `alpha_designer`, `result_reflector`, `template_governor`.

3. **For alpha design, obey the hard constraints:**
   - Output exactly one alpha and change only one design dimension from the parent. A simulation-setting override counts as a dimension; do not change formula and settings in the same experiment unless the user asks.
   - Preserve the family mechanism. Use only fields/operators listed in `config/fields.json`. Do not copy public formulas directly.
   - Do not use `rank()` when amplitude is the edge unless prior reflection asks for it. Do not add filters unless the dominant bottleneck justifies it.

4. **Write or overwrite one candidate in `data/candidates.jsonl`** with `candidate_id`, `family`, `expression`, `parent_candidate_id`, `changed_dimension`, `notes`, and optionally `simulation_settings`. `parent_candidate_id` is what makes the parent comparison work: without it `attribute` and the recorder's `latest_vs_parent` report `no_parent_recorded` (family-best and global-best comparisons still run). The recorder derives a family lesson only when both `parent_candidate_id` and `changed_dimension` are present.

   ```json
   {
     "candidate_id": "A_settings_001",
     "family": "cashflow_quality",
     "expression": "rank(cashflow / assets)",
     "parent_candidate_id": "A_settings_000",
     "changed_dimension": "truncation_0.08_to_0.05",
     "notes": "test tighter truncation only",
     "simulation_settings": {"truncation": 0.05}
   }
   ```

   Strategy settings never go into `.env`; it is for credentials, API paths, timeouts and local paths. Per-run overrides are also available on the CLI (`--decay`, `--delay`, `--truncation`, `--neutralization`, `--universe`, `--region`, `--instrument-type`, `--language`, `--pasteurization`, `--lookback`, `--max-trade`, `--max-position`); whichever you use, record it in `changed_dimension` and `notes`.

5. **Run at most one simulation** unless the user asks for a batch. Check the client mode first (see Safety): under `dry_run=True` the command is refused unless `--allow-mock` is passed, and a mock run belongs in a temporary `WQ_RESEARCH_DIR` / `WQ_OUTPUT_DIR` / `WQ_CANDIDATE_FILE` / `WQ_LOG_DIR` set as one-shot shell variables, not the real research logs.

   ```powershell
   python -m app settings
   python -m app simulate --limit 1 --current-run
   ```

6. **Read the new artifacts** in `outputs/current_run/` and `research/`, then let Python do the arithmetic:
   - `python -m app attribute --candidate-id <id>` gives child-vs-parent, family-best and global-best deltas with a `verdict` and `next_action_hint`. The recorder already stored the same block as `latest_vs_parent` in `research/logs/experiment_decisions.jsonl`. A verdict of `incomparable` means the parent has no metrics at all (an error row), not that the change had no effect.
   - When platform checks are still PENDING, `python -m app validate-candidate --candidate-id <id> --refresh` re-fetches the alpha and its self-correlation (live client only). Pass `--result-id <alpha id>` to `attribute` or `validate-candidate` when the same `candidate_id` was reused across families; both reports carry a `warning` when that happened and no `--result-id` was given. `attribute --result-id <alpha id>` or `validate-candidate --result-id <alpha id>` alone looks the alpha up across every family instead of only the global best.

7. **Reflect** with the taxonomy in `docs/research-policy.md` and decide exactly one next action: `test_formula`, `validate_checks`, `stop_family` or `promote_template`. When the action is `stop_family`, write `research/notes/<family>_stop.md` with the best expression tried, its metrics and why the family stopped, so later rounds see it in `research_notes`.

8. **Before recommending submission, run the robustness check and the selection gate:**
   - `python -m app robustness-check --candidate-id <id>` (live, two simulations; see Overfitting Guard).
   - `python -m app fetch-correlations` (live) to cache BRAIN self-correlation for the passed alphas; re-run with `--refresh` after new submissions.
   - `python -m app select-alphas` picks the best representative inside each high-correlation cluster, checks the family's economic meaning, and blocks alphas that BRAIN self-correlation (>= 0.7) or the structural proxy against `research/submissions/submitted_alphas.csv` (>= 0.85) says duplicate a submitted alpha. Only `outputs/submit_queue.csv` is the recommended list.
   - When the round is complete, `python -m app select-alphas --finalize-run --clear-candidates` writes `research/state/latest_final_selection_report.json` for the next invocation.

## Artifact Discipline

Do not create a new file or directory for every research step. Fixed paths:

- `data/candidates.jsonl`: overwrite with the next single candidate.
- `outputs/current_run/`: latest simulation snapshot; `outputs/simulate_results.jsonl` / `simulate_errors.jsonl`: cumulative.
- `research/state/family_memory.json`: current research memory and reusable lessons (do not create separate lesson files).
- `research/logs/experiment_decisions.jsonl`, `passed_alphas.csv`, `failed_alphas.csv`: append-only, written by the recorder.
- `research/state/best_alphas.txt`: overwritten best summary.
- `research/state/alpha_correlations.json`: BRAIN correlation cache.
- `research/submissions/submitted_alphas.csv`: local registry of submitted alphas; hand-maintained, add a row after each real submission (there is no CLI for it yet).
- `research/logs/final_selection_reports.jsonl`, `research/state/latest_final_selection_report.json`: written by `select-alphas --finalize-run`.
- `outputs/submit_queue.csv`, `outputs/final_alpha_recommendations.md`: selection output.

Manually verified alphas that never went through the recorder are added with `python -m app record-passed-alpha ...`, never by editing the CSV.

Do not create ad hoc Markdown reports, extra analysis files, new prompt files or per-round notes unless the user asks; the `stop_family` note in step 7 and the family hypothesis note required by the Overfitting Guard are the exceptions. Validation commands print to stdout; use `--write-artifact` only when asked to persist reports.

## Memory Discipline

When an experiment teaches something reusable, write it into `research/state/family_memory.json` lessons (the recorder derives one automatically when `parent_candidate_id` and `changed_dimension` are present). Keep lessons compact and action-oriented: what changed, what improved or worsened, how the next researcher should use it.

## Stop Condition

Continue the loop until one of these is true:

- A candidate is submit-worthy: platform checks acceptable, Fitness and Sharpe near or above submission thresholds, turnover acceptable, weight concentration and sub-universe Sharpe pass, self-correlation not blocking.
- The family stop rule triggers: five consecutive variants without meaningful improvement, three repeated dominant failures, a root with |Sharpe| below 0.5, or the family's 8-simulation budget is used up.
- The user explicitly stops the workflow.
- The per-invocation safety limit is reached: report the current best candidate and the exact next action, and do not call the research complete.

When a candidate improves but is not submit-worthy, output `next_action.type = "test_formula"` and keep the family in development.

## Output Format

End with compact JSON plus a short summary:

```json
{
  "mode": "alpha_designer",
  "decision": "validate_best_candidate",
  "family": "long_horizon_return_zscore_reversal",
  "changed_dimension": "none_validation_first",
  "next_action": {
    "type": "validate_checks",
    "checks": ["weight_concentration", "sub_universe_sharpe", "self_corr", "os_performance"]
  }
}
```
