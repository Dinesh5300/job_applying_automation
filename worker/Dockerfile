FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.11.28 /uv /uvx /bin/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app

COPY db /app/db
COPY worker/pyproject.toml worker/uv.lock /app/worker/
COPY worker/app /app/worker/app

RUN cd /app/worker && uv sync --frozen --no-dev

ENV PATH="/app/worker/.venv/bin:$PATH" \
    PYTHONPATH=/app/worker

WORKDIR /app/worker

RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /app/data/packages /app/data/base_resumes \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
