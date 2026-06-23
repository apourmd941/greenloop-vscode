#!/usr/bin/env python3
"""fleet_model.py — the shared cross-app data model for greenloop-fleet.

This is the foundation the per-repo engine structurally cannot have: a model of
how the apps CONNECT, not just what each app contains. Everything cross-app
(`fleet_contracts.py`, `fleet_integration.py`, the DAG ordering in
`fleet_rollup.py`, the topological scheduling + atomic change-sets in
`fleet_run.py`) imports this module so there is exactly ONE definition of an
edge, an edge-finding, the dependency graph, and the fleet spec.

It holds NO audit logic (that lives in the per-repo engine). It models the seams.

Concepts
--------
* **Edge** — a typed, versioned connection from a CONSUMER app to a TARGET it
  depends on. Unlike the old name-only `depends_on`, an edge records `kind`
  (api / event / db / orchestrator / dep), the `surface` it uses, and the
  semver `range` it expects. A bare `depends_on` string degrades to an edge with
  `range=None, surface=None, declared=False` — itself a (low) graph-incompleteness
  signal, never silently treated as "contract verified".
* **Graph** — id→app plus the reverse map (target → its consumers), a toposort
  (producers/shared-roots first), per-root dependency closures (for atomic
  change-sets + convergence invalidation), and connected components (clusters,
  for the integration phase).
* **Fleet spec** — the intended-topology source of truth (`fleet-spec.json` /
  `SYSTEM.md`). Loaded if present; otherwise SYNTHESIZED from the manifests and
  marked `inferred` so it is never mistaken for a human-confirmed contract.
* **Edge finding** — a first-class cross-app finding whose subject is an edge
  `{from,to}` or a system component, not a single owning app. These flow into
  `totals_open`, the `fix_queue`, and the fleet-green conjunction.
"""
from __future__ import annotations

import difflib
import json
import re
from collections import defaultdict
from pathlib import Path

SEVS = ("critical", "high", "medium", "low", "info")
SEV_RANK = {s: i for i, s in enumerate(SEVS)}
EDGE_KINDS = ("api", "event", "db", "orchestrator", "dep")

# Identifiers the fleet treats as the universal orchestrator node. An app whose
# egress routes through the orchestrator gets an implicit edge to it.
ORCHESTRATOR_IDS = ("orchestrator", "selran-orchestrator", "launchpad-orchestrator")


# --------------------------------------------------------------------------- #
# Semver (small, dependency-free; returns None when it cannot decide so callers
# flag "unverifiable" instead of emitting a false contract-drift finding)
# --------------------------------------------------------------------------- #
_SEMVER_RE = re.compile(r"^[vV]?(\d+)(?:\.(\d+))?(?:\.(\d+))?")


def parse_semver(v) -> tuple[int, int, int] | None:
    if v is None:
        return None
    m = _SEMVER_RE.match(str(v).strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0))


_PARTIAL_RE = re.compile(r"^\s*(\d+)(?:\.(\d+))?(?:\.(\d+))?")


def _semver_partial(s) -> tuple[int, int | None, int | None] | None:
    """Parse a possibly-PARTIAL version ('1', '1.2', '1.2.3') from the start of a
    range token, preserving which components were OMITTED (None) — caret/tilde
    semantics depend on it (e.g. '~1' = 1.x, but '~1.0' = 1.0.x)."""
    mt = _PARTIAL_RE.match(str(s))
    if not mt:
        return None
    return (int(mt.group(1)),
            int(mt.group(2)) if mt.group(2) is not None else None,
            int(mt.group(3)) if mt.group(3) is not None else None)


def _cmp(a: tuple[int, int, int], b: tuple[int, int, int]) -> int:
    return (a > b) - (a < b)


def version_satisfies(version, rng) -> bool | None:
    """Does `version` satisfy the range `rng`? Returns None (UNDECIDABLE) for
    ranges/versions we can't confidently parse — the caller must treat None as
    'cannot verify, flag it' rather than as pass or fail.

    Understood: '*' / '' / 'any' / 'latest' (any), exact '1.2.3', 'x' wildcards
    ('1.x', '1.2.x'), caret '^1.2.3', tilde '~1.2.3', and simple comparator
    conjunctions ('>=1.0.0 <2.0.0', '>=1.0,<2.0').
    """
    ver = parse_semver(version)
    if ver is None:
        return None
    r = (str(rng).strip() if rng is not None else "")
    if r in ("", "*", "any", "latest", "x"):
        return True

    def _wild(spec: str) -> bool | None:
        parts = spec.split(".")
        want = []
        for p in parts:
            if p in ("x", "X", "*"):
                break
            if not p.isdigit():
                return None
            want.append(int(p))
        return all(ver[i] == want[i] for i in range(len(want))) if want else True

    if any(c in r for c in ("x", "X")) and not r[0] in "^~<>=":
        return _wild(r)
    if r.startswith("^"):
        base = _semver_partial(r[1:])
        if base is None:
            return None
        maj, minr, pat = base
        lo = (maj, minr or 0, pat or 0)
        if maj > 0:                     # ^1, ^1.2, ^1.2.3  → <(maj+1).0.0
            hi = (maj + 1, 0, 0)
        elif minr is None:              # ^0               → <1.0.0  (0.x.x)
            hi = (1, 0, 0)
        elif minr > 0:                  # ^0.m[.p]         → <0.(m+1).0
            hi = (0, minr + 1, 0)
        elif pat is None:               # ^0.0             → <0.1.0
            hi = (0, 1, 0)
        else:                           # ^0.0.p           → exactly 0.0.p
            hi = (0, 0, pat + 1)
        return _cmp(ver, lo) >= 0 and _cmp(ver, hi) < 0
    if r.startswith("~"):
        base = _semver_partial(r[1:])
        if base is None:
            return None
        maj, minr, pat = base
        lo = (maj, minr or 0, pat or 0)
        # '~1' allows the whole 1.x line; '~1.2'/'~1.2.3' allow only 1.2.x
        hi = (maj + 1, 0, 0) if minr is None else (maj, minr + 1, 0)
        return _cmp(ver, lo) >= 0 and _cmp(ver, hi) < 0
    if any(op in r for op in (">", "<", "=")):
        ok = True
        for clause in re.split(r"[,\s]+", r.strip()):
            if not clause:
                continue
            m = re.match(r"^(>=|<=|==|>|<|=)?\s*(.+)$", clause)
            if not m:
                return None
            op, val = m.group(1) or "=", m.group(2)
            base = parse_semver(val)
            if base is None:
                return None
            c = _cmp(ver, base)
            ok = ok and (
                (op in ("=", "==") and c == 0)
                or (op == ">=" and c >= 0) or (op == "<=" and c <= 0)
                or (op == ">" and c > 0) or (op == "<" and c < 0)
            )
        return ok
    exact = parse_semver(r)
    return None if exact is None else ver == exact


# --------------------------------------------------------------------------- #
# Manifest normalization — turn a discovered/raw app into the rich shape the
# cross-app layer needs. Backward compatible: an app with only `depends_on`
# normalizes cleanly (edges carry no contract, which is itself surfaced).
# --------------------------------------------------------------------------- #
def _as_list(v):
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


def normalize_app(app: dict) -> dict:
    """Normalize one discovered app to the cross-app model. IDEMPOTENT: an already
    normalized app (its rich `consumes`/`manifest_raw` already folded into `edges`)
    is returned unchanged — re-deriving from the leftover bare `depends_on` would
    silently DROP the typed contract (range/surface) off every edge."""
    if app.get("_normalized"):
        return dict(app)
    a = dict(app)
    raw = a.get("manifest_raw") or {}
    install = (raw.get("install") or {}) if isinstance(raw, dict) else {}

    # --- typed consumer edges ---
    edges: list[dict] = []
    seen: set[tuple] = set()

    def add_edge(to, *, kind="dep", rng=None, surface=None, declared=True, via=None):
        to = str(to).strip()
        if not to:
            return
        key = (to, kind, surface)
        if key in seen:
            return
        seen.add(key)
        edges.append({"from": a.get("id"), "to": to, "kind": kind,
                      "range": rng, "surface": surface, "declared": declared, "via": via})

    # rich `consumes` (list of {id|to, range, surface, kind, via})
    for c in _as_list(a.get("consumes") if a.get("consumes") is not None else raw.get("consumes")):
        if isinstance(c, str):
            add_edge(c, kind="dep", declared=True)
        elif isinstance(c, dict):
            add_edge(c.get("id") or c.get("to"), kind=(c.get("kind") or "api"),
                     rng=c.get("range") or c.get("version"), surface=c.get("surface"),
                     via=c.get("via") or c.get("endpoint"))
    # consumed events
    for e in _as_list(a.get("consumes_events") if a.get("consumes_events") is not None
                      else raw.get("consumes_events")):
        if isinstance(e, dict):
            add_edge(e.get("from") or e.get("id") or e.get("producer") or "?",
                     kind="event", rng=e.get("range") or e.get("version"),
                     surface=("event:" + str(e.get("topic"))) if e.get("topic") else None)
    # bare depends_on (legacy) — declared edge, NO contract (range/surface None)
    dep = a.get("depends_on") or install.get("depends_on") or raw.get("depends_on") or []
    for d in _as_list(dep):
        if isinstance(d, str):
            add_edge(d, kind="dep", declared=True)
        elif isinstance(d, dict):
            add_edge(d.get("id") or d.get("to"), kind=(d.get("kind") or "dep"),
                     rng=d.get("range") or d.get("version"), surface=d.get("surface"))

    a["edges"] = edges
    a["depends_on"] = sorted({e["to"] for e in edges if e["kind"] != "event"} |
                             set(_as_list(a.get("depends_on") or install.get("depends_on"))))

    # --- producer surface ---
    provides = a.get("provides") or raw.get("provides") or {}
    if not isinstance(provides, dict):
        provides = {}
    a["provides"] = {
        "api": provides.get("api") or raw.get("api"),
        "version": provides.get("version") or a.get("version"),
        "routes": _as_list(provides.get("routes")),
        "events": _as_list(provides.get("events") or raw.get("produces_events")),
        "surface_ref": provides.get("surface_ref") or provides.get("api_ref"),
    }

    # --- runtime wiring, egress, secrets, db, orchestrator ---
    ep = a.get("endpoint") or raw.get("endpoint") or {}
    a["endpoint"] = ep if isinstance(ep, dict) else {}
    ports = a.get("ports") or raw.get("ports") or install.get("ports") or {}
    a["ports"] = ports if isinstance(ports, dict) else {"_": ports}
    a["egress"] = a.get("egress") or raw.get("egress") or install.get("egress") or "unknown"
    a["secrets"] = sorted({str(s) for s in _as_list(a.get("secrets")
                          if a.get("secrets") is not None else (raw.get("secrets") or install.get("secrets")))})
    db = a.get("db") or install.get("db") or raw.get("db")
    a["db"] = db if isinstance(db, dict) else ({"name": db} if db else None)
    a["orchestrator"] = a.get("orchestrator") or raw.get("orchestrator") or {}
    a.pop("manifest_raw", None)
    a["_normalized"] = True
    return a


def normalize_all(apps: list[dict]) -> list[dict]:
    return [normalize_app(a) for a in apps]


def load_manifest(path: str | Path) -> list[dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError(f"{path} is not a JSON array of apps")
    return normalize_all(data)


# --------------------------------------------------------------------------- #
# Graph utilities
# --------------------------------------------------------------------------- #
def index(apps: list[dict]) -> dict[str, dict]:
    return {a["id"]: a for a in apps}


def all_edges(apps: list[dict], *, include_orchestrator=True) -> list[dict]:
    """Every consumer→target edge, plus an implicit orchestrator edge for any app
    whose egress is routed through it (so the universal contract is graphed)."""
    edges = [dict(e) for a in apps for e in a.get("edges", [])]
    if include_orchestrator:
        orch = next((a["id"] for a in apps if a["id"] in ORCHESTRATOR_IDS), None) \
            or next((a["id"] for a in apps if "orchestrator" in a["id"]), None)
        if orch:
            have = {(e["from"], e["to"]) for e in edges}
            for a in apps:
                if a["id"] == orch:
                    continue
                if str(a.get("egress", "")).lower() in ("orchestrator", "external") \
                        and (a["id"], orch) not in have:
                    edges.append({"from": a["id"], "to": orch, "kind": "orchestrator",
                                  "range": (a.get("orchestrator") or {}).get("version"),
                                  "surface": "orchestrator", "declared": False, "via": None,
                                  "implicit": True})
    return edges


def reverse_consumers(apps: list[dict]) -> dict[str, set[str]]:
    """target id → set of consumer ids that depend on it."""
    rev: dict[str, set[str]] = defaultdict(set)
    for e in all_edges(apps):
        rev[e["to"]].add(e["from"])
    return dict(rev)


def dangling_edges(apps: list[dict]) -> list[dict]:
    """Edges whose target is not a discovered app (typo'd / renamed / external)."""
    ids = set(index(apps))
    return [e for e in all_edges(apps) if e["to"] not in ids]


def toposort(apps: list[dict]) -> tuple[list[str], list[list[str]]]:
    """Return (order, cycles). `order` lists ids with PRODUCERS/SHARED-ROOTS FIRST
    (a target before its consumers), so a sweep builds upstream before downstream.
    Cycles (which make a safe order impossible) are detected and returned rather
    than silently linearized; their members are appended after the acyclic order."""
    ids = list(index(apps))
    deps: dict[str, set[str]] = {i: set() for i in ids}     # i depends on deps[i] (must come first)
    for e in all_edges(apps):
        if e["from"] in deps and e["to"] in ids and e["to"] != e["from"]:
            deps[e["from"]].add(e["to"])
    order: list[str] = []
    placed: set[str] = set()
    progress = True
    while progress:
        progress = False
        for i in sorted(ids):
            if i in placed:
                continue
            if deps[i] <= placed:
                order.append(i)
                placed.add(i)
                progress = True
    remaining = [i for i in ids if i not in placed]   # in a cycle
    cycles = _find_cycles(deps, remaining) if remaining else []
    return order + sorted(remaining), cycles


def _find_cycles(deps: dict[str, set[str]], remaining: list[str]) -> list[list[str]]:
    """Report dependency cycles among `remaining` (the ids no stable topo order
    could place). Iterative DFS: a cycle is recorded whenever a neighbour is
    already on the current path (a back-edge), and each node is expanded at most
    once (a `finished` set), so the walk TERMINATES even on dense/mutual cycles.

    Returned cycles are de-duplicated by member-set; each is `[n0, …, nk, n0]`
    (closing node repeated) for readable "a → b → a" rendering by callers."""
    rem = set(remaining)
    finished: set[str] = set()
    cycles: list[list[str]] = []
    sigs: set[frozenset] = set()
    for root in remaining:
        if root in finished:
            continue
        stack = [(root, iter(sorted(deps.get(root, set()) & rem)))]
        path = [root]
        on_path = {root}
        while stack:
            node, neighbours = stack[-1]
            pushed = False
            for nxt in neighbours:
                if nxt in on_path:                       # back-edge → cycle
                    cyc = path[path.index(nxt):] + [nxt]
                    sig = frozenset(cyc)
                    if sig not in sigs:
                        sigs.add(sig)
                        cycles.append(cyc)
                elif nxt not in finished:                # descend (each node once)
                    stack.append((nxt, iter(sorted(deps.get(nxt, set()) & rem))))
                    path.append(nxt)
                    on_path.add(nxt)
                    pushed = True
                    break
            if not pushed:                               # exhausted → backtrack
                finished.add(node)
                on_path.discard(node)
                path.pop()
                stack.pop()
    return cycles


def dependency_closure(apps: list[dict], root_id: str) -> set[str]:
    """root + all TRANSITIVE reverse-consumers (everything downstream that could
    be affected by a change to root). Used for atomic change-sets + convergence
    invalidation."""
    rev = reverse_consumers(apps)
    out: set[str] = {root_id}
    frontier = [root_id]
    while frontier:
        cur = frontier.pop()
        for c in rev.get(cur, ()):  # consumers of cur
            if c not in out:
                out.add(c)
                frontier.append(c)
    return out


def clusters(apps: list[dict]) -> list[list[str]]:
    """Connected components of the (undirected) edge graph — each is a set of apps
    that interact and should be stood up together for integration verification."""
    ids = list(index(apps))
    parent = {i: i for i in ids}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    for e in all_edges(apps):
        if e["from"] in parent and e["to"] in parent:
            union(e["from"], e["to"])
    comp: dict[str, list[str]] = defaultdict(list)
    for i in ids:
        comp[find(i)].append(i)
    return sorted((sorted(v) for v in comp.values()), key=lambda c: (-len(c), c[0]))


def graph_confidence(apps: list[dict]) -> dict:
    """How much to trust DAG-based reasoning. A near-empty graph over manifest-less
    repos must not be presented as authoritative."""
    edges = all_edges(apps)
    declared = sum(1 for e in edges if e.get("declared"))
    contracted = sum(1 for e in edges if e.get("range") or e.get("surface"))
    manifestless = [a["id"] for a in apps if a.get("source") == "git"]
    n = max(1, len(edges))
    score = round((0.5 * declared / n) + (0.5 * contracted / n), 2) if edges else 0.0
    return {
        "edges": len(edges),
        "declared_edges": declared,
        "inferred_edges": len(edges) - declared,
        "contracted_edges": contracted,
        "manifestless_repos": manifestless,
        "dangling_edges": [{"from": e["from"], "to": e["to"]} for e in dangling_edges(apps)],
        "score": score,           # 0..1; low = treat the graph as a hint, not truth
    }


# --------------------------------------------------------------------------- #
# Fleet spec — intended-topology source of truth (load, else synthesize)
# --------------------------------------------------------------------------- #
def synthesize_spec(apps: list[dict]) -> dict:
    """Build a DRAFT fleet spec from the manifests. Marked inferred — it captures
    what the manifests CLAIM, which is the thing each app must then be audited
    against; a human should confirm/correct it into the real system contract."""
    edges = all_edges(apps)
    orch = next((a["id"] for a in apps if a["id"] in ORCHESTRATOR_IDS), None) \
        or next((a["id"] for a in apps if "orchestrator" in a["id"]), None)
    secret_owners: dict[str, list[str]] = defaultdict(list)
    for a in apps:
        for s in a.get("secrets", []):
            secret_owners[s].append(a["id"])
    dbs: dict[str, list[str]] = defaultdict(list)
    for a in apps:
        if a.get("db") and a["db"].get("name"):
            dbs[a["db"]["name"]].append(a["id"])
    return {
        "schema": "greenloop-fleet-spec/1",
        "inferred": True,           # synthesized from manifests; NOT human-confirmed
        "orchestrator": orch,
        "apps": sorted(index(apps)),
        "edges": [{"from": e["from"], "to": e["to"], "kind": e["kind"],
                   "range": e["range"], "surface": e["surface"]} for e in edges],
        "shared_secrets": {k: sorted(v) for k, v in secret_owners.items() if len(v) >= 2},
        "shared_dbs": {k: sorted(v) for k, v in dbs.items() if len(v) >= 1},
        "ports": {a["id"]: a.get("ports") for a in apps if a.get("ports") and a["ports"] != {"_": {}}},
    }


def load_or_synthesize_spec(path: str | Path | None, apps: list[dict]) -> tuple[dict, bool]:
    """Return (spec, synthesized?). If `path` exists, load it (authoritative);
    otherwise synthesize a draft from the manifests."""
    if path and Path(path).exists():
        try:
            spec = json.loads(Path(path).read_text(encoding="utf-8"))
            if isinstance(spec, dict) and spec.get("edges") is not None:
                spec.setdefault("inferred", False)
                return spec, False
        except (OSError, json.JSONDecodeError):
            pass
    return synthesize_spec(apps), True


def render_system_md(spec: dict) -> str:
    L = ["# SYSTEM.md — intended fleet topology\n"]
    L.append(("> ⚠️ **Inferred from manifests — confirm.** This was synthesized from the "
              "per-app `selran-app.json` declarations; correct it into the real system "
              "contract.\n") if spec.get("inferred") else
             "> Human-confirmed system contract.\n")
    if spec.get("orchestrator"):
        L.append(f"\n**Orchestrator (universal node):** `{spec['orchestrator']}` — every app with "
                 f"non-local egress must route through it.\n")
    L.append("\n## Inter-app edges (consumer → producer)\n")
    L.append("| Consumer | → | Producer | Kind | Expects version | Surface |")
    L.append("|---|---|---|---|---|---|")
    for e in spec.get("edges", []):
        L.append(f"| {e['from']} | → | {e['to']} | {e['kind']} | "
                 f"{e.get('range') or '—'} | {e.get('surface') or '—'} |")
    if spec.get("shared_secrets"):
        L.append("\n## Shared secrets (trust boundaries — rotate-once-affects-many)\n")
        for k, v in spec["shared_secrets"].items():
            L.append(f"- **{k}** — held by: {', '.join(v)}")
    if spec.get("shared_dbs"):
        L.append("\n## Shared databases\n")
        for k, v in spec["shared_dbs"].items():
            L.append(f"- **{k}** — used by: {', '.join(v)}")
    return "\n".join(L) + "\n"


# --------------------------------------------------------------------------- #
# Edge findings — first-class cross-app findings (subject = an edge or a component)
# --------------------------------------------------------------------------- #
def edge_finding(*, severity: str, kind: str, title: str, detail: str,
                 frm: str | None = None, to: str | None = None,
                 component: str | None = None, owner_repo: str | None = None,
                 affected: list[str] | None = None, category: str = "cross-app",
                 fingerprint: str | None = None) -> dict:
    """Construct a cross-app finding. `kind` is the check that produced it
    (e.g. contract-drift, version-skew, event-schema, wiring, orchestrator,
    integration, dangling-edge, shared-db, undeclared-edge). The `subject` is an
    edge {from,to} or a {component}; `owner_repo` is the best-guess repo whose
    worktree should carry the fix (the operator/engine confirms)."""
    if severity not in SEVS:
        severity = "high"
    subject = ({"type": "edge", "from": frm, "to": to} if frm or to
               else {"type": "component", "component": component or "fleet"})
    fp = fingerprint or f"{kind}:{frm or component}:{to or ''}"
    return {
        "scope": "cross-app",
        "kind": kind,
        "severity": severity,
        "title": title,
        "detail": detail,
        "subject": subject,
        "owner_repo": owner_repo,
        "affected": sorted(set(affected or ([x for x in (frm, to) if x]))),
        "category": category,
        "fingerprint": fp,
    }


# --------------------------------------------------------------------------- #
# Manifest schema validation — catch the selran-app.json defects that make an app
# misbehave or VANISH from discovery (a single-repo audit never checks this).
# --------------------------------------------------------------------------- #
KNOWN_MANIFEST_FIELDS = {
    "id", "name", "version", "repo_path", "category", "tags", "depends_on", "consumes",
    "consumes_events", "provides", "endpoint", "ports", "egress", "secrets", "db",
    "orchestrator", "run", "install", "description", "correlation", "schema", "$schema",
}
EGRESS_ENUM = {"local", "orchestrator", "external"}
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")


def validate_manifest(raw: dict, *, app_id: str | None = None) -> list[dict]:
    """Static schema checks on a parsed selran-app.json. Returns defect dicts
    {severity, kind, title, detail}. Extensions are allowed — but a TYPO of a known
    field is silently ignored by discovery, which is exactly how an app vanishes, so
    near-miss field names are flagged. fleet_contracts wraps these as findings."""
    out: list[dict] = []
    aid = app_id or raw.get("id") or raw.get("name") or "?"

    def add(sev, title, detail):
        out.append({"severity": sev, "kind": "manifest-schema", "title": title, "detail": detail})

    if not raw.get("id") and not raw.get("name"):
        add("high", f"{aid}: manifest declares neither `id` nor `name`",
            "Discovery falls back to the directory slug; a stable `id` is needed to be graphed reliably "
            "and referenced by other apps' edges.")
    rid = raw.get("id")
    if rid is not None and not _ID_RE.match(str(rid)):
        add("medium", f"{aid}: `id` {rid!r} is not a valid slug",
            "Use lowercase letters/digits/.-_ (e.g. 'selran-hub') — other apps reference this id in their edges.")
    eg = raw.get("egress")
    if eg is not None and str(eg) not in EGRESS_ENUM:
        add("medium", f"{aid}: `egress` {eg!r} is not one of {sorted(EGRESS_ENUM)}",
            "An invalid egress class normalizes to 'unknown', so the orchestrator-routing check can't run.")
    for f in ("tags", "secrets", "consumes", "consumes_events"):
        if f in raw and not isinstance(raw[f], list):
            add("low", f"{aid}: `{f}` should be a list (got {type(raw[f]).__name__})",
                "A wrong type is silently coerced/ignored, dropping that data from the graph.")
    if "depends_on" in raw and not isinstance(raw["depends_on"], (list, str)):
        add("low", f"{aid}: `depends_on` should be a list (got {type(raw['depends_on']).__name__})", "Ignored otherwise.")
    for k in raw:                                   # misspelled known field = silent data loss
        if k not in KNOWN_MANIFEST_FIELDS:
            near = difflib.get_close_matches(k, KNOWN_MANIFEST_FIELDS, n=1, cutoff=0.82)
            if near:
                add("medium", f"{aid}: unknown manifest field `{k}` — did you mean `{near[0]}`?",
                    f"`{k}` is not recognized and is silently ignored; a misspelled `{near[0]}` would drop that "
                    f"data from discovery (a common 'app vanishes' cause).")
    return out


def validate_manifest_file(repo_path: str | Path) -> tuple[list[dict], str]:
    """Read a repo's selran-app.json and validate it. Returns (defects, status) where
    status ∈ {ok, missing, unparseable}. `missing` means the repo is graphed by git
    fallback only — it declares no contracts/egress/ports."""
    mf = Path(repo_path) / "selran-app.json"
    if not mf.exists():
        return [], "missing"
    try:
        raw = json.loads(mf.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        return [{"severity": "high", "kind": "manifest-schema",
                 "title": f"selran-app.json is not valid JSON: {e}",
                 "detail": "An unparseable manifest is skipped by discovery — the app falls back to git "
                           "discovery with no metadata, or vanishes entirely."}], "unparseable"
    return (validate_manifest(raw) if isinstance(raw, dict) else
            [{"severity": "high", "kind": "manifest-schema", "title": "selran-app.json is not a JSON object",
              "detail": "Top-level must be an object."}]), "ok"


if __name__ == "__main__":  # tiny self-check
    import sys
    apps = normalize_all([
        {"id": "hub", "repo_path": "/x/hub", "source": "manifest",
         "provides": {"version": "2.0.0", "routes": [{"method": "GET", "path": "/v1/x"}]}},
        {"id": "cortex", "repo_path": "/x/cortex", "source": "manifest", "egress": "orchestrator",
         "consumes": [{"id": "hub", "range": "^1.0.0", "surface": "/v1/x"}]},
        {"id": "orchestrator", "repo_path": "/x/orch", "source": "manifest",
         "provides": {"version": "3.0.0"}},
    ])
    order, cycles = toposort(apps)
    print(json.dumps({"order": order, "cycles": cycles,
                      "closure_hub": sorted(dependency_closure(apps, "hub")),
                      "clusters": clusters(apps),
                      "confidence": graph_confidence(apps),
                      "hub_satisfies": version_satisfies("2.0.0", "^1.0.0")}, indent=2))
    sys.exit(0)
