FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DATABASE_PATH=/data/app.db

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Provision bind mounts for this UID and GID before starting the app.
RUN groupadd --system --gid 10001 dss \
    && useradd --system --uid 10001 --gid dss --home-dir /app --shell /usr/sbin/nologin dss \
    && mkdir -p /data && chown dss:dss /data

COPY app ./app
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod 0755 /usr/local/bin/docker-entrypoint.sh

USER 10001:10001
VOLUME ["/data"]
EXPOSE 8080

# /livez (process + database) only. /healthz also reports stale UniFi pushes,
# which a container restart can't fix -- point your monitoring at it instead.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/livez', timeout=4).status == 200 else 1)"

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
# --no-proxy-headers: uvicorn would otherwise believe X-Forwarded-* from
# 127.0.0.1. The app honours them only from TRUSTED_PROXY (see README).
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8080", "--no-proxy-headers"]
