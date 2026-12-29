"""CLI entrypoint and subcommand routing."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import traceback
from enum import IntEnum
from pathlib import Path

from gitfleet import __version__
from gitfleet.models import VALID_STATUSES, SyncPolicy, SyncStatus

__all__ = (
    "ExitCode",
    "build_parser",
    "main",
)


class ExitCode(IntEnum):
    """Process exit status codes returned by the gitfleet CLI."""

    OK = 0
    SYNC_ERROR = 1
    USAGE_OR_CONFIG_ERROR = 2
    LOCKED = 3
    INTERRUPTED = 130


def _parse_cli_timeout(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid timeout value: {raw!r}") from exc
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError("timeout must be a finite number >= 0")
    return value


def _parse_cli_workers(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid workers value: {raw!r}") from exc
    if value < 1:
        raise argparse.ArgumentTypeError("workers must be a positive integer >= 1")
    return value


def _parse_cli_max_retries(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid max-retries value: {raw!r}") from exc
    if value < 0:
        raise argparse.ArgumentTypeError("max-retries must be a non-negative integer >= 0")
    return value


def _build_common_parser() -> argparse.ArgumentParser:
    """Construct shared options accepted both before and after a subcommand."""
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "-c",
        "--config",
        type=Path,
        default=argparse.SUPPRESS,
        help="Path to TOML config file (overrides GITFLEET_CONFIG and auto-discovery)",
    )
    common.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Enable verbose diagnostic output",
    )
    common.add_argument(
        "--host",
        default=argparse.SUPPRESS,
        help="Restrict operation to a single configured host (e.g. github.com)",
    )
    common.add_argument(
        "--log-file",
        type=Path,
        default=argparse.SUPPRESS,
        help="Write structured logs to file (overrides GITFLEET_LOG_FILE and config)",
    )
    common.add_argument(
        "--debug",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Enable debug diagnostics and print full Python tracebacks on errors",
    )
    return common


def build_parser() -> argparse.ArgumentParser:
    """Construct top-level CLI argument parser."""
    common = _build_common_parser()
    examples = (
        "examples:\n"
        "  gitfleet sync -c config.toml --host github.com -v\n"
        "  gitfleet sync --repo owner/repo --timeout 1800 -v\n"
        "  gitfleet list --visibility private --policy sync\n"
        "  gitfleet policy owner/repo mirror\n"
        "  gitfleet status --host github.com"
    )
    parser = argparse.ArgumentParser(
        prog="gitfleet",
        description="Extensible multi-host Git repository harvester and state registry.",
        epilog=examples,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[common],
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    sync_p = subparsers.add_parser(
        "sync",
        parents=[common],
        help="Fetch remote metadata, update registry, and clone/update repositories",
    )
    sync_p.add_argument(
        "--repo",
        help="Synchronize a single repository by full_name, remote_id, or local_path",
    )
    sync_p.add_argument(
        "--workers",
        type=_parse_cli_workers,
        default=None,
        help="Concurrent git worker threads (overrides env/config; default: 4)",
    )
    sync_p.add_argument(
        "--timeout",
        type=_parse_cli_timeout,
        default=None,
        help="Per-command git timeout in seconds; 0 disables hard timeout (overrides env/config)",
    )
    sync_p.add_argument(
        "--max-retries",
        type=_parse_cli_max_retries,
        default=None,
        help="Maximum HTTP retry attempts on transient errors; 0 disables retries (default: 3)",
    )
    sync_p.add_argument(
        "--retry-backoff",
        type=_parse_cli_timeout,
        default=None,
        help="Base exponential backoff delay in seconds for HTTP retries (default: 1.0)",
    )
    sync_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Update registry metadata without executing git clone/fetch/pull",
    )
    sync_p.add_argument(
        "--metadata-only",
        action="store_true",
        help="Refresh per-host JSON registries without cloning repositories",
    )
    sync_p.add_argument(
        "--include-archived",
        action="store_true",
        default=None,
        help="Override env/config to include archived repositories",
    )
    sync_p.add_argument(
        "--include-forks",
        action="store_true",
        default=None,
        help="Override env/config to include forked repositories",
    )
    sync_p.add_argument(
        "--no-hooks",
        action="store_true",
        help="Skip configured [hooks] post_host and post_sync commands",
    )
    sync_p.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Suppress informational stdout output; emit errors to stderr only",
    )
    sync_p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON summary to stdout",
    )

    list_p = subparsers.add_parser(
        "list",
        parents=[common],
        help="Query repositories stored in local per-host registries",
    )
    list_p.add_argument(
        "--visibility",
        choices=("all", "public", "private"),
        default="all",
        help="Filter by visibility (default: all)",
    )
    list_p.add_argument(
        "--archived",
        choices=("all", "yes", "no"),
        default="all",
        help="Filter by archived flag (default: all)",
    )
    list_p.add_argument(
        "--policy",
        choices=("all", *SyncPolicy),
        default="all",
        help="Filter by local sync policy (default: all)",
    )
    list_p.add_argument(
        "--status",
        choices=("all", *sorted(VALID_STATUSES)),
        default="all",
        help="Filter by last sync status (default: all)",
    )
    list_p.add_argument(
        "--format",
        dest="output_format",
        choices=("table", "json", "paths", "names"),
        default="table",
        help="Output format (default: table)",
    )
    list_p.add_argument(
        "--json",
        dest="output_format",
        action="store_const",
        const="json",
        help="Shorthand for --format json",
    )

    policy_p = subparsers.add_parser(
        "policy",
        parents=[common],
        help="Update sync_policy (sync | ignore | mirror) for a repository in registry",
    )
    policy_p.add_argument(
        "target",
        help="Repository full_name (e.g. owner/repo) or remote_id",
    )
    policy_p.add_argument(
        "value",
        choices=tuple(SyncPolicy),
        help="New synchronization policy",
    )

    status_p = subparsers.add_parser(
        "status",
        parents=[common],
        help="Show summary statistics across per-host registries",
    )
    status_p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON summary to stdout",
    )

    return parser


def _resolve_cli_config(args: argparse.Namespace):
    from gitfleet.config import CliOverrides, resolve_runtime_config

    overrides = CliOverrides(
        config=args.config,
        git_timeout=getattr(args, "timeout", None),
        workers=getattr(args, "workers", None),
        max_retries=getattr(args, "max_retries", None),
        retry_backoff=getattr(args, "retry_backoff", None),
        host=args.host,
        verbose=args.verbose,
        debug=args.debug,
        include_archived=getattr(args, "include_archived", None),
        include_forks=getattr(args, "include_forks", None),
        log_file=args.log_file,
    )
    return resolve_runtime_config(overrides)


def cmd_sync(args: argparse.Namespace) -> int:
    """Handle 'gitfleet sync' subcommand."""
    from contextlib import nullcontext

    from gitfleet.hooks import HookContext, run_hook
    from gitfleet.lock import DEFAULT_LOCK_FILENAME, ProcessLock
    from gitfleet.log import configure_file_logging
    from gitfleet.models import RepoMeta
    from gitfleet.providers import ProviderError, create_provider
    from gitfleet.registry import HostRegistry, RegistryError
    from gitfleet.sync import sync_host_repos

    quiet = bool(getattr(args, "quiet", False))
    json_output = bool(getattr(args, "json", False))
    if quiet and args.verbose:
        raise ValueError("options -v/--verbose and -q/--quiet are mutually exclusive")
    if quiet and json_output:
        raise ValueError("options -q/--quiet and --json are mutually exclusive")

    cfg = _resolve_cli_config(args)
    suppress_stdout = quiet or json_output
    effective_verbose = cfg.verbose and not suppress_stdout
    log_verbose = cfg.verbose or cfg.debug
    hooks_enabled = not args.dry_run and not getattr(args, "no_hooks", False)
    sync_started = time.monotonic()

    with configure_file_logging(cfg.log_file, verbose=log_verbose) as log:
        log.info(
            "Starting sync (config=%s, target_root=%s, registry_dir=%s, workers=%d, dry_run=%s)",
            cfg.config_path,
            cfg.target_root,
            cfg.registry_dir,
            cfg.workers,
            args.dry_run,
        )
        hosts = [h for h in cfg.hosts if not cfg.host_filter or h.host == cfg.host_filter]
        if not hosts:
            msg = f"no matching host configuration found for {cfg.host_filter!r}"
            log.error("Sync aborted: %s", msg)
            print(f"Error: {msg}", file=sys.stderr)
            return ExitCode.USAGE_OR_CONFIG_ERROR

        lock_ctx = (
            nullcontext() if args.dry_run else ProcessLock(cfg.registry_dir / DEFAULT_LOCK_FILENAME)
        )

        exit_code = ExitCode.OK
        matched_any_repo = False
        host_errors: list[tuple[str, str]] = []
        total_changed_repos = 0
        host_reports: list[dict[str, object]] = []
        totals_counts: dict[str, int] = {str(status): 0 for status in SyncStatus}

        try:
            with lock_ctx:
                for host_cfg in hosts:
                    host_started = time.monotonic()
                    log.info("[%s] Fetching remote metadata", host_cfg.host)
                    registry_path = cfg.registry_dir / f"{host_cfg.host}.json"
                    try:
                        provider = create_provider(
                            host_cfg,
                            max_retries=cfg.max_retries,
                            retry_backoff=cfg.retry_backoff,
                        )
                        registry = HostRegistry.load(registry_path, host_cfg)
                        before_synced = {
                            rid: rec.last_synced_at for rid, rec in registry.records.items()
                        }
                        repos_by_id: dict[str, RepoMeta] = {}
                        if not host_cfg.pinned_only:
                            for meta in provider.fetch_repos():
                                repos_by_id[meta.remote_id] = meta

                        pinned_policies: dict[str, SyncPolicy] = {}
                        for pinned in cfg.repos:
                            if pinned.host != host_cfg.host:
                                continue
                            pinned_meta = provider.fetch_repo(pinned.full_name)
                            repos_by_id[pinned_meta.remote_id] = pinned_meta
                            pinned_policies[pinned_meta.remote_id] = pinned.policy

                        if host_cfg.pinned_only and not pinned_policies:
                            warn_msg = (
                                f"[{host_cfg.host}] pinned_only is enabled "
                                "but no [[repos]] entries are configured"
                            )
                            log.warning("%s", warn_msg)
                            if effective_verbose:
                                print(f"Warning: {warn_msg}", file=sys.stderr)

                        remote_repos = list(repos_by_id.values())
                        registry.merge_remote(
                            remote_repos,
                            pinned_policies=pinned_policies or None,
                        )
                        log.info(
                            "[%s] Loaded %d remote repositories",
                            host_cfg.host,
                            len(remote_repos),
                        )
                        if not suppress_stdout and args.metadata_only:
                            print(
                                f"{host_cfg.host}: metadata refreshed "
                                f"({len(remote_repos)} repos, {len(pinned_policies)} pinned)"
                            )
                    except (ProviderError, RegistryError, OSError) as exc:
                        err_detail = f"{type(exc).__name__}: {exc}"
                        host_errors.append((host_cfg.host, err_detail))
                        exit_code = ExitCode.SYNC_ERROR
                        host_reports.append(
                            {
                                "host": host_cfg.host,
                                "provider": host_cfg.provider,
                                "ok": False,
                                "error": err_detail,
                                "duration_seconds": round(time.monotonic() - host_started, 3),
                                "total_repos": 0,
                                "planned": 0,
                                "changed_repos": 0,
                                "counts": {str(status): 0 for status in SyncStatus},
                            }
                        )
                        log.error(
                            "[%s] Host error: %s",
                            host_cfg.host,
                            err_detail,
                            exc_info=log_verbose,
                        )
                        print(f"[{host_cfg.host}] host error: {err_detail}", file=sys.stderr)
                        continue

                    if args.repo is not None:
                        has_target = any(
                            args.repo in {rec.remote_id, rec.full_name, rec.local_path}
                            for rec in registry.records.values()
                        )
                        if has_target:
                            matched_any_repo = True

                    host_has_errors = False
                    host_err_msg: str | None = None
                    registry_saved = False
                    host_planned = 0
                    host_counts: dict[str, int] = {str(status): 0 for status in SyncStatus}
                    try:
                        if not args.metadata_only:
                            sync_stats = sync_host_repos(
                                registry=registry,
                                root_dir=cfg.target_root,
                                host_cfg=host_cfg,
                                workers=cfg.workers,
                                dry_run=args.dry_run,
                                include_archived=cfg.include_archived or host_cfg.include_archived,
                                include_forks=cfg.include_forks or host_cfg.include_forks,
                                verbose=effective_verbose,
                                repo_filter=args.repo,
                                git_timeout=cfg.git_timeout,
                                quiet=suppress_stdout,
                            )
                            host_has_errors = sync_stats.has_errors
                            host_planned = sync_stats.planned
                            host_counts = sync_stats.as_dict()

                            if host_has_errors:
                                exit_code = ExitCode.SYNC_ERROR
                        else:
                            for rec in registry.records.values():
                                if rec.removed_upstream:
                                    continue
                                status_key = str(rec.last_sync_status)
                                host_counts[status_key] = host_counts.get(status_key, 0) + 1
                    except (RegistryError, OSError) as exc:
                        err_detail = f"{type(exc).__name__}: {exc}"
                        host_has_errors = True
                        host_err_msg = err_detail
                        host_errors.append((host_cfg.host, err_detail))
                        exit_code = ExitCode.SYNC_ERROR
                        log.error(
                            "[%s] Host sync error: %s",
                            host_cfg.host,
                            err_detail,
                            exc_info=log_verbose,
                        )
                        print(f"[{host_cfg.host}] host error: {err_detail}", file=sys.stderr)
                    finally:
                        if not args.dry_run:
                            try:
                                registry.save()
                                registry_saved = True
                                log.debug("[%s] Registry saved", host_cfg.host)
                            except (RegistryError, OSError) as exc:
                                err_detail = f"{type(exc).__name__}: {exc}"
                                host_has_errors = True
                                host_err_msg = err_detail
                                host_errors.append((host_cfg.host, err_detail))
                                exit_code = ExitCode.SYNC_ERROR
                                log.error(
                                    "[%s] Registry save error: %s",
                                    host_cfg.host,
                                    err_detail,
                                    exc_info=log_verbose,
                                )
                                print(
                                    f"[{host_cfg.host}] registry save error: {err_detail}",
                                    file=sys.stderr,
                                )

                    host_elapsed = time.monotonic() - host_started
                    host_changed = sum(
                        1
                        for rid, rec in registry.records.items()
                        if rec.last_sync_status in {SyncStatus.CLONED, SyncStatus.UPDATED}
                        and rec.last_synced_at != before_synced.get(rid)
                    )
                    total_changed_repos += host_changed

                    for status_key, count in host_counts.items():
                        totals_counts[status_key] += count

                    if not suppress_stdout and not args.metadata_only:
                        if args.dry_run:
                            print(
                                f"{host_cfg.host}: dry-run ({host_planned} planned) "
                                f"({host_elapsed:.1f}s)"
                            )
                        else:
                            print(
                                f"{host_cfg.host}: "
                                f"{host_counts[SyncStatus.UP_TO_DATE]} ok, "
                                f"{host_counts[SyncStatus.UPDATED]} updated, "
                                f"{host_counts[SyncStatus.CLONED]} cloned, "
                                f"{host_counts[SyncStatus.DIRTY_SKIPPED]} dirty, "
                                f"{host_counts[SyncStatus.ERROR]} errors "
                                f"({host_elapsed:.1f}s)"
                            )

                    host_reports.append(
                        {
                            "host": host_cfg.host,
                            "provider": host_cfg.provider,
                            "ok": not host_has_errors,
                            "error": host_err_msg,
                            "duration_seconds": round(host_elapsed, 3),
                            "total_repos": len(remote_repos),
                            "planned": host_planned,
                            "changed_repos": host_changed,
                            "counts": host_counts,
                        }
                    )

                    if hooks_enabled and registry_saved:
                        hook_res = run_hook(
                            cfg.hooks,
                            HookContext(
                                event="post_host",
                                target_root=cfg.target_root,
                                registry_dir=cfg.registry_dir,
                                config_path=cfg.config_path,
                                metadata_only=args.metadata_only,
                                host=host_cfg.host,
                                provider=host_cfg.provider,
                                registry_file=registry_path,
                                changed_repos=host_changed,
                                has_errors=host_has_errors,
                            ),
                            verbose=effective_verbose,
                        )
                        if not hook_res.ok and cfg.hooks.fail_on_error:
                            exit_code = ExitCode.SYNC_ERROR
        except KeyboardInterrupt:
            log.warning("Sync interrupted by user (KeyboardInterrupt)")
            raise
        except Exception as exc:
            log.exception("Unhandled sync error (%s): %s", type(exc).__name__, exc)
            raise

        if host_errors:
            print("Host synchronization failures:", file=sys.stderr)
            for failed_host, reason in host_errors:
                print(f"  - {failed_host}: {reason}", file=sys.stderr)

        if args.repo is not None and not matched_any_repo:
            log.error("Repository %r not found in registries", args.repo)
            print(f"Error: repository {args.repo!r} not found in registries.", file=sys.stderr)
            exit_code = ExitCode.SYNC_ERROR

        if hooks_enabled:
            hook_res = run_hook(
                cfg.hooks,
                HookContext(
                    event="post_sync",
                    target_root=cfg.target_root,
                    registry_dir=cfg.registry_dir,
                    config_path=cfg.config_path,
                    metadata_only=args.metadata_only,
                    hosts=tuple(h.host for h in hosts),
                    changed_repos=total_changed_repos,
                    has_errors=exit_code != ExitCode.OK,
                    exit_code=int(exit_code),
                ),
                verbose=effective_verbose,
            )
            if not hook_res.ok and cfg.hooks.fail_on_error:
                exit_code = ExitCode.SYNC_ERROR

        if json_output:
            summary_payload = {
                "exit_code": int(exit_code),
                "dry_run": bool(args.dry_run),
                "metadata_only": bool(args.metadata_only),
                "duration_seconds": round(time.monotonic() - sync_started, 3),
                "hosts": host_reports,
                "totals": totals_counts,
            }
            print(json.dumps(summary_payload, indent=2))

        log.info("Finished sync (exit_code=%d)", exit_code)
        return exit_code


def cmd_list(args: argparse.Namespace) -> int:
    """Handle 'gitfleet list' subcommand."""
    from gitfleet.registry import load_all_registries, render_repo_list

    cfg = _resolve_cli_config(args)
    registries = load_all_registries(cfg.registry_dir, host_filter=cfg.host_filter)
    render_repo_list(
        registries=registries,
        visibility=args.visibility,
        archived=args.archived,
        policy=args.policy,
        status=args.status,
        output_format=args.output_format,
        target_root=cfg.target_root,
    )
    return ExitCode.OK


def cmd_policy(args: argparse.Namespace) -> int:
    """Handle 'gitfleet policy' subcommand."""
    from gitfleet.registry import set_repo_policy

    cfg = _resolve_cli_config(args)
    updated = set_repo_policy(
        registry_dir=cfg.registry_dir,
        target=args.target,
        policy=args.value,
        host_filter=cfg.host_filter,
    )
    if not updated:
        print(f"Error: repository {args.target!r} not found in registries.", file=sys.stderr)
        return ExitCode.SYNC_ERROR
    print(f"[OK] {args.target} -> sync_policy={args.value}")
    return ExitCode.OK


def cmd_status(args: argparse.Namespace) -> int:
    """Handle 'gitfleet status' subcommand."""
    from gitfleet.registry import load_all_registries, render_status_summary

    cfg = _resolve_cli_config(args)
    registries = load_all_registries(cfg.registry_dir, host_filter=cfg.host_filter)
    render_status_summary(
        registries,
        output_format="json" if getattr(args, "json", False) else "table",
    )
    return ExitCode.OK


def _apply_shared_defaults(args: argparse.Namespace) -> argparse.Namespace:
    """Populate unset shared options as None so ENV/TOML layers can apply."""
    if not hasattr(args, "config"):
        args.config = None
    if not hasattr(args, "verbose"):
        args.verbose = None
    if not hasattr(args, "debug"):
        args.debug = None
    if not hasattr(args, "host"):
        args.host = None
    if not hasattr(args, "log_file"):
        args.log_file = None
    return args


def _is_debug_enabled(args: argparse.Namespace) -> bool:
    if args.debug is not None:
        return bool(args.debug)
    raw_env = os.environ.get("GITFLEET_DEBUG", "").strip().lower()
    return raw_env in {"1", "true", "yes", "on"}


def _report_cli_error(
    exc: BaseException,
    args: argparse.Namespace,
    *,
    write_fallback_log: bool = False,
) -> None:
    debug = _is_debug_enabled(args)
    label = type(exc).__name__
    print(f"{label}: {exc}", file=sys.stderr)
    if debug:
        traceback.print_exc(file=sys.stderr)

    if write_fallback_log:
        from gitfleet.config import resolve_fallback_log_file
        from gitfleet.log import configure_file_logging

        fallback_log = resolve_fallback_log_file(args.log_file)
        if fallback_log is not None:
            with configure_file_logging(fallback_log, verbose=debug or bool(args.verbose)) as log:
                log.error("%s: %s", label, exc, exc_info=True)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint registered in pyproject.toml.

    Returns:
        Exit status code from ``ExitCode``.
    """
    from gitfleet.config import ConfigError
    from gitfleet.lock import LockError

    parser = build_parser()
    args = _apply_shared_defaults(parser.parse_args(argv))

    handlers = {
        "sync": cmd_sync,
        "list": cmd_list,
        "policy": cmd_policy,
        "status": cmd_status,
    }
    try:
        return handlers[args.command](args)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return ExitCode.INTERRUPTED
    except LockError as exc:
        _report_cli_error(exc, args, write_fallback_log=True)
        return ExitCode.LOCKED
    except (ConfigError, ValueError) as exc:
        _report_cli_error(exc, args, write_fallback_log=True)
        return ExitCode.USAGE_OR_CONFIG_ERROR
    except Exception as exc:
        _report_cli_error(exc, args, write_fallback_log=True)
        return ExitCode.SYNC_ERROR


if __name__ == "__main__":
    sys.exit(main())
