FROM python:3.12-slim

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends cron \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir uv

COPY pyproject.toml uv.lock ./
RUN uv sync --no-dev --frozen --no-install-project

COPY onleihe.py crawl.sh entrypoint.sh ./
RUN uv sync --no-dev --frozen
RUN chmod +x crawl.sh entrypoint.sh

# Daily at 03:00 UTC — edit the time here if needed
RUN echo "0 3 * * * root /app/crawl.sh >> /var/log/onleihe.log 2>&1" \
    > /etc/cron.d/onleihe \
    && chmod 0644 /etc/cron.d/onleihe

ENV PATH="/app/.venv/bin:$PATH"

ENTRYPOINT ["./entrypoint.sh"]
