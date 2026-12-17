"""Extensible multi-host Git repository harvester and state registry."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version

try:
    __version__: str = version("gitfleet")
except PackageNotFoundError as exc:
    raise RuntimeError(
        "Package 'gitfleet' metadata is not installed. Run 'uv sync' or 'pip install -e .'."
    ) from exc

__all__ = ["__version__"]
