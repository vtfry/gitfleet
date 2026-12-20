-include .local/local.mk

.DEFAULT_GOAL := help

UV ?= uv
PY := $(UV) run python
RUFF := $(UV) run ruff

.PHONY: help
help: ## Show available targets
	@$(PY) -c 'import re, sys; \
    lines = open(sys.argv[1], encoding="utf-8").readlines(); \
    [print(f"  {m.group(1):<14} {m.group(2)}") for l in lines \
    if (m := re.match(r"^([a-zA-Z0-9_-]+):.*?## (.*)$$", l))]' $(MAKEFILE_LIST)

.PHONY: sync
sync: ## Install or update .venv dependencies from uv.lock
	$(UV) sync

.PHONY: lint
lint: ## Run ruff static analysis
	$(RUFF) check .

.PHONY: fmt
fmt: ## Auto-fix lint issues and format code with ruff
	$(RUFF) check --fix .
	$(RUFF) format .

.PHONY: local-checks
local-checks:: ## Hook for optional machine-local checks in .local/local.mk
	@true

.PHONY: check
check: lint local-checks ## Run full quality gate
	$(RUFF) format --check .

.PHONY: test
test: ## Run unit test suite
	$(PY) -m unittest discover -s tests -v

.PHONY: clean
clean: ## Remove Python and ruff cache artifacts
	@$(PY) -c 'import pathlib, shutil; \
    [shutil.rmtree(p, ignore_errors=True) \
    for pat in ("__pycache__", ".ruff_cache", ".pytest_cache", "*.egg-info") \
    for p in pathlib.Path(".").rglob(pat) \
    if ".venv" not in p.parts]'

.PHONY: run
run: ## Smoke-test CLI entrypoint (--help)
	$(UV) run gitfleet --help

.PHONY: status
status: ## Display summary across local gitfleet registries
	$(UV) run gitfleet status
