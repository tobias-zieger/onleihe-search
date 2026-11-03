#!/bin/sh
set -e

touch /var/log/onleihe.log
# Stream cron job output to docker logs
tail -f /var/log/onleihe.log &

echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] Initial run..." >> /var/log/onleihe.log 2>&1
/app/crawl.sh >> /var/log/onleihe.log 2>&1
echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] Initial run done." >> /var/log/onleihe.log 2>&1

# cron -f runs in the foreground as PID 1
exec cron -f
