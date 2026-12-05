# logs

Runtime logs. Log files are ignored by git.

`logs/agent/` is the state directory of the unattended VM runner (`deploy/vm/run_research_round.sh`): `runner.log`, the `STOP` kill switch, per-round and self-test output. See `deploy/vm/README.md`.

`logs/ga/ga.log` is the output of `deploy/vm/run_ga.sh` (the genetic algorithm, `python -m app ga-run`) and `logs/ga/run_ga.lock` keeps that script to one copy, and `logs/brain_simulate.lock` is the lock `ga-run` and `simulate` share so that only one simulation is in flight at a time (POSIX only).
