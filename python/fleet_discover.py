#!/usr/bin/env python3
"""fleet_discover.py — enumerate the Selran apps under a root folder.

Deterministic glue for the greenloop-fleet skill. Holds NO audit logic — it only
finds repos and emits a fleet manifest the orchestrator (fleet_run.py) and the
aggregator (fleet_rollup.py) consume.

Discovery order:
  1. `selran-app.json` manifests (primary) — the same marker the Launchpad scans,
     at a direct child or one level deeper (NOT the root itself: the root is the
     container of apps, not an app).
  2. Git fallback — any `<root>/*/.git` or `<root>/*/*/.git` directory without a
     manifest is still included so nothing is silently skipped.

Excluded by default: an `archived/` subtree, and the orchestrator's own repo
(`selran-devloop`). Both can be re-included with flags.

Each app also carries a `dirty` flag (uncommitted changes present) — a worktree
audit is cut from the committed tip, so local work in a dirty repo is invisible
and must be surfaced.

Output (stdout): JSON array, one object per app:
  {id, name, repo_path, version, category, tags[], depends_on[], source, dirty}
where source ∈ {"manifest", "git"}. De-duped by resolved repo_path (manifest wins).

Usage:
  fleet_discover.py [--root ~/NeutronDev] [--include-self] [--include-archived]
                    [--only id,id,...] [--exclude id,id,...]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fleet_model as fm  # noqa: E402  (sibling module; path set above)

SELF_REPO_NAME = "selran-devloop"  # the orchestrator's own repo; skipped by default


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-") or "app"


def _resolve(p: str, base: Path) -> Path:
    """Expand ~ and make absolute relative to the manifest's own dir."""
    pp = Path(os.path.expanduser(p))
    return (pp if pp.is_absolute() else (base / pp)).resolve()


def _is_dirty(repo: Path) -> bool:
    """True if the repo has uncommitted changes (invisible to a committed-tip worktree audit)."""
    try:
        cp = subprocess.run(["git", "-C", str(repo), "status", "--porcelain"],
                            capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return False
    return cp.returncode == 0 and bool(cp.stdout.strip())


def _read_manifest(manifest: Path) -> dict | None:
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    base = manifest.parent
    repo_path = data.get("repo_path")
    resolved = _resolve(repo_path, base) if repo_path else base.resolve()
    install = data.get("install") or {}
    depends_on = install.get("depends_on") or data.get("depends_on") or []
    if isinstance(depends_on, str):
        depends_on = [depends_on]
    name = data.get("name") or base.name
    return {
        "id": data.get("id") or _slug(name),
        "name": name,
        "repo_path": str(resolved),
        "version": data.get("version"),
        "category": data.get("category"),
        "tags": data.get("tags") or [],
        "depends_on": list(depends_on),
        "source": "manifest",
        # full manifest kept so fleet_model.normalize_app can extract the cross-app
        # surface (provides / consumes / egress / ports / secrets / db / orchestrator).
        "manifest_raw": data,
    }


def discover(root: Path, *, include_self: bool, include_archived: bool) -> list[dict]:
    root = root.expanduser().resolve()
    by_path: dict[str, dict] = {}

    # 1. selran-app.json manifests (primary). Direct children + one level down —
    #    never the root itself (the root is the container, not an app).
    for manifest in sorted(root.glob("*/selran-app.json")) + sorted(root.glob("*/*/selran-app.json")):
        if not include_archived and "archived" in manifest.parts:
            continue
        app = _read_manifest(manifest)
        if app:
            by_path.setdefault(app["repo_path"], app)  # first/manifest wins

    # 2. Git fallback — repos with a .git DIR but no manifest entry yet (both levels,
    #    symmetric with the manifest glob). Match only .git directories so a worktree's
    #    `.git` *file* can't masquerade as a separate repo.
    for gitdir in sorted(root.glob("*/.git")) + sorted(root.glob("*/*/.git")):
        if not gitdir.is_dir():
            continue
        repo = gitdir.parent.resolve()
        if not include_archived and "archived" in repo.parts:
            continue
        key = str(repo)
        if key in by_path:
            continue
        by_path[key] = {
            "id": _slug(repo.name),
            "name": repo.name,
            "repo_path": key,
            "version": None,
            "category": None,
            "tags": [],
            "depends_on": [],
            "source": "git",
        }

    apps = list(by_path.values())
    if not include_self:
        apps = [a for a in apps if Path(a["repo_path"]).name != SELF_REPO_NAME]
    for a in apps:
        a["dirty"] = _is_dirty(Path(a["repo_path"]))
    # Normalize to the cross-app model (typed contract edges, provides, egress,
    # ports, secrets, db, orchestrator) so every downstream script reads one shape.
    apps = [fm.normalize_app(a) for a in apps]
    apps.sort(key=lambda a: a["id"])
    return apps


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Discover Selran apps under a root folder.")
    ap.add_argument("--root", default="~/NeutronDev", help="folder to scan (default ~/NeutronDev)")
    ap.add_argument("--include-self", action="store_true", help="include the selran-devloop orchestrator repo")
    ap.add_argument("--include-archived", action="store_true", help="include repos under an archived/ subtree")
    ap.add_argument("--only", default="", help="comma-separated app ids to keep (whitelist)")
    ap.add_argument("--exclude", default="", help="comma-separated app ids to drop")
    args = ap.parse_args(argv)

    apps = discover(Path(args.root), include_self=args.include_self, include_archived=args.include_archived)

    only = {s.strip() for s in args.only.split(",") if s.strip()}
    drop = {s.strip() for s in args.exclude.split(",") if s.strip()}
    if only:
        apps = [a for a in apps if a["id"] in only]
    if drop:
        apps = [a for a in apps if a["id"] not in drop]

    json.dump(apps, sys.stdout, indent=2)
    sys.stdout.write("\n")
    dirty = [a["id"] for a in apps if a.get("dirty")]
    print(f"# {len(apps)} app(s) discovered under {Path(args.root).expanduser()}", file=sys.stderr)
    if dirty:
        print(f"# ⚠️ dirty (uncommitted work, invisible to a worktree audit): {', '.join(dirty)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
