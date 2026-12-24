# gitfleet

Cross-platform (Windows and Linux) CLI utility for harvesting repository metadata from Git hosting services and synchronizing local clones with an atomic per-host JSON state registry.

## Features

- **Zero runtime dependencies**: built exclusively on the Python 3.13+ standard library (`urllib.request`, `json`, `tomllib`, `subprocess`, `concurrent.futures`).
- **Atomic per-host registry & process lock**: tracks repositories by immutable `remote_id` in `registry/<host>.json` (preserving local paths and policies across renames, flagging `removed_upstream`) and guards concurrent runs via a non-blocking `gitfleet.lock`.
- **Fault-isolated multi-host sync**: continues syncing healthy hosts when an individual host fails, reporting a consolidated failure summary and non-zero exit code.
- **Structured rotating file logs**: optional UTC ISO-8601 file logging (`RotatingFileHandler`) via `log_file`, `GITFLEET_LOG_FILE`, or `--log-file` for unattended cron, systemd, and Task Scheduler runs.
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

Copy `config.example.toml` to `.local/gitfleet.toml` (or `config.toml`) and adjust paths and host entries:

```bash
cp config.example.toml config.toml
```

When `-c`/`--config` and `GITFLEET_CONFIG` are not set, `gitfleet` searches the current working directory in priority order:

1. `.local/gitfleet.toml`
2. `.local/config.toml`
3. `gitfleet.local.toml`
4. `config.local.toml`
5. `gitfleet.toml`
6. `config.toml`

Runtime settings resolve with precedence **`CLI > ENV > TOML > Defaults`**. Supported environment overrides: `GITFLEET_CONFIG`, `GITFLEET_TARGET_ROOT`, `GITFLEET_REGISTRY_DIR`, `GITFLEET_GIT_TIMEOUT`, `GITFLEET_WORKERS`, `GITFLEET_HOST`, `GITFLEET_VERBOSE`, `GITFLEET_INCLUDE_ARCHIVED`, `GITFLEET_INCLUDE_FORKS`, and `GITFLEET_LOG_FILE`.

Example `config.toml`:

```toml
target_root = "./repos"
registry_dir = "./registry"
git_timeout = 900
workers = 4

[[hosts]]
host = "github.com"
provider = "github"
transport = "ssh"
token_env = "GITHUB_TOKEN"
api_url = "https://api.github.com"
include_archived = false
include_forks = false
```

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

## CLI Usage

Both `gitfleet` and the short `gf` alias are installed as entrypoints. Shared options `-c`/`--config <path>`, `-v`/`--verbose`, `--host <host>`, and `--log-file <path>` can be placed either before or after any subcommand (`sync`, `list`, `policy`, `status`).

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
- `--metadata-only`: refresh registries without cloning or updating repositories
- `--dry-run`: preview actions without executing `git` commands
- `--include-archived` / `--include-forks`: override host-level filters for the current run
- `--verbose`: print detailed per-repository progress

### List tracked repositories

Inspect repositories stored in the local registry:

```bash
uv run gitfleet list
uv run gitfleet list --visibility private --policy sync
uv run gitfleet list --status error --format json
uv run gitfleet list --archived yes --format json
```

### Set repository sync policy

Change how a specific repository is handled (`sync`, `mirror`, or `ignore`):

```bash
uv run gitfleet policy owner/repo ignore
uv run gitfleet policy --host github.com owner/repo mirror
```

### View registry status summary

Display aggregated counts per host (`TOTAL`, `SYNC`, `MIRROR`, `IGNORE`, `ARCHIVED`, `REMOVED`, `PENDING`, `ERRORS`):

```bash
uv run gitfleet status
```

## Development

Common tasks are wrapped in the `Makefile`:

```bash
make check       # Run ruff linter, formatter check, and ASCII check
make test        # Run unit test suite
make fmt         # Format code with ruff
make status      # Show local registry summary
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
|       |-- cli.py
|       |-- config.py
|       |-- lock.py
|       |-- log.py
|       |-- models.py
|       |-- registry.py
|       |-- sync.py
|       `-- providers/
|           |-- __init__.py
|           |-- base.py
|           |-- gitea.py
|           |-- github.py
|           `-- gitlab.py
`-- tests/
    |-- test_cli.py
    |-- test_config.py
    |-- test_gitea.py
    |-- test_github.py
    |-- test_gitlab.py
    |-- test_lock.py
    |-- test_log.py
    |-- test_registry.py
    `-- test_sync.py
```

## License

MIT
