# Multi-stage build for efficient container size
FROM python:3.12-slim AS builder

# Build arguments
ARG VERSION="unknown"
ARG COMMIT_SHA="unknown"
ARG BUILD_DATE="unknown"

# Copy uv binary from official image
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app

# Compile bytecode and use copy link mode (avoids cross-device hardlink issues)
ENV UV_COMPILE_BYTECODE=1
ENV UV_LINK_MODE=copy

# Install dependencies first (layer-cached when only src changes)
COPY pyproject.toml uv.lock* ./
RUN uv sync --frozen --no-dev --no-install-project

# Install the project itself
COPY . .
RUN uv sync --frozen --no-dev

# Official Bitwarden CLI (OSS build), used by bitwarden_create_text_send so that Send
# encryption always follows Bitwarden's own clients. Bump BW_VERSION + BW_SHA256 together
# when Bitwarden raises its minimum client version (login then fails with "Please update").
FROM python:3.12-slim AS bwcli
ARG BW_VERSION=2026.11.1
ARG BW_SHA256=242d77fa741230cbc2f4972eecfc709c73e431cb46adfbd6dade1f367e5a5262
RUN apt-get update && apt-get install -y --no-install-recommends curl unzip ca-certificates \
    && curl -fsSL -o /tmp/bw.zip \
       "https://github.com/bitwarden/clients/releases/download/cli-v${BW_VERSION}/bw-oss-linux-${BW_VERSION}.zip" \
    && echo "${BW_SHA256}  /tmp/bw.zip" | sha256sum -c - \
    && unzip -q /tmp/bw.zip -d /usr/local/bin && chmod 755 /usr/local/bin/bw \
    && /usr/local/bin/bw --version

# Production stage — slim image, no uv, no build tools
FROM python:3.12-slim AS production

# Create non-root user for security
RUN groupadd -g 1001 bitwarden && \
    useradd -u 1001 -g bitwarden -s /bin/sh -m bitwarden

# Install curl for health check (deployment platforms may override HEALTHCHECK
# with `wget ... || curl ... || exit 1`, and python:3.12-slim ships neither).
RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY --from=bwcli /usr/local/bin/bw /usr/local/bin/bw

# Copy virtual environment and source from builder
COPY --from=builder --chown=bitwarden:bitwarden /app/.venv /app/.venv
COPY --from=builder --chown=bitwarden:bitwarden /app/src /app/src

# Put venv on PATH so `python -m bitwarden_mcp` resolves correctly
ENV PATH="/app/.venv/bin:$PATH"

# Default environment — HTTP transport with gateway-mode auth (SOP-compliant)
ENV MCP_TRANSPORT=http
ENV MCP_HTTP_PORT=8080
ENV MCP_HTTP_HOST=0.0.0.0
ENV AUTH_MODE=gateway

USER bitwarden

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
  CMD curl -fsS http://localhost:8080/health || exit 1

CMD ["python", "-m", "bitwarden_mcp"]

# OCI image labels
LABEL org.opencontainers.image.title="bitwarden-mcp"
LABEL org.opencontainers.image.description="Bitwarden MCP server — Public API organization member/group tools for Claude"
LABEL org.opencontainers.image.version="${VERSION}"
LABEL org.opencontainers.image.created="${BUILD_DATE}"
LABEL org.opencontainers.image.revision="${COMMIT_SHA}"
LABEL org.opencontainers.image.licenses="Apache-2.0"
