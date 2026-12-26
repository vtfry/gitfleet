"""Unit tests for the cross-platform non-blocking ProcessLock."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from gitfleet.lock import LockError, ProcessLock


class ProcessLockTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.lock_path = Path(self._tmp.name) / "registry" / "gitfleet.lock"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_acquire_writes_pid_metadata_and_blocks_second_holder(self) -> None:
        first = ProcessLock(self.lock_path)
        second = ProcessLock(self.lock_path)

        with first:
            self.assertTrue(self.lock_path.is_file())
            self.assertTrue(first.owner_path.is_file())
            content = first.owner_path.read_text(encoding="utf-8")
            self.assertIn('"pid"', content)

            with self.assertRaises(LockError) as ctx:
                second.acquire()
            msg = str(ctx.exception)
            self.assertIn("lock is held by another process", msg)
            self.assertIn("pid=", msg)

        self.assertFalse(first.owner_path.exists())

        # After release, another holder can acquire immediately.
        with second:
            self.assertTrue(self.lock_path.is_file())

    def test_acquire_wraps_mkdir_os_error_into_lock_error(self) -> None:
        blocking_file = Path(self._tmp.name) / "not-a-dir"
        blocking_file.write_text("occupied", encoding="utf-8")

        lock = ProcessLock(blocking_file / "gitfleet.lock")
        with self.assertRaises(LockError) as ctx:
            lock.acquire()
        self.assertIn("Failed to open lock file", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
