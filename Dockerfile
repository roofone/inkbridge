# InkBridge sync service. Used as-is by docker compose and by the Home Assistant local app
# (HA passes a BUILD_FROM arg, which this file ignores on purpose: one image for both).
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY pyproject.toml README.md ./
COPY backend ./backend
RUN pip install ".[server]"

# Defaults for the long-running service; override with env vars or HA app options.
ENV INKBRIDGE_SOURCE=gdrive \
    INKBRIDGE_DB_PATH=/data/inkbridge.db \
    INKBRIDGE_GOOGLE_CREDENTIALS=/config/google-service-account.json \
    INKBRIDGE_HTTP_PORT=8080 \
    INKBRIDGE_POLL_SECONDS=1800 \
    INKBRIDGE_INCLUDE=Notion

VOLUME ["/data"]
EXPOSE 8080

HEALTHCHECK --interval=2m --timeout=10s --start-period=5m \
  CMD python -c "import urllib.request,sys; sys.exit(urllib.request.urlopen('http://127.0.0.1:8080/health').status != 200)"

CMD ["inkbridge", "watch"]
