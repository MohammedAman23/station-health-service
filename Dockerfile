# Production image for the Station Health service.
#
# Two stages: the builder installs dependencies into a virtualenv, and the runtime stage copies
# only that virtualenv and the app code. No compilers or pip caches end up in the final image.

# ---- builder ------------------------------------------------------------------------------
FROM python:3.12-slim AS builder

ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

WORKDIR /build
# Copy only the dependency manifest first, so Docker caches this (slow) layer until
# pyproject.toml changes, instead of reinstalling on every code edit.
COPY pyproject.toml ./
COPY app/__init__.py app/__init__.py
# Install the dependencies, then remove the (stub) project package itself: the real code is
# copied into /srv/app below, and a second copy in site-packages could shadow it.
RUN pip install . && pip uninstall -y station-health-service

# ---- runtime ------------------------------------------------------------------------------
FROM python:3.12-slim AS runtime

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Run as an unprivileged user: a compromised process cannot modify the image or bind low ports.
RUN useradd --create-home --uid 10001 app
WORKDIR /srv
COPY --from=builder /opt/venv /opt/venv
COPY --chown=app:app app ./app
COPY --chown=app:app migrations ./migrations
COPY --chown=app:app alembic.ini ./
COPY --chown=app:app scripts ./scripts
USER app

EXPOSE 8000

# The container's own liveness check (ECS/Kubernetes use their own probes on /healthz).
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).status == 200 else 1)"

# The API process only. Migrations run as a separate one-off step (the `migrate` service in
# docker-compose.yml, an ECS one-off task in production), never on every replica's startup,
# where several replicas would race to migrate the same database.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
