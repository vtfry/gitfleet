"""Domain models and type definitions."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

__all__ = (
    "DEFAULT_GIT_TIMEOUT",
    "DEFAULT_HOOK_TIMEOUT",
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_RETRY_BACKOFF",
    "DEFAULT_WORKERS",
    "VALID_POLICIES",
    "VALID_STATUSES",
    "VALID_TRANSPORTS",
    "AppConfig",
    "HooksConfig",
    "HostConfig",
    "PinnedRepoConfig",
    "RepoMeta",
    "RepoRecord",
    "SyncPolicy",
    "SyncStatus",
    "TransportType",
)


class TransportType(StrEnum):
    """Supported Git remote transport protocols."""

    SSH = "ssh"
    HTTPS = "https"


class SyncPolicy(StrEnum):
    """Repository synchronization mode."""

    SYNC = "sync"
    IGNORE = "ignore"
    MIRROR = "mirror"


class SyncStatus(StrEnum):
    """Recorded synchronization outcome for a repository."""

    PENDING = "pending"
    CLONED = "cloned"
    UPDATED = "updated"
    UP_TO_DATE = "up_to_date"
    DIRTY_SKIPPED = "dirty_skipped"
    IGNORED = "ignored"
    ERROR = "error"


DEFAULT_GIT_TIMEOUT: Final[float] = 900.0
DEFAULT_HOOK_TIMEOUT: Final[float] = 300.0
DEFAULT_MAX_RETRIES: Final[int] = 3
DEFAULT_RETRY_BACKOFF: Final[float] = 1.0
DEFAULT_WORKERS: Final[int] = 4

VALID_TRANSPORTS: Final[frozenset[str]] = frozenset(TransportType)
VALID_POLICIES: Final[frozenset[str]] = frozenset(SyncPolicy)
VALID_STATUSES: Final[frozenset[str]] = frozenset(SyncStatus)


@dataclass(frozen=True, slots=True)
class HostConfig:
    """Configuration for a single remote Git host and its provider."""

    host: str
    provider: str = "github"
    include_archived: bool = False
    include_forks: bool = False
    transport: TransportType = TransportType.SSH
    token_env: str = "GITHUB_TOKEN"
    api_url: str = "https://api.github.com"
    owner: str | None = None
    pinned_only: bool = False


@dataclass(frozen=True, slots=True)
class PinnedRepoConfig:
    """Explicitly pinned repository configuration entry from [[repos]]."""

    host: str
    full_name: str
    policy: SyncPolicy = SyncPolicy.SYNC


@dataclass(frozen=True, slots=True)
class HooksConfig:
    """Lifecycle hook commands and Python plugins executed during synchronization."""

    post_host: tuple[str, ...] = ()
    post_sync: tuple[str, ...] = ()
    plugins: tuple[str, ...] = ()
    order: tuple[str, ...] = ()
    disabled: tuple[str, ...] = ()
    timeout: float = DEFAULT_HOOK_TIMEOUT
    fail_on_error: bool = False


@dataclass(frozen=True, slots=True)
class AppConfig:
    """Top-level runtime configuration resolved from TOML and CLI arguments."""

    target_root: Path
    registry_dir: Path
    hosts: list[HostConfig] = field(default_factory=list)
    repos: list[PinnedRepoConfig] = field(default_factory=list)
    git_timeout: float = DEFAULT_GIT_TIMEOUT
    workers: int = DEFAULT_WORKERS
    max_retries: int = DEFAULT_MAX_RETRIES
    retry_backoff: float = DEFAULT_RETRY_BACKOFF
    host_filter: str | None = None
    verbose: bool = False
    debug: bool = False
    include_archived: bool = False
    include_forks: bool = False
    log_file: Path | None = None
    config_path: Path | None = None
    hooks: HooksConfig = field(default_factory=HooksConfig)


@dataclass(frozen=True, slots=True)
class RepoMeta:
    """Normalized repository metadata returned by a remote Git provider."""

    remote_id: str
    name: str
    full_name: str
    clone_url_ssh: str
    clone_url_https: str
    private: bool = False
    archived: bool = False
    fork: bool = False
    disabled: bool = False
    default_branch: str = "main"
    topics: tuple[str, ...] = ()
    pushed_at: str | None = None


@dataclass(slots=True)
class RepoRecord:
    """Persistent registry entry combining remote metadata with local sync state."""

    remote_id: str
    name: str
    full_name: str
    clone_url_ssh: str
    clone_url_https: str
    private: bool
    archived: bool
    fork: bool
    disabled: bool
    default_branch: str
    topics: list[str]
    pushed_at: str | None
    local_path: str
    sync_policy: SyncPolicy = SyncPolicy.SYNC
    last_synced_at: str | None = None
    last_sync_status: SyncStatus = SyncStatus.PENDING
    removed_upstream: bool = False

    @classmethod
    def from_meta(
        cls,
        meta: RepoMeta,
        local_path: str,
        sync_policy: SyncPolicy = SyncPolicy.SYNC,
    ) -> RepoRecord:
        """Create a new registry record from remote repository metadata."""
        return cls(
            remote_id=meta.remote_id,
            name=meta.name,
            full_name=meta.full_name,
            clone_url_ssh=meta.clone_url_ssh,
            clone_url_https=meta.clone_url_https,
            private=meta.private,
            archived=meta.archived,
            fork=meta.fork,
            disabled=meta.disabled,
            default_branch=meta.default_branch,
            topics=list(meta.topics),
            pushed_at=meta.pushed_at,
            local_path=local_path,
            sync_policy=sync_policy,
        )

    def update_from_meta(self, meta: RepoMeta) -> None:
        """Refresh mutable metadata fields from an upstream RepoMeta snapshot."""
        self.name = meta.name
        self.full_name = meta.full_name
        self.clone_url_ssh = meta.clone_url_ssh
        self.clone_url_https = meta.clone_url_https
        self.private = meta.private
        self.archived = meta.archived
        self.fork = meta.fork
        self.disabled = meta.disabled
        self.default_branch = meta.default_branch
        self.topics = list(meta.topics)
        self.pushed_at = meta.pushed_at
        self.removed_upstream = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize the record into a JSON-compatible dictionary."""
        return {
            "remote_id": self.remote_id,
            "name": self.name,
            "full_name": self.full_name,
            "clone_url_ssh": self.clone_url_ssh,
            "clone_url_https": self.clone_url_https,
            "private": self.private,
            "archived": self.archived,
            "fork": self.fork,
            "disabled": self.disabled,
            "default_branch": self.default_branch,
            "topics": list(self.topics),
            "pushed_at": self.pushed_at,
            "local_path": self.local_path,
            "sync_policy": self.sync_policy,
            "last_synced_at": self.last_synced_at,
            "last_sync_status": self.last_sync_status,
            "removed_upstream": self.removed_upstream,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RepoRecord:
        """Deserialize a record from a raw JSON dictionary."""
        raw_policy = str(data.get("sync_policy", SyncPolicy.SYNC))
        policy = SyncPolicy(raw_policy) if raw_policy in VALID_POLICIES else SyncPolicy.SYNC
        raw_status = str(data.get("last_sync_status", SyncStatus.PENDING))
        status = SyncStatus(raw_status) if raw_status in VALID_STATUSES else SyncStatus.PENDING
        raw_topics = data.get("topics")
        topics = [str(item) for item in raw_topics] if isinstance(raw_topics, list) else []

        return cls(
            remote_id=str(data["remote_id"]),
            name=str(data["name"]),
            full_name=str(data["full_name"]),
            clone_url_ssh=str(data["clone_url_ssh"]),
            clone_url_https=str(data["clone_url_https"]),
            private=bool(data.get("private", False)),
            archived=bool(data.get("archived", False)),
            fork=bool(data.get("fork", False)),
            disabled=bool(data.get("disabled", False)),
            default_branch=str(data.get("default_branch", "main")),
            topics=topics,
            pushed_at=str(data["pushed_at"]) if data.get("pushed_at") is not None else None,
            local_path=str(data["local_path"]),
            sync_policy=policy,
            last_synced_at=(
                str(data["last_synced_at"]) if data.get("last_synced_at") is not None else None
            ),
            last_sync_status=status,
            removed_upstream=bool(data.get("removed_upstream", False)),
        )
