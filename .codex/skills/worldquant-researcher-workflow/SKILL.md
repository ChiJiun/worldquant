---
name: worldquant-researcher-workflow
description: "Run disciplined WorldQuant BRAIN alpha research workflows. Use when Codex should act like a quantitative researcher: read research memory, find market mechanisms, design exactly one alpha experiment, run or prepare BRAIN simulation, parse artifacts, reflect on bottlenecks, update family memory, decide stop/continue/validate/promote, or maintain the repo's researcher workflow."
---

# WorldQuant Researcher Workflow

## Invocation

Use the skill command with an explicit mode when you want to force a loop:

```text
$worldquant-researcher-workflow pass-alpha-search
$worldquant-researcher-workflow pass-alpha-improvement
$worldquant-researcher-workflow literature-scout
$worldquant-researcher-workflow hypothesis-builder
$worldquant-researcher-workflow alpha-designer
$worldquant-researcher-workflow result-reflector
$worldquant-researcher-workflow template-governor
```

If no mode is provided, infer the mode from research memory and the latest artifacts.
If the explicit command and the memory state conflict, follow the explicit command unless it would violate a hard stop condition.

Run every command with the interpreter that has this project installed (`.venv\Scripts\python.exe -m app ...` in the main checkout; the PowerShell examples below use the Anaconda interpreter from the README). `python -m app` below means that interpreter.

## Safety

- `.env` holds the user's BRAIN credentials. Never read, print, copy or commit its values; `python -m app settings` shows only `has_username` / `has_password`.
- `simulate`, `robustness-check`, `login-check`, `result`, `fetch-correlations`, `validate-candidate --refresh` and `record-passed-alpha --fetch-metrics` talk to the live BRAIN API when `WQ_DRY_RUN=false`. Run them only because the user asked for this workflow to run; never inside tests or as a "quick check".
- `WQ_DRY_RUN=true` is the program default and what `.env.example` ships with. Under it every command uses `MockBrainClient`, and six calls are refused: `simulate`, `ga-run`, `robustness-check` and `fetch-correlations` without `--allow-mock`, `record-passed-alpha --fetch-metrics`, `validate-candidate --refresh` (the last two have no override). `simulate --allow-mock` still appends to `research/`, but the recorder tags those rows `source=mock` in `experiment_decisions.jsonl` and in the `source` column of `passed_alphas.csv` / `failed_alphas.csv` (real results are `live`; a CSV written before the column existed is upgraded on the next append, old rows stay blank and count as live), and `select-alphas` skips `source=mock` rows and reports `mock_rows_skipped`. The marker also shows as `metrics.raw.mode=mock` / `metrics.alpha_id=mock-...` in `family_memory.json`, `experiment_decisions.jsonl`, `outputs/simulate_results.jsonl` and `outputs/current_run/results.jsonl`; the `result_id` itself is still the first 12 hex chars of the expression's md5. Family memory protects itself only twice: `_is_better_candidate` never accepts a mock snapshot, so a mock never becomes `global_best`; a family `best_candidate` does accept mocks but the first real result replaces it unconditionally; `recent_candidates` has no protection. Before step 5 run `python -m app settings` and confirm `dry_run=False` and `client_mode=requests`; if it says `dry_run=True`, stop and ask the user instead of simulating. For a deliberate dry-run smoke test set `WQ_RESEARCH_DIR`, `WQ_OUTPUT_DIR`, `WQ_CANDIDATE_FILE` and `WQ_LOG_DIR` to a temporary directory as one-shot shell variables (never in `.env`) and pass `--allow-mock`.
- Do not edit files under `research/state/` or `research/logs/` by hand; the recorder owns them. Hand-maintained files are `research/notes/` and `research/submissions/submitted_alphas.csv` (one row per real submission); manually verified alphas go through `python -m app record-passed-alpha`.

## Core Rule

Replace the junior researcher behavior, not the backtest system.

The LLM owns research judgment:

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

Start every round with the read-only brief (no API calls):

```powershell
C:\Users\USER\anaconda3\python.exe -m app research-brief
```

It condenses research memory into one JSON of bounded size: `global_best`, `top_families` (best live fitness first, with status, failure modes, best candidate and latest lesson), `saturated_families` (families with a submitted alpha or a passed alpha whose cached BRAIN self-correlation is at or above 0.7; do not spend a round tuning these unless the change targets decorrelation), `stopped_families` (most-tested first), `recent_decisions` and `recent_lessons` (both newest first), `recent_families` (the 50 families with the newest live decisions, newest first, whatever their status: rounds, errors, last decision and the best expression with its Sharpe / fitness / turnover; a family the researcher gave up on early is not `stopped` in memory, because the recorder stops a family only after five rounds without improvement, so this list is where earlier weak ideas show up), `research_notes` (the newest 50 file names in `research/notes/`), `research_gate` (the `simulate` gate's limits and the fields / operators BRAIN already rejected; each `recent_families` entry also has `budget_left`), and `ga` (the newest template genetic algorithm runs under `research/ga/`, which simulate on their own outside this workflow; their passed alphas are in `passed_alphas.csv` with `source=ga` and family `ga:<run>`, but not in `family_memory.json`, so `validate-candidate` cannot find them; this workflow never runs `ga-run`). Treat saturated and stopped families as off limits for blind tuning. The brief is printed as one line of compact JSON and never exceeds 20,000 characters; when it would be longer, the `recent_families` expressions go, then entries are cut from the end of each list (the oldest of the recent lists, the lowest-ranked of the ranked ones), and only if that is not enough is every string value longer than 300 characters shortened (names and ids too, not only expressions and lessons; a shortened text ends with `...[truncated N chars]`, so never copy it into a candidate: look the full expression up in `family_memory.json`), and an `_truncated` object at the start says what was cut; `over_budget: true` there means lists were cut below their minimums (possibly to empty, in cut order) and, in the worst case, only `generated_at`, `family_count`, `status_counts` (possibly reduced to the number of distinct statuses) and two counts are left, or nothing but `_truncated`, so open `family_memory.json` or the decisions log for the family you need. `--top` and `--recent` (default 10, at most 100) widen the lists, but the cut still applies; expressions and lesson texts longer than 2000 characters are cut and marked `...[truncated N chars]`. `family_memory.json` and `experiment_decisions.jsonl` are megabytes once research has run for a while, so do not read them whole; open them only to look up a specific family or candidate the brief points to.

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

If `research/` is missing, run:

```powershell
C:\Users\USER\anaconda3\python.exe -m app init-research
```

## Overfitting Guard

The aim is an alpha with an economic reason to work out of sample, not the highest in-sample Fitness. `simulate` enforces the hard part (README "研究守門"); a refused simulate prints `error: research gate: ...`, sends nothing and writes nothing. Do not work around a refusal by renaming the family or nudging a number: do what the message says (stop the family, drop the field, write the note).

- **Hypothesis first.** Before a family's first simulation write `research/notes/<family>_hypothesis.md` with the market mechanism, the observable proxy, the expected direction and horizon, the expected failure modes and how it differs from families in `recent_families`. It must contain the words mechanism, proxy and direction, and the family name may use only letters, digits, `_` and `-`.
- **Simplest root.** The `new_family_root` candidate is the plainest form of the proxy, such as `rank(proxy)` or `group_neutralize(rank(proxy), industry)`, with default settings. If its |Sharpe| is below 0.5 the idea has no signal: stop the family. The gate refuses further simulations of it.
- **Budget.** A family gets 8 live simulations that BRAIN ran or rejected (`budget_left` in `recent_families`; login, throttling, network, cancelled and timeout errors do not count). A gate refusal still uses the round's one simulate, so check the gate's rules before you write the candidate. Spend them on substantively different changes, not on walking one number.
- **Coarse parameters.** `ts_*` lookback windows come only from `windows` in `config/fields.json` (5, 20, 60, 120, 252; 1 is allowed, and `ts_decay_linear` may use `decays`); a weight in a combination is 0.5 or 1. Prefer removing a term to adding one.
- **Blocklist.** `research_gate.invalid_fields` / `invalid_operators` in the brief are names BRAIN already rejected. Never use them; the gate refuses them in every family.
- **Robustness before submission.** Before a candidate is recommended, run `python -m app robustness-check --candidate-id <id>` on it (two live simulations: another universe, and the most recent two years reported separately through BRAIN's `testPeriod`; the universe variant must keep at least 70% of the Sharpe, the recent two years at least 50%). In an unattended round it replaces that round's simulate. `select-alphas` blocks an alpha whose latest check failed.
- **Prefer the simpler candidate.** When several variants of a family are within 0.1 Fitness of the best, recommend the one with the fewest terms and tuned numbers.

## One-Round Workflow

The workflow has two loops:

- `pass_alpha_search_loop`: search for the first candidate that can plausibly pass validation.
- `pass_alpha_improvement_loop`: improve an already pass-worthy candidate until it is ready to submit.

Perform one loop at a time.

## Loop Policy

- In `pass_alpha_search_loop`, keep proposing new families until one family produces a pass-worthy candidate or the family is abandoned.
- If a family is abandoned, write that outcome into research memory and immediately continue searching with a new family.
- In `pass_alpha_improvement_loop`, stay on the same family and change only one design dimension at a time.
- If the pass-worthy family can no longer improve meaningfully, freeze the best candidate for that family and stop tuning that family.
- The overall workflow stops only when a pass-worthy candidate is finalized, the user stops it, or the invocation safety limit is reached.

1. Diagnose current state.
   - Identify best global candidate, best family candidate, recent failures, and stopped families.
   - If any candidate has `Fitness > 1.2` and `Turnover < 40`, prioritize validation over more tuning.
   - Once a family has a pass-worthy candidate, stay in `pass_alpha_improvement_loop` until validation blocks clear or the family is stopped.
   - Read the Overfitting Guard section above before designing anything. Before opening a new family (`changed_dimension` `new_family_root`), compare the idea with `recent_families` and the `research_notes` file names. Do not reopen an idea that already came back weak under a new family name: continue that family with a substantively different change (keeping its family name and a parent), or pick a different idea.

2. Choose exactly one mode:
   - `literature_scout`: find mechanism, no formula.
   - `hypothesis_builder`: produce falsifiable family hypothesis, no formula.
   - `alpha_designer`: produce exactly one expression.
   - `result_reflector`: analyze latest result and choose one next action.
   - `template_governor`: promote only robust families into templates.

3. For alpha design, obey hard constraints:
   - Output exactly one alpha.
   - Change only one design dimension from the parent.
   - A simulation setting override counts as a design dimension. Do not change formula and settings in the same experiment unless the user explicitly asks.
   - Preserve the family mechanism.
   - Use only supported fields/operators from `config/fields.json`.
   - Do not copy public formulas directly.
   - Do not use `rank()` when amplitude is the edge unless prior reflection explicitly asks for it.
   - Do not add filters unless the dominant bottleneck justifies it.

4. Write or update one candidate in `data/candidates.jsonl`.
   Include:
   - `candidate_id`
   - `family`
   - `expression`
   - `parent_candidate_id`
   - `changed_dimension`
   - `notes`

5. Run at most one simulation unless the user explicitly asks for a batch. Check the client mode first (see Safety): `settings` must show `dry_run=False` and `client_mode=requests`. Under `dry_run=True` the command is refused unless `--allow-mock` is passed, and a mock run belongs in a temporary `WQ_RESEARCH_DIR` / `WQ_OUTPUT_DIR` / `WQ_CANDIDATE_FILE` / `WQ_LOG_DIR` set as one-shot shell variables, not the real research logs. If `settings` shows `dry_run=True`, stop and ask the user.

```powershell
C:\Users\USER\anaconda3\python.exe -m app settings
C:\Users\USER\anaconda3\python.exe -m app simulate --limit 1 --current-run
```

Strategy/simulation settings should not be stored in `.env`. `.env` is for credentials, API paths, timeouts, and local paths. The LLM should choose strategy settings per candidate or per run.

Preferred candidate-level form:

```json
{
  "candidate_id": "A_settings_001",
  "family": "cashflow_quality",
  "expression": "rank(cashflow / assets)",
  "parent_candidate_id": "A_settings_000",
  "changed_dimension": "truncation_0.08_to_0.05",
  "simulation_settings": {
    "instrument_type": "EQUITY",
    "region": "USA",
    "universe": "TOP3000",
    "language": "FASTEXPR",
    "decay": 0,
    "delay": 1,
    "truncation": 0.05,
    "neutralization": "INDUSTRY",
    "pasteurization": "ON",
    "lookback": 0,
    "max_trade": "OFF",
    "max_position": "OFF"
  }
}
```

The LLM may also choose per-run BRAIN settings when that is the single tested dimension:

```powershell
C:\Users\USER\anaconda3\python.exe -m app simulate --limit 1 --current-run `
  --instrument-type EQUITY `
  --region USA `
  --universe TOP3000 `
  --language FASTEXPR `
  --decay 0 `
  --delay 1 `
  --truncation 0.08 `
  --neutralization INDUSTRY `
  --pasteurization ON `
  --lookback 0 `
  --max-trade OFF `
  --max-position OFF
```

Supported per-run setting dimensions:

- Instrument Type: `--instrument-type`
- Region: `--region`
- Universe: `--universe`
- Language: `--language`
- Decay: `--decay`
- Delay: `--delay`
- Truncation: `--truncation`
- Neutralization: `--neutralization`
- Pasteurization: `--pasteurization`
- Lookback: `--lookback`
- Max Trade: `--max-trade`
- Max Position: `--max-position`

If a setting is overridden, include it in `changed_dimension` and `notes` in `data/candidates.jsonl`.

6. Read new artifacts from `outputs/current_run/` and `research/`.
   Run `python -m app attribute --candidate-id <id>` to get the child-vs-parent metric deltas and verdict instead of eyeballing them; the same block is stored as `latest_vs_parent` in `research/logs/experiment_decisions.jsonl`. `incomparable` means the parent has no metrics (an error row), not a neutral change.
   When a candidate's platform checks are still PENDING, run `python -m app validate-candidate --candidate-id <id> --refresh` to re-fetch the alpha and its self-correlation before deciding. Pass `--result-id <alpha id>` to `attribute` or `validate-candidate` when the same `candidate_id` was reused across families (the report warns when that happened and no `--result-id` was given). `attribute --result-id <alpha id>` or `validate-candidate --result-id <alpha id>` alone looks the alpha up across every family instead of only the global best.

7. Reflect with the taxonomy in `docs/research-policy.md` (path relative to the repository root; shared with the Claude Code skill under `.claude/skills/`).
   Decide exactly one next action:
   - `test_formula`
   - `validate_checks`
   - `stop_family`
   - `promote_template`

   When the action is `stop_family`, write `research/notes/<family>_stop.md` with the best expression tried, its metrics and why the family stopped, so later rounds see it in `research_notes`.

8. Before recommending submission, run `python -m app robustness-check --candidate-id <id>` (live, two simulations; see Overfitting Guard), then the selection gate:
   - select the best representative inside each high-correlation variant cluster
   - verify the candidate still preserves the family/hypothesis economic meaning
   - compare against `research/submissions/submitted_alphas.csv`
   - only use `outputs/submit_queue.csv` as the recommended submission list
   - when the round is complete, run `select-alphas --finalize-run --clear-candidates` so the next workflow can continue from `research/state/latest_final_selection_report.json`

## Artifact Discipline

Do not create a new file or directory for every research step.

Use these fixed files/directories:

- `data/candidates.jsonl`: overwrite with the next single candidate.
- `outputs/current_run/`: overwrite the latest simulation snapshot.
- `outputs/simulate_results.jsonl`: append cumulative live results.
- `outputs/simulate_errors.jsonl`: append cumulative errors.
- `research/state/family_memory.json`: current research memory.
- `research/logs/experiment_decisions.jsonl`: append decisions.
- `research/logs/passed_alphas.csv` and `research/logs/failed_alphas.csv`: append candidate classification.
- `research/state/best_alphas.txt`: overwrite best summary.
- `research/submissions/submitted_alphas.csv`: local submitted-alpha registry used to block high-correlation resubmissions.
- `research/state/latest_final_selection_report.json`: latest structured final selection state for workflow continuation.
- `research/logs/final_selection_reports.jsonl`: append-only final selection history.
- `outputs/submit_queue.csv`: final recommended submission queue after variant, economic-meaning, and submitted-correlation gates.

Do not create ad hoc Markdown reports, extra analysis files, new prompt files, or per-round notes unless the user explicitly asks; the `stop_family` note in step 7 and the family hypothesis note required by the Overfitting Guard are the exceptions.

Validation commands should print to stdout by default. Use `--write-artifact` only when the user explicitly asks to persist validation reports.

## Memory Discipline

When an experiment teaches something reusable, write it into `research/state/family_memory.json` instead of creating a new file.

Useful lessons include:

- a one-change experiment materially improved or worsened Sharpe, Fitness, turnover, drawdown, or sub-universe checks
- a design direction repeatedly causes the same failure
- a family reaches a stop rule
- a candidate reaches submit-worthy validation

Keep lessons compact and action-oriented: what changed, what improved/worsened, and how the next researcher should use it.

## Stop Condition

Do not stop the workflow just because one experiment finished.

Continue the loop until one of these is true:

- A candidate is submit-worthy: platform checks are acceptable, Fitness and Sharpe are near or above submission thresholds, turnover is acceptable, weight concentration passes, sub-universe Sharpe passes, and self-correlation is not blocking.
- The family stop rule triggers: five consecutive variants without meaningful improvement, three repeated dominant failures, a root with |Sharpe| below 0.5, or the family's 8-simulation budget is used up.
- The user explicitly stops the workflow.
- A safety limit for the current invocation is reached; in that case, report the current best candidate and the exact next action, but do not call the research complete.

When a candidate improves but is not submit-worthy, output `next_action.type = "test_formula"` and keep the family in development.

## Output Format

When acting as the researcher agent, end with compact JSON plus a short summary:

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

Use `docs/research-policy.md` (relative to the repository root) for the full policy and failure taxonomy. The Claude Code
version of this skill lives in `.claude/skills/worldquant-researcher-workflow/SKILL.md`; keep the two in sync when the loop changes.

The PowerShell examples above use the Anaconda interpreter from the README; any interpreter that has this project installed
works (for example `.venv\Scripts\python.exe`). The refused dry-run commands, the `source=mock` tagging and the one-shot
environment variables for a smoke test are listed under Safety at the top of this file.
