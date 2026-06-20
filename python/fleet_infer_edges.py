#!/usr/bin/env python3
"""fleet_infer_edges.py — propose cross-app edges from CODE evidence (Step P3b).

The contract graph is only as good as the hand-declared `depends_on`/`consumes`.
When apps don't declare their seams, the cross-app checker is starved (the real-fleet
symptom: 5 name-only edges, 0 multi-app clusters, graph-confidence 0.5). This script
mines each repo for evidence that it references ANOTHER app — that app's id appearing
in code/config, or another app's declared port — and proposes LOW-CONFIDENCE
candidate edges.

Design rule (honesty): inference PROPOSES, a human CONFIRMS, the manifest DECLARES,
and `fleet_contracts.py` VERIFIES. So this writes a separate `fleet-inferred-edges.json`
suggestion artifact — it does NOT silently inject guesses into the verified contract
findings (that would blur "verified" with "guessed"). Promote confirmed candidates to
typed `consumes` entries in the manifest, then the contract check has real seams.

Evidence sources, conservative to limit noise:
  - another app's **id** appearing as a token in this repo's tracked files (ids with a
    hyphen / ≥6 chars only — avoids matching common words), excluding this app's own manifest;
  - another app's declared **port** number appearing in this repo.

Uses `git grep` (tracked files only, respects .gitignore). Edges already declared in
the manifest are skipped.

Usage:
  fleet_infer_edges.py --manifest fleet-manifest.json --out-dir ~/.greenloop/fleet
                       [--max-evidence 3]
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fleet_model as fm  # noqa: E402


def _ports(app: dict) -> set[str]:
    out: set[str] = set()
    ep = app.get("endpoint") or {}
    vals = [ep.get("port")] + list((app.get("ports") or {}).values())
    for v in vals:
        if isinstance(v, dict):
            vals.extend(v.values())
            continue
        if v is not None and str(v).isdigit() and len(str(v)) >= 4:   # real port, not a tiny int
            out.add(str(v))
    return out


def _git_grep(repo: Path, token: str, *, fixed=True, max_hits=3) -> list[str]:
    """Return up to max_hits 'file:line: text' results for token in tracked files."""
    cmd = ["git", "-C", str(repo), "grep", "-nI", "--max-count=2"]
    if fixed:
        cmd.append("-F")
    cmd += ["-e", token, "--", ".", ":!selran-app.json"]
    try:
        cp = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return []
    if cp.returncode not in (0, 1):     # 1 = no match (fine), >1 = error
        return []
    return [ln.strip()[:160] for ln in cp.stdout.splitlines()[:max_hits] if ln.strip()]


def infer(apps: list[dict], *, max_evidence: int = 3) -> list[dict]:
    idx = fm.index(apps)
    declared = {(e["from"], e["to"]) for e in fm.all_edges(apps)}
    # only strong, low-ambiguity id tokens
    id_targets = {a["id"]: a for a in apps if ("-" in a["id"] or len(a["id"]) >= 6)}
    port_targets = {p: a for a in apps for p in _ports(a)}

    candidates: list[dict] = []
    for a in apps:
        repo = Path(a["repo_path"])
        if not (repo / ".git").exists():
            continue
        proposed: dict[str, dict] = {}     # to_id -> candidate

        for tid, ta in id_targets.items():
            if tid == a["id"] or (a["id"], tid) in declared:
                continue
            hits = _git_grep(repo, tid, max_hits=max_evidence)
            if hits:
                proposed.setdefault(tid, {"to": tid, "kind": "inferred", "signals": [], "evidence": []})
                proposed[tid]["signals"].append("id-reference")
                proposed[tid]["evidence"] += [{"signal": f"id '{tid}'", "hit": h} for h in hits]

        for port, ta in port_targets.items():
            tid = ta["id"]
            if tid == a["id"] or (a["id"], tid) in declared or tid in proposed:
                continue
            hits = _git_grep(repo, port, max_hits=max_evidence)
            # require the port to look intentional (paired with host/url/localhost nearby is ideal,
            # but keep it simple: any tracked-file reference to another app's real port)
            if hits:
                proposed.setdefault(tid, {"to": tid, "kind": "inferred", "signals": [], "evidence": []})
                proposed[tid]["signals"].append(f"port-{port}")
                proposed[tid]["evidence"] += [{"signal": f"port {port}", "hit": h} for h in hits]

        for tid, cand in proposed.items():
            candidates.append({
                "from": a["id"], "to": tid, "kind": "inferred",
                "confidence": "medium" if len(set(cand["signals"])) > 1 else "low",
                "signals": sorted(set(cand["signals"])),
                "evidence": cand["evidence"][:max_evidence],
                "suggested_manifest_edge": {"id": tid, "range": "^<producer-version>", "surface": "<route-or-topic>"},
            })
    candidates.sort(key=lambda c: (c["from"], c["to"]))
    return candidates


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Propose cross-app edges from code evidence (low-confidence candidates).")
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--max-evidence", type=int, default=3)
    ap.add_argument("--generated", default="")
    args = ap.parse_args(argv)

    apps = fm.load_manifest(args.manifest)
    candidates = infer(apps, max_evidence=args.max_evidence)
    doc = {
        "schema": "greenloop-fleet-inferred-edges/1",
        "generated": args.generated or _dt.datetime.now().isoformat(timespec="seconds"),
        "note": "CANDIDATES from code evidence — confirm, then promote to typed `consumes` in the "
                "manifest so fleet_contracts.py can VERIFY them. Not auto-injected into contract findings.",
        "declared_edges": len(fm.all_edges(apps)),
        "candidate_count": len(candidates),
        "candidates": candidates,
    }
    out = Path(args.out_dir).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    (out / "fleet-inferred-edges.json").write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    print(f"edge inference: {len(candidates)} candidate edge(s) from code evidence "
          f"({doc['declared_edges']} already declared); wrote {out / 'fleet-inferred-edges.json'}. "
          f"Confirm + add to manifests to make them verifiable.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
