# Production Dockerfile for AI Software Engineer Platform Backend (TASK-FS3)

FROM python:3.10-slim

WORKDIR /app

# Prevent writing .pyc files to disk & force unbuffered stdout/stderr
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV PYTHONPATH=/app

# Install lightweight system tools (git & curl only)
RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements file first for layer caching
COPY requirements.txt .

# Upgrade pip to latest version for improved network resilience & retry handling
RUN pip install --no-cache-dir --upgrade pip

# Install CPU-only PyTorch (~140MB) with extended socket timeout (1000s)
RUN pip install --no-cache-dir --default-timeout=1000 torch --extra-index-url https://download.pytorch.org/whl/cpu

# Install remaining Python dependencies
RUN pip install --no-cache-dir -r requirements.txt

# Copy project source code into container
COPY . .

# Pre-download embedding & cross-encoder models into MODEL_CACHE_DIR for offline runtime
ENV MODEL_CACHE_DIR=/app/model_cache
ARG PRELOAD_MODELS=true
RUN if [ "$PRELOAD_MODELS" = "true" ]; then python scripts/download_models.py || true; fi

# Expose backend API port
EXPOSE 8000

# Container Healthcheck
HEALTHCHECK --interval=30s --timeout=10s --start-period=15s --retries=3 \
    CMD sh -c "curl -f http://localhost:${PORT:-8000}/api/v1/health || exit 1"

# Launch uvicorn server with dynamic port support (Render assigns $PORT=10000)
CMD ["sh", "-c", "uvicorn src.api.server:app --host 0.0.0.0 --port ${PORT:-8000}"]
