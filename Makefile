.PHONY: all format format-check lint typecheck mda-typecheck mda-test robin-slack-test test tests prompt-budget integration_tests help run dev dev-mda mda-cli mda-cli-install dev-ui postgres migration tunnel web build-dashboard desktop install-desktop install-checkout swagger cli hooks

# Default target executed when no arguments are given to make.
all: help

######################
# DEVELOPMENT
######################

# Local PostgreSQL. An explicit POSTGRES_URI (shell environment, or the gitignored .env
# that langgraph dev loads) is left alone; without one, `dev` starts a postgres:16 container
# on loopback port 5433 with a named volume, so `docker rm` does not lose local data.
ifeq ($(origin POSTGRES_URI),undefined)
POSTGRES_URI := $(shell sh scripts/dotenv_value.sh .env POSTGRES_URI)
endif
dev: $(if $(POSTGRES_URI),,postgres)
	@if command -v lsof >/dev/null 2>&1 && lsof -nP -iTCP:2024 -sTCP:LISTEN >/dev/null 2>&1; then \
		echo 'Port 2024 is already in use (a stale container or another backend?):' >&2; \
		lsof -nP -iTCP:2024 -sTCP:LISTEN >&2; exit 1; fi
	uv run --extra dev langgraph dev --no-browser --port 2024 --n-jobs-per-worker 10

# `langsmith mda`, built from this checkout (../scripts/langsmith-mda): what every local
# mda command here runs. The runtime it compiles is the SDK mda/ installs editable.
# Relative to mda/, where the recipes run it, so a checkout path with spaces works.
LANGSMITH_MDA := ../../scripts/langsmith-mda

# The Managed Deep Agents runtime `make dev` sends every agent run to (mda/README.md).
dev-mda: export MDA_LANGGRAPH_API_VERSION = $(shell cat mda/langgraph-api-version 2>/dev/null)
dev-mda: export FF_TRANSCRIPT_API = true
dev-mda: export MDA_EXPERIMENTAL_FEATURES = media_offload
dev-mda:
	cd mda && uv run --locked $(LANGSMITH_MDA) dev --port 2025 --no-browser

# The Rust `mda` CLI, which CI still builds, tests and deploys with (ci_test_robin.yaml,
# robin_deploy_mda.yml); nothing local needs it. Built with cargo from this checkout's SDK (../sdks/managed-deepagents),
# the source mda/ installs editable, then copied to where its `mda` command runs it from
# (managed_deepagents/_binaries/mda, which the SDK gitignores). cargo rebuilds only what
# changed. The binary is replaced by renaming a fresh copy over it: overwriting it in
# place leaves macOS its old cached code signature, and the kernel kills the new build
# on launch (exit 137). `make mda-cli-install MDA_BIN=<path>` installs a binary built
# elsewhere instead.
MDA_SDK := ../sdks/managed-deepagents
MDA_BIN ?= $(MDA_SDK)/target/release/mda
mda-cli:
	cargo build --locked --release --manifest-path $(MDA_SDK)/Cargo.toml
	@$(MAKE) --no-print-directory mda-cli-install
mda-cli-install:
	@dest="$$(cd mda && uv run --locked python -c 'from managed_deepagents._cli import binary_path; print(binary_path())')" && \
		if ! cmp -s $(MDA_BIN) "$$dest"; then \
			mkdir -p "$$(dirname "$$dest")" && cp $(MDA_BIN) "$$dest.tmp" && mv -f "$$dest.tmp" "$$dest" && \
			echo "Installed the mda CLI at $$dest"; \
		fi

postgres:
	docker compose up -d --wait postgres

migration:
	uv run python scripts/new_migration.py "$(m)"

# UI development in one terminal: Vite, the backend fronting it, and MDA.
# http://localhost:2024 hot-reloads without a build or any cross-origin setup.
# Ctrl-C stops all three. Command-line variables reach every recipe.
dev-ui:
	$(MAKE) --no-print-directory -j3 web dev dev-mda DASHBOARD_DEV_SERVER_URL=http://localhost:3000 TURBO_UI=stream

web:
	pnpm run dev

# Public URL for GitHub and Slack webhooks and LangSmith's sandbox proxy callback while
# developing (docs/DEVELOPMENT.md, step 3). ngrok's free plan includes one static domain:
# NGROK_DOMAIN=<name>.ngrok-free.dev. A pasted https:// URL with a trailing slash also works.
# The policy file exposes only routes that check their own credentials; langgraph dev has no
# auth, so the rest of the API stays local. Another tunnel is fine only if it enforces the
# same allowlist (or a filtering proxy does).
tunnel:
	@test -n "$(NGROK_DOMAIN)" || { echo 'Set NGROK_DOMAIN=<your-domain>.ngrok-free.dev (claim it under Domains at https://dashboard.ngrok.com)' >&2; exit 1; }
	$(eval DOMAIN := $(shell DOMAIN="$(NGROK_DOMAIN)"; DOMAIN="$${DOMAIN#https://}"; DOMAIN="$${DOMAIN#http://}"; echo "$${DOMAIN%/}"))
	ngrok http 2024 --url https://$(DOMAIN) --traffic-policy-file examples/ngrok/webhooks-only.yml

# Build the dashboard into ui/.output/public; `make dev` then serves it at /.
# With a LangGraph http.mount_prefix, pass DASHBOARD_BASE_PATH=<prefix>/ so the
# build's asset URLs and router match where the server mounts it.
build-dashboard:
	pnpm install --frozen-lockfile --filter open-swe-dashboard...
	pnpm --filter open-swe-dashboard run build

run:
	uv run uvicorn openswe.webapp:app --reload --port 8000

swagger:
	uv run python -c 'import json; from pathlib import Path; from openswe.webapp import app; Path("swagger.json").write_text(json.dumps(app.openapi(), indent=2, sort_keys=True) + "\n", encoding="utf-8")'

desktop:
	pnpm run dev:desktop

install-desktop:
	@test -z "$$(git status --porcelain)" || { echo 'Commit or stash repository changes first.' >&2; exit 1; }
	@git switch main
	@git pull --ff-only origin main
	@./scripts/install_desktop.sh

install-checkout:
	@./scripts/install_desktop.sh

install:
	uv sync --extra dev

hooks:
	prek install

# Single-file `oswe` binary. Bun compiles its own runtime into the output,
# so the result runs on any machine without Node or Bun installed.
cli:
	@command -v bun >/dev/null 2>&1 || { echo 'bun is required: https://bun.com/docs/installation' >&2; exit 1; }
	pnpm install --frozen-lockfile --filter open-swe-cli --filter open-swe
	pnpm --filter open-swe-cli run build
	@echo "Built $(CURDIR)/cli/dist/oswe"

######################
# TESTING
######################

TEST_FILE ?= tests/
PYTEST_ARGS ?=

test tests:
	@if [ -d "$(TEST_FILE)" ] || [ -f "$(TEST_FILE)" ]; then \
		uv run pytest -vvv $(PYTEST_ARGS) $(TEST_FILE); \
	else \
		echo "Skipping tests: path not found: $(TEST_FILE)"; \
	fi

# Rewrites tests/agent/prompt_budget.json from the prompt as it is now; commit the diff.
prompt-budget:
	@if [ -z "$$TEST_ANALYTICS_POSTGRES_URI" ]; then \
		echo 'TEST_ANALYTICS_POSTGRES_URI is required (docs/DEVELOPMENT.md)' >&2; exit 1; fi
	UPDATE_PROMPT_BUDGET=1 uv run pytest -q tests/agent/test_prompt_budget.py

integration_tests:
	@if [ -d "tests/integration_tests/" ] || [ -f "tests/integration_tests/" ]; then \
		uv run pytest -vvv tests/integration_tests/; \
	else \
		echo "Skipping integration tests: path not found: tests/integration_tests/"; \
	fi

######################
# LINTING AND FORMATTING
######################

PYTHON_FILES=.

# These locks record ../sdks/managed-deepagents's pyproject.toml, dependency groups included,
# so an edit there fails this until they are relocked (CI runs it on SDK changes too).
lint:
	uv lock --check
	uv lock --project mda --check
	uv lock --project templates/robin-slack --check
	uv run ruff check $(PYTHON_FILES)
	uv run ruff format $(PYTHON_FILES) --diff

format:
	uv run ruff format $(PYTHON_FILES)
	uv run ruff check --fix $(PYTHON_FILES)

format-check:
	uv run ruff format $(PYTHON_FILES) --check

typecheck:
	uv run ty check openswe packages tests
	uv run ty check --python-version 3.8 openswe/sandbox_scripts/*.py mda/rt/sandbox_scripts/*.py

# mda/ is its own project: checked and tested against its own environment alone,
# so an import reaching for the backend (`openswe`) or a database driver fails here.
mda-typecheck:
	cd mda && uv sync --locked --group test && uv run --with ty==0.0.84 ty check --python .venv

mda-test:
	cd mda && uv run --locked --group test pytest $(PYTEST_ARGS)

# templates/robin-slack plays mda/'s graph from its own project, with no Robin backend.
robin-slack-test:
	cd templates/robin-slack && uv run --locked --group test pytest $(PYTEST_ARGS)

######################
# HELP
######################

help:
	@echo '----'
	@echo 'dev                          - run LangGraph dev server (starts the local PostgreSQL container unless POSTGRES_URI is set)'
	@echo 'dev-mda                      - Managed Deep Agents dev server on :2025, where every agent run goes'
	@echo 'mda-cli                      - build the mda CLI from ../sdks/managed-deepagents (needs cargo)'
	@echo 'dev-ui                       - Vite, LangGraph, and MDA in one terminal (UI hot reload on :2024)'
	@echo 'postgres                     - start the local PostgreSQL container on 127.0.0.1:5433'
	@echo 'migration m="..."            - create the next database migration'
	@echo 'web                          - run the dashboard web server'
	@echo 'tunnel                       - ngrok tunnel to :2024 on NGROK_DOMAIN, webhooks and sandbox callbacks only'
	@echo 'run                          - run the FastAPI app alone on :8000'
	@echo 'swagger                      - regenerate swagger.json from the backend routes'
	@echo 'desktop                      - run the Electron desktop app (backend must be running)'
	@echo 'install-desktop              - install or update Robin Desktop on macOS'
	@echo 'install-checkout             - install the current checkout of Robin Desktop on macOS'
	@echo 'install                      - install dependencies (incl. dev extras)'
	@echo 'cli                          - build the Robin CLI (robin; oswe alias) into cli/dist/'
	@echo 'hooks                        - install the prek pre-commit hook'
	@echo 'format                       - run code formatters'
	@echo 'lint                         - run linters'
	@echo 'typecheck                    - run ty on openswe/ and tests/'
	@echo 'mda-typecheck                - type-check mda/ against its own environment'
	@echo 'mda-test                     - run mda/ tests in its own environment'
	@echo 'test                         - run unit tests'
	@echo 'prompt-budget                - rewrite the prompt budget file from the current prompt'
	@echo 'integration_tests            - run integration tests'
	@echo '----'
