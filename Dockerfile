# Minimal image for Stage 1 (runs migrations). Hardened in Stage 10.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    MORINGA_PROJECT_ROOT=/app

WORKDIR /app

COPY pyproject.toml ./
COPY src ./src
RUN pip install .

COPY config ./config
COPY sql ./sql

RUN useradd --create-home appuser
USER appuser
