#!/bin/sh
set -e

LIBRARIES_FILE=/config/libraries.txt

if [ -f "$LIBRARIES_FILE" ]; then
    while IFS= read -r line || [ -n "$line" ]; do
        case "$line" in
            ''|\#*) continue ;;
        esac
        (cd /data && /app/.venv/bin/onleihe add "$line")
    done < "$LIBRARIES_FILE"
fi

cd /data && /app/.venv/bin/onleihe crawl --all && /app/.venv/bin/onleihe export /web
