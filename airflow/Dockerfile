# Airflow 3 (official image) + the pipeline in its own virtual environment.
#
# Airflow pins hundreds of packages of its own; installing the pipeline into the same environment
# would let either side break the other. So the pipeline lives in /opt/moringa, installed from the
# same hash-checked lock as the app image, and the DAG calls /opt/moringa/bin/moringa-pipeline.
# Build from the repository root: docker build -f airflow/Dockerfile .

FROM apache/airflow:3.4.0-python3.12

USER root
RUN python -m venv /opt/moringa && chown -R airflow: /opt/moringa
USER airflow
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
COPY --chown=airflow requirements/runtime.lock /tmp/build/requirements/
RUN /opt/moringa/bin/pip install -q --require-hashes -r /tmp/build/requirements/runtime.lock
COPY --chown=airflow pyproject.toml /tmp/build/
COPY --chown=airflow src /tmp/build/src
RUN /opt/moringa/bin/pip install -q --no-deps /tmp/build && rm -rf /tmp/build

COPY --chown=airflow config /opt/moringa/app/config
COPY --chown=airflow sql /opt/moringa/app/sql
COPY --chown=airflow airflow/dags /opt/airflow/dags
COPY --chown=airflow airflow/start-api-server.sh /opt/moringa/start-api-server.sh

ENV MORINGA_PROJECT_ROOT=/opt/moringa/app \
    DATA_DIR=/data/raw \
    AIRFLOW__CORE__LOAD_EXAMPLES=false
