"""Cross-process and in-process file locks for safe incremental group and catalog writes."""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import threading
import time

DEFAULT_MAX_CONCURRENT_GROUPS = 4

_REGISTRY_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.Lock] = {}


class GroupLockError(ValueError):
    """Raised when another writer already holds a group's exclusive lock."""


class ConcurrencyLimitError(ValueError):
    """Raised when the bounded concurrent group-apply slots are all held."""


def _thread_lock_for(path: Path) -> threading.Lock:
    key = os.path.normcase(str(path.resolve()))
    with _REGISTRY_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


def _try_os_lock(fd: int) -> bool:
    if os.name == "nt":
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    import fcntl
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _os_unlock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    else:
        import fcntl
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass


def _open_lock_fd(path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o666)
    os.lseek(fd, 0, os.SEEK_END)
    if os.lseek(fd, 0, os.SEEK_CUR) == 0:
        os.write(fd, b"\0")
    return fd


@contextmanager
def acquire_file_lock(
    path: Path,
    *,
    blocking: bool = True,
    timeout: float = 15.0,
    error_cls: type[Exception] = GroupLockError,
    error_message: str = "LOCKED: lock is held by another writer",
):
    """Acquire an in-process thread lock plus an OS file lock (auto-released on crash)."""
    tlock = _thread_lock_for(path)
    if blocking:
        acquired_thread = tlock.acquire(timeout=timeout)
    else:
        acquired_thread = tlock.acquire(blocking=False)
    if not acquired_thread:
        raise error_cls(error_message)
    fd: int | None = None
    try:
        fd = _open_lock_fd(path)
        deadline = time.monotonic() + max(0.0, timeout)
        while not _try_os_lock(fd):
            if not blocking or time.monotonic() >= deadline:
                raise error_cls(error_message)
            time.sleep(0.02)
        yield path
    finally:
        if fd is not None:
            try:
                _os_unlock(fd)
            finally:
                os.close(fd)
        tlock.release()


@contextmanager
def group_write_lock(locks_dir: Path, graph_id: str, *, blocking: bool = False, timeout: float = 0.0):
    """Per-group exclusive writer lock (non-blocking by default so concurrent same-group applies refuse)."""
    lock_path = Path(locks_dir) / f"group-{graph_id}.lock"
    with acquire_file_lock(
        lock_path,
        blocking=blocking,
        timeout=timeout,
        error_cls=GroupLockError,
        error_message=f"GROUP_LOCKED: graph {graph_id!r} already has an active writer",
    ):
        yield lock_path


@contextmanager
def bounded_concurrency_slot(
    locks_dir: Path,
    *,
    max_concurrent: int = DEFAULT_MAX_CONCURRENT_GROUPS,
    wait_seconds: float = 15.0,
):
    """Acquire one of ``max_concurrent`` cross-process execution slots for distinct group applies."""
    if max_concurrent < 1:
        raise ValueError("max_concurrent must be >= 1")
    deadline = time.monotonic() + max(0.0, wait_seconds)
    while True:
        acquired: tuple[int, Path, threading.Lock] | None = None
        for slot in range(max_concurrent):
            slot_path = Path(locks_dir) / f"slot-{slot}.lock"
            tlock = _thread_lock_for(slot_path)
            if not tlock.acquire(blocking=False):
                continue
            fd: int | None = None
            try:
                fd = _open_lock_fd(slot_path)
                if _try_os_lock(fd):
                    acquired = (fd, slot_path, tlock)
                    break
                os.close(fd)
                fd = None
                tlock.release()
            except BaseException:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                tlock.release()
                raise
        if acquired is not None:
            fd, _slot_path, tlock = acquired
            try:
                yield slot
            finally:
                try:
                    _os_unlock(fd)
                finally:
                    try:
                        os.close(fd)
                    finally:
                        tlock.release()
            return
        if time.monotonic() >= deadline:
            raise ConcurrencyLimitError(
                f"CONCURRENCY_LIMIT: all {max_concurrent} concurrent group-apply slots are busy"
            )
        time.sleep(0.02)


@contextmanager
def catalog_write_lock(locks_dir: Path, *, timeout: float = 30.0):
    """Short cross-process exclusive lock serializing catalog SQLite publication writes."""
    lock_path = Path(locks_dir) / "catalog.write.lock"
    with acquire_file_lock(
        lock_path,
        blocking=True,
        timeout=timeout,
        error_cls=RuntimeError,
        error_message="CATALOG_LOCK_TIMEOUT: could not acquire catalog write lock",
    ):
        yield lock_path
