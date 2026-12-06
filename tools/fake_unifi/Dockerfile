FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    FAKE_UNIFI_DATA=/data \
    FAKE_UNIFI_HOST=0.0.0.0 \
    FAKE_UNIFI_PORT=12445

WORKDIR /app

COPY tools/fake_unifi/requirements.txt /app/tools/fake_unifi/requirements.txt
RUN pip install --no-cache-dir -r /app/tools/fake_unifi/requirements.txt \
    && groupadd --system --gid 10002 fakeunifi \
    && useradd --system --uid 10002 --gid fakeunifi --home-dir /app --shell /usr/sbin/nologin fakeunifi \
    && mkdir -p /data && chown fakeunifi:fakeunifi /data

COPY tests/__init__.py tests/fakes.py /app/tests/
COPY tools/__init__.py /app/tools/__init__.py
COPY tools/fake_unifi /app/tools/fake_unifi

USER 10002:10002
VOLUME ["/data"]
EXPOSE 12445

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os,ssl,urllib.request; ctx=ssl._create_unverified_context(); urllib.request.urlopen('https://127.0.0.1:%s/health' % os.environ.get('FAKE_UNIFI_PORT','12445'), context=ctx, timeout=4)"

CMD ["python", "-m", "tools.fake_unifi"]
