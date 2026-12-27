"""One job at a time per customer.

A connector that logs in as the customer (SPID) must not run twice at once for
the same codice fiscale: the portal allows one session per user, so two jobs
end each other's session and each one sends the customer another SPID request.
The second job is refused at once, before any request leaves, with
`rate_limited / subject_busy`: the caller retries later, the customer's phone
stays quiet.

Where the lock lives:
  * one process (the CLI, a Lambda container, the worker pod): in memory;
  * several processes on one machine: PA_BRIDGE_LOCK_DIR=<dir>, one flock'd
    file per customer;
  * several Lambdas: not a lock but the queue. An SQS FIFO queue with
    MessageGroupId = message_group_id(cf) never hands two messages of the same
    group to two consumers at once. That is the production path; it is
    described here and in deploy/template.yaml, not built.

Lock names and group ids are a hash of the codice fiscale, never the code
itself: they end up in file names, logs and queue metadata.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Protocol

from .envelope import RateLimited

BUSY_RETRY_AFTER_S = 30.0


class SubjectBusy(RateLimited):
    def __init__(self) -> None:
        super().__init__(
            "another job is already running for this customer; running a second one would end its session "
            "and send the customer another SPID request",
            reason="subject_busy",
            retry_after=BUSY_RETRY_AFTER_S,
            details={"retry_after_s": BUSY_RETRY_AFTER_S},
        )


def key(codice_fiscale: str) -> str:
    return hashlib.sha256(f"pa-bridge|{codice_fiscale.upper()}".encode()).hexdigest()[:32]


def message_group_id(codice_fiscale: str) -> str:
    """For an SQS FIFO producer: same customer, same group, so never two in flight."""
    return key(codice_fiscale)


class Locks(Protocol):
    def acquire(self, k: str) -> bool: ...
    def release(self, k: str) -> None: ...


class MemoryLocks:
    def __init__(self) -> None:
        self._held: set[str] = set()
        self._guard = threading.Lock()

    def acquire(self, k: str) -> bool:
        with self._guard:
            if k in self._held:
                return False
            self._held.add(k)
            return True

    def release(self, k: str) -> None:
        with self._guard:
            self._held.discard(k)


class FileLocks:
    """flock on <dir>/<key>.lock. The kernel drops the lock if the process dies."""

    def __init__(self, directory: str | Path) -> None:
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._fds: dict[str, int] = {}
        self._guard = threading.Lock()

    def acquire(self, k: str) -> bool:
        with self._guard:
            if k in self._fds:
                return False
            fd = os.open(self.dir / f"{k}.lock", os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                return False
            self._fds[k] = fd
            return True

    def release(self, k: str) -> None:
        with self._guard:
            fd = self._fds.pop(k, None)
        if fd is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)  # the file stays: deleting it would race with the next locker
            os.close(fd)


_memory = MemoryLocks()
_files: dict[str, FileLocks] = {}


def from_env() -> Locks:
    d = os.environ.get("PA_BRIDGE_LOCK_DIR")
    if not d:
        return _memory
    return _files.setdefault(d, FileLocks(d))


@contextmanager
def hold(codice_fiscale: str, locks: Locks | None = None) -> Iterator[None]:
    locks = locks or from_env()
    k = key(codice_fiscale)
    if not locks.acquire(k):
        raise SubjectBusy()
    try:
        yield
    finally:
        locks.release(k)
