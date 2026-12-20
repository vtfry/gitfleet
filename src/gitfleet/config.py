"""TOML configuration loader and validator for gitfleet."""

from __future__ import annotations

import math
import os
import sys
import tomllib
from pathlib import Path
from typing import Any, Final

from gitfleet.models import (
    DEFAULT_GIT_TIMEOUT,
    VALID_TRANSPORTS,
    AppConfig,
    HostConfig,
    TransportType,
)

__all__ = (
    "DEFAULT_API_URLS",
    "DEFAULT_TOKEN_ENVS",
    "ConfigError",
    "load_config",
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
    transport: TransportType = transport_str  # type: ignore[assignment]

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

    return HostConfig(
        host=host,
        provider=provider,
        include_archived=include_archived,
        include_forks=include_forks,
        transport=transport,
        token_env=token_env,
        api_url=api_url,
        owner=owner,
    )


def load_config(config_path: Path) -> AppConfig:
    """Load, validate, and resolve paths from a TOML configuration file."""
    resolved_cfg = config_path.expanduser().resolve()
    if not resolved_cfg.is_file():
        raise ConfigError(f"Configuration file not found: {resolved_cfg}")

    try:
        raw_bytes = resolved_cfg.read_bytes()
        data = tomllib.loads(raw_bytes.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise ConfigError(f"Configuration file must be valid UTF-8: {resolved_cfg}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML syntax in {resolved_cfg}: {exc}") from exc

    if not isinstance(data, dict):
        raise ConfigError(f"Root of {resolved_cfg} must be a TOML table")

    base_dir = resolved_cfg.parent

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

    return AppConfig(
        target_root=target_root,
        registry_dir=registry_dir,
        hosts=hosts,
        git_timeout=git_timeout,
    )
