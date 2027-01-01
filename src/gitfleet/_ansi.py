"""TTY-safe ANSI color helpers honoring the NO_COLOR convention."""

from __future__ import annotations

import os
from enum import StrEnum
from typing import Final, TextIO

__all__ = (
    "colorize_status",
    "supports_color",
)


class _Ansi(StrEnum):
    RESET = "\033[0m"
    DIM = "\033[2m"
    RED = "\033[31m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    CYAN = "\033[36m"


_STATUS_COLORS: Final[dict[str, _Ansi]] = {
    "cloned": _Ansi.GREEN,
    "updated": _Ansi.GREEN,
    "ok": _Ansi.GREEN,
    "up_to_date": _Ansi.CYAN,
    "dirty_skipped": _Ansi.YELLOW,
    "warn": _Ansi.YELLOW,
    "error": _Ansi.RED,
    "fail": _Ansi.RED,
    "ignored": _Ansi.DIM,
    "pending": _Ansi.DIM,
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
    code = _STATUS_COLORS.get(status)
    if code is None or not supports_color(stream):
        return text
    return f"{code}{text}{_Ansi.RESET}"
