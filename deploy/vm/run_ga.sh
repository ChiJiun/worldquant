#!/usr/bin/env bash
# Keep the template genetic algorithm (`python -m app ga-run --forever`) running on a Linux VM.
#
# cron calls this every few minutes under `flock -n`, so at most one ga-run is alive and a crashed
# or rebooted one comes back on the next tick. ga-run resumes from research/ga/<run>/ by itself,
# simulates one alpha at a time and shares the BRAIN simulation lock with the researcher's
# `simulate`. Setup and operation: deploy/vm/README.md ("Genetic algorithm").
#
# Exit codes: 0 ga-run ended (paused, finished, used up the search space) or another run_ga.sh is
# already running, 2 bad setup, 3 refused by
# the preflight (not a live, credentialed setup), otherwise ga-run's own exit code (1 on an error,
# for example after it wrote research/ga/STOP because of repeated simulation errors).
set -uo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$REPO_DIR" || exit 2

# Shared with the researcher runner: WQ_GA_* settings may live in the same untracked file.
RUNNER_ENV="${WQ_RUNNER_ENV_FILE:-$HOME/.config/wq-runner/env}"
if [ -f "$RUNNER_ENV" ]; then
  set -a
  # shellcheck disable=SC1090
  . "$RUNNER_ENV"
  set +a
fi

PYTHON="${WQ_RUNNER_PYTHON:-.venv/bin/python}"
TEMPLATE="${WQ_GA_TEMPLATE:-research/ga/templates/default.json}"
RUN_NAME="${WQ_GA_RUN_NAME:-ga}"
LOG_DIR="${WQ_GA_LOG_DIR:-$REPO_DIR/logs/ga}"
# Optional extra ga-run options for a new run, for example "--population 40 --parents 10".
read -r -a EXTRA_ARGS <<<"${WQ_GA_EXTRA_ARGS:-}"

mkdir -p "$LOG_DIR" || exit 2
LOG="$LOG_DIR/ga.log"

log() {
  printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >>"$LOG"
}

# One launcher at a time, also when someone starts it by hand while cron runs it: two ga-run
# processes on the same run would breed and simulate the same children. ga-run inherits fd 9, so
# the lock lasts as long as it runs.
exec 9>>"$LOG_DIR/run_ga.lock" || exit 2
if ! flock -n 9; then
  log "skip: another run_ga.sh holds $LOG_DIR/run_ga.lock"
  exit 0
fi

# Preflight: only a live, credentialed setup may run (same check as run_research_round.sh).
if ! settings="$("$PYTHON" -m app settings 2>&1)"; then
  log "error: '$PYTHON -m app settings' failed: $(printf '%s' "$settings" | tail -n 1)"
  exit 2
fi
for want in "dry_run=False" "client_mode=requests" "has_username=True" "has_password=True"; do
  if ! grep -qxF "$want" <<<"$settings"; then
    log "refuse: settings does not show $want"
    exit 3
  fi
done

args=(-m app ga-run --run-name "$RUN_NAME" --forever)
if [ -f "$TEMPLATE" ]; then
  args+=(--template "$TEMPLATE")
fi
args+=("${EXTRA_ARGS[@]}")

log "start: $PYTHON ${args[*]}"
"$PYTHON" "${args[@]}" >>"$LOG" 2>&1
status=$?
log "end: ga-run exit=$status"
exit "$status"
