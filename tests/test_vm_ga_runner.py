"""Tests for deploy/vm/run_ga.sh with a fake interpreter: nothing reaches BRAIN."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "deploy" / "vm" / "run_ga.sh"

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None,
    reason="the VM script is a POSIX shell script",
)

FAKE_PYTHON = r'''
import json, os, sys
args = sys.argv[1:]
if args[:3] == ["-m", "app", "settings"]:
    print(os.environ.get("FAKE_SETTINGS", "dry_run=False\nclient_mode=requests\nhas_username=True\nhas_password=True"))
    sys.exit(0)
with open(os.environ["FAKE_RECORD"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps(args) + "\n")
sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
'''


@pytest.fixture()
def sandbox(tmp_path: Path):
    fake = tmp_path / "fake-python"
    fake.write_text(f"#!{sys.executable}\n{FAKE_PYTHON}", encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    record = tmp_path / "calls.jsonl"

    def run(**extra: str) -> subprocess.CompletedProcess[str]:
        env = {key: value for key, value in os.environ.items() if not key.startswith(("WQ_", "FAKE_"))}
        env.update(
            {
                "HOME": str(tmp_path / "home"),
                "WQ_RUNNER_ENV_FILE": str(tmp_path / "no-env"),
                "WQ_RUNNER_PYTHON": str(fake),
                "WQ_GA_LOG_DIR": str(tmp_path / "logs"),
                "WQ_GA_TEMPLATE": str(tmp_path / "template.json"),
                "FAKE_RECORD": str(record),
            }
        )
        env.update(extra)
        return subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60, check=False)

    def calls():
        import json

        return [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()] if record.exists() else []

    return tmp_path, run, calls


def test_starts_ga_run_forever_with_the_template(sandbox):
    tmp_path, run, calls = sandbox
    (tmp_path / "template.json").write_text("{}", encoding="utf-8")

    result = run(WQ_GA_RUN_NAME="main", WQ_GA_EXTRA_ARGS="--population 40 --parents 10")

    assert result.returncode == 0
    assert calls() == [
        ["-m", "app", "ga-run", "--run-name", "main", "--forever", "--template", str(tmp_path / "template.json"), "--population", "40", "--parents", "10"]
    ]
    assert "end: ga-run exit=0" in (tmp_path / "logs" / "ga.log").read_text(encoding="utf-8")


def test_without_a_template_file_it_resumes_the_existing_run(sandbox):
    _tmp_path, run, calls = sandbox

    assert run().returncode == 0
    assert calls() == [["-m", "app", "ga-run", "--run-name", "ga", "--forever"]]


@pytest.mark.parametrize("missing", ["dry_run=False", "client_mode=requests", "has_username=True", "has_password=True"])
def test_preflight_refuses_a_setup_that_is_not_live(sandbox, missing):
    tmp_path, run, calls = sandbox
    lines = ["dry_run=False", "client_mode=requests", "has_username=True", "has_password=True"]
    settings = "\n".join(line for line in lines if line != missing)

    result = run(FAKE_SETTINGS=settings)

    assert result.returncode == 3
    assert calls() == []
    assert f"does not show {missing}" in (tmp_path / "logs" / "ga.log").read_text(encoding="utf-8")


def test_a_second_launcher_skips_while_one_holds_the_lock(sandbox):
    import fcntl

    tmp_path, run, calls = sandbox
    (tmp_path / "logs").mkdir()
    with open(tmp_path / "logs" / "run_ga.lock", "a") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        result = run()

    assert result.returncode == 0
    assert calls() == []
    assert "skip: another run_ga.sh" in (tmp_path / "logs" / "ga.log").read_text(encoding="utf-8")


def test_ga_run_exit_code_is_passed_through(sandbox):
    _tmp_path, run, _calls = sandbox

    assert run(FAKE_EXIT="1").returncode == 1
