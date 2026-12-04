#!/bin/sh
set -e

LIBRARIES_ALL_FILE=/config/libraries-all.txt
LIBRARIES_FILE=/config/libraries.txt
SKIP_DELAY=${1:-}  # pass "nodelay" to skip the random sleep (used on first start)

# Acquire exclusive lock; exit silently if another crawl is still running.
exec 9>/var/lock/onleihe-crawl.lock
flock -n 9 || {
    echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] Crawl already running, skipping."
    exit 0
}

# Register all libraries and mark personal ones.
(cd /data && /app/.venv/bin/onleihe auto-add-and-mark \
    --all-file  "$LIBRARIES_ALL_FILE" \
    --mine-file "$LIBRARIES_FILE") || \
    echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] Warning: auto-add-and-mark failed."

# Spread load: sleep a random number of seconds within the hour.
# Skipped on the very first run so the initial library is crawled immediately.
if [ "$SKIP_DELAY" != "nodelay" ]; then
    sleep $(python3 -c "import random; print(random.randint(0, 3599))")
fi

cd /data && /app/.venv/bin/onleihe crawl --next
