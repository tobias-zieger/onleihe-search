#!/bin/sh
set -e

touch /var/log/onleihe.log
# Stream cron job output to docker logs
tail -f /var/log/onleihe.log &

# Crawl the first (highest-priority) library immediately without random delay,
# so the UI is populated as soon as the container starts.
echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] Running startup crawl..." >> /var/log/onleihe.log 2>&1
/app/crawl.sh nodelay >> /var/log/onleihe.log 2>&1
echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] Startup crawl done." >> /var/log/onleihe.log 2>&1

# cron -f runs in the foreground as PID 1
exec cron -f
