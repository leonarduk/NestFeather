.PHONY: format lint local-up local-down lambda-up lambda-down lambda-test lambda-test-price lambda-test-trading smoke-test-pr-comments

format:
	isort --sp backend/pyproject.toml backend tests
	black --config backend/pyproject.toml backend tests

lint:
	ruff check --config backend/pyproject.toml backend tests
	black --check --config backend/pyproject.toml backend tests
	pytest


# Requires `gh` CLI (authenticated) and network access — hits the live
# GitHub API against a stable, merged PR. Not part of `make lint`/`pytest`.
smoke-test-pr-comments:
	python scripts/dev_tools/smoke_test_extract_pr_comments.py

local-up:
	docker compose -f docker-compose.local.yml --env-file .env.local up --build

local-down:
	docker compose -f docker-compose.local.yml --env-file .env.local down --remove-orphans

PYTHON ?= python3
LAMBDA_INTEGRATION_DIR := tests/integration
LAMBDA_ACTUAL_DIR := $(LAMBDA_INTEGRATION_DIR)/actual

.PHONY: lambda-test lambda-test-price-refresh

lambda-test: lambda-test-price-refresh

lambda-test-price-refresh:
	mkdir -p $(LAMBDA_ACTUAL_DIR)
	$(PYTHON) -m tests.integration.invoke_lambda price-refresh $(LAMBDA_INTEGRATION_DIR)/payloads/price_refresh_event.json > $(LAMBDA_ACTUAL_DIR)/price_refresh_response.json
	jq -e --slurpfile expected $(LAMBDA_INTEGRATION_DIR)/expected/price_refresh_response.json '. == $$expected[0]' $(LAMBDA_ACTUAL_DIR)/price_refresh_response.json
