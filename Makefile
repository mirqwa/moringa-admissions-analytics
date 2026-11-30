.PHONY: install lock lint test test-unit smoke db migrate up down pipeline web perf-db perf-data perf-bench perf-down

install:
	pip install -e ".[dev]"

# Regenerate requirements/*.lock (hash-checked, Python 3.12) after changing pyproject.toml
lock:
	sh scripts/lock_deps.sh

lint:
	ruff check src tests scripts
	ruff format --check src tests scripts

# Unit tests need nothing; integration tests use the database from .env
# (start it with `make db migrate`) and are skipped if it is not reachable.
test:
	pytest -rs

test-unit:
	pytest tests/unit

# Against the running stack (docker compose up): schedule registered, roles enforced over HTTP
smoke:
	python scripts/smoke_stack.py

db:
	docker compose up -d db

migrate:
	docker compose run --rm --build migrate

up:
	docker compose up --build

down:
	docker compose down

pipeline:
	moringa-pipeline run

# Dashboard on http://localhost:8050 (development server; Docker uses gunicorn)
web:
	flask --app "webapp.app:create_app" run -p 8050

# Performance test at 1M rows (Stage 11, docs/performance.md): its own PostgreSQL on port 5434.
perf-db:
	docker compose --profile perf up -d --wait db-perf

perf-data: perf-db
	python scripts/generate_scale_data.py

# LABEL=before|after: EXPLAIN (ANALYZE, BUFFERS) of Q1-Q5 and the marts, saved in sql/perf/$(LABEL)/
perf-bench:
	python scripts/benchmark_queries.py --label $(or $(LABEL),after)

perf-down:
	docker compose --profile perf stop db-perf
