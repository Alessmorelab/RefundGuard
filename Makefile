export UV_CACHE_DIR ?= .uv-cache

.PHONY: dev setup
dev: setup
	uv run uvicorn refund_guard.api.main:app --host 127.0.0.1 --port 8000

setup:
	uv sync --locked
	docker compose up -d --wait
	uv run alembic upgrade head
	uv run python scripts/seed.py
