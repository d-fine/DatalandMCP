# Use Ubuntu base image and install both OpenJDK and Python 3.13
FROM eclipse-temurin:21.0.7_6-jre-alpine AS base

# Set working directory
WORKDIR /app

# Install Python 3.13 and other dependencies (Java already included in base image)
RUN apk add --no-cache \
    git \
    build-base \
    curl \
    sed \
    python3 \
    py3-pip \
    bash \
    dos2unix

# Install PDM
RUN python3 -m pip install --break-system-packages pdm

# Copy project files
# The lockfile is required: without it pdm resolves the newest dependency versions at container start, which
# breaks the server (e.g. pydantic >= 2.12 is incompatible with the pinned mcp/fastmcp versions)
COPY pyproject.toml pdm.lock /app/
COPY README.md /app/
COPY bin/ /app/bin/
COPY src/ /app/src/
COPY entrypoint.sh /app/entrypoint.sh
COPY healthcheck.sh /app/healthcheck.sh

# Fix line endings and make scripts executable
RUN dos2unix /app/entrypoint.sh /app/healthcheck.sh /app/bin/*.sh && \
    chmod +x /app/bin/*.sh && chmod +x /app/healthcheck.sh && chmod +x /app/entrypoint.sh

# Set environment variables
ENV PYTHONPATH=/app/src

# Expose the MCP server port (reachable only via the reverse proxy, not published to the host)
EXPOSE 8001

# Install dependencies and run mcp server
ENTRYPOINT ["/app/entrypoint.sh"]