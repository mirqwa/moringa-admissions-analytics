#!/bin/sh
# Regenerate the hash-checked dependency locks from pyproject.toml (make lock).
#
#   requirements/runtime.lock   what the Docker image installs
#   requirements/dev.lock       runtime + the dev tools (pytest, ruff), what CI installs
#
# Resolved for Python 3.12, the version of the image and CI, inside the official
# python:3.12-slim image so the result does not depend on this machine's Python.
# pip-tools is pinned, so the same pyproject.toml and index give the same locks.
# Afterwards: run the tests, then commit requirements/*.lock. Dependabot keeps them current.
set -eu
cd "$(dirname "$0")/.."

COMPILE="pip-compile -q --generate-hashes --strip-extras --allow-unsafe --no-emit-index-url"

docker run --rm -u "$(id -u):$(id -g)" -e HOME=/tmp -v "$PWD":/src -w /src python:3.12-slim sh -c "
  pip install -q --user 'pip-tools==7.4.1'
  export PATH=/tmp/.local/bin:\$PATH
  $COMPILE -o requirements/runtime.lock pyproject.toml
  $COMPILE --extra dev -o requirements/dev.lock pyproject.toml
"
echo "locks written: requirements/runtime.lock, requirements/dev.lock"
