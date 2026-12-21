# syntax=docker/dockerfile:1
#
# Image of the Dataland MCP server.
#
#   clients  generates the Dataland API clients from the OpenAPI specs of DATALAND_BASE_URL (needs Java)
#   build    installs the locked dependencies into /app/.venv
#   test     unit tests, linter and type checker against the generated clients (CI: --target test)
#   runtime  slim Python image with the virtualenv and the sources, runs as an unprivileged user
#
# Build arguments:
#   DATALAND_BASE_URL  Dataland environment whose API the clients are generated for. Use the environment the server
#                      will call (the DATALAND_BASE_URL of the deployment).
#   CLIENTS_REVISION   Any value; a new value regenerates the clients despite the build cache.

ARG PYTHON_IMAGE=python:3.12-slim-trixie@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14
ARG JAVA_IMAGE=eclipse-temurin:21-jre-noble@sha256:24993b031606539deb2743c4623a63285995177fcabbf8f99378a241dddab5f7
ARG PDM_VERSION=2.29.8

FROM ${JAVA_IMAGE} AS clients
ARG DATALAND_BASE_URL=https://dataland.com
# Changing it regenerates the clients although nothing else changed (CI passes the run id: the Dataland API may have
# changed since the cached layer was built)
ARG CLIENTS_REVISION=0
WORKDIR /build
COPY bin/generate_dataland_api_clients.sh bin/
RUN echo "Generating the API clients (revision ${CLIENTS_REVISION})" \
    && DATALAND_BASE_URL="${DATALAND_BASE_URL}" OPENAPI_GENERATOR_JAR=/tmp/openapi-generator-cli.jar \
    bash bin/generate_dataland_api_clients.sh

FROM ${PYTHON_IMAGE} AS build
ARG PDM_VERSION
ENV PDM_CHECK_UPDATE=false PIP_DISABLE_PIP_VERSION_CHECK=1
RUN pip install --no-cache-dir "pdm==${PDM_VERSION}"
WORKDIR /app
COPY pyproject.toml pdm.lock README.md ./
COPY --from=clients /build/clients ./clients
# Exactly the locked versions; never re-resolve. Precompiled bytecode: the generated clients are large and the
# unprivileged runtime user cannot write .pyc files, so they would otherwise be compiled on every start.
RUN pdm install --prod --frozen-lockfile --no-editable \
    && .venv/bin/python -m compileall -q -j 0 .venv/lib

FROM build AS test
RUN pdm install --frozen-lockfile --no-editable --group test
COPY src ./src
COPY tests ./tests
RUN .venv/bin/ruff check src tests \
    && .venv/bin/ruff format --check src tests \
    && .venv/bin/mypy \
    && .venv/bin/pytest -q -p no:cacheprovider

FROM ${PYTHON_IMAGE} AS runtime
RUN useradd --system --uid 10001 --user-group --home-dir /app --no-create-home mcp \
    && mkdir -p /data/fastmcp && chown mcp:mcp /data/fastmcp
WORKDIR /app
COPY --from=build /app/.venv ./.venv
COPY src ./src
COPY healthcheck.py ./
RUN .venv/bin/python -m compileall -q src
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONPATH=/app/src \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    FASTMCP_HOME=/data/fastmcp
# Encrypted OAuth state (registered clients, Keycloak tokens); must survive restarts
VOLUME /data/fastmcp
USER mcp
# Reachable only via the reverse proxy, not published to the host
EXPOSE 8001
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 CMD ["python", "/app/healthcheck.py"]
ENTRYPOINT ["python", "src/dataland_mcp.py", "--transport=streamable-http", "--host=0.0.0.0", "--port=8001"]
