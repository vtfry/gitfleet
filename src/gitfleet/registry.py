"""Atomic per-host JSON state registry and CLI rendering helpers."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from collections.abc import Mapping
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from gitfleet._ansi import colorize_status
from gitfleet.models import (
    VALID_POLICIES,
    HostConfig,
    RepoMeta,
    RepoRecord,
    SyncPolicy,
    SyncStatus,
)

__all__ = (
    "SCHEMA_VERSION",
    "HostRegistry",
    "RegistryError",
    "load_all_registries",
    "render_repo_list",
    "render_status_summary",
    "set_repo_policy",
)

SCHEMA_VERSION: Final[int] = 1


class RegistryError(RuntimeError):
    """Raised when a registry file cannot be parsed or atomically written."""


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _build_local_path(host: str, full_name: str) -> str:
    cleaned = full_name.strip("/")
    return f"{host}/{cleaned}"


class HostRegistry:
    """Atomic per-host JSON state registry keyed by immutable remote_id."""

    def __init__(
        self,
        path: Path,
        host: str,
        provider: str,
        updated_at: str | None = None,
        records: dict[str, RepoRecord] | None = None,
    ) -> None:
        """Initialize an in-memory registry bound to a target JSON file path."""
        self.path = path
        self.host = host
        self.provider = provider
        self.updated_at = updated_at
        self.records: dict[str, RepoRecord] = records if records is not None else {}

    @classmethod
    def load(cls, path: Path, host_cfg: HostConfig) -> HostRegistry:
        """Load a host registry from disk or initialize an empty one if missing.

        Raises:
            RegistryError: If the file cannot be parsed or fails schema validation.
        """
        if not path.exists():
            return cls(path=path, host=host_cfg.host, provider=host_cfg.provider)

        try:
            raw_text = path.read_text(encoding="utf-8")
            payload = json.loads(raw_text)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RegistryError(f"Failed to load registry {path}: {exc}") from exc

        if not isinstance(payload, dict):
            raise RegistryError(f"Invalid registry root object in {path}")

        if "schema_version" not in payload:
            raise RegistryError(f"Missing required field 'schema_version' in {path}")
        schema_version = payload["schema_version"]
        if isinstance(schema_version, bool) or schema_version != SCHEMA_VERSION:
            raise RegistryError(
                f"Unsupported schema_version {schema_version} in {path} (expected {SCHEMA_VERSION})"
            )

        raw_host = payload.get("host")
        if not isinstance(raw_host, str) or not raw_host.strip():
            raise RegistryError(f"Missing or invalid 'host' field in {path}")
        host = raw_host.strip()

        raw_provider = payload.get("provider")
        if not isinstance(raw_provider, str) or not raw_provider.strip():
            raise RegistryError(f"Missing or invalid 'provider' field in {path}")
        provider = raw_provider.strip()

        raw_updated = payload.get("updated_at")
        updated_at = str(raw_updated) if isinstance(raw_updated, str) and raw_updated else None

        if "repositories" not in payload or not isinstance(payload["repositories"], dict):
            raise RegistryError(f"Missing or invalid 'repositories' mapping in {path}")
        raw_repos = payload["repositories"]

        records: dict[str, RepoRecord] = {}
        for key, entry in raw_repos.items():
            if not isinstance(entry, dict):
                raise RegistryError(f"Invalid repository record '{key}' in {path}")
            try:
                rec = RepoRecord.from_dict(entry)
            except KeyError as exc:
                raise RegistryError(f"Missing field {exc} in record '{key}' of {path}") from exc
            if key != rec.remote_id:
                raise RegistryError(
                    f"Record key '{key}' does not match remote_id '{rec.remote_id}' in {path}"
                )
            records[rec.remote_id] = rec

        return cls(
            path=path,
            host=host,
            provider=provider,
            updated_at=updated_at,
            records=records,
        )

    def merge_remote(
        self,
        remote_repos: list[RepoMeta],
        *,
        pinned_policies: Mapping[str, SyncPolicy] | None = None,
    ) -> None:
        """Merge fetched remote metadata into local state and mark missing upstream repos."""
        seen_ids: set[str] = set()
        for meta in remote_repos:
            seen_ids.add(meta.remote_id)
            pinned_policy = (
                pinned_policies.get(meta.remote_id) if pinned_policies is not None else None
            )
            existing = self.records.get(meta.remote_id)
            if existing is None:
                local_path = _build_local_path(self.host, meta.full_name)
                self.records[meta.remote_id] = RepoRecord.from_meta(
                    meta,
                    local_path=local_path,
                    sync_policy=pinned_policy if pinned_policy is not None else SyncPolicy.SYNC,
                )
            else:
                existing.update_from_meta(meta)
                existing.removed_upstream = False
                if pinned_policy is not None:
                    existing.sync_policy = pinned_policy

        for remote_id, record in self.records.items():
            if remote_id not in seen_ids:
                record.removed_upstream = True

    def save(self) -> None:
        """Atomically serialize and persist the registry to disk as UTF-8 JSON.

        Raises:
            RegistryError: If creating directories or atomically replacing the file fails.
        """
        self.updated_at = _utc_now_iso()
        sorted_records = sorted(
            self.records.values(),
            key=lambda r: (r.full_name.lower(), r.remote_id),
        )
        payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "host": self.host,
            "provider": self.provider,
            "updated_at": self.updated_at,
            "repositories": {rec.remote_id: rec.to_dict() for rec in sorted_records},
        }
        serialized = json.dumps(payload, indent=2, ensure_ascii=True) + "\n"

        parent = self.path.parent
        tmp_path: Path | None = None
        try:
            parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="\n",
                dir=parent,
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                tmp_file.write(serialized)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())

            os.replace(tmp_path, self.path)
        except OSError as exc:
            if tmp_path is not None and tmp_path.exists():
                with suppress(OSError):
                    tmp_path.unlink()
            raise RegistryError(f"Failed to atomically save registry {self.path}: {exc}") from exc


def load_all_registries(registry_dir: Path, host_filter: str | None) -> list[HostRegistry]:
    """Load all JSON registry files from registry_dir, optionally filtered by host."""
    if not registry_dir.is_dir():
        return []

    registries: list[HostRegistry] = []
    for file_path in sorted(registry_dir.glob("*.json")):
        if file_path.name.startswith("."):
            continue
        if host_filter and file_path.stem != host_filter:
            continue
        try:
            stub_cfg = HostConfig(host=file_path.stem)
            reg = HostRegistry.load(file_path, stub_cfg)
        except RegistryError:
            # Skip non-registry sidecar JSON files unless explicitly targeted by host_filter
            if host_filter:
                raise
            continue
        if host_filter and reg.host != host_filter and file_path.stem != host_filter:
            continue
        registries.append(reg)

    return registries


def _matches_filters(
    rec: RepoRecord,
    visibility: str,
    archived: str,
    policy: str,
    status: str = "all",
) -> bool:
    if visibility == "public" and rec.private:
        return False
    if visibility == "private" and not rec.private:
        return False

    if archived in {"yes", "only"} and not rec.archived:
        return False
    if archived in {"no", "exclude"} and rec.archived:
        return False

    if policy != "all" and rec.sync_policy != policy:
        return False

    if status != "all" and rec.last_sync_status != status:  # noqa: SIM103
        return False

    return True


def _format_table(
    rows: list[list[str]],
    headers: list[str],
    *,
    status_col: int | None = None,
) -> str:
    widths = [len(h) for h in headers]
    for row in rows:
        for idx, cell in enumerate(row):
            if len(cell) > widths[idx]:
                widths[idx] = len(cell)

    def fmt_row(values: list[str], *, colorize: bool = False) -> str:
        cells: list[str] = []
        for idx, val in enumerate(values):
            padded = val.ljust(widths[idx])
            if colorize and status_col is not None and idx == status_col:
                padded = colorize_status(val, stream=sys.stdout, label=padded)
            cells.append(padded)
        return "  ".join(cells).rstrip()

    lines = [fmt_row(headers), fmt_row(["-" * w for w in widths])]
    lines.extend(fmt_row(row, colorize=True) for row in rows)
    return "\n".join(lines)


def render_repo_list(
    registries: list[HostRegistry],
    visibility: str,
    archived: str,
    policy: str,
    output_format: str,
    status: str = "all",
    target_root: Path | None = None,
) -> None:
    """Filter and print repository records across registries in the requested format."""
    matched: list[tuple[str, RepoRecord]] = []
    for reg in registries:
        matched.extend(
            (reg.host, rec)
            for rec in reg.records.values()
            if _matches_filters(
                rec,
                visibility=visibility,
                archived=archived,
                policy=policy,
                status=status,
            )
        )

    matched.sort(key=lambda item: (item[0].lower(), item[1].full_name.lower()))

    if output_format == "json":
        out_items: list[dict[str, Any]] = []
        for host, rec in matched:
            entry = rec.to_dict()
            entry["host"] = host
            out_items.append(entry)
        print(json.dumps(out_items, indent=2, ensure_ascii=True))
        return

    if output_format == "names":
        for _, rec in matched:
            print(rec.full_name)
        return

    if output_format == "paths":
        base_root = target_root if target_root is not None else Path.cwd()
        for _, rec in matched:
            resolved_path = (base_root / Path(*rec.local_path.split("/"))).resolve()
            print(resolved_path)
        return

    if not matched:
        print("No repositories matched the given filters.")
        return

    headers = ["HOST", "REPOSITORY", "VISIBILITY", "ARCHIVED", "POLICY", "STATUS", "UPSTREAM"]
    rows: list[list[str]] = []
    for host, rec in matched:
        vis = "private" if rec.private else "public"
        arch = "yes" if rec.archived else "no"
        upstream = "removed" if rec.removed_upstream else "active"
        rows.append(
            [
                host,
                rec.full_name,
                vis,
                arch,
                rec.sync_policy,
                rec.last_sync_status,
                upstream,
            ]
        )

    print(_format_table(rows, headers, status_col=headers.index("STATUS")))


def set_repo_policy(
    registry_dir: Path,
    target: str,
    policy: str,
    host_filter: str | None,
) -> bool:
    """Update sync_policy for a repository matched by remote_id, full_name, or local_path.

    Raises:
        RegistryError: If the policy is invalid or the target matches multiple records.
        LockError: If the registry lock is already held by another process.
    """
    from gitfleet.lock import DEFAULT_LOCK_FILENAME, ProcessLock

    if policy not in VALID_POLICIES:
        allowed = ", ".join(sorted(VALID_POLICIES))
        raise RegistryError(f"Invalid policy '{policy}'. Allowed: {allowed}")

    typed_policy = SyncPolicy(policy)
    with ProcessLock(registry_dir / DEFAULT_LOCK_FILENAME):
        registries = load_all_registries(registry_dir, host_filter=host_filter)

        matches: list[tuple[HostRegistry, RepoRecord]] = []
        for reg in registries:
            matches.extend(
                (reg, rec)
                for rec in reg.records.values()
                if target in {rec.remote_id, rec.full_name, rec.local_path}
            )

        if not matches:
            return False

        if len(matches) > 1:
            candidates = ", ".join(f"{reg.host}:{rec.full_name}" for reg, rec in matches)
            raise RegistryError(
                f"Ambiguous repository target '{target}' matched multiple entries: {candidates}. "
                "Specify --host or use full_name / remote_id."
            )

        target_reg, target_rec = matches[0]
        target_rec.sync_policy = typed_policy
        target_reg.save()
        return True


def render_status_summary(
    registries: list[HostRegistry],
    *,
    output_format: str = "table",
) -> None:
    """Render an aggregated per-host status summary as a table or JSON."""
    if output_format == "json":
        hosts_payload: list[dict[str, Any]] = []
        totals_dict = {
            "total": 0,
            "sync": 0,
            "mirror": 0,
            "ignore": 0,
            "archived": 0,
            "removed": 0,
            "pending": 0,
            "errors": 0,
        }
        for reg in sorted(registries, key=lambda r: r.host.lower()):
            recs = list(reg.records.values())
            entry = {
                "host": reg.host,
                "provider": reg.provider,
                "updated_at": reg.updated_at,
                "total": len(recs),
                "sync": sum(1 for r in recs if r.sync_policy == SyncPolicy.SYNC),
                "mirror": sum(1 for r in recs if r.sync_policy == SyncPolicy.MIRROR),
                "ignore": sum(1 for r in recs if r.sync_policy == SyncPolicy.IGNORE),
                "archived": sum(1 for r in recs if r.archived),
                "removed": sum(1 for r in recs if r.removed_upstream),
                "pending": sum(1 for r in recs if r.last_sync_status == SyncStatus.PENDING),
                "errors": sum(1 for r in recs if r.last_sync_status == SyncStatus.ERROR),
            }
            for key in totals_dict:
                totals_dict[key] += int(entry[key])
            hosts_payload.append(entry)

        print(
            json.dumps(
                {"hosts": hosts_payload, "totals": totals_dict},
                indent=2,
                ensure_ascii=True,
            )
        )
        return

    if not registries:
        print("No registry files found.")
        return

    headers = [
        "HOST",
        "TOTAL",
        "SYNC",
        "MIRROR",
        "IGNORE",
        "ARCHIVED",
        "REMOVED",
        "PENDING",
        "ERRORS",
        "UPDATED_AT",
    ]
    rows: list[list[str]] = []
    totals = [0, 0, 0, 0, 0, 0, 0, 0]

    for reg in sorted(registries, key=lambda r: r.host.lower()):
        recs = list(reg.records.values())
        total = len(recs)
        sync_cnt = sum(1 for r in recs if r.sync_policy == SyncPolicy.SYNC)
        mirror_cnt = sum(1 for r in recs if r.sync_policy == SyncPolicy.MIRROR)
        ignore_cnt = sum(1 for r in recs if r.sync_policy == SyncPolicy.IGNORE)
        arch_cnt = sum(1 for r in recs if r.archived)
        rem_cnt = sum(1 for r in recs if r.removed_upstream)
        pend_cnt = sum(1 for r in recs if r.last_sync_status == SyncStatus.PENDING)
        err_cnt = sum(1 for r in recs if r.last_sync_status == SyncStatus.ERROR)

        counts = [
            total,
            sync_cnt,
            mirror_cnt,
            ignore_cnt,
            arch_cnt,
            rem_cnt,
            pend_cnt,
            err_cnt,
        ]
        for idx, val in enumerate(counts):
            totals[idx] += val

        rows.append(
            [
                reg.host,
                *(str(c) for c in counts),
                reg.updated_at or "-",
            ]
        )

    if len(rows) > 1:
        rows.append(
            [
                "TOTAL",
                *(str(c) for c in totals),
                "-",
            ]
        )

    print(_format_table(rows, headers))
