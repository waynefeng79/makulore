FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MAKULORE_DATA_DIR=/data \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

RUN pip install --no-cache-dir uv

COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
COPY skills ./skills

RUN uv sync --frozen --no-dev --no-cache

RUN mkdir -p /data

EXPOSE 8000

VOLUME ["/data"]

CMD ["makulore", "serve", "--host", "0.0.0.0", "--port", "8000"]
