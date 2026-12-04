FROM python:3.12-slim

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends cron util-linux \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir uv

COPY pyproject.toml uv.lock ./
RUN uv sync --no-dev --frozen --no-install-project

COPY onleihe.py crawl.sh entrypoint.sh ./
RUN uv sync --no-dev --frozen
RUN chmod +x crawl.sh entrypoint.sh

# Hourly round-robin: crawls one library per hour at a random minute (chosen
# by the script itself via sleep), so the load is spread across the day.
RUN echo "0 * * * * root /app/crawl.sh >> /var/log/onleihe.log 2>&1" \
    > /etc/cron.d/onleihe \
    && chmod 0644 /etc/cron.d/onleihe

ENV PATH="/app/.venv/bin:$PATH"

# Default entrypoint runs the crawler + cron. The serve container overrides
# the command to ["onleihe", "serve", ...] and skips this entrypoint.
ENTRYPOINT ["./entrypoint.sh"]
CMD []
