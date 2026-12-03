FROM ghcr.io/astral-sh/uv:0.13.7 AS uv
FROM python:3.13.18-slim-bookworm AS base

COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy
WORKDIR /app

COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --locked --no-dev

FROM base AS worker
RUN apt-get update \
    && apt-get install -y --no-install-recommends poppler-utils tesseract-ocr tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*
COPY app/ app/
USER 65534:65534
CMD [".venv/bin/python", "-m", "app.extraction_worker"]

FROM base AS api
COPY app/ app/
COPY alembic.ini ./
COPY migrations/ migrations/
EXPOSE 8000
CMD [".venv/bin/uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
