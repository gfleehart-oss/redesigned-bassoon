FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

COPY pyproject.toml README.md ./
COPY palletquote ./palletquote
COPY integrations ./integrations
COPY web ./web
COPY config ./config
COPY claude ./claude

RUN pip install --no-cache-dir ".[web]" \
    && useradd --uid 10001 --create-home --shell /usr/sbin/nologin app \
    && chown -R app:app /app

USER app

EXPOSE 8080

# Bind 0.0.0.0:$PORT. Do not run migrations; /healthz does not touch a database.
CMD exec gunicorn --bind "0.0.0.0:${PORT:-8080}" --workers 1 --threads 8 --timeout 120 web.wsgi:app
