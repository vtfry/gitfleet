.DEFAULT_GOAL := help

-include .local/local.mk

UV ?= uv
PY := $(UV) run python
RUFF := $(UV) run ruff

define STEP
@$(PY) -c 'import sys; \
c = "\033[1;36m" if sys.stdout.isatty() else ""; \
r = "\033[0m" if c else ""; \
print(f"\n{c}{sys.argv[1]}:{r} {sys.argv[2]}")'
endef

.PHONY: help
help: ## Show targets (+: included)
	@$(PY) -c 'import pathlib, re, sys; \
	tty = sys.stdout.isatty(); \
	c_tgt = "\033[1;32m" if tty else ""; \
	c_loc = "\033[33m" if tty else ""; \
	rst = "\033[0m" if tty else ""; \
	pat = re.compile(r"^([a-zA-Z0-9_-]+):.*?## (.*)$$"); \
	[print(f"{mark} {c_tgt}{m.group(1):<15}{rst} {m.group(2)}") \
	for f in sys.argv[1:] if pathlib.Path(f).is_file() \
	for l in pathlib.Path(f).read_text(encoding="utf-8").splitlines() \
	if (m := pat.match(l)) \
	for mark in [f"{c_loc}+{rst}" if f != sys.argv[1] else " "]]' $(MAKEFILE_LIST)

.PHONY: sync
sync: ## Install or update .venv dependencies from uv.lock
	$(STEP) "SYNC" "Syncing environment via uv"
	$(UV) sync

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

.PHONY: doctor
doctor: ## Run offline environment and configuration diagnostics
	$(STEP) "DOCTOR" "Running offline gitfleet diagnostics"
	$(UV) run gitfleet doctor --offline

.PHONY: status
status: ## Display summary across local gitfleet registries
	$(STEP) "STATUS" "Reading local gitfleet registries"
	$(UV) run gitfleet status

.PHONY: build
build: ## Build sdist and wheel packages into dist/
	$(STEP) "BUILD" "Building distribution artifacts"
	$(UV) build

.PHONY: assert-git-clean
assert-git-clean:
	$(STEP) "RELEASE" "Verifying clean git working tree"
	@$(PY) -c 'import subprocess, sys; \
	out = subprocess.check_output(["git", "status", "--porcelain"], text=True).rstrip(); \
	ok = "\033[1;32m[OK]\033[0m" if sys.stdout.isatty() else "[OK]"; \
	fail = "\033[1;31m[FAIL]\033[0m" if sys.stderr.isatty() else "[FAIL]"; \
	print(f"{fail} Uncommitted changes present:\n{out}", file=sys.stderr) \
	if out else print(f"{ok} Git working tree is clean."); \
	sys.exit(1 if out else 0)'

.PHONY: release-check
release-check: assert-git-clean ok build ## Verify clean tree, run quality gate, and build packages

.PHONY: tag-%
tag-%: release-check ## Create signed release tag vX.Y.Z (usage: make tag-6.6.6 [MSG="..."])
	@$(PY) -c 'import re, subprocess, sys, tomllib; \
	ver = sys.argv[1]; \
	msg = sys.argv[2].strip() or f"Release v{ver}"; \
	assert re.fullmatch(r"\d+\.\d+\.\d+", ver), f"Invalid version {ver!r} (expected X.Y.Z)"; \
	pkg_ver = tomllib.load(open("pyproject.toml", "rb"))["project"]["version"]; \
	assert pkg_ver == ver, f"pyproject.toml version is {pkg_ver!r}, expected {ver!r}"; \
	subprocess.run(["git", "tag", "-s", f"v{ver}", "-m", f"Release v{ver}: {msg}" \
	if not msg.startswith("Release ") else msg], check=True)' "$*" "$(MSG)"

.PHONY: clean
clean: ## Remove Python, ruff, and build artifacts
	$(STEP) "CLEAN" "Removing cache and build artifacts"
	@$(PY) -c 'import pathlib, shutil; \
	shutil.rmtree("dist", ignore_errors=True); \
	[shutil.rmtree(p, ignore_errors=True) \
	for pat in ("__pycache__", ".ruff_cache", ".pytest_cache", "*.egg-info") \
	for p in pathlib.Path(".").rglob(pat) \
	if ".venv" not in p.parts]'
