"""Environment, configuration, TLS, and remote host diagnostics."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import ssl
import subprocess
import sys
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Final, TextIO
from urllib.parse import quote, urlencode, urlparse

from gitfleet._ansi import colorize_status
from gitfleet.lock import (
    DEFAULT_LOCK_FILENAME,
    _acquire_os_lock,
    _owner_meta_path,
    _read_lock_holder,
    _release_os_lock,
)
from gitfleet.models import AppConfig, HostConfig, TransportType
from gitfleet.providers._http import fetch_json_object, fetch_json_page
from gitfleet.providers.base import ProviderError
from gitfleet.sync import resolve_git_binary

__all__ = (
    "MIN_GIT_VERSION",
    "MIN_PYTHON_VERSION",
    "CheckStatus",
    "DoctorCheck",
    "DoctorReport",
    "render_doctor_report",
    "run_doctor",
)

MIN_PYTHON_VERSION: Final[tuple[int, int]] = (3, 13)
MIN_GIT_VERSION: Final[tuple[int, int]] = (2, 25)

_DOCTOR_HTTP_TIMEOUT: Final[float] = 15.0
_DOCTOR_SSH_TIMEOUT: Final[float] = 10.0
_GIT_VERSION_RE: Final[re.Pattern[str]] = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")


class CheckStatus(StrEnum):
    """Severity status for an individual diagnostic check."""

    OK = "ok"
    WARN = "warn"
    FAIL = "fail"


@dataclass(frozen=True, slots=True)
class DoctorCheck:
    """Single diagnostic check outcome."""

    name: str
    status: CheckStatus
    summary: str
    hint: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": str(self.status),
            "summary": self.summary,
            "hint": self.hint,
        }


@dataclass(frozen=True, slots=True)
class DoctorReport:
    """Aggregated diagnostic report returned by run_doctor."""

    checks: tuple[DoctorCheck, ...]
    strict: bool = False
    offline: bool = False

    @property
    def ok_count(self) -> int:
        return sum(1 for item in self.checks if item.status == CheckStatus.OK)

    @property
    def warn_count(self) -> int:
        return sum(1 for item in self.checks if item.status == CheckStatus.WARN)

    @property
    def fail_count(self) -> int:
        return sum(1 for item in self.checks if item.status == CheckStatus.FAIL)

    @property
    def healthy(self) -> bool:
        if self.fail_count > 0:
            return False
        if self.strict and self.warn_count > 0:  # noqa: SIM103
            return False
        return True

    def as_dict(self, *, exit_code: int) -> dict[str, Any]:
        return {
            "healthy": self.healthy,
            "exit_code": exit_code,
            "strict": self.strict,
            "offline": self.offline,
            "summary": {
                "ok": self.ok_count,
                "warn": self.warn_count,
                "fail": self.fail_count,
                "total": len(self.checks),
            },
            "checks": [item.as_dict() for item in self.checks],
        }


def _check_python() -> DoctorCheck:
    ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    min_str = f"{MIN_PYTHON_VERSION[0]}.{MIN_PYTHON_VERSION[1]}"
    exe = sys.executable or "python"
    if sys.version_info >= MIN_PYTHON_VERSION:
        return DoctorCheck("python", CheckStatus.OK, f"Python {ver} (>= {min_str}; {exe})")
    return DoctorCheck(
        "python",
        CheckStatus.FAIL,
        f"Python {ver} is older than required >= {min_str} ({exe})",
        hint=f"Upgrade to Python {min_str} or newer.",
    )


def _parse_git_version(raw_output: str) -> tuple[int, ...] | None:
    match = _GIT_VERSION_RE.search(raw_output)
    if match is None:
        return None
    return tuple(int(part) for part in match.groups() if part is not None)


def _check_git() -> DoctorCheck:
    git_bin = resolve_git_binary()
    if git_bin is None:
        return DoctorCheck(
            "git",
            CheckStatus.FAIL,
            "git executable not found in PATH",
            hint="Install Git and ensure 'git' is available on PATH.",
        )

    try:
        proc = subprocess.run(
            [git_bin, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return DoctorCheck(
            "git",
            CheckStatus.FAIL,
            f"failed to execute '{git_bin} --version': {exc}",
            hint="Verify Git installation permissions and executable integrity.",
        )

    raw = (proc.stdout or proc.stderr or "").strip()
    if proc.returncode != 0:
        return DoctorCheck(
            "git",
            CheckStatus.FAIL,
            f"git --version exited with {proc.returncode}: {raw or 'no output'}",
        )

    parsed = _parse_git_version(raw)
    min_str = f"{MIN_GIT_VERSION[0]}.{MIN_GIT_VERSION[1]}"
    if parsed is None:
        return DoctorCheck("git", CheckStatus.OK, f"{raw} ({git_bin})")

    ver_str = ".".join(str(part) for part in parsed)
    if parsed[:2] >= MIN_GIT_VERSION:
        return DoctorCheck("git", CheckStatus.OK, f"git {ver_str} (>= {min_str}; {git_bin})")
    return DoctorCheck(
        "git",
        CheckStatus.WARN,
        f"git {ver_str} is older than recommended >= {min_str} ({git_bin})",
        hint=f"Upgrade Git to >= {min_str} for full mirror/ff-only support.",
    )


def _check_directory_access(name: str, directory: Path) -> DoctorCheck:
    try:
        if directory.exists():
            if not directory.is_dir():
                return DoctorCheck(
                    name,
                    CheckStatus.FAIL,
                    f"path exists and is not a directory: {directory}",
                    hint="Point configuration to a valid directory path.",
                )
            if not os.access(directory, os.R_OK | os.W_OK):
                return DoctorCheck(
                    name,
                    CheckStatus.FAIL,
                    f"directory is not readable/writable: {directory}",
                    hint="Adjust filesystem permissions for the current user.",
                )
            return DoctorCheck(name, CheckStatus.OK, f"writable directory: {directory}")

        ancestor = directory.parent
        while ancestor != ancestor.parent and not ancestor.exists():
            ancestor = ancestor.parent
        if not ancestor.exists() or not os.access(ancestor, os.W_OK):
            return DoctorCheck(
                name,
                CheckStatus.FAIL,
                f"cannot create directory {directory} (parent not writable: {ancestor})",
                hint="Create the directory manually or fix parent permissions.",
            )
        return DoctorCheck(
            name,
            CheckStatus.OK,
            f"directory does not exist yet (parent writable): {directory}",
        )
    except OSError as exc:
        return DoctorCheck(name, CheckStatus.FAIL, f"filesystem error for {directory}: {exc}")


def _check_lock(registry_dir: Path) -> DoctorCheck:
    lock_path = registry_dir / DEFAULT_LOCK_FILENAME
    owner_path = _owner_meta_path(lock_path)
    try:
        if not lock_path.exists():
            return DoctorCheck("lock", CheckStatus.OK, f"no active lock ({lock_path.name})")

        fd = os.open(lock_path, os.O_RDWR)
        try:
            if os.fstat(fd).st_size == 0:
                os.write(fd, b" ")
            try:
                _acquire_os_lock(fd)
            except OSError:
                holder = _read_lock_holder(lock_path)
                return DoctorCheck(
                    "lock",
                    CheckStatus.WARN,
                    f"lock is currently held by another process{holder}",
                    hint="Wait for the active 'gitfleet' run to finish before syncing.",
                )
            _release_os_lock(fd)
        finally:
            os.close(fd)

        if owner_path.exists():
            holder = _read_lock_holder(lock_path)
            return DoctorCheck(
                "lock",
                CheckStatus.WARN,
                f"stale lock metadata present at {owner_path.name}{holder}",
                hint=f"No process holds the OS lock; safe to remove {owner_path}.",
            )
        return DoctorCheck("lock", CheckStatus.OK, f"no active lock ({lock_path.name})")
    except OSError as exc:
        return DoctorCheck("lock", CheckStatus.WARN, f"unable to inspect {lock_path}: {exc}")


def _check_tls_and_proxy() -> list[DoctorCheck]:
    checks: list[DoctorCheck] = []
    cert_file = os.environ.get("SSL_CERT_FILE", "").strip()
    cert_dir = os.environ.get("SSL_CERT_DIR", "").strip()

    if cert_file:
        cert_path = Path(cert_file)
        if not cert_path.is_file() or not os.access(cert_path, os.R_OK):
            checks.append(
                DoctorCheck(
                    "tls",
                    CheckStatus.FAIL,
                    f"SSL_CERT_FILE points to unreadable/missing file: {cert_file}",
                    hint="Unset SSL_CERT_FILE or point it to a valid PEM bundle.",
                )
            )
            return checks
    if cert_dir:
        dir_path = Path(cert_dir)
        if not dir_path.is_dir() or not os.access(dir_path, os.R_OK):
            checks.append(
                DoctorCheck(
                    "tls",
                    CheckStatus.FAIL,
                    f"SSL_CERT_DIR points to unreadable/missing directory: {cert_dir}",
                    hint="Unset SSL_CERT_DIR or point it to a valid CA directory.",
                )
            )
            return checks

    try:
        ctx = ssl.create_default_context()
        ca_count = ctx.cert_store_stats().get("x509_ca", 0)
    except (ssl.SSLError, OSError) as exc:
        checks.append(
            DoctorCheck(
                "tls",
                CheckStatus.FAIL,
                f"failed to initialize TLS trust store: {exc}",
                hint="Inspect SSL_CERT_FILE / SSL_CERT_DIR and system CA certificates.",
            )
        )
        return checks

    if cert_file or cert_dir:
        override_parts: list[str] = []
        if cert_file:
            override_parts.append(f"SSL_CERT_FILE={cert_file}")
        if cert_dir:
            override_parts.append(f"SSL_CERT_DIR={cert_dir}")
        checks.append(
            DoctorCheck(
                "tls",
                CheckStatus.WARN,
                f"custom TLS trust override active ({', '.join(override_parts)}; {ca_count} CAs)",
                hint="Verify the custom CA bundle is up to date and trusted.",
            )
        )
    else:
        checks.append(
            DoctorCheck(
                "tls",
                CheckStatus.OK,
                f"system TLS trust store loaded ({ca_count} root CAs)",
            )
        )

    active_proxies = [
        f"{key}={os.environ[key]}"
        for key in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY")
        if os.environ.get(key, "").strip()
    ]
    if active_proxies:
        checks.append(
            DoctorCheck(
                "proxy",
                CheckStatus.OK,
                f"proxy environment active ({', '.join(active_proxies)})",
            )
        )
    return checks


def _build_api_probe(host_cfg: HostConfig, token: str) -> tuple[str, dict[str, str], bool]:
    base = host_cfg.api_url.rstrip("/")
    provider = host_cfg.provider.strip().lower()
    headers: dict[str, str] = {
        "Accept": "application/json",
        "User-Agent": "gitfleet",
    }

    if provider == "github":
        headers["Accept"] = "application/vnd.github+json"
        headers["X-GitHub-Api-Version"] = "2022-11-28"
        if token:
            headers["Authorization"] = f"Bearer {token}"
            return f"{base}/user", headers, True
        encoded_owner = quote(host_cfg.owner or "", safe="")
        params = urlencode({"per_page": 1})
        return f"{base}/users/{encoded_owner}/repos?{params}", headers, False

    if provider == "gitlab":
        if token:
            headers["PRIVATE-TOKEN"] = token
            return f"{base}/user", headers, True
        encoded_owner = quote(host_cfg.owner or "", safe="")
        params = urlencode({"per_page": 1})
        return f"{base}/users/{encoded_owner}/projects?{params}", headers, False

    # gitea / forgejo
    if token:
        headers["Authorization"] = f"token {token}"
        return f"{base}/user", headers, True
    encoded_owner = quote(host_cfg.owner or "", safe="")
    params = urlencode({"limit": 1, "page": 1})
    return f"{base}/users/{encoded_owner}/repos?{params}", headers, False


def _extract_identity(payload: dict[str, Any]) -> str | None:
    for key in ("login", "username", "name"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _check_host_api(
    host_cfg: HostConfig,
    token: str,
    *,
    max_retries: int,
    retry_backoff: float,
) -> DoctorCheck:
    check_name = f"host:{host_cfg.host}:api"
    parsed_api = urlparse(host_cfg.api_url)
    expected_origin = (parsed_api.scheme, parsed_api.netloc)
    url, headers, is_auth_probe = _build_api_probe(host_cfg, token)

    try:
        if is_auth_probe:
            payload, _ = fetch_json_object(
                url,
                headers=headers,
                expected_origin=expected_origin,
                host=host_cfg.host,
                provider_label=host_cfg.provider,
                timeout=_DOCTOR_HTTP_TIMEOUT,
                max_retries=max_retries,
                retry_backoff=retry_backoff,
            )
            identity = _extract_identity(payload)
            who = f" as {identity}" if identity else ""
            return DoctorCheck(
                check_name,
                CheckStatus.OK,
                f"authenticated API reachable{who} ({host_cfg.api_url})",
            )

        fetch_json_page(
            url,
            headers=headers,
            expected_origin=expected_origin,
            host=host_cfg.host,
            provider_label=host_cfg.provider,
            timeout=_DOCTOR_HTTP_TIMEOUT,
            max_retries=max_retries,
            retry_backoff=retry_backoff,
        )
        return DoctorCheck(
            check_name,
            CheckStatus.OK,
            f"public owner API reachable for '{host_cfg.owner}' ({host_cfg.api_url})",
        )
    except ProviderError as exc:
        return DoctorCheck(
            check_name,
            CheckStatus.FAIL,
            str(exc),
            hint=f"Check network connectivity, api_url, and {host_cfg.token_env}.",
        )


def _resolve_ssh_command(host: str) -> list[str] | None:
    raw_cmd = os.environ.get("GIT_SSH_COMMAND", "").strip()
    if raw_cmd:
        parts = shlex.split(raw_cmd, posix=os.name != "nt")
        if not parts:
            return None
        return [*parts, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-T", f"git@{host}"]

    ssh_bin = shutil.which("ssh")
    if ssh_bin is None:
        return None
    return [ssh_bin, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-T", f"git@{host}"]


def _check_host_ssh(host_cfg: HostConfig) -> DoctorCheck:
    check_name = f"host:{host_cfg.host}:ssh"
    cmd = _resolve_ssh_command(host_cfg.host)
    if cmd is None:
        return DoctorCheck(
            check_name,
            CheckStatus.FAIL,
            "ssh executable not found in PATH",
            hint="Install OpenSSH client or switch host transport to 'https'.",
        )

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_DOCTOR_SSH_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return DoctorCheck(
            check_name,
            CheckStatus.FAIL,
            f"SSH handshake timed out after {_DOCTOR_SSH_TIMEOUT:g}s for {host_cfg.host}",
            hint="Check firewall/port 22 access or switch host transport to 'https'.",
        )
    except OSError as exc:
        return DoctorCheck(check_name, CheckStatus.FAIL, f"failed to run ssh: {exc}")

    output = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
    lower = output.lower()
    # Git hosting providers exit with code 1 on 'ssh -T' even when authentication succeeds
    # because interactive shell access is disabled.
    auth_ok_markers = (
        "successfully authenticated",
        "welcome to gitlab",
        "hi ",
        "you've successfully authenticated",
    )
    if proc.returncode == 0 or any(marker in lower for marker in auth_ok_markers):
        first_line = next((line.strip() for line in output.splitlines() if line.strip()), "ok")
        return DoctorCheck(check_name, CheckStatus.OK, f"SSH authenticated ({first_line})")

    detail = next(
        (line.strip() for line in output.splitlines() if line.strip()),
        f"ssh exited with {proc.returncode}",
    )
    return DoctorCheck(
        check_name,
        CheckStatus.FAIL,
        f"SSH authentication failed for {host_cfg.host}: {detail}",
        hint="Verify your SSH key is loaded in ssh-agent and registered on the host.",
    )


def run_doctor(
    cfg: AppConfig,
    *,
    offline: bool = False,
    strict: bool = False,
) -> DoctorReport:
    """Execute environment, configuration, and per-host diagnostics.

    Raises:
        ValueError: If cfg.host_filter does not match any configured host.
    """
    hosts = [h for h in cfg.hosts if not cfg.host_filter or h.host == cfg.host_filter]
    if not hosts:
        raise ValueError(f"no matching host configuration found for {cfg.host_filter!r}")

    checks: list[DoctorCheck] = [
        _check_python(),
        _check_git(),
        DoctorCheck(
            "config",
            CheckStatus.OK,
            f"loaded {cfg.config_path} ({len(hosts)} host(s) selected)",
        ),
        _check_directory_access("target_root", cfg.target_root),
        _check_directory_access("registry_dir", cfg.registry_dir),
        _check_lock(cfg.registry_dir),
        *_check_tls_and_proxy(),
    ]

    for host_cfg in hosts:
        token = os.environ.get(host_cfg.token_env, "").strip()
        token_check_name = f"host:{host_cfg.host}:token"
        if token:
            checks.append(
                DoctorCheck(
                    token_check_name,
                    CheckStatus.OK,
                    f"env {host_cfg.token_env} is set",
                )
            )
        elif host_cfg.owner:
            checks.append(
                DoctorCheck(
                    token_check_name,
                    CheckStatus.WARN,
                    f"env {host_cfg.token_env} is unset (public owner '{host_cfg.owner}' only)",
                    hint=f"Set {host_cfg.token_env} to access private repositories.",
                )
            )
        else:
            checks.append(
                DoctorCheck(
                    token_check_name,
                    CheckStatus.FAIL,
                    f"env {host_cfg.token_env} is required when 'owner' is unset",
                    hint=f"Export {host_cfg.token_env} or set 'owner' in [[hosts]].",
                )
            )

        if offline:
            continue

        if token or host_cfg.owner:
            checks.append(
                _check_host_api(
                    host_cfg,
                    token,
                    max_retries=cfg.max_retries,
                    retry_backoff=cfg.retry_backoff,
                )
            )

        if host_cfg.transport == TransportType.SSH:
            checks.append(_check_host_ssh(host_cfg))

    return DoctorReport(checks=tuple(checks), strict=strict, offline=offline)


def render_doctor_report(
    report: DoctorReport,
    *,
    output_format: str = "table",
    exit_code: int = 0,
    stream: TextIO | None = None,
) -> None:
    """Render DoctorReport as aligned human-readable lines or JSON."""
    out = sys.stdout if stream is None else stream
    if output_format == "json":
        print(json.dumps(report.as_dict(exit_code=exit_code), indent=2), file=out)
        return

    for item in report.checks:
        raw_label = f"[{item.status.upper():<4}]"
        badge = colorize_status(str(item.status), stream=out, label=raw_label)
        print(f"{badge} {item.name}: {item.summary}", file=out)
        if item.hint and item.status != CheckStatus.OK:
            print(f"       hint: {item.hint}", file=out)

    print(
        f"Summary: {report.ok_count} ok, {report.warn_count} warn, {report.fail_count} fail",
        file=out,
    )
