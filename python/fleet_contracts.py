#!/usr/bin/env python3
"""fleet_contracts.py — static cross-seam contract checker (Step 2).

The per-repo engine audits each app against its OWN spec, so a producer↔consumer
mismatch lives in neither repo's findings: producer A renames /v1→/v2 and A's
audit is green; consumer B calls its local model of A and B's audit is green; the
broken seam is invisible. This script is the missing join: for every edge
(consumer → producer) it compares what the consumer EXPECTS to what the producer
actually DECLARES, and emits first-class EDGE findings into the fleet.

Checks (all grounded — it flags what it can verify and explicitly flags what it
cannot, never guesses a pass):
  - version skew      — producer's shipped version does not satisfy consumer's range
  - surface drift     — consumer calls a route/method the producer does not expose
  - event mismatch    — subscriber expects a topic/version the publisher doesn't emit
  - wiring / ports    — consumer's target endpoint/port ≠ producer's binding; reserved
                        16xxx ports; orchestrator port disagreement
  - dangling edge     — target isn't a discovered app (typo/rename/external)
  - orchestrator      — an app's orchestrator-client version disagrees with the
                        orchestrator's declared version
  - shared-DB drift   — apps sharing a database disagree on schema_version
  - name-only edges   — declared dep with NO contract (range+surface absent): the
                        seam is unverifiable; surfaced (aggregated) as incompleteness

Output: `fleet-contracts.json` {schema, generated, graph_confidence, findings[]}
where each finding is a fleet_model.edge_finding. fleet_rollup.py ingests these
into totals_open / fix_queue / the fleet-green conjunction.

Usage:
  fleet_contracts.py --manifest fleet-manifest.json --out-dir ~/.greenloop/fleet
                     [--spec fleet-spec.json]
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

RESERVED_PORT_LO, RESERVED_PORT_HI = 16000, 16999     # codex range — never a Selran app (memory)
ORCH_PORT = 15454                                      # canonical orchestrator port


def _split_route(s: str) -> tuple[str | None, str]:
    """'GET /v1/x' → ('GET', '/v1/x'); '/v1/x' → (None, '/v1/x'). A bare path has
    no method constraint (matches any verb), preserving method-less declarations."""
    parts = str(s).split()
    if len(parts) >= 2:
        return parts[0].upper(), parts[-1]
    return None, (parts[-1] if parts else "")


def _routes_of(app: dict) -> set[tuple[str | None, str]] | None:
    """Producer's exposed routes as (method, path) tuples (method None = any),
    or None if it declares none (→ unverifiable)."""
    routes = (app.get("provides") or {}).get("routes") or []
    out: set[tuple[str | None, str]] = set()
    for r in routes:
        if isinstance(r, str):
            out.add(_split_route(r))             # "GET /v1/x" → ("GET", "/v1/x")
        elif isinstance(r, dict) and r.get("path"):
            m = r.get("method")
            out.add((str(m).upper() if m else None, str(r["path"])))
    return out or None


def _paths_compatible(a: str, b: str) -> bool:
    return a == b or a.startswith(b.rstrip("/") + "/") or b.startswith(a.rstrip("/") + "/")


def _events_of(app: dict) -> dict[str, object] | None:
    """topic → version (or None) that the producer publishes; None if none declared."""
    evs = (app.get("provides") or {}).get("events") or []
    out: dict[str, object] = {}
    for e in evs:
        if isinstance(e, str):
            out[e] = None
        elif isinstance(e, dict) and e.get("topic"):
            out[e["topic"]] = e.get("version")
    return out or None


def _surface_matches(surface: str, producer_routes: set[tuple[str | None, str]]) -> bool:
    """A consumed surface matches only when the producer exposes a path-compatible
    route AND the methods are compatible (either side unspecified = wildcard). So
    a consumer's POST /items does NOT match a producer that only exposes GET /items."""
    smethod, spath = _split_route(surface)
    return any(_paths_compatible(spath, ppath) and (smethod is None or pmethod is None or smethod == pmethod)
               for pmethod, ppath in producer_routes)


def _fmt_routes(routes: set[tuple[str | None, str]]) -> list[str]:
    return sorted(f"{m or 'ANY'} {p}" for m, p in routes)


def _ports_of(app: dict) -> set[int]:
    out: set[int] = set()
    ep = app.get("endpoint") or {}
    for v in [ep.get("port")] + list((app.get("ports") or {}).values()):
        if isinstance(v, (int, str)) and str(v).isdigit():
            out.add(int(v))
        elif isinstance(v, dict):
            for vv in v.values():
                if str(vv).isdigit():
                    out.add(int(vv))
    return out


def check(apps: list[dict]) -> list[dict]:
    idx = fm.index(apps)
    findings: list[dict] = []
    name_only: list[str] = []

    for e in fm.all_edges(apps):
        frm, to = e["from"], e["to"]
        target = idx.get(to)

        # dangling: target not in the fleet
        if target is None:
            findings.append(fm.edge_finding(
                severity="high" if e.get("declared") else "medium",
                kind="dangling-edge", frm=frm, to=to, owner_repo=frm,
                title=f"{frm} depends on '{to}', which is not a discovered app",
                detail="The edge target is not in the fleet (typo, rename, or an external "
                       "dependency). Either fix the id, add the app to the fleet, or declare "
                       "it external so its contract is intentionally out of scope."))
            continue

        # name-only edge: a declared dep carrying NO contract → unverifiable
        if e["kind"] == "dep" and not e.get("range") and not e.get("surface"):
            name_only.append(f"{frm}→{to}")

        # version skew / drift — ONLY for app-version edges (api/dep). An EVENT edge's
        # range is an event-SCHEMA version (checked in the event block below) and an
        # ORCHESTRATOR edge's range is the orchestrator-client version (checked in its
        # own block); comparing either against the producer's app `provides.version`
        # is a category error that yields spurious skew + double-report findings.
        rng, pv = e.get("range"), (target.get("provides") or {}).get("version")
        if rng and e["kind"] in ("api", "dep"):
            sat = fm.version_satisfies(pv, rng)
            if sat is False:
                findings.append(fm.edge_finding(
                    severity="high", kind="version-skew", frm=frm, to=to,
                    owner_repo=to, affected=[frm, to],
                    title=f"{frm} expects {to} {rng}, but {to} ships {pv}",
                    detail=f"Producer '{to}' version {pv} does not satisfy consumer '{frm}' "
                           f"range '{rng}'. Either the producer made an incompatible change or "
                           f"the consumer's pin is stale — fix as a coordinated change-set."))
            elif pv is None:
                findings.append(fm.edge_finding(
                    severity="low", kind="version-unverifiable", frm=frm, to=to, owner_repo=to,
                    title=f"Cannot verify {frm}→{to} version: {to} declares no provides.version (consumer pins '{rng}')",
                    detail="The consumer pins a version range but the producer declares no version, "
                           "so the seam can't be verified — declare provides.version on the producer. "
                           "(Greenloop flags the unverifiable seam rather than guessing a pass.)"))
            elif sat is None:
                findings.append(fm.edge_finding(
                    severity="low", kind="version-unverifiable", frm=frm, to=to, owner_repo=frm,
                    title=f"Cannot verify {frm}→{to} version (range '{rng}' vs '{pv}')",
                    detail="Range or shipped version isn't machine-comparable; pin a semver "
                           "range and declare provides.version so this seam is checkable."))

        # surface drift (skip event surfaces — handled below)
        surf = e.get("surface")
        if surf and not str(surf).startswith("event:") and e["kind"] in ("api", "dep"):
            ppaths = _routes_of(target)
            if ppaths is None:
                findings.append(fm.edge_finding(
                    severity="low", kind="surface-unverifiable", frm=frm, to=to, owner_repo=to,
                    title=f"{frm} uses {to} surface '{surf}', but {to} declares no routes",
                    detail="Producer declares no provides.routes/surface_ref, so the consumed "
                           "surface can't be verified. Add a route/OpenAPI declaration."))
            elif not _surface_matches(str(surf), ppaths):
                findings.append(fm.edge_finding(
                    severity="high", kind="contract-drift", frm=frm, to=to,
                    owner_repo=to, affected=[frm, to],
                    title=f"{frm} calls {to} '{surf}', which {to} does not expose",
                    detail=f"Consumer '{frm}' depends on a surface (path+method) the producer '{to}' "
                           f"does not declare (exposed: {_fmt_routes(ppaths)}). Producer drift or a "
                           f"stale consumer — fix as a coordinated change-set."))

        # event mismatch
        if e["kind"] == "event" or (surf and str(surf).startswith("event:")):
            topic = str(surf)[6:] if surf and str(surf).startswith("event:") else (e.get("surface") or "?")
            pevents = _events_of(target)
            if pevents is None:
                findings.append(fm.edge_finding(
                    severity="low", kind="event-unverifiable", frm=frm, to=to, owner_repo=to,
                    title=f"{frm} subscribes to {to} '{topic}', but {to} declares no events",
                    detail="Publisher declares no provides.events; add topic+schema declarations."))
            elif topic not in pevents:
                findings.append(fm.edge_finding(
                    severity="high", kind="event-schema", frm=frm, to=to,
                    owner_repo=to, affected=[frm, to],
                    title=f"{frm} subscribes to topic '{topic}' that {to} does not publish",
                    detail=f"Publisher '{to}' emits {sorted(pevents)}; subscriber '{frm}' expects "
                           f"'{topic}'. Topic renamed/removed or subscriber stale."))
            elif e.get("range"):
                pev = pevents.get(topic)
                if pev is None:
                    # subscriber pins an event-schema range but publisher declares the topic
                    # with NO version → unverifiable; must be surfaced, never silently passed
                    findings.append(fm.edge_finding(
                        severity="low", kind="event-version-unverifiable", frm=frm, to=to, owner_repo=to,
                        title=f"Cannot verify {frm}→{to} event '{topic}' version "
                              f"(subscriber wants {e['range']}, publisher declares no version)",
                        detail="The subscriber requires a specific event-schema version but the publisher "
                               "publishes the topic without one, so the seam can't be checked. Declare "
                               "provides.events[].version on the publisher."))
                elif fm.version_satisfies(pev, e["range"]) is False:
                    findings.append(fm.edge_finding(
                        severity="high", kind="event-schema", frm=frm, to=to,
                        owner_repo=to, affected=[frm, to],
                        title=f"{frm} expects {to} topic '{topic}' {e['range']}, gets {pev}",
                        detail="Event schema version incompatible between publisher and subscriber."))

        # wiring: consumer's target endpoint/port vs producer's binding
        via = e.get("via") or {}
        if isinstance(via, dict) and via.get("port"):
            want = via["port"]
            bound = _ports_of(target)
            if str(want).isdigit() and bound and int(want) not in bound:
                findings.append(fm.edge_finding(
                    severity="high", kind="wiring", frm=frm, to=to, owner_repo=frm,
                    affected=[frm, to],
                    title=f"{frm} targets {to} on port {want}, but {to} binds {sorted(bound)}",
                    detail="Runtime wiring mismatch: the consumer's configured port is not one the "
                           "producer binds. With dynamic ports, resolve through the port registry, "
                           "not a hardcoded value."))

        # orchestrator conformance
        if e["kind"] == "orchestrator":
            cv = (idx[frm].get("orchestrator") or {}).get("version") or e.get("range")
            ov = (target.get("provides") or {}).get("version")
            if cv and ov and fm.version_satisfies(ov, cv) is False:
                findings.append(fm.edge_finding(
                    severity="high", kind="orchestrator", frm=frm, to=to, owner_repo=frm,
                    title=f"{frm} orchestrator client expects {cv}, orchestrator ships {ov}",
                    detail="App's orchestrator-client version disagrees with the orchestrator's "
                           "surface; all LLM/egress flows through it, so this breaks the app."))

    # port policy (reserved 16xxx range; orchestrator port agreement)
    for a in apps:
        for p in _ports_of(a):
            if RESERVED_PORT_LO <= p <= RESERVED_PORT_HI:
                findings.append(fm.edge_finding(
                    severity="high", kind="port-policy", component=a["id"], owner_repo=a["id"],
                    title=f"{a['id']} binds reserved port {p} (16xxx is reserved for codex)",
                    detail="The 16000 range is reserved; Selran services use the 15000 range. Re-allocate."))
        if a["id"] in fm.ORCHESTRATOR_IDS or "orchestrator" in a["id"]:
            ports = _ports_of(a)
            if ports and ORCH_PORT not in ports:
                findings.append(fm.edge_finding(
                    severity="low", kind="port-policy", component=a["id"], owner_repo=a["id"],
                    title=f"orchestrator binds {sorted(ports)} not the canonical {ORCH_PORT}",
                    detail="Consumers expect the orchestrator on 15454; confirm the agreed port."))

    # shared-DB schema-version disagreement
    db_apps: dict[str, list[dict]] = defaultdict(list)
    for a in apps:
        if a.get("db") and a["db"].get("name"):
            db_apps[a["db"]["name"]].append(a)
    for name, group in db_apps.items():
        if len(group) < 2:
            continue
        vers = {str(g["db"].get("schema_version")) for g in group if g["db"].get("schema_version") is not None}
        missing = sorted(g["id"] for g in group if g["db"].get("schema_version") is None)
        if len(vers) >= 2:
            findings.append(fm.edge_finding(
                severity="medium", kind="shared-db", component=name,
                affected=[g["id"] for g in group], owner_repo=group[0]["id"],
                title=f"apps sharing database '{name}' disagree on schema_version ({sorted(vers)})",
                detail="A shared database with divergent schema_version means at least one app "
                       "reads/writes against the wrong shape. Reconcile + migrate in lockstep."))
        elif missing and vers:
            # some sharers declare a schema_version, others omit it → agreement is
            # UNVERIFIABLE; flag it rather than silently treating the seam as a pass.
            findings.append(fm.edge_finding(
                severity="low", kind="shared-db-unverifiable", component=name,
                affected=[g["id"] for g in group], owner_repo=group[0]["id"],
                title=f"apps sharing database '{name}' can't be schema-checked: {missing} declare no schema_version",
                detail="At least one app sharing this database omits db.schema_version while others "
                       "declare one, so schema agreement across the shared DB can't be verified. "
                       "Declare db.schema_version on every sharer."))

    # manifest schema validation — catch the selran-app.json defects that make an app
    # misbehave or VANISH from discovery (missing id, bad egress enum, typo'd field,
    # manifestless repo). A per-repo audit never checks this; the fleet must.
    for a in apps:
        defects, mstatus = fm.validate_manifest_file(a["repo_path"])
        if mstatus == "missing":
            if a.get("source") == "git":
                findings.append(fm.edge_finding(
                    severity="low", kind="manifest-missing", component=a["id"], owner_repo=a["id"],
                    title=f"{a['id']} has no selran-app.json (graphed by git fallback only)",
                    detail="Without a manifest it declares no contracts/egress/ports/version — invisible to the "
                           "cross-app graph and drags graph-confidence down. Add a minimal manifest."))
            continue
        for d in defects:
            findings.append(fm.edge_finding(
                severity=d["severity"], kind=d["kind"], component=a["id"], owner_repo=a["id"],
                title=d["title"], detail=d["detail"]))

    # aggregate the (numerous) name-only edges into ONE incompleteness finding
    if name_only:
        findings.append(fm.edge_finding(
            severity="low", kind="contract-unverifiable", component="fleet-graph",
            affected=sorted({s.split("→")[0] for s in name_only}),
            title=f"{len(name_only)} dependency edge(s) are name-only (no contract to verify)",
            detail="These edges declare a target but no version range or surface, so the seam "
                   "can't be checked: " + ", ".join(sorted(name_only)[:30])
                   + (" …" if len(name_only) > 30 else "")
                   + ". Promote depends_on to typed `consumes` entries ({id, range, surface}).",
            fingerprint="contract-unverifiable:fleet-graph"))
    return findings


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Static cross-seam contract checks across the fleet.")
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--spec", default=None, help="authoritative fleet-spec.json (optional)")
    ap.add_argument("--generated", default="")
    args = ap.parse_args(argv)

    try:
        apps = fm.load_manifest(args.manifest)
    except (OSError, ValueError, json.JSONDecodeError) as e:
        print(f"error: cannot load manifest {args.manifest}: {e}", file=sys.stderr)
        return 2
    findings = check(apps)
    conf = fm.graph_confidence(apps)
    generated = args.generated or _dt.datetime.now().isoformat(timespec="seconds")

    by_sev = {s: sum(1 for f in findings if f["severity"] == s) for s in fm.SEVS}
    doc = {
        "schema": "greenloop-fleet-contracts/1",
        "generated": generated,
        "graph_confidence": conf,
        "by_severity": by_sev,
        "findings": findings,
    }
    out = Path(args.out_dir).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    (out / "fleet-contracts.json").write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

    print(f"contract check: {len(findings)} cross-app finding(s) — "
          f"crit={by_sev['critical']} high={by_sev['high']} med={by_sev['medium']} low={by_sev['low']}; "
          f"graph-confidence={conf['score']}; wrote {out / 'fleet-contracts.json'}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
