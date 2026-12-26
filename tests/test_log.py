"""Unit tests for structured UTC file logging and log rotation."""

from __future__ import annotations

import logging
import re
import tempfile
import unittest
from pathlib import Path

from gitfleet.log import configure_file_logging, get_logger

_UTC_ISO_LINE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z \| [A-Z]+ +\| .+$")


class FileLoggingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        logger = get_logger()
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()
        logger.disabled = False
        self._tmp.cleanup()

    def test_none_log_file_disables_logger_without_creating_files(self) -> None:
        with configure_file_logging(None, verbose=True) as log:
            self.assertTrue(log.disabled)
            log.info("should not be written anywhere")
            log.error("should also be ignored")

        self.assertEqual(list(self.tmp_dir.iterdir()), [])
        self.assertFalse(get_logger().disabled)

    def test_writes_utc_iso_timestamps_and_respects_verbosity(self) -> None:
        log_path = self.tmp_dir / "nested" / "gitfleet.log"
        orig_factory = logging.getLogRecordFactory()

        def fixed_time_factory(*args, **kwargs) -> logging.LogRecord:
            record = orig_factory(*args, **kwargs)
            record.created = 1700000000.0
            return record

        logging.setLogRecordFactory(fixed_time_factory)
        try:
            with configure_file_logging(log_path, verbose=False) as log:
                log.debug("debug hidden in normal mode")
                log.info("sync started")
                log.warning("dirty working tree")
                log.error("clone failed")
        finally:
            logging.setLogRecordFactory(orig_factory)

        self.assertEqual(get_logger().handlers, [])
        content = log_path.read_text(encoding="utf-8")
        lines = content.splitlines()
        self.assertEqual(len(lines), 3)
        for line in lines:
            self.assertRegex(line, _UTC_ISO_LINE_RE)

        self.assertEqual(lines[0], "2023-11-14T22:13:20Z | INFO    | sync started")
        self.assertEqual(lines[1], "2023-11-14T22:13:20Z | WARNING | dirty working tree")
        self.assertEqual(lines[2], "2023-11-14T22:13:20Z | ERROR   | clone failed")

    def test_verbose_mode_includes_debug_records(self) -> None:
        log_path = self.tmp_dir / "verbose.log"

        with configure_file_logging(log_path, verbose=True) as log:
            log.debug("detailed diagnostic")
            log.info("summary event")

        lines = log_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("| DEBUG   | detailed diagnostic", lines[0])
        self.assertIn("| INFO    | summary event", lines[1])

    def test_rotates_log_files_when_max_bytes_exceeded(self) -> None:
        log_path = self.tmp_dir / "rotating.log"

        with configure_file_logging(
            log_path,
            verbose=False,
            max_bytes=120,
            backup_count=2,
        ) as log:
            for idx in range(10):
                log.info("iteration %02d payload message for rotation", idx)

        self.assertTrue(log_path.is_file())
        self.assertTrue((self.tmp_dir / "rotating.log.1").is_file())
        self.assertTrue((self.tmp_dir / "rotating.log.2").is_file())
        self.assertFalse((self.tmp_dir / "rotating.log.3").exists())

    def test_handlers_are_closed_even_if_exception_occurs(self) -> None:
        log_path = self.tmp_dir / "error.log"

        with self.assertRaises(RuntimeError), configure_file_logging(log_path) as log:
            log.info("before crash")
            self.assertEqual(len(log.handlers), 1)
            raise RuntimeError("boom")

        self.assertEqual(get_logger().handlers, [])
        self.assertIn("before crash", log_path.read_text(encoding="utf-8"))
        self.assertEqual(logging.getLogger("gitfleet").handlers, [])

    def test_validates_max_bytes_and_backup_count(self) -> None:
        log_path = self.tmp_dir / "invalid.log"

        for bad_max_bytes in (0, -5, True):
            with (
                self.assertRaises(ValueError),
                configure_file_logging(
                    log_path,
                    max_bytes=bad_max_bytes,
                ),
            ):
                pass

        for bad_backup_count in (-1, False):
            with (
                self.assertRaises(ValueError),
                configure_file_logging(
                    log_path,
                    backup_count=bad_backup_count,
                ),
            ):
                pass

        self.assertFalse(log_path.exists())

    def test_restores_previous_disabled_state(self) -> None:
        logger = get_logger()
        logger.disabled = True
        log_path = self.tmp_dir / "restore.log"

        with configure_file_logging(log_path) as log:
            self.assertFalse(log.disabled)
            log.info("enabled inside context")

        self.assertTrue(logger.disabled)

        with configure_file_logging(None) as log:
            self.assertTrue(log.disabled)

        self.assertTrue(logger.disabled)


if __name__ == "__main__":
    unittest.main()
