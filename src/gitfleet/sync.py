"""Parallel Git synchronization engine wrapping the system git executable."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from gitfleet._ansi import colorize_status
from gitfleet.log import get_logger
from gitfleet.models import (
    DEFAULT_GIT_TIMEOUT,
    HostConfig,
    RepoRecord,
    SyncPolicy,
    SyncStatus,
    TransportType,
)
from gitfleet.registry import HostRegistry

__all__ = (
    "HostSyncStats",
    "format_repo_progress",
    "resolve_git_binary",
    "sync_host_repos",
)

_STATUS_MARKERS: dict[SyncStatus, str] = {
    SyncStatus.CLONED: "C",
    SyncStatus.UPDATED: "U",
    SyncStatus.UP_TO_DATE: "=",
    SyncStatus.DIRTY_SKIPPED: "M",
    SyncStatus.IGNORED: "-",
    SyncStatus.PENDING: "?",
    SyncStatus.ERROR: "!",
}


@dataclass(slots=True)
class HostSyncStats:
    """Aggregated per-host outcome counters for a single sync pass."""

    has_errors: bool = False
    planned: int = 0
    counts: dict[str, int] = field(
        default_factory=lambda: {str(status): 0 for status in SyncStatus}
    )

    def record(self, status: SyncStatus) -> None:
        key = str(status)
        self.counts[key] = self.counts.get(key, 0) + 1
        if status == SyncStatus.ERROR:
            self.has_errors = True

    def as_dict(self) -> dict[str, int]:
        return dict(self.counts)

    def __bool__(self) -> bool:
        """Allow legacy callers checking bool(sync_host_repos(...)) for errors."""
        return self.has_errors


def format_repo_progress(
    host: str,
    status: SyncStatus,
    full_name: str,
    detail: str,
    *,
    stream,
    verbose: bool = False,
) -> str:
    """Format a compact or verbose progress line for a repository."""
    if verbose:
        badge = colorize_status(status, stream=stream, label=f"{status:<15}")
        return f"  {badge} {host}/{full_name} ({detail})"
    marker = _STATUS_MARKERS.get(status, "?")
    badge = colorize_status(status, stream=stream, label=f"{marker} {status:<13}")
    if status == SyncStatus.ERROR:
        return f"  {badge} {host}/{full_name} ({detail})"
    return f"  {badge} {host}/{full_name}"


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _select_clone_url(rec: RepoRecord, host_cfg: HostConfig) -> str:
    if host_cfg.transport == TransportType.HTTPS:
        return rec.clone_url_https
    return rec.clone_url_ssh


def resolve_git_binary() -> str | None:
    """Return resolved path to the 'git' executable in PATH, or None if missing."""
    return shutil.which("git")


def _normalize_timeout(git_timeout: float) -> float | None:
    if git_timeout <= 0:
        return None
    return git_timeout


def _run_git(
    args: list[str],
    cwd: Path | None = None,
    timeout: float | None = DEFAULT_GIT_TIMEOUT,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    env.setdefault("GCM_INTERACTIVE", "never")
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
    env.setdefault("GIT_HTTP_LOW_SPEED_LIMIT", "1000")
    env.setdefault("GIT_HTTP_LOW_SPEED_TIME", "60")
    return subprocess.run(
        ["git", *args],  # noqa: S607
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _format_git_error(proc: subprocess.CompletedProcess[str]) -> str:
    detail = (proc.stderr or proc.stdout or "").strip()
    if not detail:
        return f"git exited with {proc.returncode}"

    lines = [line.strip() for line in detail.splitlines() if line.strip()]
    for line in lines:
        lower = line.lower()
        if lower.startswith(("fatal:", "error:")) or "permission denied" in lower:
            return f"git exited with {proc.returncode}: {line}"
    return f"git exited with {proc.returncode}: {lines[-1]}"


def _sync_single_repo(
    rec: RepoRecord,
    root_dir: Path,
    host_cfg: HostConfig,
    timeout: float | None = DEFAULT_GIT_TIMEOUT,
) -> tuple[SyncStatus, str]:
    target_dir = root_dir / Path(*rec.local_path.split("/"))
    clone_url = _select_clone_url(rec, host_cfg)

    try:
        if rec.sync_policy == SyncPolicy.MIRROR:
            if not target_dir.exists():
                target_dir.parent.mkdir(parents=True, exist_ok=True)
                res = _run_git(
                    ["clone", "--mirror", clone_url, str(target_dir)],
                    timeout=timeout,
                )
                if res.returncode != 0:
                    return SyncStatus.ERROR, _format_git_error(res)
                return SyncStatus.CLONED, "mirrored repository"

            res_bare = _run_git(
                ["rev-parse", "--is-bare-repository"],
                cwd=target_dir,
                timeout=timeout,
            )
            if res_bare.returncode != 0 or res_bare.stdout.strip() != "true":
                return (
                    SyncStatus.ERROR,
                    f"directory exists and is not a bare mirror: {target_dir}",
                )

            res_url = _run_git(
                ["remote", "set-url", "origin", clone_url],
                cwd=target_dir,
                timeout=timeout,
            )
            if res_url.returncode != 0:
                return SyncStatus.ERROR, _format_git_error(res_url)

            res_upd = _run_git(["remote", "update", "--prune"], cwd=target_dir, timeout=timeout)
            if res_upd.returncode != 0:
                return SyncStatus.ERROR, _format_git_error(res_upd)
            return SyncStatus.UPDATED, "mirror updated"

        if not target_dir.exists():
            target_dir.parent.mkdir(parents=True, exist_ok=True)
            res = _run_git(["clone", clone_url, str(target_dir)], timeout=timeout)
            if res.returncode != 0:
                return SyncStatus.ERROR, _format_git_error(res)
            return SyncStatus.CLONED, "cloned repository"

        if not (target_dir / ".git").exists():
            return SyncStatus.ERROR, f"directory exists without .git: {target_dir}"

        res_url = _run_git(
            ["remote", "set-url", "origin", clone_url],
            cwd=target_dir,
            timeout=timeout,
        )
        if res_url.returncode != 0:
            return SyncStatus.ERROR, _format_git_error(res_url)

        res_fetch = _run_git(["fetch", "--prune", "origin"], cwd=target_dir, timeout=timeout)
        if res_fetch.returncode != 0:
            return SyncStatus.ERROR, _format_git_error(res_fetch)

        res_status = _run_git(["status", "--porcelain"], cwd=target_dir, timeout=timeout)
        if res_status.returncode != 0:
            return SyncStatus.ERROR, _format_git_error(res_status)

        if res_status.stdout.strip():
            return SyncStatus.DIRTY_SKIPPED, "fetched; pull skipped due to dirty working tree"

        res_head = _run_git(["rev-parse", "HEAD"], cwd=target_dir, timeout=timeout)
        if res_head.returncode != 0:
            return SyncStatus.UP_TO_DATE, "empty repository fetched"
        before_sha = res_head.stdout.strip()

        res_pull = _run_git(["pull", "--ff-only"], cwd=target_dir, timeout=timeout)
        if res_pull.returncode != 0:
            return SyncStatus.ERROR, _format_git_error(res_pull)

        res_after = _run_git(["rev-parse", "HEAD"], cwd=target_dir, timeout=timeout)
        after_sha = res_after.stdout.strip() if res_after.returncode == 0 else before_sha

        if after_sha != before_sha:
            return SyncStatus.UPDATED, f"fast-forwarded {before_sha[:7]}..{after_sha[:7]}"
        return SyncStatus.UP_TO_DATE, "already up to date"

    except subprocess.TimeoutExpired:
        limit = f"{timeout:g}s" if timeout is not None else "configured limit"
        return SyncStatus.ERROR, f"git command timed out after {limit}"
    except OSError as exc:
        return SyncStatus.ERROR, f"OS error: {exc}"


def _should_skip_repo(
    rec: RepoRecord,
    include_archived: bool,
    include_forks: bool,
) -> str | None:
    if rec.removed_upstream:
        return "removed upstream"
    if rec.sync_policy == SyncPolicy.IGNORE:
        return "policy=ignore"
    if rec.archived and not include_archived:
        return "archived"
    if rec.fork and not include_forks:
        return "fork"
    return None


def sync_host_repos(
    registry: HostRegistry,
    root_dir: Path,
    host_cfg: HostConfig,
    workers: int,
    dry_run: bool,
    include_archived: bool,
    include_forks: bool,
    verbose: bool,
    repo_filter: str | None = None,
    git_timeout: float = DEFAULT_GIT_TIMEOUT,
    quiet: bool = False,
) -> HostSyncStats:
    """Synchronize eligible repositories for a host in parallel and update registry records.

    Mutates ``registry`` records in place with resulting status and timestamps
    unless ``dry_run`` is enabled. When ``quiet`` is True, all informational
    stdout output is suppressed while errors continue to be emitted to stderr.

    Returns:
        Aggregated ``HostSyncStats`` (evaluates to True in boolean context if
        at least one repository failed to synchronize).
    """
    log = get_logger()
    stats = HostSyncStats()
    show_verbose = verbose and not quiet
    effective_archived = include_archived or host_cfg.include_archived
    effective_forks = include_forks or host_cfg.include_forks
    max_workers = max(1, workers)
    effective_timeout = _normalize_timeout(git_timeout)

    candidates: list[RepoRecord] = []
    for rec in sorted(registry.records.values(), key=lambda r: r.full_name.lower()):
        if repo_filter is not None:
            if repo_filter not in {rec.remote_id, rec.full_name, rec.local_path}:
                continue
            if rec.removed_upstream:
                log.debug("[%s] skip %s (removed upstream)", host_cfg.host, rec.full_name)
                if show_verbose:
                    skip_badge = colorize_status(
                        SyncStatus.IGNORED,
                        stream=sys.stdout,
                        label=f"{'skip':<15}",
                    )
                    print(f"  {skip_badge} {host_cfg.host}/{rec.full_name} (removed upstream)")
                continue
            candidates.append(rec)
            continue

        skip_reason = _should_skip_repo(
            rec,
            include_archived=effective_archived,
            include_forks=effective_forks,
        )
        if skip_reason is not None:
            if rec.sync_policy == SyncPolicy.IGNORE:
                if not dry_run:
                    rec.last_sync_status = SyncStatus.IGNORED
                stats.record(SyncStatus.IGNORED)
            log.debug("[%s] skip %s (%s)", host_cfg.host, rec.full_name, skip_reason)
            if show_verbose:
                skip_badge = colorize_status(
                    SyncStatus.IGNORED,
                    stream=sys.stdout,
                    label=f"{'skip':<15}",
                )
                print(f"  {skip_badge} {host_cfg.host}/{rec.full_name} ({skip_reason})")
            continue
        candidates.append(rec)

    if not candidates:
        if show_verbose:
            if repo_filter is not None:
                print(f"{host_cfg.host}: skip (no match for '{repo_filter}')")
            else:
                print(f"{host_cfg.host}: nothing to sync")
        return stats

    if dry_run:
        stats.planned = len(candidates)
        if not quiet:
            for rec in candidates:
                url = _select_clone_url(rec, host_cfg)
                badge = colorize_status(
                    SyncStatus.UP_TO_DATE,
                    stream=sys.stdout,
                    label=f"~ dry-run {rec.sync_policy:<6}",
                )
                print(f"  {badge} {host_cfg.host}/{rec.full_name} <- {url}")
        return stats

    if resolve_git_binary() is None:
        detail = "git executable not found in PATH"
        for rec in candidates:
            rec.last_sync_status = SyncStatus.ERROR
            stats.record(SyncStatus.ERROR)
            log.error("[%s] error: %s (%s)", host_cfg.host, rec.full_name, detail)
            line = format_repo_progress(
                host_cfg.host,
                SyncStatus.ERROR,
                rec.full_name,
                detail,
                stream=sys.stderr,
                verbose=True,
            )
            print(line, file=sys.stderr)
        return stats

    state_lock = threading.Lock()
    print_lock = threading.Lock()
    completed_ids: set[str] = set()

    executor = ThreadPoolExecutor(max_workers=max_workers)
    future_map = {}
    try:
        future_map = {
            executor.submit(_sync_single_repo, rec, root_dir, host_cfg, effective_timeout): rec
            for rec in candidates
        }
        for future in as_completed(future_map):
            rec = future_map[future]
            status, detail = future.result()
            with state_lock:
                completed_ids.add(rec.remote_id)
                rec.last_sync_status = status
                stats.record(status)
                if status != SyncStatus.ERROR:
                    rec.last_synced_at = _utc_now_iso()

            if status == SyncStatus.ERROR:
                log.error("[%s] %s: %s (%s)", host_cfg.host, status, rec.full_name, detail)
            elif status == SyncStatus.DIRTY_SKIPPED:
                log.warning("[%s] %s: %s (%s)", host_cfg.host, status, rec.full_name, detail)
            else:
                log.info("[%s] %s: %s (%s)", host_cfg.host, status, rec.full_name, detail)

            if status == SyncStatus.ERROR:
                line = format_repo_progress(
                    host_cfg.host,
                    status,
                    rec.full_name,
                    detail,
                    stream=sys.stderr,
                    verbose=True,
                )
                with print_lock:
                    print(line, file=sys.stderr)
            elif not quiet and (
                show_verbose
                or status in {SyncStatus.CLONED, SyncStatus.UPDATED, SyncStatus.DIRTY_SKIPPED}
            ):
                line = format_repo_progress(
                    host_cfg.host,
                    status,
                    rec.full_name,
                    detail,
                    stream=sys.stdout,
                    verbose=show_verbose,
                )
                with print_lock:
                    print(line, file=sys.stdout)
    except KeyboardInterrupt:
        for future in future_map:
            future.cancel()
        with state_lock, print_lock:
            for rec in candidates:
                if rec.remote_id not in completed_ids:
                    completed_ids.add(rec.remote_id)
                    rec.last_sync_status = SyncStatus.ERROR
                    stats.record(SyncStatus.ERROR)
                    log.warning("[%s] interrupted: %s", host_cfg.host, rec.full_name)
                    print(
                        f"[{host_cfg.host}] interrupted: {rec.full_name}",
                        file=sys.stderr,
                    )
        raise
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    return stats
