"""CLI entrypoint and subcommand routing for gitfleet."""

from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

from gitfleet import __version__
from gitfleet.models import VALID_STATUSES


def _parse_cli_timeout(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid timeout value: {raw!r}") from exc
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError("timeout must be a finite number >= 0")
    return value


def _build_common_parser() -> argparse.ArgumentParser:
    """Construct shared options accepted both before and after a subcommand."""
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "-c",
        "--config",
        type=Path,
        default=argparse.SUPPRESS,
        help="Path to TOML configuration file (default: config.toml)",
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

    # --- sync ---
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
        type=int,
        default=4,
        help="Concurrent git worker threads (default: 4)",
    )
    sync_p.add_argument(
        "--timeout",
        type=_parse_cli_timeout,
        default=None,
        help="Per-command git timeout in seconds; 0 disables hard timeout (overrides config)",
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
        help="Override config to include archived repositories",
    )
    sync_p.add_argument(
        "--include-forks",
        action="store_true",
        help="Override config to include forked repositories",
    )

    # --- list ---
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
        choices=("all", "sync", "ignore", "mirror"),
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
        choices=("table", "json"),
        default="table",
        help="Output format (default: table)",
    )

    # --- policy ---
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
        choices=("sync", "ignore", "mirror"),
        help="New synchronization policy",
    )

    # --- status ---
    subparsers.add_parser(
        "status",
        parents=[common],
        help="Show summary statistics across per-host registries",
    )

    return parser


def cmd_sync(args: argparse.Namespace) -> int:
    """Handle 'gitfleet sync' subcommand."""

    from gitfleet.config import load_config
    from gitfleet.providers import create_provider
    from gitfleet.registry import HostRegistry
    from gitfleet.sync import sync_host_repos

    cfg = load_config(args.config)
    effective_timeout = cfg.git_timeout if args.timeout is None else args.timeout
    hosts = [h for h in cfg.hosts if not args.host or h.host == args.host]
    if not hosts:
        print(f"Error: no matching host configuration found for {args.host!r}", file=sys.stderr)
        return 2

    exit_code = 0
    matched_any_repo = False
    for host_cfg in hosts:
        provider = create_provider(host_cfg)
        registry = HostRegistry.load(cfg.registry_dir / f"{host_cfg.host}.json", host_cfg)
        remote_repos = provider.fetch_repos()
        registry.merge_remote(remote_repos)

        if args.repo is not None:
            has_target = any(
                args.repo in {rec.remote_id, rec.full_name, rec.local_path}
                for rec in registry.records.values()
            )
            if has_target:
                matched_any_repo = True

        try:
            if not args.metadata_only:
                has_errors = sync_host_repos(
                    registry=registry,
                    root_dir=cfg.target_root,
                    host_cfg=host_cfg,
                    workers=args.workers,
                    dry_run=args.dry_run,
                    include_archived=args.include_archived or host_cfg.include_archived,
                    include_forks=args.include_forks or host_cfg.include_forks,
                    verbose=args.verbose,
                    repo_filter=args.repo,
                    git_timeout=effective_timeout,
                )

                if has_errors:
                    exit_code = 1
        finally:
            if not args.dry_run:
                registry.save()

    if args.repo is not None and not matched_any_repo:
        print(f"Error: repository {args.repo!r} not found in registries.", file=sys.stderr)
        return 1

    return exit_code


def cmd_list(args: argparse.Namespace) -> int:
    """Handle 'gitfleet list' subcommand."""
    from gitfleet.config import load_config
    from gitfleet.registry import load_all_registries, render_repo_list

    cfg = load_config(args.config)
    registries = load_all_registries(cfg.registry_dir, host_filter=args.host)
    render_repo_list(
        registries=registries,
        visibility=args.visibility,
        archived=args.archived,
        policy=args.policy,
        status=args.status,
        output_format=args.output_format,
    )
    return 0


def cmd_policy(args: argparse.Namespace) -> int:
    """Handle 'gitfleet policy' subcommand."""
    from gitfleet.config import load_config
    from gitfleet.registry import set_repo_policy

    cfg = load_config(args.config)
    updated = set_repo_policy(
        registry_dir=cfg.registry_dir,
        target=args.target,
        policy=args.value,
        host_filter=args.host,
    )
    if not updated:
        print(f"Error: repository {args.target!r} not found in registries.", file=sys.stderr)
        return 1
    print(f"[OK] {args.target} -> sync_policy={args.value}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    """Handle 'gitfleet status' subcommand."""
    from gitfleet.config import load_config
    from gitfleet.registry import load_all_registries, render_status_summary

    cfg = load_config(args.config)
    registries = load_all_registries(cfg.registry_dir, host_filter=args.host)
    render_status_summary(registries)
    return 0


def _apply_shared_defaults(args: argparse.Namespace) -> argparse.Namespace:
    """Populate default values for shared options suppressed during subparser routing."""
    if not hasattr(args, "config"):
        args.config = Path("config.toml")
    if not hasattr(args, "verbose"):
        args.verbose = False
    if not hasattr(args, "host"):
        args.host = None
    return args


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint registered in pyproject.toml."""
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
        return 130
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
