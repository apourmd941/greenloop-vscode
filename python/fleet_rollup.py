#!/usr/bin/env python3
"""fleet_rollup.py — combine every app's audit + the cross-app checks into one report.

Deterministic glue for the greenloop-fleet skill. Reads each repo's
`.audit/status.json` (schema greenloop-status/1) and `.devloop/last-run.json`,
plus the cross-app layer's `fleet-contracts.json` (static seam checks) and
`fleet-integration.json` (live seam checks) if present, then emits:
  - fleet-status.json  (schema greenloop-fleet-status/2) — machine readable
  - AUDIT_FLEET.md     — human readable roll-up

It performs NO auditing; it only aggregates artifacts the per-repo engine and the
cross-app scripts wrote.

GREEN, redefined (this is the v2 change). A pile of green repos is NOT a green
system. The fleet verdict is now a conjunction:

    fleet_green = (every audited repo: open.critical==0 and open.high==0)
                  AND (no open critical/high CROSS-APP finding)
                  AND (the cross-app layer actually ran — contracts at minimum)

When the cross-app layer hasn't run, the verdict is explicitly relabeled
"per-repo green (cross-app contracts UNVERIFIED)" and `fleet_green=false`, so N
green repos are never mistaken for an interoperating system. `per_repo_green` is
preserved as a separate field for anyone who wants the old number.

SCHEMA-DRIFT GUARD: status.json carries severity counts at the TOP LEVEL `open`
(canonical). Older CI templates read nested `.findings.open.*` (a fixed fail-open
bug). Both shapes are tolerated; a status.json with NEITHER is "incomplete".

Usage:
  fleet_rollup.py --manifest fleet-manifest.json --out-dir <dir>
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fleet_model as fm  # noqa: E402

SEVS = fm.SEVS
SEV_RANK = fm.SEV_RANK


def _open_block(status: dict) -> dict | None:
    raw = (status.get("findings") or {}).get("open")
    if not isinstance(raw, dict):
        raw = status.get("open")
    return raw if isinstance(raw, dict) else None


def _load_json(path: Path) -> dict | list | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _norm_pattern(text: str) -> str:
    return re.sub(r"\s+", " ", str(text).strip().lower())


def collect(app: dict) -> dict:
    """Read one app's audit artifacts into a normalized row (unchanged per-repo logic)."""
    repo = Path(app["repo_path"])
    status = _load_json(repo / ".audit" / "status.json")
    last = _load_json(repo / ".devloop" / "last-run.json") or {}
    ob = _open_block(status) if isinstance(status, dict) else None
    row = {
        "id": app["id"],
        "name": app.get("name") or app["id"],
        "repo_path": str(repo),
        "depends_on": app.get("depends_on") or [],
        "dirty": bool(app.get("dirty")),
        "audited": isinstance(status, dict),
        "open_present": ob is not None,
        "open": {s: int(ob.get(s, 0) or 0) for s in SEVS} if ob else {s: 0 for s in SEVS},
        "total_findings": None, "challenged": None, "refuted": None, "profile": None,
        "commit": None, "date": None, "coverage_confidence": None,
        "could_not_verify": [], "high_findings": [], "patterns": [],
        "findings_list": None, "findings_detail_missing": False,
        "stop_reason": last.get("stop_reason"),
    }
    if isinstance(status, dict):
        for k in ("total_findings", "challenged", "refuted", "profile", "commit", "date", "coverage_confidence"):
            row[k] = status.get(k, row.get(k))
        row["could_not_verify"] = status.get("could_not_verify") or []
        row["high_findings"] = status.get("high_findings") or []
        row["patterns"] = status.get("patterns") or []
        row["findings_list"] = status.get("findings_list")

    # Count-sync guard: open counts say work exists, but no finding DETAIL is present
    # (neither high_findings[] nor findings_list[]) → the status.json is structurally
    # incomplete; the fix queue / dashboard / audit-fix would be EMPTY despite the
    # counts. Flag it instead of silently treating the counts as actionable (or, worse,
    # letting a repo read green-ish with hidden work).
    _workish = row["open_present"] and (row["open"]["critical"] + row["open"]["high"]) > 0
    _detail = bool(row["high_findings"]) or isinstance(row.get("findings_list"), list)
    row["findings_detail_missing"] = bool(_workish and not _detail)

    row["green"] = row["open_present"] and row["open"]["critical"] == 0 and row["open"]["high"] == 0
    sr = (row["stop_reason"] or "").lower()
    if not row["audited"]:
        row["state"] = "unaudited"
    elif not row["open_present"]:
        row["state"] = "incomplete"
    elif row["findings_detail_missing"]:
        row["state"] = "incomplete-structure"   # open counts but no finding detail → status.json corrupt/partial
    elif sr.startswith("green") or row["green"]:
        row["state"] = "green"
    elif sr.startswith("stuck"):
        row["state"] = "stuck"
    elif sr.startswith("budget"):
        row["state"] = "budget"
    elif "error" in sr:
        row["state"] = "error"
    else:
        row["state"] = "needs-pass"
    return row


def rollup(apps: list[dict], generated: str, cross_app: list[dict] | None = None,
           verification_level: str = "per-repo") -> dict:
    rows = [collect(a) for a in apps]
    cross_app = cross_app or []

    # severity totals = per-app open + cross-app (edge/system) findings
    per_app_totals = {s: sum(r["open"][s] for r in rows) for s in SEVS}
    edge_open = {s: sum(1 for f in cross_app if f.get("severity") == s) for s in SEVS}
    totals = {s: per_app_totals[s] + edge_open[s] for s in SEVS}

    audited = [r for r in rows if r["audited"]]
    per_repo_green = bool(audited) and all(r["green"] for r in audited)
    cross_app_clean = edge_open["critical"] == 0 and edge_open["high"] == 0
    cross_app_ran = verification_level in ("contracts", "integration")
    # The redefined conjunction: a green system requires the seams to be checked AND clean.
    fleet_green = per_repo_green and cross_app_clean and cross_app_ran

    if fleet_green:
        verdict_label = (f"FLEET GREEN (cross-app {verification_level} verified)")
    elif per_repo_green and not cross_app_ran:
        verdict_label = "per-repo green — cross-app contracts UNVERIFIED"
    elif per_repo_green and not cross_app_clean:
        verdict_label = "per-repo green, but CROSS-APP CONTRACTS BROKEN"
    else:
        verdict_label = "NOT GREEN"

    # cross-app recurring patterns — cluster from the STRONGEST signal available, not
    # just the (usually empty) per-app free-text patterns[]. Three sources, merged:
    #   1. cross-app finding fingerprint  — deterministic, exact (contract/integration)
    #   2. per-app high-finding category  — structured, populated by the engine
    #   3. free-text patterns[]           — heuristic fallback
    # Clustering on category is what surfaces fleet-wide themes (e.g. the same class of
    # bug in N apps) that free-text alone misses → that's why recurring was always 0.
    pat_clusters: dict[str, set] = defaultdict(set)
    pat_label: dict[str, str] = {}
    pat_source: dict[str, str] = {}

    def _add(key: str, app_ids, label: str, source: str) -> None:
        ids = {a for a in (app_ids if isinstance(app_ids, (set, list, tuple)) else [app_ids]) if a}
        if not ids:
            return
        pat_clusters[key] |= ids
        pat_label.setdefault(key, label)
        pat_source.setdefault(key, source)

    for f in cross_app:                                          # 1. fingerprint
        fp = f.get("fingerprint")
        if fp:
            _add("fp:" + str(fp), f.get("affected") or [f.get("owner_repo")],
                 f"{f.get('kind')}: {f.get('title')}", "contract")
    for r in rows:                                               # 2. category, 3. free-text
        for f in r["high_findings"]:
            cat = f.get("category")
            if cat:
                _add("cat:" + _norm_pattern(cat), r["id"], str(cat).strip(), "category")
        for p in r["patterns"]:
            kk = _norm_pattern(p)
            if kk:
                _add("txt:" + kk, r["id"], str(p).strip(), "free-text")

    recurring = sorted(
        ({"pattern": pat_label[k], "apps": sorted(v), "count": len(v), "source": pat_source[k]}
         for k, v in pat_clusters.items() if len(v) >= 2),
        key=lambda x: (-x["count"], x["pattern"]))

    # shared-dependency awareness (reverse graph over typed edges)
    rev = fm.reverse_consumers(apps)
    shared_deps = sorted(({"dependency": dep, "consumers": sorted(v), "count": len(v)}
                          for dep, v in rev.items() if len(v) >= 2),
                         key=lambda x: (-x["count"], x["dependency"]))
    shared_root_ids = {d["dependency"] for d in shared_deps}

    # shared-secret trust boundaries (rotate-once-affects-many)
    sec_owners: dict[str, set] = defaultdict(set)
    for a in apps:
        for s in a.get("secrets", []):
            sec_owners[s].add(a["id"])
    shared_secrets = sorted(({"secret": s, "apps": sorted(v), "count": len(v)}
                             for s, v in sec_owners.items() if len(v) >= 2),
                            key=lambda x: (-x["count"], x["secret"]))

    # DAG ordering inputs: producers/roots get a lower rank (fix earlier)
    order, cycles = fm.toposort(apps)
    rank = {aid: i for i, aid in enumerate(order)}
    cons_count = {a["id"]: len(rev.get(a["id"], ())) for a in apps}

    # global fix queue = per-app high_findings + cross-app crit/high findings,
    # ordered: severity → upstream/root first (low dep_rank) → higher blast-radius → id
    queue: list[dict] = []
    for r in rows:
        for f in r["high_findings"]:
            owner = r["id"]
            queue.append({
                "scope": "app", "app": owner, "repo_path": r["repo_path"],
                "severity": str(f.get("severity", "high")).lower(), "title": f.get("title"),
                "location": f.get("location"), "category": f.get("category"),
                "effort": f.get("effort"), "status": f.get("status"),
                "dep_rank": rank.get(owner, 10**9), "shared_root": owner in shared_root_ids,
                "consumer_count": cons_count.get(owner, 0), "affected": [owner],
            })
    for f in cross_app:
        if f.get("severity") not in ("critical", "high"):
            continue
        owner = f.get("owner_repo")
        aff = f.get("affected") or ([owner] if owner else [])
        queue.append({
            "scope": "cross-app", "app": owner, "kind": f.get("kind"),
            "severity": f["severity"], "title": f.get("title"), "subject": f.get("subject"),
            "affected": aff, "category": f.get("category"),
            "dep_rank": min([rank.get(x, 10**9) for x in aff] or [10**9]),
            "shared_root": bool(set(aff) & shared_root_ids),
            "consumer_count": max([cons_count.get(x, 0) for x in aff] or [0]),
        })
    queue.sort(key=lambda f: (SEV_RANK.get(f["severity"], SEV_RANK["high"]),
                              0 if f["scope"] == "cross-app" else 1,   # seam fixes first within a severity
                              f.get("dep_rank", 10**9), -f.get("consumer_count", 0),
                              f.get("app") or "", f.get("title") or ""))

    return {
        "schema": "greenloop-fleet-status/2",
        "generated": generated,
        "fleet_green": fleet_green,
        "per_repo_green": per_repo_green,
        "cross_app_clean": cross_app_clean,
        "verification_level": verification_level,     # per-repo | contracts | integration
        "verdict_label": verdict_label,
        "app_count": len(rows),
        "audited_count": len(audited),
        "totals_open": totals,
        "totals_open_per_app": per_app_totals,
        "totals_open_cross_app": edge_open,
        "graph_confidence": fm.graph_confidence(apps),
        "dependency_cycles": cycles,
        "states": {st: sum(1 for r in rows if r["state"] == st)
                   for st in ("green", "needs-pass", "incomplete", "incomplete-structure",
                              "stuck", "budget", "error", "unaudited")},
        "dirty_apps": [r["id"] for r in rows if r["dirty"]],
        "apps": rows,
        "recurring_patterns": recurring,
        "shared_dependencies": shared_deps,
        "shared_secrets": shared_secrets,
        "cross_app_findings": cross_app,
        "fix_queue": queue,
    }


def render_md(fs: dict) -> str:
    L = ["# Fleet Audit — AUDIT_FLEET.md\n", f"_Generated {fs['generated']}_\n"]
    icon = "🟢" if fs["fleet_green"] else ("🟡" if fs["per_repo_green"] else "🔴")
    t = fs["totals_open"]
    L.append(f"{icon} **{fs['verdict_label']}** — {fs['audited_count']}/{fs['app_count']} apps audited · "
             f"verification: **{fs['verification_level']}** · "
             f"open: {t['critical']} crit, {t['high']} high, {t['medium']} med, {t['low']} low "
             f"(per-app {fs['totals_open_per_app']['critical']}c/{fs['totals_open_per_app']['high']}h · "
             f"cross-app {fs['totals_open_cross_app']['critical']}c/{fs['totals_open_cross_app']['high']}h)\n")
    gc = fs["graph_confidence"]
    L.append(f"\n> Graph confidence **{gc['score']}** — {gc['declared_edges']} declared / "
             f"{gc['contracted_edges']} contracted of {gc['edges']} edges"
             + (f"; {len(gc['manifestless_repos'])} manifest-less repo(s)" if gc["manifestless_repos"] else "")
             + (f"; ⚠️ dangling: {', '.join(e['from']+'→'+e['to'] for e in gc['dangling_edges'])}" if gc["dangling_edges"] else "")
             + ". DAG-based ordering is only as trustworthy as this number.\n")
    if fs["verification_level"] == "per-repo":
        L.append("\n> ⚠️ **Cross-app contracts were NOT checked.** This verdict reflects each repo "
                 "in isolation — run `fleet_contracts.py` (and `fleet_integration.py`) before "
                 "trusting it as system-level correctness.\n")
    if fs["dependency_cycles"]:
        L.append("\n> ⚠️ **Dependency cycles** (no safe build/fix order): "
                 + "; ".join(" → ".join(c) for c in fs["dependency_cycles"]) + "\n")
    if fs["dirty_apps"]:
        L.append(f"\n> ⚠️ Dirty working trees (uncommitted work invisible to the audit): "
                 f"{', '.join(fs['dirty_apps'])}\n")

    L.append("\n## Apps\n| App | State | Crit | High | Med | Low | Profile | Commit |")
    L.append("|---|---|--:|--:|--:|--:|---|---|")
    for r in sorted(fs["apps"], key=lambda r: (r["green"], r["id"])):
        o = r["open"]
        L.append(f"| {r['name']} | {r['state']} | {o['critical']} | {o['high']} | "
                 f"{o['medium']} | {o['low']} | {r['profile'] or '—'} | {(r['commit'] or '')[:9] or '—'} |")

    caf = fs["cross_app_findings"]
    if caf:
        L.append(f"\n## Cross-app contract findings — {len(caf)}\n")
        L.append("| Sev | Kind | Subject | Finding |")
        L.append("|---|---|---|---|")
        for f in sorted(caf, key=lambda f: (SEV_RANK.get(f["severity"], 9), f["kind"])):
            s = f.get("subject", {})
            subj = (f"{s.get('from')}→{s.get('to')}" if s.get("type") == "edge" else s.get("component", "—"))
            L.append(f"| {f['severity']} | {f['kind']} | `{subj}` | {f['title']} |")

    if fs["fix_queue"]:
        total = len(fs["fix_queue"])
        L.append(f"\n## Global fix queue (severity → seam-first → root → blast-radius) — {total} item(s)\n")
        for f in fs["fix_queue"][:50]:
            tag = "🔗" if f["scope"] == "cross-app" else "  "
            root = " ·root" if f.get("shared_root") else ""
            br = f" ·{f['consumer_count']}↓" if f.get("consumer_count") else ""
            who = f.get("app") or (",".join(f.get("affected", [])) or "fleet")
            L.append(f"- {tag} **[{f['severity']}]** {who}: {f.get('title') or '(untitled)'}{root}{br}")
        if total > 50:
            L.append(f"\n_…and {total - 50} more — see `fleet-status.json`._")

    if fs["recurring_patterns"]:
        L.append("\n## Recurring patterns across apps (likely fleet-wide themes)\n")
        for p in fs["recurring_patterns"]:
            L.append(f"- _{p['count']} apps_ ({', '.join(p['apps'])}): {p['pattern']}")
        L.append("\n> Heuristic — clustered from per-app free-text `patterns[]`; confirm before treating as one root.")

    if fs["shared_dependencies"]:
        L.append("\n## Shared dependencies (fix once, not per consumer)\n")
        for d in fs["shared_dependencies"]:
            L.append(f"- **{d['dependency']}** — used by {d['count']} apps: {', '.join(d['consumers'])}")
    if fs["shared_secrets"]:
        L.append("\n## Shared secrets (trust boundaries — rotate-once-affects-many)\n")
        for s in fs["shared_secrets"]:
            L.append(f"- **{s['secret']}** — held by {s['count']} apps: {', '.join(s['apps'])}")

    nonterminal = [r for r in fs["apps"] if r["state"] in ("needs-pass", "incomplete", "incomplete-structure", "stuck", "budget", "error", "unaudited")]
    if nonterminal:
        L.append("\n## Needs attention\n")
        for r in nonterminal:
            L.append(f"- **{r['name']}** — {r['state']}"
                     + (f" (stop: {r['stop_reason']})" if r.get("stop_reason") else ""))
    return "\n".join(L) + "\n"


def _load_cross_app(out: Path) -> tuple[list[dict], str]:
    """Merge fleet-contracts.json + fleet-integration.json findings; return
    (findings, verification_level). Integration presence upgrades the level."""
    findings: list[dict] = []
    level = "per-repo"
    c = _load_json(out / "fleet-contracts.json")
    if isinstance(c, dict) and isinstance(c.get("findings"), list):
        findings += c["findings"]
        level = "contracts"
    i = _load_json(out / "fleet-integration.json")
    if isinstance(i, dict) and isinstance(i.get("findings"), list):
        findings += i["findings"]
        level = "integration"
    return findings, level


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Roll up per-repo audits + cross-app checks into a fleet report.")
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--generated", default="")
    args = ap.parse_args(argv)

    try:
        apps = fm.load_manifest(args.manifest)
    except (ValueError, OSError, json.JSONDecodeError) as e:
        print(f"error: {args.manifest}: {e}", file=sys.stderr)
        return 2

    out = Path(args.out_dir).expanduser()
    cross_app, level = _load_cross_app(out)
    generated = args.generated or _dt.datetime.now().isoformat(timespec="seconds")
    fs = rollup(apps, generated, cross_app=cross_app, verification_level=level)

    out.mkdir(parents=True, exist_ok=True)
    (out / "fleet-status.json").write_text(json.dumps(fs, indent=2) + "\n", encoding="utf-8")
    (out / "AUDIT_FLEET.md").write_text(render_md(fs), encoding="utf-8")

    print(f"{fs['verdict_label']} — {fs['audited_count']}/{fs['app_count']} audited; "
          f"open crit={fs['totals_open']['critical']} high={fs['totals_open']['high']} "
          f"(cross-app {fs['totals_open_cross_app']['critical']}c/{fs['totals_open_cross_app']['high']}h); "
          f"level={level}; wrote {out / 'AUDIT_FLEET.md'}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
