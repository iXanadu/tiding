#!/bin/bash
# LOG-ROTATE-1: copy-then-truncate rotation for the service's stdout/stderr.
#
# launchd holds the log files open for the server's whole life. A rename
# rotation (newsyslog) leaves the server writing to the renamed, then deleted,
# file and the live path stays empty until the next restart. Both descriptors
# are opened in append mode, so truncating in place is safe: the server's next
# write lands at the new end of file. Lines written between the copy and the
# truncate (a few milliseconds) are lost; that is the cost of copy-truncate.
#
# Usage: rotate-logs.sh [LOG_DIR]   (default /opt/srv/engram/logs)
# Env:   ROTATE_MAX_KB (default 10240), ROTATE_KEEP (default 5)
set -euo pipefail

dir="${1:-/opt/srv/engram/logs}"
max_kb="${ROTATE_MAX_KB:-10240}"
keep="${ROTATE_KEEP:-5}"

for f in "$dir/engram.log" "$dir/engram.err"; do
    [ -f "$f" ] || continue
    bytes=$(stat -f%z "$f" 2>/dev/null || stat -c%s "$f")
    [ $((bytes / 1024)) -ge "$max_kb" ] || continue
    rm -f "$f.$((keep - 1)).gz"
    for ((i = keep - 2; i >= 0; i--)); do
        [ -f "$f.$i.gz" ] && mv "$f.$i.gz" "$f.$((i + 1)).gz"
    done
    cp -p "$f" "$f.0"
    : > "$f"
    gzip -f "$f.0"
    echo "$(date -u +%FT%TZ) rotated $f ($bytes bytes)"
done
