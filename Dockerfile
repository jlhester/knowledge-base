FROM ghcr.io/astral-sh/uv:python3.13-trixie-slim AS build
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=0
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.13-slim-trixie
# pg_dump, for the daily backup. Its version must not be older than the database's.
RUN apt-get update && apt-get install -y --no-install-recommends postgresql-client-17 tzdata && rm -rf /var/lib/apt/lists/*
COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH KB_DATA=/data PYTHONUNBUFFERED=1
USER 1000:1000
WORKDIR /data
EXPOSE 8110
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8110/', timeout=8)"]
CMD ["kb", "serve", "--host", "0.0.0.0"]
