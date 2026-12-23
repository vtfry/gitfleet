.DEFAULT_GOAL := help

-include .local/local.mk

UV ?= uv
PY := $(UV) run python
RUFF := $(UV) run ruff

define STEP
@$(PY) -c 'import sys; \
c = "\033[1;36m" if sys.stdout.isatty() else ""; \
r = "\033[0m" if c else ""; \
print(f"{c}==> [{sys.argv[1]}]{r} {sys.argv[2]}")'
endef

.PHONY: help
help: ## Show targets (+: included)
	@$(PY) -c 'import pathlib, re, sys; \
	tty = sys.stdout.isatty(); \
	c_tgt = "\033[1;32m" if tty else ""; \
	c_loc = "\033[33m" if tty else ""; \
	rst = "\033[0m" if tty else ""; \
	pat = re.compile(r"^([a-zA-Z0-9_-]+):.*?## (.*)$$$$"); \
	[print(f"{mark} {c_tgt}{m.group(1):<15}{rst} {m.group(2)}") \
	for f in sys.argv[1:] if pathlib.Path(f).is_file() \
	for l in pathlib.Path(f).read_text(encoding="utf-8").splitlines() \
	if (m := pat.match(l)) \
	for mark in [f"{c_loc}+{rst}" if f != sys.argv[1] else " "]]' $(MAKEFILE_LIST)

.PHONY: sync
sync: ## Install or update .venv dependencies from uv.lock
	$(STEP) "SYNC" "Syncing environment via uv"
	$(UV) sync

.PHONY: fmt
fmt: ## Auto-fix lint issues and format code with ruff
	$(STEP) "FMT" "Formatting and fixing code with ruff"
	@$(RUFF) check --fix .
	@$(RUFF) format .

.PHONY: lint
lint: ## Run ruff static analysis
	$(STEP) "LINT" "Running ruff check"
	@$(RUFF) check .

.PHONY: local-checks
local-checks:: ## Hook for optional machine-local checks in .local/local.mk
	@true

.PHONY: check
check: lint local-checks ## Run full quality gate
	$(STEP) "FORMAT" "Verifying ruff code formatting"
	$(RUFF) format --check .

.PHONY: test
test: ## Run unit test suite
	$(STEP) "TEST" "Running unittest suite"
	$(PY) -m unittest discover -s tests -v

.PHONY: ok
ok: check test ## Run full check and test pipeline
	$(STEP) "OK" "All checks and tests passed"

.PHONY: run
run: ## Smoke-test CLI entrypoint (--help)
	$(STEP) "RUN" "Running gitfleet CLI smoke test"
	$(UV) run gitfleet --help

.PHONY: status
status: ## Display summary across local gitfleet registries
	$(STEP) "STATUS" "Reading local gitfleet registries"
	$(UV) run gitfleet status

.PHONY: clean
clean: ## Remove Python and ruff cache artifacts
	$(STEP) "CLEAN" "Removing cache and build artifacts"
	@$(PY) -c 'import pathlib, shutil; \
    [shutil.rmtree(p, ignore_errors=True) \
    for pat in ("__pycache__", ".ruff_cache", ".pytest_cache", "*.egg-info") \
    for p in pathlib.Path(".").rglob(pat) \
    if ".venv" not in p.parts]'
