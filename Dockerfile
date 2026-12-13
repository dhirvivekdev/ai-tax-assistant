# syntax=docker/dockerfile:1
#
# Dockerfile: the recipe for the app's IMAGE. An image is a frozen, self-contained
# copy of everything the app needs (a small Linux, Python, our libraries, our code).
# A CONTAINER is a running instance of that image. Build once, run the same thing on
# your laptop, in CI and on the server: "works on my machine" stops being a problem.
#
# Each instruction below creates a LAYER. Docker caches layers and reuses them when
# nothing they depend on has changed, so the order matters: slow, rarely-changing
# steps go first.

# 1. Start from an official image that already has Python 3.12 on Debian Linux.
#    "slim" leaves out compilers and docs: smaller download, less to patch.
FROM python:3.12-slim

# 2. Python settings that suit containers:
#    - don't write .pyc files (the image is read-only in spirit; they're just clutter)
#    - print logs immediately instead of buffering them, so `docker logs` is live
#    - pip's "running as root" warning is for shared systems; this image has nothing
#      else to break, and the app itself runs as an ordinary user (step 6)
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore

# 3. All later commands run inside /app in the image.
WORKDIR /app

# 4. Copy the project files the install needs. Tests, the virtualenv, .git and your
#    .env are kept out by .dockerignore.
COPY pyproject.toml README.md ./
COPY engine/ engine/
COPY parsing/ parsing/
COPY assistant/ assistant/
COPY api/ api/
COPY alembic.ini ./
COPY migrations/ migrations/

# 5. Install the app and its libraries. The cache mount keeps pip's download cache
#    between builds (outside the image), so rebuilding after a code change doesn't
#    download FastAPI and friends again. "postgres" adds the PostgreSQL driver and
#    "redis" the Redis client.
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install ".[api,assistant,parsing,postgres,redis]"

# 6. Never run a server as root. If someone ever broke into the app, they'd be an
#    ordinary user who can only write to /data, not the whole system.
RUN useradd --create-home --uid 10001 app \
    && mkdir /data && chown app:app /data
USER app

# 7. Where the SQLite file lives if DATABASE_URL isn't set. /data will be a VOLUME
#    (see compose.yaml): storage that outlives the container. With compose.yaml the
#    app uses PostgreSQL instead, and this is only the fallback.
ENV TAX_DB_PATH=/data/tax_assistant.db

# 8. Documentation only: the app listens on 8000 inside the container.
EXPOSE 8000

# 9. Docker asks this every 30 s; three failures in a row mark the container
#    "unhealthy". Uses Python itself, because slim images have no curl.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)"

# 10. The command the container runs. --host 0.0.0.0 means "accept connections from
#     outside the container" (127.0.0.1 would only accept them from inside it).
#     --proxy-headers: in production a reverse proxy sits in front (phase 4).
CMD ["uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
