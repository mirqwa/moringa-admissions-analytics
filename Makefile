.PHONY: install lint test test-unit db migrate up down pipeline

install:
	pip install -e ".[dev]"

lint:
	ruff check src tests
	ruff format --check src tests

# Unit tests need nothing; integration tests use the database from .env
# (start it with `make db migrate`) and are skipped if it is not reachable.
test:
	pytest -rs

test-unit:
	pytest tests/unit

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
