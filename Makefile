.PHONY: install lint test up down pipeline

install:
	pip install -e ".[dev]"

lint:
	ruff check src tests

test:
	pytest

up:
	docker compose up --build

down:
	docker compose down

pipeline:
	moringa-pipeline run
