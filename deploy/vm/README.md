# Unattended research rounds on a Linux VM

`run_research_round.sh` runs **one** round of the researcher workflow without a human: it starts Claude Code headless (`claude -p "/worldquant-researcher-workflow [mode]"`), which reads the research memory, writes one candidate, runs a live BRAIN simulation and records the result. Cron calls it repeatedly; `flock` keeps rounds from overlapping.

Nothing here submits an alpha: the CLI has no submit command. The round ends at `outputs/submit_queue.csv`; submission stays a manual step.

## What limits the agent

Two layers. The first one is the one that counts.

**1. `tool_guard.py`, a PreToolUse hook.** Claude Code's hook documentation says PreToolUse "Runs after Claude creates tool parameters and before processing the tool call" and matches every tool name except `EndConversation`. It does not say in so many words that this includes calls that need no permission; the runner's self-test below checks exactly that case, because one of its probes is `echo`, a read-only command Claude Code runs without a prompt. Subagents do not come into it: the `Agent` tool is removed with `--disallowedTools` and blocked by the guard as well. The guard blocks the call (exit code 2) unless it is one of these:

| Tool | Let through |
| --- | --- |
| Bash | Exactly `<python> -m app <subcommand> ...` on one line, run from the repository root, made only of letters, digits, spaces and `_ . , : = @ % + / -`. No quotes, pipes, `;`, `&&`, redirection, variables, `cd`, `cat`, `ls` or any other command. Subcommands: `settings`, `login-check`, `research`, `research-brief`, `init-research`, `simulate`, `robustness-check`, `result`, `attribute`, `validate-candidate`, `fetch-correlations`, `select-alphas`. Not `record-passed-alpha`, not `init-data`, not `ga-run`. |
| Bash, options | Each subcommand has a fixed list of options (`SUBCOMMAND_OPTIONS`). Every option must be spelled out in full (argparse would otherwise accept `--lim` for `--limit`) and may appear once (argparse keeps the last of repeated options); only `fetch-correlations --alpha-id` may repeat. Option values and positional arguments must be plain ids, numbers or words: no `/`, no `..`, no leading `-`. Not offered: `--help`, `simulate --input`, `simulate --expression`, `simulate --family`, `simulate --candidate-id`, `simulate --allow-mock`, `simulate --skip-research-gate` (so the research gate in `simulate` always runs), and `robustness-check` / `fetch-correlations --allow-mock`. |
| Bash, `simulate` | Additionally needs `--limit 1`, so one call sends one candidate from `data/candidates.jsonl`, and is let through once per round (the first call creates a marker file atomically; later calls are blocked). |
| Bash, `robustness-check` | Additionally needs `--candidate-id`. It shares the once-per-round marker with `simulate`: a round runs one `simulate` or one `robustness-check` (two BRAIN simulations of one recorded alpha), not both. |
| Bash, `fetch-correlations` | Additionally needs `--limit N` with N from 1 to 20 (`FETCH_CORRELATIONS_MAX_LIMIT`). Without it the command calls BRAIN once per uncached passed alpha (twice with `--kind both`); `--limit` caps the number of calls in one run, failed calls included. It is not limited to once per round. |
| Read | Paths that resolve (symlinks followed) inside the repository, except `.git/` and any file whose name contains `.env` (backups and swap files included) other than `.env.example`. |
| Edit, Write | `data/candidates.jsonl`, and Markdown files directly in `research/notes/` whose name is letters, digits, `_` and `-` followed by `.md`. No subdirectories, no names starting with `.`, and not `CLAUDE.md`, `AGENTS.md` or `SKILL.md` (any case): Claude Code loads a subdirectory's `CLAUDE.md` once it reads, writes or edits another file in that directory, `@` imports included, without a tool call the guard could see, and treats `.claude/` directories as skills and rules. |
| Grep | Needs a `path` inside the repository that is not the repository root, so it cannot sweep the directory that holds `.env`. Its optional `glob` follows the Glob rule below. |
| Glob | An optional `path` that resolves inside the repository, and a pattern that does not start with `/`, `~` or a drive letter, has no `..` segment and contains no `{` or `}` (a brace alternative such as `{..,x}/*` would expand to `..` or an absolute path after the check). Write `*.md` and `*.json` as two calls instead of `*.{md,json}`. |
| Skill | Only a `skill` field exactly equal to `worldquant-researcher-workflow`. The Skill tool's input fields are not documented, so a denial logs the field names it got (not their values). |
| TodoWrite and the task-list tools | Always. |
| Anything else (WebFetch, WebSearch, Agent, MCP tools, unknown tools) | Never. |

An internal error, malformed input or missing configuration also blocks (tested). The hook is registered with `"onFailure": "block"` and a 20 second timeout, which Claude Code documents as turning a crash or a hang of the hook process into a block; that part is not exercised by the tests or by the self-test below.

**2. Claude Code's own permission settings.** `--permission-mode dontAsk` (a call that would prompt is denied), an allow list of `Bash(<python> -m app *)`, `Edit(./data/candidates.jsonl)` and `Edit(./research/notes/*.md)`, `--disallowedTools "Read(./.env)" "WebFetch" "WebSearch" "Agent"`, and the settings `permissions.blockReadsOutsideWorkingDirectories` / `blockWritesOutsideWorkingDirectories`. Two more settings back up the write rule: `claudeMdExcludes` with `<repo>/research/notes/**` (Claude Code's documentation says it matches absolute paths but does not say whether it covers subdirectory files loaded on demand, so the guard's refusal to write a `CLAUDE.md` is what counts) and `disableSkillShellExecution: true` (no `` !`...` `` shell injection from skills; the workflow skill uses none). No `--dangerously-skip-permissions`. On their own these flags are not enough: Claude Code runs read-only shell commands such as `cat`, `ls` and `grep` without a prompt in every mode, which is why the hook exists.

**The runner checks that the hook really runs.** It first refuses (exit 2) a Claude Code older than 2.1.314, the newest minimum version Claude Code's documentation gives for the settings used here (`blockWritesOutsideWorkingDirectories`; `blockReadsOutsideWorkingDirectories` needs 2.1.257 and `onFailure` 2.1.295; the documentation gives no minimum for `args`, `claudeMdExcludes` or `disableSkillShellExecution`). Before the first round on each combination of Claude Code version and guard digest it asks Claude for two harmless calls, `echo wq-guard-probe` and a read of `/etc/hostname`, and continues only when the guard's log shows both were blocked; it then writes `logs/agent/guard-verified-<version>-<digest>` so later runs skip the check. The digest is the first 12 hex digits of a SHA-256 over the settings JSON the runner builds, `tool_guard.py` and `run_research_round.sh`, so a `git pull` that changes any of them, or a different interpreter path, runs the self-test again before the next round. If they were not both blocked, it writes `logs/agent/STOP` and exits 4. Two exceptions, when the guard logged nothing at all: if `claude` failed (a non-zero exit code, or exit 0 with an error JSON result) with no JSON or at most one turn, Claude never got to work, see "Claude unavailable" below; if the exit code comes from `timeout` itself (124 or 137 when it killed `claude`, 125 to 127 when it failed or could not start `claude`, for example a bad `WQ_RUNNER_TIMEOUT`), it counts as an ordinary failure. Either way the runner exits with that code (see the exit code table for 2, 3 and 4). The self-test and a round classify a `claude` run with the same function (`classify_outcome`). The self-test runs with the live setup like a round, so its simulate marker is created before it starts and the guard blocks every `simulate` in it. A round without a single guard call also writes `STOP` and exits 4, and removes the `guard-verified` file, when it ended successfully or its JSON reports more than one turn; a round that fails with no JSON or at most one turn is treated as Claude being unavailable (see below), unless the exit code comes from `timeout` (124 to 127 or 137), which is an ordinary failure. This errs on the safe side: a round in which the model answers without calling any tool at all is also treated as an unwired hook and pauses the loop until someone deletes `STOP`. A real research round always runs at least `python -m app research`, so this should be rare.

What this does not cover:

- `python -m app` itself reads `.env` and talks to BRAIN; the agent chooses which allowed subcommands to run and with which arguments.
- The agent decides what goes into `data/candidates.jsonl`, so the alpha it simulates is its own choice. That is the point of the loop.
- "One round" is an instruction in the system prompt. What is enforced is one `simulate --limit 1` or one `robustness-check` call per run of the script, in the round only (the self-test blocks all of them), so at most one BRAIN simulation, or two for a robustness check; plus `--max-turns` and the wall-clock timeout.
- The Claude token and, through `.env`, the BRAIN credentials are in the environment or files of the same Unix user the agent runs as. The guard keeps the agent's tools away from them; it is not an operating-system sandbox.
- The guard's rules are covered by tests. Its wiring into a real Claude Code session is checked only by the self-test above, on the machine where the runner runs. The self-test shows that the hook ran and logged a block; it does not separately prove the blocked `echo` never executed (Claude Code documents exit code 2 as blocking the call, and `onFailure: "block"` as making a hook failure do what exit code 2 does).
- The tests that follow symlinks out of the repository need to create a symlink, which Windows usually refuses without extra privileges, so they skip there and run on CI (Ubuntu). A separate test replaces `os.path.realpath` to check, on every platform, that the guard resolves links rather than only normalising the path.
- Claude Code's headless documentation says `--bare` skips hooks and skills and will become the default for `-p` in a future release. If that happens, the self-test fails (no guard log), the runner writes `STOP` and exits 4: safe, but the loop stays paused until the runner is updated.
- Do not clone with a token in the remote URL; the guard blocks reads of `.git/`, but the token would still sit on disk.

## Setup

Requirements: Linux x86_64 or arm64, Python 3.8+ (CI runs 3.11 to 3.13), git, `flock` and `timeout` (util-linux / coreutils), Claude Code 2.1.314 or later (for the settings and `onFailure` used above), and enough memory for it (its documentation asks for 4 GB).

```bash
git clone https://github.com/ChiJiun/worldquant.git ~/worldquant
cd ~/worldquant
python3 -m venv .venv            # Debian/Ubuntu: needs the python3-venv package, or
                                 # `python3 -m venv --without-pip .venv` plus get-pip.py
.venv/bin/python -m pip install -e ".[dev]"
.venv/bin/python -m pytest -q
curl -fsSL https://claude.ai/install.sh | bash   # installs ~/.local/bin/claude
```

Clone on the VM rather than copying a Windows checkout: the script must keep LF line endings.

Then, by hand:

1. **Research data.** `research/`, `data/` and `outputs/` are not in git. Copy them from the machine that has them, or start empty with `python -m app init-research`. Once the VM runs rounds it owns the research state; do not run rounds against a second copy and merge later.
2. **BRAIN credentials.** Create `~/worldquant/.env` from `.env.example` with `WQ_DRY_RUN=false`, `WQ_CLIENT_MODE=requests`, `WQ_USERNAME` and `WQ_PASSWORD`, then `chmod 600 .env`. Check with `.venv/bin/python -m app settings` and `.venv/bin/python -m app login-check`.
3. **Claude login.** Either run `claude auth login` on the VM once (open the printed URL in a browser on any machine and paste the code back), or create a long-lived token with `claude setup-token` and store it:

   ```bash
   mkdir -p ~/.config/wq-runner && chmod 700 ~/.config/wq-runner
   printf 'CLAUDE_CODE_OAUTH_TOKEN=%s\n' '<token>' > ~/.config/wq-runner/env
   chmod 600 ~/.config/wq-runner/env
   ```

   Leave `ANTHROPIC_API_KEY` unset unless API billing is intended: Claude Code prefers it over a subscription login in `-p` mode.
4. **One supervised round.** Run `deploy/vm/run_research_round.sh` in a terminal. The first run does the self-test and then one real round. Read `logs/agent/runner.log`, the newest `logs/agent/round-*.json` and its `.guard.log` before scheduling anything.
5. **Schedule.** One round per hour, never overlapping:

   ```cron
   7 * * * * flock -n /tmp/wq-research.lock $HOME/worldquant/deploy/vm/run_research_round.sh >/dev/null 2>&1
   ```

   The cron line discards output, so `logs/agent/runner.log` is the only place a refused or failed run shows up.

## Operating it

| Task | Command |
| --- | --- |
| Pause | `touch ~/worldquant/logs/agent/STOP` |
| Resume | `rm ~/worldquant/logs/agent/STOP` |
| What happened | `tail -n 30 ~/worldquant/logs/agent/runner.log` |
| Last round's report | newest `~/worldquant/logs/agent/round-*.json`, field `result` |
| What the agent tried | the matching `round-*.guard.log`: one `allow` or `deny` line per tool call |
| Research state | `.venv/bin/python -m app research` |
| Update the code | pause, `git pull --ff-only`, `.venv/bin/python -m pytest -q`, resume (a pull that changes the guard or the runner makes the next run self-test again) |
| Re-run the self-test | `rm ~/worldquant/logs/agent/guard-verified-*` |

Files in `logs/agent/`: `runner.log`, `STOP`, `consecutive_failures`, `claude_unavailable_since`, `guard-verified-<claude version>-<digest>`, and per round `round-<UTC>.json`, `.json.err`, `.guard.log` and `.simulate` (present only when the round's simulate was let through). A self-test leaves `selftest-<UTC>.json`, `.json.err`, `.guard.log` and `.simulate`; its `.simulate` is written by the runner before the self-test starts, always exists, and means the opposite: every simulate was blocked.

## Settings

Set these in `~/.config/wq-runner/env` or in the environment of the cron line.

| Variable | Default | Meaning |
| --- | --- | --- |
| `WQ_RUNNER_MODE` | empty | Skill mode, for example `pass-alpha-improvement`; empty lets the skill infer it from research memory |
| `WQ_RUNNER_MODEL` | empty | Passed as `--model`; empty uses the Claude Code default |
| `WQ_RUNNER_TIMEOUT` | `45m` | Wall-clock limit for one `claude` run (`timeout` syntax); `SIGKILL` follows 30 seconds after `SIGTERM` |
| `WQ_RUNNER_MAX_TURNS` | `80` | Passed as `--max-turns` |
| `WQ_RUNNER_BASH_TIMEOUT_MS` | `1800000` | Exported as `BASH_DEFAULT_TIMEOUT_MS` and `BASH_MAX_TIMEOUT_MS`, so a `simulate` is not cut off at the Bash tool's two-minute default. It must cover two simulations: with the genetic algorithm running, `simulate` may first wait for the GA's simulation to finish (up to `WQ_MAX_POLL_ATTEMPTS` x `WQ_POLL_INTERVAL_SECONDS`, ten minutes by default) and then poll its own for as long; a `simulate` killed while polling leaves a BRAIN simulation that the recorder never sees. A `robustness-check` runs two simulations one after the other and can wait for the GA before each, so in the worst case it needs about twice this; a check cut off by the timeout writes no report |
| `WQ_RUNNER_MAX_FAILURES` | `3` | Consecutive failures before the runner writes `STOP` |
| `WQ_RUNNER_MAX_UNAVAILABLE_HOURS` | `192` | Hours Claude may keep failing before any tool call before the runner writes `STOP` (see "Claude unavailable"); the default outlasts a weekly usage limit |
| `WQ_RUNNER_KEEP_LOGS` | `200` | Number of round (and self-test) file sets kept |
| `WQ_RUNNER_STATE_DIR` | `logs/agent` | Where the files above live |
| `WQ_RUNNER_PYTHON` | `.venv/bin/python` | Interpreter. The agent must type exactly this string, so keep it free of spaces |
| `WQ_RUNNER_CLAUDE` | `claude` | Claude Code executable |
| `WQ_RUNNER_ENV_FILE` | `~/.config/wq-runner/env` | The optional file described above |

The five numeric settings must be positive integers; anything else exits 2 before Claude starts.

## Exit codes

| Code | Meaning | Counted as a failure |
| --- | --- | --- |
| `0` | Round finished, or skipped because `STOP` exists (a `skip:` line is logged) | no |
| `2` | Missing tooling (including a Claude Code older than 2.1.314) or bad configuration | no |
| `3` | Preflight refused: `python -m app settings` did not show `dry_run=False`, `client_mode=requests`, `has_username=True` and `has_password=True` | no |
| `4` | The tool guard did not run or did not block; `STOP` is written at once | `STOP` |
| other, Claude unavailable | Same exit code as the row below, when `claude` failed with no guard call and at most one turn, other than an exit code from `timeout` (124 to 127, 137; see "Claude unavailable") | no; `STOP` after `WQ_RUNNER_MAX_UNAVAILABLE_HOURS` |
| other | Exit code of `claude` or `timeout` (`124` or `137` mean the round hit `WQ_RUNNER_TIMEOUT`; `125` to `127` mean `timeout` itself failed). When `claude` exits with 2, 3 or 4 the runner reports 1 instead, so those three always mean the rows above; `runner.log` keeps the original code | yes |

A round also counts as a failure when `claude` exits 0 but its JSON result has `is_error` true or a `subtype` starting with `error`; the runner then exits 1. Without any guard call and with at most one turn that is "Claude unavailable" instead (see below). `subtype` is listed in the Agent SDK's result message documentation; `is_error` is taken from Claude Code's actual `--output-format json` output, and the documentation does not say that the CLI's JSON matches the SDK's. When they are missing the runner logs `unknown` and goes by the exit code alone. Codes 2 and 3 do not stop the loop: cron keeps calling the script, and each call logs its reason to `runner.log` and exits (the only silent cases are a state directory that cannot be created and a repository directory that cannot be entered).

### Claude unavailable

When `claude` (in the self-test or a round) fails (a non-zero exit code, or exit 0 with an error JSON result) without a single guard call and with no JSON or at most one turn, Claude never got to work: typically the plan's usage limit is reached, the login expired or the network is down. An exit code from `timeout` itself (124 or 137 when it killed `claude`, 125 to 127 when it failed or could not start it) is not counted here even without a guard call: a usage limit fails fast, so a hang or a broken setup is an ordinary failure, and it leaves `claude_unavailable_since` as it is. Nothing ran, so the runner logs an `unavailable:` line, leaves `consecutive_failures` alone and does not write `STOP`; the next scheduled run simply tries again, so rounds resume by themselves once the usage limit resets. Missed hours are not made up: each round starts from the latest research memory, so a pause only means fewer rounds. The time of the first such failure is kept in `claude_unavailable_since`; a passed self-test, a round that ends after at least one guard call (successful or not), and every write of `STOP` and every run skipped because `STOP` exists delete it, so deleting `STOP` restarts the clock. If it is older than `WQ_RUNNER_MAX_UNAVAILABLE_HOURS`, the runner writes `STOP`, because by then the cause is probably not a usage limit; delete `STOP` after fixing it. A file that does not hold a plain epoch second (empty, not a number, or starting with 0) restarts the clock. The runner does not read Claude's error message, so a usage limit and a logged-out Claude look the same here; `runner.log` and the round's `.json` / `.json.err` show which it was. A self-test that fails with more than one turn and no guard call is not "unavailable": the hook did not run, and the runner writes `STOP` and exits 4 as above.

A usage limit hit in the middle of a round, after tool calls, is an ordinary failure. Normally the first round after the limit resets succeeds and clears the count; but if one round needs more than a whole usage window, every round fails midway and the loop stops after `WQ_RUNNER_MAX_FAILURES` of them; lower `WQ_RUNNER_MAX_TURNS` or pick a cheaper `WQ_RUNNER_MODEL` then. If the Claude account has usage credits (extra usage) turned on, reaching a limit does not stop requests: rounds keep running and are billed, and the runner never sees Claude as unavailable.

## Genetic algorithm

`deploy/vm/run_ga.sh` keeps `python -m app ga-run --forever` running next to the hourly rounds, so BRAIN keeps simulating without spending Claude usage. It does not start Claude and the tool guard does not apply to it (the guard refuses `ga-run`). It runs the same preflight as the round runner (exit code 3 unless `python -m app settings` shows a live, credentialed setup) and then runs `ga-run` in the foreground until it ends, appending all output to `logs/ga/ga.log`. Each simulation (submit and poll) holds `logs/brain_simulate.lock`, the same lock the researcher's `simulate` takes, so the two never have a simulation in flight together: a round's `simulate` waits for the GA's current simulation to finish, and the other way round (hence the `WQ_RUNNER_BASH_TIMEOUT_MS` default of 30 minutes). The exception is a connection or system failure after BRAIN accepted the simulation (a poll timeout or an HTTP error while polling): the lock is released while BRAIN may still be running it, so `ga-run` waits ten minutes before its next submit, but a round's `simulate` may go ahead in that time. Only one `ga-run` works on `research/ga` at a time (`research/ga/.lock`); a second one, for example started by hand, prints an `error:` line and exits 1.

Setup:

1. Put a template at `research/ga/templates/default.json` (not in git; see `config/ga_template.example.json` and the `ga-run` part of the main README for the format).
2. Run `WQ_GA_EXTRA_ARGS=--max-simulations=1 deploy/vm/run_ga.sh` once in a terminal: it simulates one child, pauses, and exits 0. Read `logs/ga/ga.log` and `research/ga/ga/results.jsonl`.
3. Schedule it. The script takes `logs/ga/run_ga.lock` itself (a second copy, by cron or by hand, logs a `skip:` line and exits 0), so at most one `ga-run` works on the runs; a run that ended or died (reboot, crash) comes back on the next tick and resumes where it stopped:

   ```cron
   */10 * * * * flock -n /tmp/wq-ga.lock $HOME/worldquant/deploy/vm/run_ga.sh >/dev/null 2>&1
   ```

   The `flock -n` on the cron line only keeps `ga.log` free of a `skip:` line every ten minutes while `ga-run` keeps running.

| Task | Command |
| --- | --- |
| Pause | `touch ~/worldquant/research/ga/STOP` (takes effect before the next submit) |
| Resume | `rm ~/worldquant/research/ga/STOP` |
| What happened | `tail -n 30 ~/worldquant/logs/ga/ga.log` |
| Progress | `.venv/bin/python -m app research-brief`, field `ga` |
| Update the code | pause it as well as the rounds before `git pull` |

`ga-run` writes `research/ga/STOP` itself after 10 consecutive simulation errors (wrong BRAIN credentials, a network or BRAIN outage, or a template or settings BRAIN refuses for every expression; an expired session is renewed by the client and is not an error) and exits 1; later ticks log a `paused` run and exit 0 until the file is deleted. A simulation BRAIN rejects itself (a 400 or 422 submit, or a poll that ends in `ERROR` / `FAIL` / `FAILED`) is not one of those errors once a child of the current template (its text under the current effective settings; editing only `gene_pool` keeps it the same) has succeeded in some GA run: that combination is sent at most twice and then skipped, so a template with a whole invalid gene value still runs to the end. A run whose search space is used up (`exhausted`: every combination has a result or was rejected twice, provided the search space has at most 200,000 combinations; above that `exhausted` only means breeding stopped finding new ones) also ends the loop: later ticks start `ga-run`, find nothing to do and exit 0. Start a new template under a new `WQ_GA_RUN_NAME` then. `logs/ga/ga.log` is not rotated.

Settings, in `~/.config/wq-runner/env` or the cron line:

| Variable | Default | Meaning |
| --- | --- | --- |
| `WQ_GA_TEMPLATE` | `research/ga/templates/default.json` | Template of a new run; when the file is missing `ga-run` is started without `--template`, which only resumes existing runs |
| `WQ_GA_RUN_NAME` | `ga` | `--run-name`; runs are `research/ga/<name>`, `<name>-2`, ... |
| `WQ_GA_EXTRA_ARGS` | empty | Extra `ga-run` options split on spaces, for example `--population 40 --parents 10`; the GA parameters among them (`--population` to `--seed`) only shape new runs |
| `WQ_GA_LOG_DIR` | `logs/ga` | Where `ga.log` goes |
| `WQ_RUNNER_PYTHON` | `.venv/bin/python` | Interpreter (shared with the round runner) |
| `WQ_RUNNER_ENV_FILE` | `~/.config/wq-runner/env` | The optional settings file |

Exit codes: `0` when `ga-run` ended (paused, used up its search space) or another `run_ga.sh` holds the lock, `2` when `python -m app settings` failed or the log directory cannot be created, `3` when the preflight refused, otherwise `ga-run`'s own code (`1` on an error, `2` on a bad option).
