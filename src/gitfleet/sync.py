"""Parallel Git synchronization engine wrapping the system git executable."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from pathlib import Path

from gitfleet._ansi import colorize_status
from gitfleet.log import get_logger
from gitfleet.models import DEFAULT_GIT_TIMEOUT, HostConfig, RepoRecord, SyncStatus
from gitfleet.registry import HostRegistry

__all__ = ("sync_host_repos",)


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _select_clone_url(rec: RepoRecord, host_cfg: HostConfig) -> str:
    if host_cfg.transport == "https":
        return rec.clone_url_https
    return rec.clone_url_ssh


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
        ["git", *args],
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
        if rec.sync_policy == "mirror":
            if not target_dir.exists():
                target_dir.parent.mkdir(parents=True, exist_ok=True)
                res = _run_git(
                    ["clone", "--mirror", clone_url, str(target_dir)],
                    timeout=timeout,
                )
                if res.returncode != 0:
                    return "error", _format_git_error(res)
                return "cloned", "mirrored repository"

            res_bare = _run_git(
                ["rev-parse", "--is-bare-repository"],
                cwd=target_dir,
                timeout=timeout,
            )
            if res_bare.returncode != 0 or res_bare.stdout.strip() != "true":
                return "error", f"directory exists and is not a bare mirror: {target_dir}"

            res_url = _run_git(
                ["remote", "set-url", "origin", clone_url],
                cwd=target_dir,
                timeout=timeout,
            )
            if res_url.returncode != 0:
                return "error", _format_git_error(res_url)

            res_upd = _run_git(["remote", "update", "--prune"], cwd=target_dir, timeout=timeout)
            if res_upd.returncode != 0:
                return "error", _format_git_error(res_upd)
            return "updated", "mirror updated"

        # Standard 'sync' policy
        if not target_dir.exists():
            target_dir.parent.mkdir(parents=True, exist_ok=True)
            res = _run_git(["clone", clone_url, str(target_dir)], timeout=timeout)
            if res.returncode != 0:
                return "error", _format_git_error(res)
            return "cloned", "cloned repository"

        if not (target_dir / ".git").exists():
            return "error", f"directory exists without .git: {target_dir}"

        res_url = _run_git(
            ["remote", "set-url", "origin", clone_url],
            cwd=target_dir,
            timeout=timeout,
        )
        if res_url.returncode != 0:
            return "error", _format_git_error(res_url)

        res_fetch = _run_git(["fetch", "--prune", "origin"], cwd=target_dir, timeout=timeout)
        if res_fetch.returncode != 0:
            return "error", _format_git_error(res_fetch)

        res_status = _run_git(["status", "--porcelain"], cwd=target_dir, timeout=timeout)
        if res_status.returncode != 0:
            return "error", _format_git_error(res_status)

        if res_status.stdout.strip():
            return "dirty_skipped", "fetched; pull skipped due to dirty working tree"

        res_head = _run_git(["rev-parse", "HEAD"], cwd=target_dir, timeout=timeout)
        if res_head.returncode != 0:
            # Empty repository without commits yet
            return "up_to_date", "empty repository fetched"
        before_sha = res_head.stdout.strip()

        res_pull = _run_git(["pull", "--ff-only"], cwd=target_dir, timeout=timeout)
        if res_pull.returncode != 0:
            return "error", _format_git_error(res_pull)

        res_after = _run_git(["rev-parse", "HEAD"], cwd=target_dir, timeout=timeout)
        after_sha = res_after.stdout.strip() if res_after.returncode == 0 else before_sha

        if after_sha != before_sha:
            return "updated", f"fast-forwarded {before_sha[:7]}..{after_sha[:7]}"
        return "up_to_date", "already up to date"

    except subprocess.TimeoutExpired:
        limit = f"{timeout:g}s" if timeout is not None else "configured limit"
        return "error", f"git command timed out after {limit}"
    except OSError as exc:
        return "error", f"OS error: {exc}"


def _should_skip_repo(
    rec: RepoRecord,
    include_archived: bool,
    include_forks: bool,
) -> str | None:
    if rec.removed_upstream:
        return "removed upstream"
    if rec.sync_policy == "ignore":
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
) -> bool:
    """Synchronize eligible repositories for a host in parallel and update registry records.

    Mutates ``registry`` records in place with resulting status and timestamps
    unless ``dry_run`` is enabled. When ``quiet`` is True, all informational
    stdout output is suppressed while errors continue to be emitted to stderr.

    Returns:
        True if at least one repository failed to synchronize, False otherwise.
    """
    log = get_logger()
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
                    print(f"[{host_cfg.host}] skip {rec.full_name} (removed upstream)")
                continue
            candidates.append(rec)
            continue

        skip_reason = _should_skip_repo(
            rec,
            include_archived=effective_archived,
            include_forks=effective_forks,
        )
        if skip_reason is not None:
            if rec.sync_policy == "ignore" and not dry_run:
                rec.last_sync_status = "ignored"
            log.debug("[%s] skip %s (%s)", host_cfg.host, rec.full_name, skip_reason)
            if show_verbose:
                print(f"[{host_cfg.host}] skip {rec.full_name} ({skip_reason})")
            continue
        candidates.append(rec)

    if not candidates:
        if show_verbose:
            if repo_filter is not None:
                print(f"[{host_cfg.host}] skip (no match for '{repo_filter}')")
            else:
                print(f"[{host_cfg.host}] nothing to sync")
        return False

    if dry_run:
        if not quiet:
            for rec in candidates:
                url = _select_clone_url(rec, host_cfg)
                print(f"[{host_cfg.host}] dry-run {rec.sync_policy}: {rec.full_name} <- {url}")
        return False

    if shutil.which("git") is None:
        detail = "git executable not found in PATH"
        err_label = colorize_status("error", stream=sys.stderr)
        for rec in candidates:
            rec.last_sync_status = "error"
            log.error("[%s] error: %s (%s)", host_cfg.host, rec.full_name, detail)
            print(
                f"[{host_cfg.host}] {err_label}: {rec.full_name} ({detail})",
                file=sys.stderr,
            )
        return True

    has_errors = False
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
                if status != "error":
                    rec.last_synced_at = _utc_now_iso()
                else:
                    has_errors = True

            if status == "error":
                log.error("[%s] %s: %s (%s)", host_cfg.host, status, rec.full_name, detail)
            elif status == "dirty_skipped":
                log.warning("[%s] %s: %s (%s)", host_cfg.host, status, rec.full_name, detail)
            else:
                log.info("[%s] %s: %s (%s)", host_cfg.host, status, rec.full_name, detail)

            if status == "error":
                styled_status = colorize_status(status, stream=sys.stderr)
                with print_lock:
                    print(
                        f"[{host_cfg.host}] {styled_status}: {rec.full_name} ({detail})",
                        file=sys.stderr,
                    )
            elif not quiet and (show_verbose or status in {"cloned", "updated", "dirty_skipped"}):
                styled_status = colorize_status(status, stream=sys.stdout)
                with print_lock:
                    print(
                        f"[{host_cfg.host}] {styled_status}: {rec.full_name} ({detail})",
                        file=sys.stdout,
                    )
    except KeyboardInterrupt:
        for future in future_map:
            future.cancel()
        with state_lock, print_lock:
            for rec in candidates:
                if rec.remote_id not in completed_ids:
                    completed_ids.add(rec.remote_id)
                    rec.last_sync_status = "error"
                    log.warning("[%s] interrupted: %s", host_cfg.host, rec.full_name)
                    print(
                        f"[{host_cfg.host}] interrupted: {rec.full_name}",
                        file=sys.stderr,
                    )
        raise
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    return has_errors
