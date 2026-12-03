#!/bin/sh
# Clone the four tool repositories into vendor/ (depth 1). Usage: scripts/fetch.sh [OWNER]
set -eu
OWNER="${1:-${CAPSTONE_OWNER:-}}"
if [ -z "$OWNER" ]; then
  echo "usage: scripts/fetch.sh OWNER (or set CAPSTONE_OWNER)" >&2
  exit 2
fi
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
mkdir -p "$ROOT/vendor"
while read -r NAME REF; do
  [ -z "$NAME" ] && continue
  if [ -d "$ROOT/vendor/$NAME" ]; then
    echo "skip $NAME (vendor/$NAME exists)"
    continue
  fi
  git clone --depth 1 --branch "$REF" "https://github.com/$OWNER/$NAME" "$ROOT/vendor/$NAME"
done < "$ROOT/versions.txt"
