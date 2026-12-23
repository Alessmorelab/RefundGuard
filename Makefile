export UV_CACHE_DIR ?= .uv-cache

.PHONY: dev setup services
dev: setup
	uv run --no-sync uvicorn refund_guard.api.main:app --host 127.0.0.1 --port 8000 --timeout-graceful-shutdown 3

services:
	uv sync --locked --inexact
	docker compose up -d --wait

setup: services
	uv run --no-sync alembic upgrade head
	uv run --no-sync python scripts/seed.py

.PHONY: demo check
demo: services
	uv run --no-sync pytest -q -s tests/test_phase1_labs.py::test_phase1_demo

check: services
	uv run --no-sync ruff check .
	uv run --no-sync ruff format --check .
	uv run --no-sync pytest -q

.PHONY: evaluate models
evaluate: services
	RG_EVAL_REPORT=agent-eval.json uv run --no-sync pytest -qs tests/test_agent_evaluation.py

models:
	uv sync --locked --extra ai
	uv run --no-sync python scripts/models.py
