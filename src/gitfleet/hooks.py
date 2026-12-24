"""Out-of-process lifecycle hook runner."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from gitfleet.log import get_logger
from gitfleet.models import DEFAULT_HOOK_TIMEOUT, HooksConfig

__all__ = (
    "HookContext",
    "HookEvent",
    "HookResult",
    "run_hook",
)

HookEvent = Literal["post_host", "post_sync"]


@dataclass(frozen=True, slots=True)
class HookContext:
    """Runtime metadata passed to external hook processes via GITFLEET_HOOK_* env vars."""

    event: HookEvent
    target_root: Path
    registry_dir: Path
    config_path: Path | None = None
    metadata_only: bool = False
    host: str | None = None
    provider: str | None = None
    registry_file: Path | None = None
    hosts: tuple[str, ...] = ()
    changed_repos: int = 0
    has_errors: bool = False
    exit_code: int = 0

    def to_env(self) -> dict[str, str]:
        """Serialize context attributes into string environment variables."""
        env: dict[str, str] = {
            "GITFLEET_HOOK_EVENT": self.event,
            "GITFLEET_TARGET_ROOT": str(self.target_root),
            "GITFLEET_REGISTRY_DIR": str(self.registry_dir),
            "GITFLEET_METADATA_ONLY": "1" if self.metadata_only else "0",
            "GITFLEET_HOOK_CHANGED_REPOS": str(self.changed_repos),
            "GITFLEET_HOOK_HAS_ERRORS": "1" if self.has_errors else "0",
        }
        if self.config_path is not None:
            env["GITFLEET_CONFIG_PATH"] = str(self.config_path)
        if self.host is not None:
            env["GITFLEET_HOOK_HOST"] = self.host
        if self.provider is not None:
            env["GITFLEET_HOOK_PROVIDER"] = self.provider
        if self.registry_file is not None:
            env["GITFLEET_HOOK_REGISTRY_FILE"] = str(self.registry_file)
        if self.hosts:
            env["GITFLEET_HOOK_HOSTS"] = ",".join(self.hosts)
        if self.event == "post_sync":
            env["GITFLEET_HOOK_EXIT_CODE"] = str(self.exit_code)
        return env


@dataclass(frozen=True, slots=True)
class HookResult:
    """Outcome of a single hook execution."""

    event: HookEvent
    executed: bool
    ok: bool
    returncode: int = 0
    detail: str = ""


def _normalize_timeout(timeout: float) -> float | None:
    if timeout <= 0:
        return None
    return timeout


def run_hook(
    hooks_cfg: HooksConfig,
    ctx: HookContext,
    *,
    verbose: bool = False,
    base_env: Mapping[str, str] | None = None,
) -> HookResult:
    """Execute configured command for ctx.event if present.

    Captures execution, timeout, and non-zero exit failures into HookResult
    (with diagnostics written to stderr) rather than raising exceptions.
    """
    command = hooks_cfg.post_host if ctx.event == "post_host" else hooks_cfg.post_sync
    if not command:
        return HookResult(event=ctx.event, executed=False, ok=True, detail="not configured")

    log = get_logger()
    env = dict(os.environ if base_env is None else base_env)
    env.update(ctx.to_env())
    timeout = _normalize_timeout(
        hooks_cfg.timeout if hooks_cfg.timeout >= 0 else DEFAULT_HOOK_TIMEOUT
    )
    cwd = ctx.config_path.parent if ctx.config_path is not None else ctx.target_root
    if cwd.name == ".local":
        cwd = cwd.parent
    if not cwd.exists():
        cwd = None

    scope = f"[{ctx.host}] " if ctx.host else ""
    log.info("%sRunning hook %s: %s", scope, ctx.event, " ".join(command))
    if verbose:
        print(f"{scope}hook {ctx.event}: running {' '.join(command)}")

    try:
        proc = subprocess.run(
            list(command),
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        limit = f"{timeout:g}s" if timeout is not None else "configured limit"
        detail = f"hook '{ctx.event}' timed out after {limit}"
        log.error("%s%s", scope, detail)
        print(f"{scope}hook error: {detail}", file=sys.stderr)
        return HookResult(event=ctx.event, executed=True, ok=False, returncode=-1, detail=detail)
    except OSError as exc:
        detail = f"hook '{ctx.event}' failed to start: {exc}"
        log.error("%s%s", scope, detail)
        print(f"{scope}hook error: {detail}", file=sys.stderr)
        return HookResult(event=ctx.event, executed=True, ok=False, returncode=-1, detail=detail)

    if proc.returncode != 0:
        stderr_line = (proc.stderr or proc.stdout or "").strip().splitlines()
        hint = f": {stderr_line[-1].strip()}" if stderr_line else ""
        detail = f"hook '{ctx.event}' exited with {proc.returncode}{hint}"
        log.error("%s%s", scope, detail)
        print(f"{scope}hook error: {detail}", file=sys.stderr)
        return HookResult(
            event=ctx.event,
            executed=True,
            ok=False,
            returncode=proc.returncode,
            detail=detail,
        )

    log.info("%sHook %s completed successfully", scope, ctx.event)
    if verbose and proc.stdout.strip():
        for line in proc.stdout.strip().splitlines():
            print(f"{scope}hook {ctx.event}: {line}")
    return HookResult(event=ctx.event, executed=True, ok=True, returncode=0, detail="ok")
