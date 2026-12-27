"""Base protocol and exception types for Git hosting providers."""

from __future__ import annotations

from typing import Protocol

from gitfleet.models import RepoMeta

__all__ = (
    "GitProvider",
    "ProviderError",
)


class ProviderError(RuntimeError):
    """Raised when a Git hosting provider fails to fetch or parse repository metadata."""


class GitProvider(Protocol):
    """Unified interface for Git hosting API providers."""

    def fetch_repos(self) -> list[RepoMeta]:
        """Fetch repository metadata from the remote hosting service."""

    def fetch_repo(self, full_name: str) -> RepoMeta:
        """Fetch metadata for a single repository by its full name."""
