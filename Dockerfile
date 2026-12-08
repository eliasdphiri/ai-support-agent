# AI Customer Support Agent - Production Dockerfile
# Multi-stage build for optimized image size

# ============================================================================
# Stage 1: Builder
# ============================================================================
FROM python:3.11-slim AS builder

# Set working directory
WORKDIR /build

# Install system dependencies for building Python packages
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    g++ \
    make \
    libpq-dev \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements file
COPY requirements.txt ./

# Install Python dependencies
RUN pip install --no-cache-dir --upgrade pip setuptools wheel && \
    pip install --no-cache-dir -r requirements.txt

# ============================================================================
# Stage 2: Runtime
# ============================================================================
FROM python:3.11-slim

# Build arguments
ARG BUILD_DATE=unknown
ARG VCS_REF=unknown
ARG VERSION=2.4.1

# Labels
LABEL org.opencontainers.image.created=$BUILD_DATE \
      org.opencontainers.image.authors="Elias Dan Phiri - Senior Cloud & AI Automation Consultant" \
      org.opencontainers.image.url="https://github.com/eliasdphiri/ai-support-agent" \
      org.opencontainers.image.version=$VERSION \
      org.opencontainers.image.revision=$VCS_REF \
      org.opencontainers.image.title="AI Customer Support Agent" \
      org.opencontainers.image.description="Production-grade AI agent for customer support automation"

# Set working directory
WORKDIR /app

# Install runtime dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq5 \
    curl \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Create non-root user for security
RUN groupadd -r aiagent && \
    useradd -r -g aiagent -u 1000 -d /app -s /sbin/nologin aiagent && \
    chown -R aiagent:aiagent /app

# Copy Python packages from builder
COPY --from=builder /usr/local/lib/python3.11/site-packages /usr/local/lib/python3.11/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

# Copy application code (see .dockerignore for what is left out)
COPY --chown=aiagent:aiagent . .

# Create necessary directories
RUN mkdir -p logs data && \
    chown -R aiagent:aiagent logs data

# Switch to non-root user
USER aiagent

# Environment variables
# VCS_REF is exported so the service can report its commit in the
# ai_agent_deployment_version_info metric.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app \
    APP_ENV=production \
    LOG_LEVEL=INFO \
    VCS_REF=$VCS_REF

# Expose ports: 8000 API, 9090 Prometheus metrics
EXPOSE 8000 9090

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=40s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

# Default command. Host, port, worker count and log level come from the
# API_HOST, API_PORT, API_WORKERS and LOG_LEVEL settings (see src/config.py).
CMD ["python", "-m", "src.main"]
