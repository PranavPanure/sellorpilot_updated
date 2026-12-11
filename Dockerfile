FROM python:3.12-slim AS builder
ENV PIP_NO_CACHE_DIR=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /build
COPY requirements.txt ./requirements.txt
RUN python -m venv /opt/venv && /opt/venv/bin/pip install --upgrade pip && /opt/venv/bin/pip install -r requirements.txt

FROM python:3.12-slim AS runtime
ENV PATH="/opt/venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
RUN groupadd --system sellerpilot && useradd --system --gid sellerpilot --home-dir /app sellerpilot
COPY --from=builder /opt/venv /opt/venv
COPY --chown=sellerpilot:sellerpilot . .
RUN chmod 0555 /app/docker-entrypoint.sh
USER sellerpilot
EXPOSE 8000
# Managed hosts pick the port and pass it in; compose sets PORT=8000 itself, so
# the default keeps that unchanged. /health is the probe rather than
# /health/ready, which under APP_ENV=production answers 503 until every
# integration is configured - correct for a release gate, fatal for a liveness
# check, since the container would be killed for being incompletely set up.
HEALTHCHECK --interval=30s --timeout=5s --start-period=45s --retries=3   CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8000')+'/health', timeout=4)" || exit 1
ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["sh", "-c", "exec uvicorn api.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
