.PHONY: install lock lint test test-unit smoke db migrate up down pipeline web perf-db perf-data perf-bench perf-down \
        backup backups restore backup-selftest dag-check dag-run

install:
	pip install -e ".[dev]"

# Regenerate requirements/*.lock (hash-checked, Python 3.12) after changing pyproject.toml
lock:
	sh scripts/lock_deps.sh

lint:
	ruff check src tests scripts airflow
	ruff format --check src tests scripts airflow

# Unit tests need nothing; integration tests use the database from .env
# (start it with `make db migrate`) and are skipped if it is not reachable.
test:
	pytest -rs

test-unit:
	pytest tests/unit

# Against the running stack (docker compose up): schedule registered, roles enforced over HTTP
smoke:
	python scripts/smoke_stack.py

# Airflow (the running stack): checks of the DAG itself, inside the Airflow image; then one
# whole run of the weekly DAG through Airflow's API, waiting for the result
dag-check:
	docker compose exec -T airflow-scheduler python - < airflow/tests/check_dag.py

dag-run:
	python scripts/run_dag.py

# Backups (the `backup` service; scripts/backup/). Restoring the live database needs CONFIRM=yes:
#   make restore FILE=moringa_dw_20261130T050000Z.dump CONFIRM=yes
backup:
	docker compose exec backup sh /scripts/backup.sh once

backups:
	docker compose exec backup ls -lh /backups

restore:
	docker compose exec -e CONFIRM=$(CONFIRM) backup sh /scripts/restore.sh $(FILE)

# Backup -> erase someone -> restore the older backup -> still erased (scratch databases only)
backup-selftest:
	docker compose exec -T backup sh /scripts/selftest.sh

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
