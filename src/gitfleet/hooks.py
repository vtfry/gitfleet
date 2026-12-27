"""Lifecycle hook runner supporting external commands and Python plugins."""

from __future__ import annotations

import hashlib
import importlib
import importlib.metadata
import importlib.util
import os
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal, Protocol, runtime_checkable

from gitfleet.log import get_logger
from gitfleet.models import DEFAULT_HOOK_TIMEOUT, HooksConfig

__all__ = (
    "HOOK_ENTRY_POINT_GROUP",
    "HookContext",
    "HookEvent",
    "HookPlugin",
    "HookResult",
    "run_hook",
)

HOOK_ENTRY_POINT_GROUP: Final[str] = "gitfleet.hooks"

HookEvent = Literal["post_host", "post_sync"]


@dataclass(frozen=True, slots=True)
class HookContext:
    """Runtime metadata passed to lifecycle hooks and Python hook plugins."""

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


@runtime_checkable
class HookPlugin(Protocol):
    """Protocol implemented by object-based in-process hook plugins."""

    def on_hook(self, ctx: HookContext) -> None:
        """Handle a lifecycle hook event."""


@dataclass(frozen=True, slots=True)
class HookResult:
    """Outcome of a lifecycle hook dispatch for a single event."""

    event: HookEvent
    executed: bool
    ok: bool
    returncode: int = 0
    detail: str = ""


@dataclass(frozen=True, slots=True)
class _LoadedPlugin:
    name: str
    handler: Callable[[HookContext], None]


def _normalize_timeout(timeout: float) -> float | None:
    if timeout <= 0:
        return None
    return timeout


def _resolve_base_dir(ctx: HookContext) -> Path:
    if ctx.config_path is None:
        return ctx.target_root
    base_dir = ctx.config_path.parent
    if base_dir.name == ".local":
        return base_dir.parent
    return base_dir


def _adapt_plugin_callable(target: Any, name: str) -> Callable[[HookContext], None]:
    if isinstance(target, HookPlugin):
        return target.on_hook
    if callable(target):
        return target
    raise TypeError(f"Hook plugin '{name}' is neither callable nor implements on_hook(ctx)")


def _split_plugin_spec(raw_spec: str) -> tuple[str | None, str]:
    if "=" in raw_spec:
        prefix, target = raw_spec.split("=", 1)
        clean_name = prefix.strip()
        clean_target = target.strip()
        if clean_name and clean_target:
            return clean_name, clean_target
    return None, raw_spec.strip()


def _load_file_plugin(file_path: Path, explicit_name: str | None) -> _LoadedPlugin:
    resolved = file_path.resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"Hook plugin script not found: {resolved}")

    plugin_name = explicit_name or resolved.stem
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:12]
    module_name = f"gitfleet_user_hook_{plugin_name}_{digest}"

    spec = importlib.util.spec_from_file_location(module_name, resolved)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot create module spec for hook script: {resolved}")

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    for attr_name in ("on_hook", "handle_hook", "hook"):
        if hasattr(module, attr_name):
            handler = _adapt_plugin_callable(getattr(module, attr_name), plugin_name)
            return _LoadedPlugin(name=plugin_name, handler=handler)

    raise AttributeError(f"Hook script {resolved} must define 'on_hook', 'handle_hook', or 'hook'")


def _load_import_plugin(target_spec: str, explicit_name: str | None) -> _LoadedPlugin:
    if ":" not in target_spec:
        raise ValueError(
            f"Invalid hook plugin specification '{target_spec}': "
            "expected 'path/to/script.py' or 'module.path:callable'"
        )
    module_path, attr_path = target_spec.split(":", 1)
    module_path = module_path.strip()
    attr_path = attr_path.strip()
    if not module_path or not attr_path:
        raise ValueError(f"Invalid hook plugin specification '{target_spec}'")

    plugin_name = explicit_name or attr_path.rsplit(".", 1)[-1]
    obj: Any = importlib.import_module(module_path)
    for part in attr_path.split("."):
        obj = getattr(obj, part)

    handler = _adapt_plugin_callable(obj, plugin_name)
    return _LoadedPlugin(name=plugin_name, handler=handler)


def _discover_plugins(
    hooks_cfg: HooksConfig,
    base_dir: Path,
    disabled_set: set[str],
) -> list[_LoadedPlugin]:
    plugins_by_name: dict[str, _LoadedPlugin] = {}

    entry_points = sorted(
        importlib.metadata.entry_points(group=HOOK_ENTRY_POINT_GROUP),
        key=lambda ep: ep.name,
    )
    for ep in entry_points:
        if ep.name in disabled_set:
            continue
        loaded = ep.load()
        handler = _adapt_plugin_callable(loaded, ep.name)
        plugins_by_name[ep.name] = _LoadedPlugin(name=ep.name, handler=handler)

    for raw_spec in hooks_cfg.plugins:
        explicit_name, target_spec = _split_plugin_spec(raw_spec)
        if explicit_name is not None and explicit_name in disabled_set:
            continue

        is_file_spec = target_spec.endswith(".py") or "/" in target_spec or "\\" in target_spec
        if is_file_spec:
            candidate = Path(os.path.expandvars(target_spec)).expanduser()
            if not candidate.is_absolute():
                candidate = base_dir / candidate
            inferred_name = explicit_name or candidate.stem
            if inferred_name in disabled_set:
                continue
            plugin = _load_file_plugin(candidate, explicit_name)
        else:
            inferred_name = explicit_name or target_spec.rsplit(":", 1)[-1].rsplit(".", 1)[-1]
            if inferred_name in disabled_set:
                continue
            plugin = _load_import_plugin(target_spec, explicit_name)

        plugins_by_name[plugin.name] = plugin

    return list(plugins_by_name.values())


def _order_steps(
    step_names: list[str],
    order: tuple[str, ...],
) -> list[str]:
    available = set(step_names)
    ordered: list[str] = []
    seen: set[str] = set()
    for name in order:
        if name in available and name not in seen:
            ordered.append(name)
            seen.add(name)
    for name in step_names:
        if name not in seen:
            ordered.append(name)
            seen.add(name)
    return ordered


def _run_subprocess_command(
    command: tuple[str, ...],
    hooks_cfg: HooksConfig,
    ctx: HookContext,
    *,
    cwd: Path | None,
    verbose: bool,
    base_env: Mapping[str, str] | None,
) -> HookResult:
    log = get_logger()
    env = dict(os.environ if base_env is None else base_env)
    env.update(ctx.to_env())
    timeout = _normalize_timeout(
        hooks_cfg.timeout if hooks_cfg.timeout >= 0 else DEFAULT_HOOK_TIMEOUT
    )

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


def run_hook(
    hooks_cfg: HooksConfig,
    ctx: HookContext,
    *,
    verbose: bool = False,
    base_env: Mapping[str, str] | None = None,
) -> HookResult:
    """Execute configured Python hook plugins and external command for ctx.event.

    Captures plugin, execution, timeout, and non-zero exit failures into HookResult
    (with diagnostics written to stderr) rather than raising exceptions.
    """
    log = get_logger()
    scope = f"[{ctx.host}] " if ctx.host else ""
    disabled_set = set(hooks_cfg.disabled)
    base_dir = _resolve_base_dir(ctx)

    try:
        plugins = _discover_plugins(hooks_cfg, base_dir, disabled_set)
    except Exception as exc:
        detail = f"hook plugin load error ({type(exc).__name__}): {exc}"
        log.error("%s%s", scope, detail, exc_info=verbose)
        print(f"{scope}hook error: {detail}", file=sys.stderr)
        return HookResult(event=ctx.event, executed=True, ok=False, returncode=-1, detail=detail)

    command = hooks_cfg.post_host if ctx.event == "post_host" else hooks_cfg.post_sync
    has_command = bool(command) and ctx.event not in disabled_set

    if not plugins and not has_command:
        return HookResult(event=ctx.event, executed=False, ok=True, detail="not configured")

    plugin_map = {plugin.name: plugin for plugin in plugins}
    step_names = list(plugin_map.keys())
    if has_command:
        step_names.append(ctx.event)

    ordered_steps = _order_steps(step_names, hooks_cfg.order)
    cwd = base_dir if base_dir.exists() else None

    failures: list[str] = []
    last_returncode = 0

    for step_name in ordered_steps:
        if step_name == ctx.event and has_command:
            cmd_res = _run_subprocess_command(
                command,
                hooks_cfg,
                ctx,
                cwd=cwd,
                verbose=verbose,
                base_env=base_env,
            )
            if not cmd_res.ok:
                failures.append(cmd_res.detail)
                last_returncode = cmd_res.returncode or 1
            continue

        plugin = plugin_map[step_name]
        log.info("%sRunning hook plugin '%s' for %s", scope, plugin.name, ctx.event)
        if verbose:
            print(f"{scope}hook {ctx.event}: running plugin '{plugin.name}'")
        try:
            plugin.handler(ctx)
        except Exception as exc:
            detail = f"hook plugin '{plugin.name}' failed ({type(exc).__name__}): {exc}"
            log.error("%s%s", scope, detail, exc_info=verbose)
            print(f"{scope}hook error: {detail}", file=sys.stderr)
            failures.append(detail)
            last_returncode = 1

    if failures:
        return HookResult(
            event=ctx.event,
            executed=True,
            ok=False,
            returncode=last_returncode,
            detail="; ".join(failures),
        )

    return HookResult(event=ctx.event, executed=True, ok=True, returncode=0, detail="ok")
