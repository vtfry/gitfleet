"""TTY-safe ANSI color helpers honoring the NO_COLOR convention."""

from __future__ import annotations

import os
from typing import Final, TextIO

__all__ = (
    "colorize_status",
    "supports_color",
)

_RESET: Final[str] = "\033[0m"
_STATUS_CODES: Final[dict[str, str]] = {
    "cloned": "\033[32m",
    "updated": "\033[32m",
    "up_to_date": "\033[36m",
    "dirty_skipped": "\033[33m",
    "error": "\033[31m",
    "ignored": "\033[2m",
    "pending": "\033[2m",
}


def supports_color(stream: TextIO) -> bool:
    """Return True when ANSI color sequences should be emitted to ``stream``."""
    if os.environ.get("NO_COLOR", ""):
        return False
    if os.environ.get("TERM", "").strip().lower() == "dumb":
        return False
    isatty = getattr(stream, "isatty", None)
    if not callable(isatty):
        return False
    try:
        return bool(isatty())
    except OSError:
        return False


def colorize_status(
    status: str,
    *,
    stream: TextIO,
    label: str | None = None,
) -> str:
    """Wrap ``label`` (or ``status``) in ANSI color codes when supported by ``stream``."""
    text = status if label is None else label
    code = _STATUS_CODES.get(status)
    if code is None or not supports_color(stream):
        return text
    return f"{code}{text}{_RESET}"
