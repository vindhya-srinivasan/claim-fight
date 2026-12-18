# ClaimFight application image. Stateless: all durable state (cases, encrypted documents,
# checkpoints, approvals, audit) lives in PostgreSQL; users file and IMR data are mounted.
FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app/src

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY src ./src
COPY config/policy.yaml config/plans.yaml ./config/
COPY data/corpus ./data/corpus
COPY scripts ./scripts

# Unprivileged runtime user; the app never needs root.
RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin claimfight \
 && mkdir -p /app/data/imr /app/state \
 && chown -R claimfight:claimfight /app/state
USER claimfight

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz').status==200 else 1)"

CMD ["sh", "-c", "python scripts/bootstrap_users.py && exec uvicorn claimfight.web.app:build --factory --host 0.0.0.0 --port 8000 --proxy-headers"]
