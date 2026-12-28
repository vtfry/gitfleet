"""TOML configuration loader and validator."""

from __future__ import annotations

import math
import os
import sys
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from gitfleet.models import (
    DEFAULT_GIT_TIMEOUT,
    DEFAULT_HOOK_TIMEOUT,
    DEFAULT_MAX_RETRIES,
    DEFAULT_RETRY_BACKOFF,
    DEFAULT_WORKERS,
    VALID_POLICIES,
    VALID_TRANSPORTS,
    AppConfig,
    HooksConfig,
    HostConfig,
    PinnedRepoConfig,
    SyncPolicy,
    TransportType,
)

__all__ = (
    "DEFAULT_API_URLS",
    "DEFAULT_CONFIG_CANDIDATES",
    "DEFAULT_TOKEN_ENVS",
    "CliOverrides",
    "ConfigError",
    "discover_config_path",
    "load_config",
    "resolve_fallback_log_file",
    "resolve_runtime_config",
)

DEFAULT_CONFIG_CANDIDATES: Final[tuple[str, ...]] = (
    ".local/gitfleet.toml",
    ".local/config.toml",
    "gitfleet.local.toml",
    "config.local.toml",
    "gitfleet.toml",
    "config.toml",
)

DEFAULT_API_URLS: Final[dict[str, str]] = {
    "github": "https://api.github.com",
    "gitlab": "https://gitlab.com/api/v4",
    "gitea": "https://gitea.com/api/v1",
    "forgejo": "https://codeberg.org/api/v1",
}

DEFAULT_TOKEN_ENVS: Final[dict[str, str]] = {
    "github": "GITHUB_TOKEN",
    "gitlab": "GITLAB_TOKEN",
    "gitea": "GITEA_TOKEN",
    "forgejo": "FORGEJO_TOKEN",
}

_TRUTHY_ENV: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on"})
_FALSY_ENV: Final[frozenset[str]] = frozenset({"0", "false", "no", "off"})


@dataclass(frozen=True, slots=True)
class CliOverrides:
    """Optional configuration overrides supplied via CLI flags."""

    config: Path | None = None
    target_root: Path | None = None
    registry_dir: Path | None = None
    git_timeout: float | None = None
    workers: int | None = None
    max_retries: int | None = None
    retry_backoff: float | None = None
    host: str | None = None
    verbose: bool | None = None
    debug: bool | None = None
    include_archived: bool | None = None
    include_forks: bool | None = None
    log_file: Path | None = None


def resolve_fallback_log_file(
    cli_log_file: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> Path | None:
    """Resolve log file path from CLI flag or GITFLEET_LOG_FILE before full config load."""
    env_map = os.environ if env is None else env
    work_dir = Path.cwd() if cwd is None else cwd

    if cli_log_file is not None:
        return _resolve_path(str(cli_log_file), work_dir)
    if raw_env := env_map.get("GITFLEET_LOG_FILE", "").strip():
        if raw_env.lower() in {"none", "off"}:
            return None
        return _resolve_path(raw_env, work_dir)
    return None


class ConfigError(ValueError):
    """Raised when the TOML configuration file is missing or invalid."""


def _default_target_root(
    win_default: str = "d:/repos",
    posix_default: str = "~/repos",
) -> str:
    return win_default if sys.platform == "win32" else posix_default


def _default_registry_dir(
    win_default: str = "d:/repos/_meta/registry",
    posix_default: str = "~/repos/_meta/registry",
) -> str:
    return win_default if sys.platform == "win32" else posix_default


def _resolve_path(raw: str, base_dir: Path) -> Path:
    expanded = Path(os.path.expandvars(raw)).expanduser()
    if not expanded.is_absolute():
        return (base_dir / expanded).resolve()
    return expanded.resolve()


def _parse_bool(value: Any, field_name: str, context: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{context}: '{field_name}' must be a boolean")
    return value


def _parse_str(value: Any, field_name: str, context: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{context}: '{field_name}' must be a non-empty string")
    return value.strip()


def _parse_non_negative_float(value: Any, field_name: str, context: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{context}: '{field_name}' must be a non-negative number")
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise ConfigError(f"{context}: '{field_name}' must be a finite number >= 0")
    return result


def _parse_non_negative_int(value: Any, field_name: str, context: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ConfigError(f"{context}: '{field_name}' must be a non-negative integer >= 0")
    return value


def _parse_positive_int(value: Any, field_name: str, context: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ConfigError(f"{context}: '{field_name}' must be a positive integer >= 1")
    return value


def _parse_env_non_negative_int(raw: str, var_name: str) -> int:
    try:
        parsed = int(raw.strip())
    except ValueError as exc:
        raise ConfigError(
            f"Environment variable {var_name} must be a non-negative integer >= 0 (got {raw!r})"
        ) from exc
    return _parse_non_negative_int(parsed, var_name, "env")


def _parse_env_bool(raw: str, var_name: str) -> bool:
    normalized = raw.strip().lower()
    if normalized in _TRUTHY_ENV:
        return True
    if normalized in _FALSY_ENV:
        return False
    raise ConfigError(f"Environment variable {var_name} must be a boolean (got {raw!r})")


def _parse_env_float(raw: str, var_name: str) -> float:
    try:
        parsed = float(raw.strip())
    except ValueError as exc:
        raise ConfigError(
            f"Environment variable {var_name} must be a non-negative number (got {raw!r})"
        ) from exc
    return _parse_non_negative_float(parsed, var_name, "env")


def _parse_env_int(raw: str, var_name: str) -> int:
    try:
        parsed = int(raw.strip())
    except ValueError as exc:
        raise ConfigError(
            f"Environment variable {var_name} must be a positive integer >= 1 (got {raw!r})"
        ) from exc
    return _parse_positive_int(parsed, var_name, "env")


def discover_config_path(
    explicit_path: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> Path:
    """Resolve configuration file path using CLI > ENV > local auto-discovery order.

    Raises:
        ConfigError: If no configuration file can be found in the search paths.
    """
    env_map = os.environ if env is None else env
    work_dir = Path.cwd() if cwd is None else cwd

    try:
        if explicit_path is not None:
            return _resolve_path(str(explicit_path), work_dir)

        raw_env_cfg = env_map.get("GITFLEET_CONFIG", "").strip()
        if raw_env_cfg:
            return _resolve_path(raw_env_cfg, work_dir)

        checked: list[Path] = []
        for rel_candidate in DEFAULT_CONFIG_CANDIDATES:
            candidate = (work_dir / rel_candidate).resolve()
            checked.append(candidate)
            if candidate.is_file():
                return candidate
    except OSError as exc:
        raise ConfigError(f"Failed to access configuration path in {work_dir}: {exc}") from exc

    searched_list = ", ".join(DEFAULT_CONFIG_CANDIDATES)
    raise ConfigError(f"No configuration file found in {work_dir} (searched: {searched_list})")


def _parse_host(raw_host: Any, index: int) -> HostConfig:
    context = f"hosts[{index}]"
    if not isinstance(raw_host, dict):
        raise ConfigError(f"{context}: entry must be a TOML table")

    host = _parse_str(raw_host.get("host"), "host", context)
    context = f"hosts[{host}]"

    raw_provider = raw_host.get("provider", "github")
    provider = _parse_str(raw_provider, "provider", context).lower()

    raw_transport = raw_host.get("transport", "ssh")
    transport_str = _parse_str(raw_transport, "transport", context).lower()
    if transport_str not in VALID_TRANSPORTS:
        allowed = ", ".join(sorted(VALID_TRANSPORTS))
        raise ConfigError(f"{context}: 'transport' must be one of: {allowed}")
    transport = TransportType(transport_str)

    include_archived = _parse_bool(
        raw_host.get("include_archived", False),
        "include_archived",
        context,
    )
    include_forks = _parse_bool(
        raw_host.get("include_forks", False),
        "include_forks",
        context,
    )

    default_token_env = DEFAULT_TOKEN_ENVS.get(provider, "GITFLEET_TOKEN")
    token_env = _parse_str(raw_host.get("token_env", default_token_env), "token_env", context)

    default_api_url = DEFAULT_API_URLS.get(provider, f"https://{host}/api/v1")
    api_url = _parse_str(raw_host.get("api_url", default_api_url), "api_url", context).rstrip("/")

    raw_owner = raw_host.get("owner")
    owner: str | None = None
    if raw_owner is not None:
        owner = _parse_str(raw_owner, "owner", context)

    pinned_only = _parse_bool(
        raw_host.get("pinned_only", False),
        "pinned_only",
        context,
    )

    return HostConfig(
        host=host,
        provider=provider,
        include_archived=include_archived,
        include_forks=include_forks,
        transport=transport,
        token_env=token_env,
        api_url=api_url,
        owner=owner,
        pinned_only=pinned_only,
    )


def _parse_pinned_repo(
    raw_repo: Any,
    index: int,
    configured_hosts: set[str],
) -> PinnedRepoConfig:
    context = f"repos[{index}]"
    if not isinstance(raw_repo, dict):
        raise ConfigError(f"{context}: entry must be a TOML table")

    host = _parse_str(raw_repo.get("host"), "host", context)
    if host not in configured_hosts:
        raise ConfigError(f"{context}: unknown host '{host}' (must be defined under [[hosts]])")

    raw_full_name = _parse_str(raw_repo.get("full_name"), "full_name", context)
    parts = [part for part in raw_full_name.strip("/").split("/") if part]
    if len(parts) < 2:
        raise ConfigError(
            f"{context}: 'full_name' must be in 'owner/repo' format (got {raw_full_name!r})"
        )
    full_name = "/".join(parts)
    context = f"repos[{host}/{full_name}]"

    raw_policy = raw_repo.get("policy", "sync")
    policy_str = _parse_str(raw_policy, "policy", context).lower()
    if policy_str not in VALID_POLICIES:
        allowed = ", ".join(sorted(VALID_POLICIES))
        raise ConfigError(f"{context}: 'policy' must be one of: {allowed}")
    policy = SyncPolicy(policy_str)

    return PinnedRepoConfig(
        host=host,
        full_name=full_name,
        policy=policy,
    )


def _parse_str_list(raw: Any, field_name: str, context: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError(f"{context}: '{field_name}' must be a list of strings")
    items: list[str] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(f"{context}: '{field_name}[{idx}]' must be a non-empty string")
        items.append(item.strip())
    return tuple(items)


def _parse_hook_command(raw: Any, field_name: str, context: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not raw:
        raise ConfigError(f"{context}: '{field_name}' must be a non-empty list of strings")
    parts: list[str] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(f"{context}: '{field_name}[{idx}]' must be a non-empty string")
        parts.append(item)
    return tuple(parts)


def _parse_hooks(raw_hooks: Any) -> HooksConfig:
    if raw_hooks is None:
        return HooksConfig()
    context = "hooks"
    if not isinstance(raw_hooks, dict):
        raise ConfigError(f"{context}: section [hooks] must be a TOML table")

    post_host = _parse_hook_command(raw_hooks.get("post_host"), "post_host", context)
    post_sync = _parse_hook_command(raw_hooks.get("post_sync"), "post_sync", context)
    plugins = _parse_str_list(raw_hooks.get("plugins"), "plugins", context)
    order = _parse_str_list(raw_hooks.get("order"), "order", context)
    disabled = _parse_str_list(raw_hooks.get("disabled"), "disabled", context)

    raw_timeout = raw_hooks.get("timeout")
    timeout = (
        DEFAULT_HOOK_TIMEOUT
        if raw_timeout is None
        else _parse_non_negative_float(raw_timeout, "timeout", context)
    )
    fail_on_error = _parse_bool(
        raw_hooks.get("fail_on_error", False),
        "fail_on_error",
        context,
    )
    return HooksConfig(
        post_host=post_host,
        post_sync=post_sync,
        plugins=plugins,
        order=order,
        disabled=disabled,
        timeout=timeout,
        fail_on_error=fail_on_error,
    )


def load_config(config_path: Path) -> AppConfig:
    """Load, validate, and resolve paths from a TOML configuration file.

    Raises:
        ConfigError: If the file cannot be read, parsed, or fails validation.
    """
    try:
        resolved_cfg = config_path.expanduser().resolve()
        if not resolved_cfg.is_file():
            raise ConfigError(f"Configuration file not found: {resolved_cfg}")
        raw_bytes = resolved_cfg.read_bytes()
    except OSError as exc:
        raise ConfigError(f"Failed to read configuration file {config_path}: {exc}") from exc

    try:
        data = tomllib.loads(raw_bytes.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise ConfigError(f"Configuration file must be valid UTF-8: {resolved_cfg}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML syntax in {resolved_cfg}: {exc}") from exc

    if not isinstance(data, dict):
        raise ConfigError(f"Root of {resolved_cfg} must be a TOML table")

    base_dir = (
        resolved_cfg.parent.parent if resolved_cfg.parent.name == ".local" else resolved_cfg.parent
    )

    raw_target = data.get("target_root")
    if raw_target is None:
        target_str = _default_target_root()
    else:
        target_str = _parse_str(raw_target, "target_root", "root")
    target_root = _resolve_path(target_str, base_dir)

    raw_registry = data.get("registry_dir")
    if raw_registry is None:
        registry_str = _default_registry_dir()
    else:
        registry_str = _parse_str(raw_registry, "registry_dir", "root")
    registry_dir = _resolve_path(registry_str, base_dir)

    raw_timeout = data.get("git_timeout")
    if raw_timeout is None:
        git_timeout = DEFAULT_GIT_TIMEOUT
    else:
        git_timeout = _parse_non_negative_float(raw_timeout, "git_timeout", "root")

    raw_workers = data.get("workers")
    if raw_workers is None:
        workers = DEFAULT_WORKERS
    else:
        workers = _parse_positive_int(raw_workers, "workers", "root")

    raw_max_retries = data.get("max_retries")
    if raw_max_retries is None:
        max_retries = DEFAULT_MAX_RETRIES
    else:
        max_retries = _parse_non_negative_int(raw_max_retries, "max_retries", "root")

    raw_retry_backoff = data.get("retry_backoff")
    if raw_retry_backoff is None:
        retry_backoff = DEFAULT_RETRY_BACKOFF
    else:
        retry_backoff = _parse_non_negative_float(raw_retry_backoff, "retry_backoff", "root")

    raw_log_file = data.get("log_file")
    log_file: Path | None = None
    if raw_log_file is not None:
        log_str = _parse_str(raw_log_file, "log_file", "root")
        log_file = _resolve_path(log_str, base_dir)

    raw_hosts = data.get("hosts", [])
    if not isinstance(raw_hosts, list):
        raise ConfigError("root: 'hosts' must be an array of tables ([[hosts]])")

    hosts: list[HostConfig] = []
    seen_hosts: set[str] = set()
    for idx, entry in enumerate(raw_hosts):
        host_cfg = _parse_host(entry, idx)
        if host_cfg.host in seen_hosts:
            raise ConfigError(f"Duplicate host entry in configuration: '{host_cfg.host}'")
        seen_hosts.add(host_cfg.host)
        hosts.append(host_cfg)

    raw_repos = data.get("repos", [])
    if not isinstance(raw_repos, list):
        raise ConfigError("root: 'repos' must be an array of tables ([[repos]])")

    repos: list[PinnedRepoConfig] = []
    seen_repos: set[tuple[str, str]] = set()
    for idx, entry in enumerate(raw_repos):
        repo_cfg = _parse_pinned_repo(entry, idx, seen_hosts)
        repo_key = (repo_cfg.host, repo_cfg.full_name)
        if repo_key in seen_repos:
            raise ConfigError(
                "Duplicate repository entry in configuration: "
                f"'{repo_cfg.host}/{repo_cfg.full_name}'"
            )
        seen_repos.add(repo_key)
        repos.append(repo_cfg)

    hooks = _parse_hooks(data.get("hooks"))

    return AppConfig(
        target_root=target_root,
        registry_dir=registry_dir,
        hosts=hosts,
        repos=repos,
        git_timeout=git_timeout,
        workers=workers,
        max_retries=max_retries,
        retry_backoff=retry_backoff,
        log_file=log_file,
        config_path=resolved_cfg,
        hooks=hooks,
    )


def resolve_runtime_config(
    cli: CliOverrides | None = None,
    *,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> AppConfig:
    """Build final AppConfig merging CLI > ENV > TOML > Defaults layers.

    Raises:
        ConfigError: If configuration discovery, loading, or override parsing fails.
    """
    env_map = os.environ if env is None else env
    work_dir = Path.cwd() if cwd is None else cwd
    overrides = CliOverrides() if cli is None else cli

    cfg_path = discover_config_path(overrides.config, env=env_map, cwd=work_dir)
    base_cfg = load_config(cfg_path)

    target_root = base_cfg.target_root
    registry_dir = base_cfg.registry_dir
    git_timeout = base_cfg.git_timeout
    workers = base_cfg.workers
    max_retries = base_cfg.max_retries
    retry_backoff = base_cfg.retry_backoff
    host_filter = base_cfg.host_filter
    verbose = base_cfg.verbose
    debug = base_cfg.debug
    include_archived = base_cfg.include_archived
    include_forks = base_cfg.include_forks
    log_file = base_cfg.log_file

    # Layer 2: Environment variables (GITFLEET_*)
    if raw_env := env_map.get("GITFLEET_TARGET_ROOT", "").strip():
        target_root = _resolve_path(raw_env, work_dir)

    if raw_env := env_map.get("GITFLEET_REGISTRY_DIR", "").strip():
        registry_dir = _resolve_path(raw_env, work_dir)

    raw_timeout = env_map.get("GITFLEET_GIT_TIMEOUT", "").strip()
    if not raw_timeout:
        raw_timeout = env_map.get("GITFLEET_TIMEOUT", "").strip()
    if raw_timeout:
        git_timeout = _parse_env_float(raw_timeout, "GITFLEET_GIT_TIMEOUT")

    if raw_env := env_map.get("GITFLEET_WORKERS", "").strip():
        workers = _parse_env_int(raw_env, "GITFLEET_WORKERS")

    if raw_env := env_map.get("GITFLEET_MAX_RETRIES", "").strip():
        max_retries = _parse_env_non_negative_int(raw_env, "GITFLEET_MAX_RETRIES")

    if raw_env := env_map.get("GITFLEET_RETRY_BACKOFF", "").strip():
        retry_backoff = _parse_env_float(raw_env, "GITFLEET_RETRY_BACKOFF")

    if raw_env := env_map.get("GITFLEET_HOST", "").strip():
        host_filter = raw_env

    if raw_env := env_map.get("GITFLEET_VERBOSE", "").strip():
        verbose = _parse_env_bool(raw_env, "GITFLEET_VERBOSE")

    if raw_env := env_map.get("GITFLEET_DEBUG", "").strip():
        debug = _parse_env_bool(raw_env, "GITFLEET_DEBUG")

    if raw_env := env_map.get("GITFLEET_INCLUDE_ARCHIVED", "").strip():
        include_archived = _parse_env_bool(raw_env, "GITFLEET_INCLUDE_ARCHIVED")

    if raw_env := env_map.get("GITFLEET_INCLUDE_FORKS", "").strip():
        include_forks = _parse_env_bool(raw_env, "GITFLEET_INCLUDE_FORKS")

    if raw_env := env_map.get("GITFLEET_LOG_FILE", "").strip():
        log_file = None if raw_env.lower() in {"none", "off"} else _resolve_path(raw_env, work_dir)

    # Layer 3: Explicit CLI flags
    if overrides.target_root is not None:
        target_root = _resolve_path(str(overrides.target_root), work_dir)
    if overrides.registry_dir is not None:
        registry_dir = _resolve_path(str(overrides.registry_dir), work_dir)
    if overrides.git_timeout is not None:
        git_timeout = _parse_non_negative_float(overrides.git_timeout, "--timeout", "cli")
    if overrides.workers is not None:
        workers = _parse_positive_int(overrides.workers, "--workers", "cli")
    if overrides.max_retries is not None:
        max_retries = _parse_non_negative_int(overrides.max_retries, "--max-retries", "cli")
    if overrides.retry_backoff is not None:
        retry_backoff = _parse_non_negative_float(overrides.retry_backoff, "--retry-backoff", "cli")
    if overrides.host is not None:
        host_filter = overrides.host
    if overrides.verbose is not None:
        verbose = overrides.verbose
    if overrides.debug is not None:
        debug = overrides.debug
    if overrides.include_archived is not None:
        include_archived = overrides.include_archived
    if overrides.include_forks is not None:
        include_forks = overrides.include_forks
    if overrides.log_file is not None:
        log_file = _resolve_path(str(overrides.log_file), work_dir)

    return AppConfig(
        target_root=target_root,
        registry_dir=registry_dir,
        hosts=base_cfg.hosts,
        repos=base_cfg.repos,
        git_timeout=git_timeout,
        workers=workers,
        max_retries=max_retries,
        retry_backoff=retry_backoff,
        host_filter=host_filter,
        verbose=verbose,
        debug=debug,
        include_archived=include_archived,
        include_forks=include_forks,
        log_file=log_file,
        config_path=base_cfg.config_path,
        hooks=base_cfg.hooks,
    )
