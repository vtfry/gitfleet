"""Non-blocking OS-level process lock preventing concurrent registry and disk mutations.

Uses ``fcntl.flock`` on POSIX systems and ``msvcrt.locking`` on Windows to guard
``registry_dir`` and target clone trees against overlapping ``gitfleet`` runs.
Because Windows enforces mandatory read/write locks on locked byte ranges, holder
diagnostics (PID and acquisition timestamp) are stored in a companion
``<lock>.owner.json`` sidecar file so contending processes can inspect them safely.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType

__all__ = (
    "DEFAULT_LOCK_FILENAME",
    "LockError",
    "ProcessLock",
)

DEFAULT_LOCK_FILENAME = "gitfleet.lock"


class LockError(RuntimeError):
    """Raised when another gitfleet process already holds the lock."""


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _acquire_os_lock(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _release_os_lock(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


def _owner_meta_path(lock_path: Path) -> Path:
    return lock_path.with_name(f"{lock_path.name}.owner.json")


def _read_lock_holder(lock_path: Path) -> str:
    meta_path = _owner_meta_path(lock_path)
    try:
        raw = meta_path.read_text(encoding="utf-8").strip()
        if not raw:
            return ""
        data = json.loads(raw)
        if isinstance(data, dict):
            pid = data.get("pid")
            started = data.get("acquired_at")
            parts: list[str] = []
            if pid is not None:
                parts.append(f"pid={pid}")
            if isinstance(started, str) and started:
                parts.append(f"since {started}")
            if parts:
                return f" ({', '.join(parts)})"
    except (OSError, ValueError):
        pass
    return ""


class ProcessLock:
    """Non-blocking exclusive file lock protecting registry and repository mutations."""

    def __init__(self, lock_path: Path) -> None:
        """Initialize the lock with target lock file path."""
        self.lock_path = lock_path
        self.owner_path = _owner_meta_path(lock_path)
        self._fd: int | None = None

    def acquire(self) -> None:
        """Acquire exclusive lock immediately.

        Raises:
            LockError: If the lock file cannot be opened or is already held.
        """
        if self._fd is not None:
            return

        flags = os.O_CREAT | os.O_RDWR
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC

        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.lock_path, flags, 0o600)
        except OSError as exc:
            raise LockError(f"Failed to open lock file {self.lock_path}: {exc}") from exc

        try:
            # Ensure at least 1 byte exists for Windows msvcrt.locking byte-range lock.
            if os.fstat(fd).st_size == 0:
                os.write(fd, b" ")
            _acquire_os_lock(fd)
        except OSError as exc:
            holder = _read_lock_holder(self.lock_path)
            with suppress(OSError):
                os.close(fd)
            raise LockError(
                f"Failed to acquire lock on {self.lock_path}{holder}: "
                "lock is held by another process"
            ) from exc

        self._fd = fd
        metadata = json.dumps({"pid": os.getpid(), "acquired_at": _utc_now_iso()}) + "\n"
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="\n",
                dir=self.owner_path.parent,
                prefix=f".{self.owner_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                tmp_file.write(metadata)
                tmp_file.flush()
            os.replace(tmp_path, self.owner_path)
        except OSError:
            if tmp_path is not None:
                with suppress(OSError):
                    tmp_path.unlink()

    def release(self) -> None:
        """Release the OS lock and close the underlying file descriptor."""
        if self._fd is None:
            return

        fd = self._fd
        self._fd = None
        with suppress(OSError):
            self.owner_path.unlink()
        with suppress(OSError):
            _release_os_lock(fd)
        with suppress(OSError):
            os.close(fd)

    def __enter__(self) -> ProcessLock:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.release()
