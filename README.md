# gitfleet

Cross-platform (Windows and Linux) CLI utility for harvesting repository metadata from Git hosting services and synchronizing local clones with an atomic per-host JSON state registry.

## Features

- **Zero runtime dependencies**: built exclusively on the Python 3.13+ standard library (`urllib.request`, `json`, `tomllib`, `subprocess`, `concurrent.futures`).
- **Atomic per-host registry & process lock**: tracks repositories by immutable `remote_id` in `registry/<host>.json` (preserving local paths and policies across renames, flagging `removed_upstream`) and guards concurrent runs via a non-blocking `gitfleet.lock`.
- **Fault-isolated multi-host sync & resilient HTTP client**: retries transient API failures (`429`, `502`, `503`, `504`, timeouts, connection drops) with exponential backoff and `Retry-After` support, and continues syncing healthy hosts when an individual host fails.
- **Structured rotating file logs**: optional UTC ISO-8601 file logging (`RotatingFileHandler`) via `log_file`, `GITFLEET_LOG_FILE`, or `--log-file` for unattended cron, systemd, and Task Scheduler runs.
- **Extensible lifecycle hooks**: combine external commands (`post_host`, `post_sync`) with in-process Python hook plugins discovered via `gitfleet.hooks` entry points or loaded directly from local scripts/modules (`plugins`, `order`, `disabled`).
- **Safe parallel synchronization**: wraps system `git` via `ThreadPoolExecutor`, leveraging native SSH keys, credential helpers, and proxy settings. Skips `git pull --ff-only` automatically when local uncommitted changes are detected (`dirty_skipped`).
- **Flexible sync policies**: per-repository control via `sync`, `mirror` (`--mirror` / `remote update --prune`), and `ignore`.
- **Multi-provider architecture**: clean `GitProvider` protocol (`src/gitfleet/providers/`) supporting GitHub, GitLab, Gitea, and Forgejo (including self-hosted instances).

## Requirements

- Python 3.13 or newer
- `git` available in `PATH`
- `uv` (recommended for environment and dependency management)

## Installation

Clone the repository and synchronize the virtual environment using `uv`:

```bash
git clone <your-repo-url> gitfleet
cd gitfleet
uv sync
```

Verify the CLI entrypoint:

```bash
uv run gitfleet --help
```

## Configuration

Generate a starter `.local/gitfleet.toml` with `gitfleet init` (interactive in a TTY or non-interactive with flags), or copy `config.example.toml`:

```bash
uv run gitfleet init
# Or non-interactive one-liner:
uv run gitfleet init --provider github --owner octocat
```

`gitfleet init` intentionally ignores `GITFLEET_*` environment variables (except `GITFLEET_DEBUG`) so existing shell defaults never overwrite or redirect newly initialized configurations.

When `-c`/`--config` and `GITFLEET_CONFIG` are not set, `gitfleet` searches the current working directory in priority order:

1. `.local/gitfleet.toml`
2. `.local/config.toml`
3. `gitfleet.local.toml`
4. `config.local.toml`
5. `gitfleet.toml`
6. `config.toml`

Runtime settings resolve with precedence **`CLI > ENV > TOML > Defaults`**. Supported environment overrides: `GITFLEET_CONFIG`, `GITFLEET_TARGET_ROOT`, `GITFLEET_REGISTRY_DIR`, `GITFLEET_GIT_TIMEOUT`, `GITFLEET_WORKERS`, `GITFLEET_MAX_RETRIES`, `GITFLEET_RETRY_BACKOFF`, `GITFLEET_HOST`, `GITFLEET_VERBOSE`, `GITFLEET_DEBUG`, `GITFLEET_INCLUDE_ARCHIVED`, `GITFLEET_INCLUDE_FORKS`, and `GITFLEET_LOG_FILE`.

Example `config.toml`:

```toml
target_root = "./repos"
registry_dir = "./registry"
git_timeout = 900
workers = 4
max_retries = 3
retry_backoff = 1.0
log_file = "./logs/gitfleet.log"

[[hosts]]
host = "github.com"
provider = "github"
transport = "ssh"
token_env = "GITHUB_TOKEN"
api_url = "https://api.github.com"
include_archived = false
include_forks = false
# pinned_only = true  # set to true to skip host-wide enumeration and sync only [[repos]]

[[repos]]
host = "github.com"
full_name = "octocat/Hello-World"
policy = "sync"

[hooks]
post_host = ["python", "scripts/on_host_done.py"]
post_sync = ["python", "scripts/on_sync_done.py"]
timeout = 300
fail_on_error = false
```

Individual external repositories declared under `[[repos]]` are fetched by `full_name` through the matching `[[hosts]]` provider and merged into `<registry_dir>/<host>.json` alongside host-wide repositories. Set `pinned_only = true` on a host entry when you only want to harvest its `[[repos]]` entries without enumerating an entire account or organization.

Export the personal access token matching each configured `token_env` (`GITHUB_TOKEN`, `GITLAB_TOKEN`, `GITEA_TOKEN`, or `FORGEJO_TOKEN`) before syncing private repositories or authenticated user endpoints:

```bash
# Linux
export GITHUB_TOKEN="ghp_your_token_here"
export GITLAB_TOKEN="glpat-your_token_here"

# Windows PowerShell
$env:GITHUB_TOKEN = "ghp_your_token_here"
$env:GITLAB_TOKEN = "glpat-your_token_here"
```

If `owner` is set on a host entry, public repositories for that user, organization, or GitLab group/subgroup (`group/subgroup`) can also be harvested without a token.

Standard network, TLS, SSH, and terminal environment variables are also honored:

- **TLS trust store**: `SSL_CERT_FILE` and `SSL_CERT_DIR` (validated by `gitfleet doctor` and used by Python's `ssl` / `urllib` client).
- **HTTP/HTTPS proxies**: `HTTPS_PROXY`, `HTTP_PROXY`, `ALL_PROXY`, and `NO_PROXY` (used by provider API requests and inherited by `git`).
- **SSH & non-interactive Git**: `GIT_SSH_COMMAND` is honored by both `gitfleet doctor` and `gitfleet sync`. When unset, `gitfleet sync` defaults to `GIT_SSH_COMMAND="ssh -o BatchMode=yes"`, `GIT_TERMINAL_PROMPT=0`, `GCM_INTERACTIVE=never`, `GIT_HTTP_LOW_SPEED_LIMIT=1000`, and `GIT_HTTP_LOW_SPEED_TIME=60` so unattended runs never hang on prompts or stalled transfers.
- **Terminal colors**: `NO_COLOR=1` or `TERM=dumb` disables ANSI escape sequences.

See `.envrc.example` for a ready-to-copy shell environment template.

## CLI Usage

Both `gitfleet` and the short `gf` alias are installed as entrypoints. Shared options `-c`/`--config <path>`, `-v`/`--verbose`, `--debug`, `--host <host>`, and `--log-file <path>` can be placed either before or after any subcommand (`init`, `doctor`, `sync`, `list`, `policy`, `status`). Passing `--debug` (or setting `GITFLEET_DEBUG=1`) prints full Python tracebacks to `stderr` and writes debug diagnostics to the log file; when `--log-file` or `GITFLEET_LOG_FILE` is set, early configuration and lock errors are also recorded in that log file.

### Initialize configuration

Create a validated starter TOML configuration file (default `.local/gitfleet.toml`):

```bash
uv run gitfleet init
uv run gitfleet init --provider gitlab --host example.com --transport https --owner my-group
uv run gitfleet init -I --force --json
```

Key options for `init`:

- `[path]` or `-c`/`--config <path>`: target configuration path (default: `.local/gitfleet.toml`; mutually exclusive)
- `-I` / `--no-interactive`: disable interactive prompts and use defaults for omitted options
- `-f` / `--force`: overwrite an existing configuration file
- `--provider <name>`: `github` (default), `gitlab`, `gitea`, or `forgejo`
- `--host <domain>`: Git host domain (automatically derives self-hosted `api_url` when customized)
- `--transport <proto>`: `ssh` (default) or `https`
- `--owner <name>`: restrict harvesting to a user, organization, or group
- `--token-env <var>` / `--api-url <url>`: override default token variable or API endpoint
- `--target-root <dir>` / `--registry-dir <dir>`: set repository clone root and JSON registry directory
- `--include-archived` / `--include-forks`: include archived or forked repositories
- `--json`: emit a machine-readable JSON summary to `stdout`

### Diagnose environment and hosts

Validate Python/Git versions, configuration, directory write permissions, lockfile status, TLS trust store (`SSL_CERT_FILE` / `SSL_CERT_DIR`), proxy environment variables, API token authentication, and SSH access:

```bash
uv run gitfleet doctor
uv run gitfleet doctor --offline
uv run gitfleet doctor --host github.com --strict --json
```

Useful flags for `doctor`:

- `--host <host>`: limit host diagnostics to a single configured host
- `--offline`: skip remote API and SSH network probes; check local environment only
- `--strict`: treat warnings (`[WARN]`) as failures (returns exit code `1`)
- `--json`: emit a machine-readable JSON diagnostic report to `stdout`

### Synchronize repositories

Fetch metadata from configured hosts, update the per-host JSON registries, and clone/update repositories:

```bash
uv run gitfleet sync
```

Useful flags for `sync`:

- `--config <path>`: path to configuration file (overrides `GITFLEET_CONFIG` and auto-discovery)
- `--host <host>`: limit sync to a single configured host
- `--repo <target>`: synchronize a single repository by `full_name`, `remote_id`, or `local_path`
- `--workers <n>`: number of parallel git workers
- `--timeout <seconds>`: per-command git timeout in seconds (`0` disables hard timeout)
- `--max-retries <n>`: maximum HTTP retry attempts on transient errors (`0` disables retries, default `3`)
- `--retry-backoff <seconds>`: base exponential backoff delay in seconds for HTTP retries (default `1.0`)
- `--metadata-only`: refresh registries without cloning or updating repositories
- `--dry-run`: preview actions without executing `git` commands or lifecycle hooks
- `--no-hooks`: skip configured `[hooks]` (`post_host` and `post_sync`) for the current run
- `--include-archived` / `--include-forks`: override host-level filters for the current run
- `-v` / `--verbose`: print detailed per-repository progress (including `up_to_date` and skipped entries)
- `-q` / `--quiet`: suppress informational `stdout` output; emit errors to `stderr` only (mutually exclusive with `-v`/`--verbose` and `--json`)
- `--json`: emit a machine-readable JSON summary object to `stdout` instead of human progress lines

### List tracked repositories

Inspect repositories stored in the local registry (`--format` supports `table`, `json`, `paths`, and `names`; `--json` is a shorthand for `--format json`):

```bash
uv run gitfleet list
uv run gitfleet list --visibility private --policy sync
uv run gitfleet list --status error --archived --json
uv run gitfleet list --format names
uv run gitfleet list --policy sync --format paths | fzf
```

### Set repository sync policy

Change how a specific repository is handled (`sync`, `mirror`, or `ignore`):

```bash
uv run gitfleet policy owner/repo ignore
uv run gitfleet policy --host github.com owner/repo mirror
```

### View registry status summary

Display aggregated counts per host (`TOTAL`, `SYNC`, `MIRROR`, `IGNORE`, `ARCHIVED`, `REMOVED`, `PENDING`, `ERRORS`) as a table or `--json`:

```bash
uv run gitfleet status
uv run gitfleet status --json
```

Status labels in `sync` progress output and `list` tables are highlighted with ANSI colors when `stdout`/`stderr` is attached to a TTY. Set `NO_COLOR=1` (or `TERM=dumb`) to disable color sequences.

### Exit Codes

`gitfleet` returns deterministic exit codes (`gitfleet.cli.ExitCode`) for scripting, cron jobs, and CI pipelines:

| Code | Name | Meaning |
| ---- | ---- | ------- |
| `0` | `OK` | Operation completed without errors |
| `1` | `SYNC_ERROR` | Runtime, provider, git, hook, or repository lookup error |
| `2` | `USAGE_OR_CONFIG_ERROR` | Invalid CLI flags, configuration error, or unknown `--host` |
| `3` | `LOCKED` | Another `gitfleet` process already holds `gitfleet.lock` |
| `130` | `INTERRUPTED` | Interrupted by user (`KeyboardInterrupt` / `SIGINT`) |

## Lifecycle Hooks

Configure external commands and in-process Python hook plugins under `[hooks]` in TOML:

- `post_host`: external command array (`shell=False`) executed after `registry/<host>.json` is saved for a host.
- `post_sync`: external command array (`shell=False`) executed once at the end of `gitfleet sync` after releasing the process lock.
- `plugins`: list of local Python scripts (`"scripts/custom_hook.py"`) or import callables (`"my_pkg.hooks:on_hook"`, optionally prefixed as `"name=..."`) receiving a `gitfleet.hooks.HookContext` instance.
- `order`: optional list of plugin names and/or `"post_host"` / `"post_sync"` specifying explicit execution order; unlisted active hooks run afterward.
- `disabled`: list of plugin names (including installed entry-point plugins) or `"post_host"` / `"post_sync"` to skip.
- `timeout`: per-command timeout in seconds (default `300`, `0` disables timeout).
- `fail_on_error`: when `true`, a hook or plugin failure sets the `gitfleet sync` exit code to `1` (default `false`).

Installed Python packages can also register entry points under group `"gitfleet.hooks"` (for example `my-plugin = "my_pkg.hooks:on_hook"`). Local scripts must define `on_hook(ctx)`, `handle_hook(ctx)`, or `hook(ctx)` (callable or `HookPlugin` object).

Python hook plugins are invoked for every lifecycle event (`post_host` after each host registry save, and `post_sync` once at the end of `gitfleet sync`). Inspect `ctx.event` inside your handler to filter specific events:

```python
from gitfleet.hooks import HookContext


def on_hook(ctx: HookContext) -> None:
    if ctx.event == "post_host" and ctx.registry_file is not None:
        print(f"Updated registry for {ctx.host}: {ctx.registry_file}")
```

External hook processes run with their working directory set to the config base directory (`config.parent`, or `config.parent.parent` when using `.local/gitfleet.toml`) and receive runtime metadata via environment variables:

- Common: `GITFLEET_HOOK_EVENT` (`post_host` or `post_sync`), `GITFLEET_TARGET_ROOT`, `GITFLEET_REGISTRY_DIR`, `GITFLEET_CONFIG_PATH`, `GITFLEET_METADATA_ONLY`, `GITFLEET_HOOK_CHANGED_REPOS`, `GITFLEET_HOOK_HAS_ERRORS`
- `post_host` only: `GITFLEET_HOOK_HOST`, `GITFLEET_HOOK_PROVIDER`, `GITFLEET_HOOK_REGISTRY_FILE`
- `post_sync` only: `GITFLEET_HOOK_HOSTS` (comma-separated), `GITFLEET_HOOK_EXIT_CODE`

## Registry Schema & Consumer Contract

Each host state file at `<registry_dir>/<host>.json` follows `schema_version = 1`:

```json
{
  "schema_version": 1,
  "host": "github.com",
  "provider": "github",
  "updated_at": "2026-12-24T12:00:00Z",
  "repositories": {
    "123456": {
      "remote_id": "123456",
      "name": "repo",
      "full_name": "owner/repo",
      "clone_url_ssh": "git@github.com:owner/repo.git",
      "clone_url_https": "https://github.com/owner/repo.git",
      "private": false,
      "archived": false,
      "fork": false,
      "disabled": false,
      "default_branch": "main",
      "topics": [],
      "pushed_at": "2026-12-24T11:30:00Z",
      "local_path": "github.com/owner/repo",
      "sync_policy": "sync",
      "last_synced_at": "2026-12-24T12:00:00Z",
      "last_sync_status": "up_to_date",
      "removed_upstream": false
    }
  }
}
```

Contract guarantees for external consumers (backup scripts, indexers, dashboards):

- **Single-writer / multi-reader**: only `gitfleet` writes `<host>.json` (under `gitfleet.lock` via atomic `os.replace`). External tools must treat `<host>.json` as read-only.
- **Sidecar files**: external consumers should store their own state in separate sidecar files (for example `<registry_dir>/<host>.s3.json`); `gitfleet list` and `gitfleet status` automatically ignore non-registry sidecar JSON files.
- **Compatibility**: adding optional fields to repository records preserves `schema_version = 1`; removing, renaming, or changing field types increments `schema_version`.

## Development

Common tasks are wrapped in the `Makefile`:

```bash
make ok          # Run full quality gate (lint, format check, and unit tests)
make check       # Run ruff linter and formatter check
make test        # Run unit test suite
make doctor      # Run offline environment and configuration diagnostics
make build       # Build sdist and wheel packages into dist/
```

## Project Layout

```text
gitfleet/
|-- config.example.toml
|-- LICENSE
|-- Makefile
|-- pyproject.toml
|-- src/
|   `-- gitfleet/
|       |-- __init__.py
|       |-- _ansi.py
|       |-- cli.py
|       |-- config.py
|       |-- doctor.py
|       |-- hooks.py
|       |-- lock.py
|       |-- log.py
|       |-- models.py
|       |-- registry.py
|       |-- sync.py
|       `-- providers/
|           |-- __init__.py
|           |-- _http.py
|           |-- base.py
|           |-- gitea.py
|           |-- github.py
|           `-- gitlab.py
`-- tests/
    |-- test_cli.py
    |-- test_config.py
    |-- test_doctor.py
    |-- test_gitea.py
    |-- test_github.py
    |-- test_gitlab.py
    |-- test_hooks.py
    |-- test_http_retry.py
    |-- test_lock.py
    |-- test_log.py
    |-- test_registry.py
    `-- test_sync.py
```

## License

MIT
