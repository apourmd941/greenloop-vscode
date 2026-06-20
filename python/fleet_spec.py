#!/usr/bin/env python3
"""fleet_spec.py — the fleet's intended-topology source of truth (Step 1).

A per-app `selran-app.json` only describes ONE app, and `spec-bootstrap` only
reconstructs ONE app's spec — so a wrong shared assumption gets independently
ratified in N per-app specs and never caught. This script materializes a single
SYSTEM contract every app is then audited AGAINST:

  - load `fleet-spec.json` if it already exists (human-confirmed, authoritative); else
  - SYNTHESIZE a draft from the discovered manifests (marked `inferred: true`),
    so there is always a topology to check seams against.

It writes `fleet-spec.json` (schema `greenloop-fleet-spec/1`) + `SYSTEM.md`. The
orchestrator is a first-class node; egress/ports/secrets/shared-DB are carried.

Usage:
  fleet_spec.py --manifest fleet-manifest.json --out-dir ~/.greenloop/fleet
                [--spec path/to/fleet-spec.json]   # existing authoritative spec
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fleet_model as fm  # noqa: E402


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Materialize the fleet's intended topology (fleet-spec.json + SYSTEM.md).")
    ap.add_argument("--manifest", required=True, help="fleet manifest JSON (from fleet_discover.py)")
    ap.add_argument("--out-dir", required=True, help="directory to write fleet-spec.json + SYSTEM.md")
    ap.add_argument("--spec", default=None, help="existing authoritative fleet-spec.json to load (optional)")
    args = ap.parse_args(argv)

    apps = fm.load_manifest(args.manifest)
    spec, synthesized = fm.load_or_synthesize_spec(args.spec, apps)
    conf = fm.graph_confidence(apps)

    out = Path(args.out_dir).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    (out / "fleet-spec.json").write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")
    (out / "SYSTEM.md").write_text(fm.render_system_md(spec), encoding="utf-8")

    print(f"{'SYNTHESIZED draft' if synthesized else 'loaded'} fleet-spec: "
          f"{len(spec.get('edges', []))} edges, orchestrator={spec.get('orchestrator')!r}; "
          f"graph-confidence={conf['score']} "
          f"({conf['declared_edges']} declared / {conf['contracted_edges']} contracted of {conf['edges']}); "
          f"wrote {out / 'fleet-spec.json'}", file=sys.stderr)
    if conf["dangling_edges"]:
        dangs = ", ".join(f"{e['from']}→{e['to']}" for e in conf["dangling_edges"])
        print(f"# ⚠️ dangling edges (target not a discovered app — typo/rename/external): {dangs}", file=sys.stderr)
    if synthesized:
        print("# ⚠️ spec is INFERRED from manifests — confirm/correct it into the real system contract.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
