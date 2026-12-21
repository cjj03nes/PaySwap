# ENCREAZE Backend — Non-Root Production Container (t254u, t265u: opt-in container bind)
# t265u: binds 0.0.0.0 inside the container ONLY because ENCREAZE_ALLOW_CONTAINER_BIND=1 is set; the server still refuses
# to start unless ENCREAZE_ALLOWED_HOSTS is non-empty (set it in the hosting dashboard). Outside containers the default is 127.0.0.1.
# Build from repository root: docker build -f deploy/Dockerfile -t encreaze-api .
FROM python:3.13-slim@sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534

ENV PYTHONDONTWRITEBYTECODE=1     PYTHONUNBUFFERED=1     ENCREAZE_COOKIE_SECURE=1     PORT=8795
ENV ENCREAZE_ALLOW_CONTAINER_BIND=1     ENCREAZE_BIND_HOST=0.0.0.0

RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin encreaze

WORKDIR /app

COPY requirements.lock.txt /app/requirements.lock.txt
COPY deploy/requirements.lock.txt /app/deploy/requirements.lock.txt
RUN pip install --no-cache-dir -r /app/requirements.lock.txt \
    && pip install --no-cache-dir -r /app/deploy/requirements.lock.txt

# t265u: bundled read-only paper projects (packages/pbot-api, pbot-optimizer, pbot-token, pdvadsm-asset-storage) so the container boots standalone.
COPY packages /app/packages
ENV ENCREAZE_PACKAGES_DIR=/app/packages
COPY encreaze_app /app/encreaze_app
COPY research /app/research
COPY web /app/web
COPY migrations /app/migrations
COPY encreaze /app/encreaze

RUN mkdir -p /app/accounts /app/data /app/ledger /app/ops     && chmod 0700 /app/accounts /app/data /app/ledger /app/ops     && chown -R encreaze:encreaze /app

USER encreaze

EXPOSE 8795

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3   CMD python3 -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get('PORT', '8795')}/api/health', timeout=3)" || exit 1

# No --port: the server honours the platform PORT env var (Render sets it), defaulting to 8795.
CMD ["python3", "-m", "encreaze_app", "serve", "--secure-cookies"]
