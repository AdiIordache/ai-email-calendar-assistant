.DEFAULT_GOAL := help
SHELL := /bin/bash

TEST_DB_PORT ?= 54329
TEST_DATABASE_URL ?= postgresql://assistant:assistant@localhost:$(TEST_DB_PORT)/assistant_test
# Named so the tests that freeze the database (docker pause) can find it; empty skips them.
TEST_DB_CONTAINER ?= assistant-test-db

.PHONY: help install auth fmt lint typecheck test test-db-up test-db-down check eval eval-export eval-import eval-combine

help: ## List the available targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-14s %s\n", $$1, $$2}'

install: ## Create the virtualenv and install all dependencies
	uv sync

auth: ## One-time Google sign-in: prints the GOOGLE_REFRESH_TOKEN line for .env
	uv run python -m assistant.google.auth

fmt: ## Format the code
	uv run ruff format .
	uv run ruff check --fix .

lint: ## Lint and check formatting
	uv run ruff check .
	uv run ruff format --check .

typecheck: ## Static type check
	uv run mypy

test-db-up: ## Start a throwaway PostgreSQL for the store tests
	@docker rm -f $(TEST_DB_CONTAINER) >/dev/null 2>&1 || true
	docker run -d --name $(TEST_DB_CONTAINER) -e POSTGRES_USER=assistant -e POSTGRES_PASSWORD=assistant \
		-e POSTGRES_DB=assistant_test -p $(TEST_DB_PORT):5432 postgres:16-alpine >/dev/null
	@until docker exec $(TEST_DB_CONTAINER) pg_isready -U assistant -d assistant_test >/dev/null 2>&1; do sleep 0.5; done

test-db-down: ## Stop the throwaway PostgreSQL
	@docker rm -f $(TEST_DB_CONTAINER) >/dev/null 2>&1 || true

test: ## Run the test suite (store tests need TEST_DATABASE_URL, see test-db-up)
	TEST_DATABASE_URL=$(TEST_DATABASE_URL) TEST_POSTGRES_CONTAINER=$(TEST_DB_CONTAINER) uv run pytest

check: lint typecheck test ## Lint, type check and test

# ---------------------------------------------------------------------------- evals
# The labelled email set through the real pipeline. See evals/README.md.
EVAL_NAME ?= trial
EVAL_DIR ?= evals/results/$(EVAL_NAME)

eval: ## Eval set against the configured model: make eval EVAL_NAME=live-1 ARGS="--yes" (costs money)
	uv run python -m evals.run run --name $(EVAL_NAME) $(ARGS)

eval-export: ## Write the eval prompts to files: make eval-export EVAL_NAME=tier-1
	uv run python -m evals.run export --out $(EVAL_DIR)

eval-import: ## Grade the answer files: make eval-import EVAL_NAME=tier-1 EVAL_MODEL=<who answered>
	uv run python -m evals.run import --answers $(EVAL_DIR) --model "$(EVAL_MODEL)" \
		--name $(EVAL_NAME) --report $(EVAL_DIR).md $(ARGS)

eval-combine: ## Compare repeated runs (pass^k): make eval-combine EVAL_NAME=tier-1 RUNS="tier-1-a tier-1-b"
	uv run python -m evals.run combine --names $(RUNS) --name $(EVAL_NAME) \
		--report $(EVAL_DIR)-combined.md

# Cloud deployment targets (deploy, destroy, tunnel, ...) live next to the Terraform code.
-include deploy/gcp/gcp.mk
