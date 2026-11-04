#!/bin/sh
set -e

touch /var/log/onleihe.log
# Stream cron job output to docker logs
tail -f /var/log/onleihe.log &

if [ ! -f /data/onleihe.db ]; then
    echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] No database found, running initial crawl..." >> /var/log/onleihe.log 2>&1
    /app/crawl.sh >> /var/log/onleihe.log 2>&1
    echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] Initial crawl done." >> /var/log/onleihe.log 2>&1
else
    echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] Database exists, skipping initial crawl." >> /var/log/onleihe.log 2>&1
fi

# cron -f runs in the foreground as PID 1
exec cron -f
