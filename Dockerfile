# One image for every service (migrate, pipeline, scheduler, web); the command differs.
#
# Stage 1 builds the package and its dependencies into a virtual environment.
# Stage 2 copies only that environment plus the config and SQL files: no
# compilers, no pip cache, no source tree. It runs as a non-root user.
# Source data is NOT in the image: it is mounted read-only at /data/raw.
# Prefect's anonymous usage telemetry is off: nothing leaves the container.

FROM python:3.12-slim AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
WORKDIR /build
# Exact, hash-checked versions from the lock (make lock); then the package itself, no deps.
COPY requirements/runtime.lock ./requirements/
RUN pip install --require-hashes -r requirements/runtime.lock
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-deps .

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/opt/venv/bin:$PATH \
    MORINGA_PROJECT_ROOT=/app \
    DATA_DIR=/data/raw \
    PREFECT_HOME=/home/app/.prefect \
    PREFECT_SERVER_ANALYTICS_ENABLED=false
RUN useradd --create-home --uid 10001 app \
    && mkdir /prefect && chown app /prefect   # Prefect server state (a volume in compose)
COPY --from=build /opt/venv /opt/venv
WORKDIR /app
COPY config ./config
COPY sql ./sql
USER app
EXPOSE 8050
HEALTHCHECK NONE
CMD ["moringa-flow", "run"]
