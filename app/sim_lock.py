"""One BRAIN simulation at a time across processes.

The genetic algorithm (``ga-run``) and the researcher's ``simulate`` share one BRAIN account. Each
submit-and-poll runs under an exclusive lock on a file in the log directory, so the two never have
simulations in flight at the same time. POSIX only (``fcntl``); elsewhere the lock is a no-op, which
is fine for a single local process.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

try:  # pragma: no cover - platform dependent
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

LOCK_NAME = "brain_simulate.lock"


@contextmanager
def lock_or_fail(path: Path) -> Iterator[None]:
    """Hold an exclusive lock on ``path`` for the ``with`` block, or raise ``RuntimeError`` at once
    when another process holds it. POSIX only, like ``simulation_lock``."""
    if fcntl is None:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError(f"another process holds {path}") from None
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def simulation_lock(log_dir: Path) -> Iterator[None]:
    """Hold the cross-process simulation lock for the duration of the ``with`` block."""
    if fcntl is None:
        yield
        return
    log_dir.mkdir(parents=True, exist_ok=True)
    with (log_dir / LOCK_NAME).open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
