FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PORT=8000 \
    SCRAPE_BASE_URL=http://127.0.0.1:8000

WORKDIR /app

# Install dependencies first for better layer caching.
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

# Application source.
COPY . /app

EXPOSE 8000

# Container-level health check (slim image has no curl; use stdlib urllib).
HEALTHCHECK --interval=5s --timeout=3s --start-period=5s --retries=10 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=2).status == 200 else 1)"

# IMPORTANT: exactly one worker. The ledger lives in process memory and the
# scrape controller runs a background thread inside the worker. Multiple
# workers would each keep a separate ledger. gthread (8 threads) also lets the
# synchronous /api/scrape/once handler issue its nested self-HTTP GET while
# another worker thread serves /metrics.
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "1", "--worker-class", "gthread", "--threads", "8", "--timeout", "30", "app:app"]
