#!/usr/bin/env bash
# Re-copy the bundled fleet scripts from the greenloop PLUGIN repo (the source of truth).
# Default: a sibling checkout of selran-devloop. Override with GREENLOOP_PLUGIN=/path.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
PLUGIN="${GREENLOOP_PLUGIN:-$HERE/../selran-devloop}"
if [ ! -d "$PLUGIN/skills/greenloop-fleet/scripts" ]; then
  echo "error: greenloop plugin not found at $PLUGIN (set GREENLOOP_PLUGIN=/path/to/selran-devloop)" >&2
  exit 1
fi
cp "$PLUGIN"/skills/greenloop-fleet/scripts/fleet_*.py "$HERE/python/"
cp "$PLUGIN"/scripts/greenloop-sarif.py "$HERE/python/"
echo "synced $(ls "$HERE"/python/*.py | wc -l | tr -d ' ') python files from $PLUGIN"
