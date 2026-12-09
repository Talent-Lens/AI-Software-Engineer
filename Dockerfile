# Production Dockerfile for AI Software Engineer Platform Backend (Render Free Tier)

FROM python:3.11-slim

WORKDIR /app

# Prevent writing .pyc files to disk, force unbuffered output, and limit glibc arenas
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    MALLOC_ARENA_MAX=2

# Copy requirements file first for layer caching
COPY requirements.txt .

# Install lean production Python dependencies without leaving pip cache on disk
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

# Copy project source code into container (filtered via .dockerignore)
COPY . .

# Pre-download embedding & cross-encoder models into MODEL_CACHE_DIR for offline runtime
ENV MODEL_CACHE_DIR=/app/model_cache
ARG PRELOAD_MODELS=true
RUN if [ "$PRELOAD_MODELS" = "true" ]; then python scripts/download_models.py || true; fi

# Expose backend API port
EXPOSE 8000

# Zero-dependency container healthcheck
HEALTHCHECK --interval=30s --timeout=10s --start-period=15s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.getenv(\"PORT\", \"8000\")}/api/v1/health', timeout=2)" || exit 1

# Single Uvicorn worker with graceful shutdown for 512 MB containers
CMD ["sh", "-c", "uvicorn src.api.server:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1 --timeout-graceful-shutdown 10"]
