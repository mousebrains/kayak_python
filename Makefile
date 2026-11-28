.PHONY: lint format typecheck test test-all coverage check pipeline build clean \
       lint-php lint-js lint-css lint-shell lint-all test-php wheel-smoke init-db install help

VENV ?= .venv
PYTHON = $(VENV)/bin/python
PIP = $(VENV)/bin/pip

## Development

lint:  ## Run Python linter + format check (mirrors CI's lint job)
	$(VENV)/bin/ruff check src/ tests/ scripts/ docs/one-offs/
	$(VENV)/bin/ruff format --check src/ tests/ scripts/ docs/one-offs/

format:  ## Auto-format Python code
	$(VENV)/bin/ruff format src/ tests/ scripts/ docs/one-offs/

typecheck:  ## Run type checker
	$(VENV)/bin/mypy src/ scripts/import_metadata.py scripts/refresh_reach_elevations.py tests/

test:  ## Run fast tests (skips @pytest.mark.slow)
	$(VENV)/bin/pytest -q

test-all:  ## Run every test including slow ones (matches CI)
	$(VENV)/bin/pytest -m '' -q

test-php:  ## Run PHP unit tests (PHPUnit via composer)
	composer test

wheel-smoke:  ## Build the wheel + run it from a fresh venv outside the checkout (S4a-2 slice C)
	bash scripts/wheel-smoke.sh

coverage:  ## Run tests with coverage report
	$(VENV)/bin/pytest -m '' --cov=kayak --cov-report=term-missing -q

lint-php:  ## Syntax-check PHP files
	@for f in src/kayak/web/php/*.php src/kayak/web/php/includes/*.php src/kayak/web/php/_internal/*.php; do php -l "$$f" || exit 1; done

lint-js:  ## Lint JavaScript files
	biome check  # paths from biome.json (src/kayak/web/static, leaflet excluded)

lint-css:  ## Lint CSS files
	biome check src/kayak/web/static/style.css

lint-shell:  ## Lint shell scripts
	shellcheck --severity=warning scripts/*.sh systemd/*.sh deploy/*.sh

lint-all: lint lint-php lint-js lint-css lint-shell  ## Run all linters

check: lint-all typecheck test test-php  ## Run all checks (incl. PHP unit tests; ~35 s extra)

## Application

pipeline:  ## Run full data pipeline
	$(VENV)/bin/levels pipeline

build:  ## Generate static HTML/CSV/text
	$(VENV)/bin/levels build

init-db:  ## Create/update database schema (schema only; metadata loads via sync-metadata)
	$(VENV)/bin/levels init-db

## Setup

install:  ## Install package in editable mode with dev dependencies
	$(PIP) install -e ".[dev]"

clean:  ## Remove build artifacts and caches
	rm -rf .mypy_cache .pytest_cache .ruff_cache
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type f -name "*.pyc" -delete 2>/dev/null || true

help:  ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | sort | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-15s\033[0m %s\n", $$1, $$2}'

.DEFAULT_GOAL := help
