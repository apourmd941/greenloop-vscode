#!/usr/bin/env python3
"""fleet_orchestrate.py — ONE command that runs the whole fleet flow in order, with
the cross-app contract pass ALWAYS included.

The failure this fixes: the phases are separate scripts, and a user who runs only
`fleet_run.py all` + `fleet_rollup.py` gets a verdict labelled "per-repo green —
cross-app contracts UNVERIFIED" because nothing forced `fleet_contracts.py` to run.
The cross-app value (the entire point of the fleet) was opt-in and usually skipped.
This orchestrator removes that footgun: contracts + manifest validation run every
time, before the roll-up.

Flow (in order):
  1. discover            → fleet-manifest.json
  2. fleet_spec          → fleet-spec.json + SYSTEM.md (intended topology)
  3. fleet_run all       → per-repo audit sweep   [ONLY with --audit; this is the spend]
  4. fleet_contracts     → static cross-seam + manifest checks   [ALWAYS]
  5. fleet_integration   → live seam probes        [ONLY with --integration plan|running|bringup]
  6. fleet_rollup        → AUDIT_FLEET.md + fleet-status.json     [ALWAYS, ingests 4 & 5]

DEFAULT is the FREE static pass: discover → spec → contracts → rollup. No spend, no
processes — exactly the safe pass to run first on a real fleet to see what the
cross-app layer surfaces. Add --audit for the per-repo deep audit (incurs spend);
the sweep runs at --scope full so history-bearing repos aren't silently shallow.

Usage:
  fleet_orchestrate.py [--root ~/NeutronDev] [--out-dir ~/.greenloop/fleet]
                       [--audit] [--scope full|auto] [--concurrency N] [--fleet-budget USD]
                       [--dry-run] [--integration none|plan|running|bringup]
                       [--manifest PATH] [--spec PATH]
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PY = sys.executable


def _step(label: str, script: str, *args, stdout_path: Path | None = None) -> int:
    cmd = [PY, str(HERE / script), *[str(a) for a in args]]
    print(f"\n──▶ {label}: {script} {' '.join(str(a) for a in args)}", file=sys.stderr)
    if stdout_path is not None:
        with open(stdout_path, "w", encoding="utf-8") as fh:
            cp = subprocess.run(cmd, text=True, stdout=fh)
    else:
        cp = subprocess.run(cmd, text=True)
    if cp.returncode not in (0, 1):     # 1 = "not green / findings present" (expected), >1 = real failure
        print(f"  ⚠️ {script} exited {cp.returncode}", file=sys.stderr)
    return cp.returncode


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Run the whole greenloop-fleet flow with cross-app checks always on.")
    ap.add_argument("--root", default="~/NeutronDev", help="folder to discover apps under")
    ap.add_argument("--out-dir", default="~/.greenloop/fleet", help="where fleet artifacts are written")
    ap.add_argument("--manifest", default=None, help="reuse an existing manifest instead of re-discovering")
    ap.add_argument("--audit", action="store_true",
                    help="ALSO run the per-repo audit sweep (incurs API spend); default is a free static pass")
    ap.add_argument("--scope", choices=("full", "auto"), default="full", help="audit scope for the sweep (default full)")
    ap.add_argument("--concurrency", type=int, default=3)
    ap.add_argument("--fleet-budget", type=float, default=200.0)
    ap.add_argument("--dry-run", action="store_true", help="rehearse the audit sweep with no spend")
    ap.add_argument("--integration", choices=("none", "plan", "running", "bringup"), default="none",
                    help="also run live integration verification (default none; 'plan' is safe/no-process)")
    ap.add_argument("--spec", default=None, help="existing authoritative fleet-spec.json")
    args = ap.parse_args(argv)

    out = Path(args.out_dir).expanduser()
    out.mkdir(parents=True, exist_ok=True)

    # Clear stale per-round derived artifacts up front. The output dir is reused
    # across runs (in the extension it's persistent globalStorage), so without this
    # a static pass inherits a prior run's fleet-integration.json — and the roll-up
    # ingests it, falsely reporting old integration findings + verification_level=
    # integration. These four are ALWAYS regenerated below (integration only when
    # requested); the manifest/spec are not touched.
    for stale in ("fleet-contracts.json", "fleet-integration.json", "fleet-status.json", "AUDIT_FLEET.md"):
        try:
            (out / stale).unlink()
        except FileNotFoundError:
            pass

    manifest = Path(args.manifest).expanduser() if args.manifest else out / "fleet-manifest.json"

    # 1. discover (unless reusing a manifest)
    if not args.manifest:
        rc = _step("discover", "fleet_discover.py", "--root", args.root, stdout_path=manifest)
        if rc != 0:
            print("error: discovery failed", file=sys.stderr)
            return 2
    try:
        n_apps = len(json.loads(manifest.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        print(f"error: no usable manifest at {manifest}", file=sys.stderr)
        return 2
    print(f"  {n_apps} app(s) in manifest", file=sys.stderr)

    # 2. intended topology
    spec_args = ["--manifest", manifest, "--out-dir", out] + (["--spec", args.spec] if args.spec else [])
    _step("fleet-spec", "fleet_spec.py", *spec_args)

    # 3. per-repo audit sweep (ONLY with --audit — this is the spend)
    if args.audit:
        run_args = ["all", "--manifest", manifest, "--concurrency", args.concurrency,
                    "--fleet-budget", args.fleet_budget, "--scope", args.scope]
        if args.dry_run:
            run_args.append("--dry-run")
        _step("audit sweep", "fleet_run.py", *run_args)
    else:
        print("  (skipping per-repo audit sweep — static pass only; add --audit to run the deep audit)", file=sys.stderr)

    # 4. static cross-seam + manifest checks — ALWAYS (this is the fix: never skipped)
    rc_contracts = _step("contracts", "fleet_contracts.py", "--manifest", manifest, "--out-dir", out)
    if rc_contracts != 0 or not (out / "fleet-contracts.json").exists():
        # A crashed/failed contracts step must NOT silently downgrade the verdict to
        # "cross-app contracts UNVERIFIED" — that is the whole value of the fleet run.
        print("error: contract check failed or produced no fleet-contracts.json "
              f"(exit {rc_contracts}); refusing to roll up an untrustworthy verdict.", file=sys.stderr)
        return 2

    # 5. live integration (optional)
    if args.integration != "none":
        _step("integration", "fleet_integration.py", "--manifest", manifest, "--out-dir", out, "--mode", args.integration)

    # 6. roll-up — ALWAYS last; ingests contracts (+ integration) into the verdict
    _step("roll-up", "fleet_rollup.py", "--manifest", manifest, "--out-dir", out)

    try:
        fs = json.loads((out / "fleet-status.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        print("error: roll-up produced no fleet-status.json", file=sys.stderr)
        return 2
    t = fs["totals_open"]
    print(f"\n══════════════════════════════════════════════════════════════", file=sys.stderr)
    print(f" {fs['verdict_label']}", file=sys.stderr)
    print(f" verification={fs['verification_level']} · {fs['audited_count']}/{fs['app_count']} audited · "
          f"open {t['critical']}c/{t['high']}h (cross-app {fs['totals_open_cross_app']['critical']}c/"
          f"{fs['totals_open_cross_app']['high']}h) · graph-confidence {fs['graph_confidence']['score']}", file=sys.stderr)
    print(f" report: {out / 'AUDIT_FLEET.md'}", file=sys.stderr)
    print(f"══════════════════════════════════════════════════════════════", file=sys.stderr)
    return 0 if fs.get("fleet_green") else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
