"""Context-managed UTC rotating file logging.

Format: ``YYYY-MM-DDTHH:MM:SSZ | LEVEL   | message`` (UTC ISO-8601).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Generator
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Final

__all__ = (
    "DEFAULT_LOG_BACKUP_COUNT",
    "DEFAULT_LOG_MAX_BYTES",
    "LOGGER_NAME",
    "configure_file_logging",
    "get_logger",
)

LOGGER_NAME: Final[str] = "gitfleet"
DEFAULT_LOG_MAX_BYTES: Final[int] = 5 * 1024 * 1024  # 5 MiB
DEFAULT_LOG_BACKUP_COUNT: Final[int] = 3


class _UtcIsoFormatter(logging.Formatter):
    """Format log timestamps in strict UTC ISO-8601 format."""

    converter = time.gmtime

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        ct = self.converter(record.created)
        if datefmt:
            return time.strftime(datefmt, ct)
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", ct)


def get_logger() -> logging.Logger:
    """Return the package-level logger instance."""
    return logging.getLogger(LOGGER_NAME)


@contextmanager
def configure_file_logging(
    log_file: Path | None,
    *,
    verbose: bool = False,
    max_bytes: int = DEFAULT_LOG_MAX_BYTES,
    backup_count: int = DEFAULT_LOG_BACKUP_COUNT,
) -> Generator[logging.Logger]:
    """Configure the gitfleet logger for the duration of a context block.

    Disables the logger without touching the filesystem when ``log_file`` is
    None; otherwise attaches a UTF-8 ``RotatingFileHandler`` (``DEBUG`` if
    ``verbose`` else ``INFO``) and closes it deterministically on exit.

    Raises:
        ValueError: If ``max_bytes < 1`` or ``backup_count < 0``.
    """
    if isinstance(max_bytes, bool) or max_bytes < 1:
        raise ValueError("max_bytes must be an integer >= 1")
    if isinstance(backup_count, bool) or backup_count < 0:
        raise ValueError("backup_count must be an integer >= 0")

    logger = get_logger()
    prev_disabled = logger.disabled
    for existing in list(logger.handlers):
        logger.removeHandler(existing)
        existing.close()

    if log_file is None:
        logger.disabled = True
        try:
            yield logger
        finally:
            logger.disabled = prev_disabled
        return

    level = logging.DEBUG if verbose else logging.INFO
    log_file.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        log_file,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )

    try:
        logger.disabled = False
        logger.propagate = False
        logger.setLevel(level)
        handler.setLevel(level)
        handler.setFormatter(_UtcIsoFormatter(fmt="%(asctime)s | %(levelname)-7s | %(message)s"))
        logger.addHandler(handler)
        yield logger
    finally:
        logger.removeHandler(handler)
        handler.close()
        logger.disabled = prev_disabled
