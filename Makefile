# arshin-match - developer tasks.
#
#   make install   first-time setup (.venv with runtime and dev dependencies)
#   make check     format check, lint and tests - the only gate (no CI/CD)
#   make test      run the pytest suite (integration tests are marked)
#
# Run `make help` for the full list.

SHELL := /bin/bash
.DEFAULT_GOAL := help
MAKEFLAGS += --no-print-directory

VENV := .venv
UV   := uv

# Overridable via .env (see .env.example) or on the command line.
-include .env

# Each target declares its own .PHONY right above the recipe, so adding a
# target cannot leave a stale list behind. File targets ($(VENV), .env)
# are deliberately absent - they really are files on disk.

# ---------------------------------------------------------------------------
# Help
# ---------------------------------------------------------------------------
.PHONY: help
help: ## Show this help
	@echo "Targets:"
	@grep --no-filename --color=never -E '^[a-zA-Z0-9_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| sort \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-24s\033[0m %s\n", $$1, $$2}'
	@echo ""
	@echo "Variables: VENV=$(VENV)"

# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------
.PHONY: install
install: $(VENV) ## Create .venv and install runtime and dev dependencies
	@test -f .env || cp .env.example .env

# Re-sync whenever the dependency declaration or the lockfile changes.
$(VENV): pyproject.toml uv.lock
	$(UV) sync --group dev
	@touch $(VENV)

# .env is user-owned and must never be overwritten: `-include .env` above
# makes make regenerate any included file that has a rule, so a
# `.env: .env.example` rule would `cp` over the user's live file whenever
# .env.example is newer.  Seeding happens in `install` only when absent.

# ---------------------------------------------------------------------------
# Install System dependencies
#
# Drop a requirements.apt.txt / requirements.dnf.txt next to the Makefile
# (one package per line, '#' comments allowed) and the matching target
# installs them.
# ---------------------------------------------------------------------------
APT_LIST := $(shell [ -f requirements.apt.txt ] \
	&& sed '/^[[:blank:]]*\#/d;s/\#.*//' requirements.apt.txt | xargs -r echo)
DNF_LIST := $(shell [ -f requirements.dnf.txt ] \
	&& sed '/^[[:blank:]]*\#/d;s/\#.*//' requirements.dnf.txt | xargs -r echo)

.PHONY: install-system-apt
install-system-apt: ## Install system dependencies from requirements.apt.txt
ifneq ($(APT_LIST),)
	@export DEBIAN_FRONTEND="noninteractive"; \
	apt-get install -y --quiet --no-install-recommends $(APT_LIST)
else
	@echo "ERROR: file requirements.apt.txt not found or empty, nothing to install..."
endif

.PHONY: install-system-dnf
install-system-dnf: ## Install system dependencies from requirements.dnf.txt
ifneq ($(DNF_LIST),)
	@dnf -y install $(DNF_LIST)
else
	@echo "ERROR: file requirements.dnf.txt not found or empty, nothing to install..."
endif

# ---------------------------------------------------------------------------
# Linting and formatting
# ---------------------------------------------------------------------------
.PHONY: lint
lint: install ## Lint with ruff
	$(UV) run --no-sync ruff check .

.PHONY: format
format: install ## Auto-format with ruff (and fix what can be fixed)
	$(UV) run --no-sync ruff format . && $(UV) run --no-sync ruff check --fix .

.PHONY: format-check
format-check: install ## Fail if anything is unformatted
	$(UV) run --no-sync ruff format --check .

# ---------------------------------------------------------------------------
# Tests
#
# The only gate is `make check` (see AGENTS.md); integration tests carry the
# `internet` (network + RF proxy) and `db` (running ClickHouse) markers and
# are run manually with the test-db / test-internet targets.
# ---------------------------------------------------------------------------
.PHONY: check
check: format-check lint test ## The full local gate (no CI/CD by design)

.PHONY: test
test: install ## Run the pytest suite (skips internet/db-marked tests)
	$(UV) run --no-sync pytest -q -m "not internet and not db"

.PHONY: test-db
test-db: install ## Run the ClickHouse integration tests (needs a running DB)
	$(UV) run --no-sync pytest -q -m db

.PHONY: test-internet
test-internet: install ## Run the tests that need network and an RF proxy
	$(UV) run --no-sync pytest -q -m internet

.PHONY: coverage
coverage: install ## Run the tests with a coverage report
	$(UV) run --no-sync pytest --cov --cov-report=term-missing

# ---------------------------------------------------------------------------
# Maintenance
# ---------------------------------------------------------------------------
.PHONY: clean
clean: ## Remove build artefacts and caches
	rm -rf tests/.pytest_cache tests/.ruff_cache tests/.coverage \
	       .pytest_cache .ruff_cache
	find . -name .venv -prune -o -type d -name __pycache__ -prune -exec rm -rf {} +

.PHONY: distclean
distclean: clean ## Also remove .venv
	rm -rf $(VENV)

.PHONY: outdated
outdated: ## Report dependencies with newer releases available
	-$(UV) tree --outdated --depth 1

.PHONY: update
update: ## Update dependencies within their current allowed ranges
	$(UV) sync --group dev --upgrade --link-mode=copy

# ---------------------------------------------------------------------------
# Optional add-on makefiles
#
# Stack-specific targets (Makefile.docker.mk, ...) dropped in beside this
# file are picked up automatically and show up in `make help`.
# Makefile.local.mk is excluded here and included last, so untracked personal
# overrides always win.
# ---------------------------------------------------------------------------
EXTRA_MAKEFILES := $(filter-out Makefile.local.mk,$(wildcard Makefile.*.mk))
ifneq ($(EXTRA_MAKEFILES),)
    $(foreach mkfile,$(EXTRA_MAKEFILES),$(eval include $(mkfile)))
endif

-include Makefile.local.mk
