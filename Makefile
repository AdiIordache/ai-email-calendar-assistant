.DEFAULT_GOAL := help
SHELL := /bin/bash

TEST_DB_PORT ?= 54329
# 127.0.0.1, not localhost: a name with two addresses (IPv6 and IPv4) doubles every connection
# timeout, which the tests that freeze the database measure.
TEST_DATABASE_URL ?= postgresql://assistant:assistant@127.0.0.1:$(TEST_DB_PORT)/assistant_test
# Named so the tests that freeze the database (docker pause) can find it; empty skips them.
TEST_DB_CONTAINER ?= assistant-test-db

.PHONY: help install auth fmt lint typecheck test test-db-up test-db-down check eval eval-export eval-import eval-combine

help: ## List the available targets
	@grep -hE '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-14s %s\n", $$1, $$2}'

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

# ---------------------------------------------------------------------------- stack
# The whole system in containers. See docs/running.md. For a second copy on one machine set
# COMPOSE_PROJECT_NAME and other host ports.
SCALE ?= 1
COMPOSE ?= docker compose
UP_TIMEOUT ?= 300
# With the optional MCP server, so that showing and stopping the stack never forgets it.
COMPOSE_WITH_MCP = $(COMPOSE) --profile mcp

.PHONY: up mcp down logs ps report stack-check reset stack-env

stack-env:
	@test -f .env || { echo "There is no .env file. Run: cp .env.example .env, then fill in the lines marked REQUIRED (docs/running.md)."; exit 1; }
	@docker info >/dev/null 2>&1 || { echo "Docker does not answer. Is it installed and running?"; exit 1; }

# Only the configuration line of --check decides here: before the first start there is no database
# and no Temporal, so the other checks fail.
up: stack-env ## Build and start everything, and wait until it is healthy: make up [SCALE=3]
	$(COMPOSE) build worker
	@echo "Checking the configuration"
	@out="$$($(COMPOSE) run --rm --no-deps -T worker python -m assistant.worker --check 2>&1)"; \
	if ! grep -q '^ok *configuration' <<<"$$out"; then \
		if grep '^FAILED *configuration' <<<"$$out"; then \
			echo "No service was started or changed. Correct .env and run make up again."; \
		else \
			echo "$$out"; \
			echo "No service was started or changed. The test of the configuration could not run; the error is above."; \
		fi; exit 1; \
	fi
	@# Twice: --wait gives up at once on a service that is still marked unhealthy after an outage.
	@start="$(COMPOSE) up -d --remove-orphans --scale worker=$(SCALE) --wait --wait-timeout $(UP_TIMEOUT)"; \
	$$start || { echo "Not healthy yet, trying once more"; sleep 15; $$start; } || { \
		echo; echo "The stack did not become healthy. The error is above; these services are not fine:"; \
		for service in $$($(COMPOSE) ps -a --format '{{.Service}} {{.State}} {{.Health}} {{.ExitCode}}' \
			| grep -vE ' running healthy | exited +0$$' | cut -d' ' -f1 | sort -u); do \
			echo "--- $$service"; $(COMPOSE) logs --no-log-prefix --tail 5 $$service; done; \
		exit 1; }
	@echo
	@echo "Dashboard:    http://$$($(COMPOSE) port dashboard 8000 | sed 's/127.0.0.1/localhost/')"
	@echo "Temporal UI:  http://$$($(COMPOSE) port temporal-ui 8080 | sed 's/127.0.0.1/localhost/')"
	@echo "Test it with make stack-check, follow it with make logs, stop it with make down."

mcp: ## Start everything as make up does, and the optional read-only MCP server
	@$(MAKE) --no-print-directory up COMPOSE="$(COMPOSE_WITH_MCP)"
	@echo "MCP server:   http://$$($(COMPOSE_WITH_MCP) port mcp 8765 | sed 's/127.0.0.1/localhost/')/mcp"

down: ## Stop everything and keep the data
	$(COMPOSE_WITH_MCP) down --remove-orphans

logs: ## Follow the logs: make logs [SERVICE=worker]
	$(COMPOSE_WITH_MCP) logs --follow --tail 100 $(SERVICE)

ps: ## Show the state of every container
	$(COMPOSE_WITH_MCP) ps -a

report: stack-env ## Recent emails, service levels, connections: make report [ARGS="--limit 50"]
	@$(COMPOSE) run --rm --no-deps -T worker python -m assistant.report $(ARGS)

stack-check: stack-env ## Test the running stack from end to end (read-only)
	@COMPOSE="$(COMPOSE)" scripts/stack_check.sh

reset: ## Stop everything and delete the data (asks first; YES=1 does not)
	@if [ "$(YES)" != "1" ]; then \
		read -r -p "Delete the database: audit trail, approvals, inbox position and workflow history? [y/N] " answer; \
		[ "$$answer" = "y" ] || { echo "Nothing was deleted."; exit 1; }; \
	fi
	$(COMPOSE_WITH_MCP) down --volumes --remove-orphans

# Cloud deployment targets (deploy, destroy, tunnel, ...) live next to the Terraform code.
-include deploy/gcp/gcp.mk
