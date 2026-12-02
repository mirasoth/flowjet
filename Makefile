# Makefile for flowjet (FlowJet) — unified agent CLI + server
# A stale VIRTUAL_ENV (e.g. from another checkout) makes `uv run` warn and
# ignore it; clear it so uv consistently uses this project's .venv.
UV_RUN ?= env -u VIRTUAL_ENV uv run
UV_INDEX_URL ?= https://pypi.org/simple
HOST ?= 0.0.0.0
PORT ?= 8618
export UV_INDEX_URL

HELM_CHART ?= deploy/helm/flowjet
HELM_RELEASE ?= flowjet
HELM_NAMESPACE ?= flowjet
HELM_SECRETS ?= $(HELM_CHART)/values-secrets.yaml
HELM_NANO_CONFIG ?= deploy/nano.yml
HELM_CONFIG := --set-file flowjet.config.nanoYml=$(HELM_NANO_CONFIG)
HELM_SECRET_VALUES := $(if $(wildcard $(HELM_SECRETS)),-f $(HELM_SECRETS))

.PHONY: sync sync-dev format format-check lint lint-fix autofix typecheck check \
	test test-unit test-integration test-server test-http test-acp test-coverage \
	run serve examples examples-sdk examples-modes examples-http examples-acp examples-e2e \
	build publish clean help \
	helm-lint helm-template helm-up helm-down

help:
	@echo "flowjet (FlowJet / fj) — agent CLI + server"
	@echo ""
	@echo "Setup:"
	@echo "  make sync            - Sync dependencies (server extras)"
	@echo "  make sync-dev        - Sync with dev + server extras"
	@echo ""
	@echo "Code quality:"
	@echo "  make format          - Format with ruff"
	@echo "  make format-check    - Check formatting (CI)"
	@echo "  make lint            - Lint with ruff"
	@echo "  make lint-fix        - Auto-fix lint issues"
	@echo "  make typecheck       - Type-check with mypy"
	@echo "  make check           - format-check + lint + typecheck (read-only gate)"
	@echo "  make autofix         - format + lint-fix (auto-fix what is mechanical)"
	@echo ""
	@echo "Testing:"
	@echo "  make test            - Run unit + integration + server tests"
	@echo "  make test-unit       - Run unit tests"
	@echo "  make test-integration - Run integration tests"
	@echo "  make test-server     - Run server + HTTP + ACP tests"
	@echo "  make test-http       - Run HTTP integration tests"
	@echo "  make test-acp        - Run ACP integration tests"
	@echo "  make test-coverage   - Tests with coverage report"
	@echo ""
	@echo "Server:"
	@echo "  make run             - Start the server (HOST=0.0.0.0 PORT=8618)"
	@echo "  make serve           - Alias for 'make run'"
	@echo ""
	@echo "Deployment (Helm):"
	@echo "  make helm-lint      - Lint chart (inject deploy/nano.yml)"
	@echo "  make helm-template  - Render chart manifests locally"
	@echo "  make helm-up        - helm upgrade --install (set HELM_* to override)"
	@echo "  make helm-down      - helm uninstall"
	@echo ""
	@echo "Examples (start server first with 'make run'):"
	@echo "  make examples        - List available example commands"
	@echo "  make examples-sdk    - OpenAI SDK end-to-end"
	@echo "  make examples-modes  - Ask vs Agent interaction modes"
	@echo "  make examples-http   - Raw HTTP end-to-end"
	@echo "  make examples-acp    - ACP WebSocket end-to-end"
	@echo "  make examples-e2e    - Run SDK + modes + HTTP + ACP"
	@echo ""
	@echo "Packaging:"
	@echo "  make build           - Build dist/ (wheel + sdist)"
	@echo "  make publish         - Build and publish to PyPI"
	@echo "  make clean           - Remove build artifacts and caches"
	@echo ""
	@echo "Options (override with VAR=value):"
	@echo "  HOST                 - Server bind address (default: 0.0.0.0)"
	@echo "  PORT                 - Server port (default: 8618)"
	@echo "  UV_RUN               - Python runner (default: env -u VIRTUAL_ENV uv run)"
	@echo "  HELM_CHART           - Chart path (default: deploy/helm/flowjet)"
	@echo "  HELM_RELEASE         - Release name (default: flowjet)"
	@echo "  HELM_NAMESPACE       - Namespace (default: flowjet)"
	@echo "  HELM_SECRETS         - Secret values file (default: chart values-secrets.yaml)"
	@echo "  HELM_NANO_CONFIG     - Nano profile (default: deploy/nano.yml)"

sync:
	uv sync --extra server

sync-dev:
	uv sync --extra dev --extra server

format:
	$(UV_RUN) ruff format src/ tests/

format-check:
	$(UV_RUN) ruff format --check src/ tests/

lint:
	$(UV_RUN) ruff check src/ tests/

lint-fix:
	$(UV_RUN) ruff check --fix src/ tests/

typecheck:
	$(UV_RUN) mypy src/flowjet/

# Read-only quality gate (CI): format-check + lint + typecheck.
check: format-check lint typecheck

# Mechanical auto-fix only: format + ruff --fix. mypy is not auto-fixable.
autofix: format lint-fix

test-unit:
	$(UV_RUN) python -m pytest tests/unit/ -q

test-integration:
	$(UV_RUN) python -m pytest tests/integration/ -q -m integration

test-server:
	$(UV_RUN) python -m pytest tests/unit/server/ tests/integration/http/ tests/integration/acp/ -q

test-http:
	$(UV_RUN) python -m pytest tests/integration/http/ -q

test-acp:
	$(UV_RUN) python -m pytest tests/integration/acp/ -q

test: test-unit test-integration test-server

test-coverage:
	$(UV_RUN) python -m pytest tests/unit/ tests/integration/ \
		--cov=flowjet --cov-report=term-missing --cov-report=xml

# --- server ---------------------------------------------------------------

run serve:
	FLOWJET_HOST=$(HOST) FLOWJET_PORT=$(PORT) $(UV_RUN) flowjet-server

examples:
	@echo "Start the server in another terminal:  make sync-dev && make run"
	@echo "Then:"
	@echo "  make examples-sdk     # OpenAI SDK end-to-end"
	@echo "  make examples-modes   # Ask vs Agent interaction modes (real nano)"
	@echo "  make examples-http    # Raw HTTP end-to-end"
	@echo "  make examples-acp     # ACP WebSocket end-to-end"
	@echo "  make examples-e2e     # Run SDK + HTTP + ACP"
	@echo "See examples/README.md"

examples-sdk:
	$(UV_RUN) python examples/e2e_openai_sdk.py

examples-modes:
	$(UV_RUN) python examples/e2e_ask_agent_modes.py

examples-http:
	$(UV_RUN) python examples/e2e_http_api.py

examples-acp:
	$(UV_RUN) python examples/e2e_acp_websocket.py

examples-e2e: examples-sdk examples-modes examples-http examples-acp

build:
	rm -rf dist/
	uv build

publish: build
	uv publish

clean:
	rm -rf dist/ build/ .pytest_cache/ .ruff_cache/ .mypy_cache/ htmlcov/ coverage.xml
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true

# --- deployment (Helm) -----------------------------------------------------

helm-lint:
	helm lint $(HELM_CHART) $(HELM_CONFIG)

helm-template:
	helm template $(HELM_RELEASE) $(HELM_CHART) --namespace $(HELM_NAMESPACE) $(HELM_CONFIG) $(HELM_SECRET_VALUES)

helm-up:
	helm upgrade --install $(HELM_RELEASE) $(HELM_CHART) --namespace $(HELM_NAMESPACE) --create-namespace $(HELM_CONFIG) $(HELM_SECRET_VALUES) --wait

helm-down:
	helm uninstall $(HELM_RELEASE) --namespace $(HELM_NAMESPACE)
