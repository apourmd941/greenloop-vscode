#!/usr/bin/env bash
# Refresh the bundled fleet scripts from the greenloop PLUGIN repo (the source of truth).
# Default: a sibling checkout of selran-devloop. Override with GREENLOOP_PLUGIN=/path.
#
# CI-safe: if the plugin repo isn't present (e.g. on GitHub Actions), this is a NO-OP —
# the committed python/ copies are used as-is. It only ever REFRESHES when the plugin
# is available locally; it never fails the build for its absence.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
PLUGIN="${GREENLOOP_PLUGIN:-$HERE/../selran-devloop}"
if [ ! -d "$PLUGIN/skills/greenloop-fleet/scripts" ]; then
  echo "sync-python: plugin not found at $PLUGIN — using committed python/ as-is (fine for CI)." >&2
  exit 0
fi
cp "$PLUGIN"/skills/greenloop-fleet/scripts/fleet_*.py "$HERE/python/"
cp "$PLUGIN"/scripts/greenloop-sarif.py "$HERE/python/"
echo "sync-python: refreshed $(ls "$HERE"/python/*.py | wc -l | tr -d ' ') files from $PLUGIN" >&2
