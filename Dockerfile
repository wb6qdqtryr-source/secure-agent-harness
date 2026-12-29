FROM python:3.12.12-slim-bookworm@sha256:593bd06efe90efa80dc4eee3948be7c0fde4134606dd40d8dd8dbcade98e669c

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/src \
    HARNESS_DATA_DIR=/data LLM_PROVIDER=mock
WORKDIR /app
COPY requirements-runtime.txt .
RUN --mount=type=secret,id=proxy_ca,target=/run/secrets/proxy_ca \
    if [ -f /run/secrets/proxy_ca ]; then export PIP_CERT=/run/secrets/proxy_ca; fi; \
    python -m pip install --no-cache-dir --disable-pip-version-check -r requirements-runtime.txt \
    && groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid appuser --no-create-home --shell /usr/sbin/nologin appuser \
    && install -d -m 0700 -o appuser -g appuser /data
COPY src/agent_harness /app/src/agent_harness
COPY docs/summary.json docs/cases.jsonl /app/docs/
RUN chmod -R a+rX /app/src && chmod 0555 /app/docs && chmod 0444 /app/docs/*
USER appuser
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/readyz', timeout=2).close()"]
CMD ["uvicorn","agent_harness.bootstrap:create_app","--factory","--host","0.0.0.0","--port","8000","--workers","1","--no-access-log","--no-proxy-headers","--limit-concurrency","64","--timeout-graceful-shutdown","20"]
