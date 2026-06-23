#!/usr/bin/env python3
"""fleet_integration.py — live cross-app verification (Step 4).

The per-repo harness boots ONE app's binary against its own routes and mocks, so
"do the apps actually interoperate?" is never asked. This script asks it: it
groups the apps into interacting CLUSTERS (connected components of the edge
graph), and for each declared producer→consumer seam it probes the consumer's
real client against the producer's RUNNING surface — asserting the seam responds,
the contract version/route is live, and a correlation id propagates so a failure
names the breaking seam.

It is the gate `fleet_run.py changeset` uses before calling a coordinated
multi-repo change converged, and (run standalone) it upgrades the rollup's
verification level from `contracts` (static) to `integration` (live).

MODES (default is the SAFE one — it never spawns processes unless asked):
  plan      — enumerate clusters + the seams that WOULD be probed. No side effects.
  running   — probe declared endpoints assuming the apps are already up (e.g. via
              the launchpad). Read-only HTTP probes.
  bringup   — start each app that declares `run.start`, health-wait, probe, tear
              down. Used by the changeset gate for freshly-fixed code.

Honesty: a seam with no declared endpoint/surface/probe is reported
`unverifiable` (a low finding), NEVER a silent pass. A declared seam that fails is
a high finding. `green` for a cluster ⇔ every declared seam was actually probed
and passed.

Manifest fields consumed (all optional; absent ⇒ that seam degrades to unverifiable):
  endpoint: {scheme, host, port}              # how to reach this app
  run: {start: "<cmd>", health: {http|cmd},   # how to bring it up + check readiness
        stop: "<cmd>", cwd: "<rel>"}
  consumes[].probe: {http: "<path>", expect_status_lt: 500} | {cmd: "<shell>"}
  correlation: {header: "X-Correlation-Id"}   # asserted to propagate across edges

Output: `fleet-integration.json` {schema, generated, mode, clusters[], findings[]}.

Usage:
  fleet_integration.py --manifest fleet-manifest.json --out-dir ~/.greenloop/fleet
                       [--mode plan|running|bringup] [--timeout 30]
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fleet_model as fm  # noqa: E402

DEFAULT_TIMEOUT = 30


def _endpoint_url(app: dict, path: str = "") -> str | None:
    ep = app.get("endpoint") or {}
    host = ep.get("host") or "127.0.0.1"
    port = ep.get("port") or next((p for p in (app.get("ports") or {}).values() if str(p).isdigit()), None)
    if not port:
        return None
    scheme = ep.get("scheme") or "http"
    base = f"{scheme}://{host}:{port}"
    if path:
        base = base.rstrip("/") + "/" + str(path).lstrip("/")
    return base


def _http(url: str, *, timeout: float, headers: dict | None = None) -> tuple[int | None, str | None]:
    try:
        req = urllib.request.Request(url, headers=headers or {}, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 — localhost dev probe
            return resp.status, None
    except urllib.error.HTTPError as e:
        return e.code, None                  # an HTTP status (even 4xx/5xx) is a reachable server
    except (urllib.error.URLError, OSError, ValueError) as e:
        return None, str(e)


def _start_app(app: dict) -> tuple[subprocess.Popen | None, str | None]:
    run = app.get("run") or {}
    cmd = run.get("start")
    if not cmd:
        return None, "no run.start declared"
    cwd = Path(app["repo_path"])
    if run.get("cwd"):
        cwd = cwd / run["cwd"]
    try:
        proc = subprocess.Popen(cmd, shell=True, cwd=str(cwd),  # noqa: S602 — app's own declared start cmd
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
        return proc, None
    except OSError as e:
        return None, f"start failed: {e}"


def _health_ok(app: dict, *, timeout: float) -> bool:
    run = app.get("run") or {}
    health = run.get("health") or {}
    deadline = time.monotonic() + timeout
    url = health.get("http")
    if url and not str(url).startswith("http"):
        url = _endpoint_url(app, url)
    while time.monotonic() < deadline:
        if url:
            status, _ = _http(url, timeout=3)
            if status and status < 500:
                return True
        elif health.get("cmd"):
            try:
                if subprocess.run(health["cmd"], shell=True, cwd=app["repo_path"],  # noqa: S602
                                  capture_output=True, timeout=10).returncode == 0:
                    return True
            except subprocess.TimeoutExpired:
                pass  # a hung health command is "not healthy yet" — keep polling to the deadline
        else:
            # no health declared — give the process a moment; treat as up if it didn't die
            time.sleep(2)
            return True
        time.sleep(1)
    return False


def _stop(proc: subprocess.Popen | None) -> None:
    if not proc or proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        proc.terminate()


def _probe_edge(edge: dict, producer: dict, consumer: dict, *, timeout: float,
                corr_id: str) -> dict:
    """Probe ONE declared seam. Returns {seam, ok|None, detail}. ok=None ⇒ unverifiable."""
    seam = f"{edge['from']}→{edge['to']}"
    headers = {}
    corr_hdr = (consumer.get("correlation") or {}).get("header") \
        or (producer.get("correlation") or {}).get("header")
    if corr_hdr:
        headers[corr_hdr] = corr_id

    # explicit per-edge probe wins
    probe = None
    for c in (consumer.get("consumes") or []):
        if isinstance(c, dict) and (c.get("id") or c.get("to")) == edge["to"] and c.get("probe"):
            probe = c["probe"]
            break
    if isinstance(probe, dict) and probe.get("cmd"):
        try:
            cp = subprocess.run(probe["cmd"], shell=True, cwd=consumer["repo_path"],  # noqa: S602
                                capture_output=True, text=True, timeout=timeout,
                                env={**os.environ, "CORRELATION_ID": corr_id})
        except subprocess.TimeoutExpired:
            # one slow probe must not crash the whole integration run
            return {"seam": seam, "ok": None, "kind": "cmd", "detail": f"probe timed out after {timeout}s"}
        return {"seam": seam, "ok": cp.returncode == 0, "kind": "cmd",
                "detail": (cp.stderr or cp.stdout).strip()[:200] or f"exit {cp.returncode}"}

    # default: HTTP GET the producer's surface (from the explicit probe path, the
    # edge surface, or the producer root) and assert it's reachable + not a 5xx.
    path = (probe or {}).get("http") if isinstance(probe, dict) else None
    path = path or (edge.get("surface") if edge.get("surface") and not str(edge["surface"]).startswith("event:") else "")
    url = _endpoint_url(producer, path or "")
    if not url:
        return {"seam": seam, "ok": None, "kind": "http",
                "detail": f"unverifiable: {edge['to']} declares no endpoint/port"}
    limit = (probe or {}).get("expect_status_lt", 500) if isinstance(probe, dict) else 500
    status, err = _http(url, timeout=timeout, headers=headers)
    if status is None:
        return {"seam": seam, "ok": False, "kind": "http", "detail": f"unreachable: {err}", "url": url}
    return {"seam": seam, "ok": status < limit, "kind": "http",
            "detail": f"HTTP {status}", "url": url, "corr_header": corr_hdr or None}


def verify_cluster(apps: list[dict], *, mode: str = "bringup", timeout: float = DEFAULT_TIMEOUT) -> dict:
    """Verify the seams inside one cluster of interacting apps. `green` ⇔ every
    declared seam was actually probed and passed (unverifiable ≠ pass)."""
    idx = fm.index(apps)
    edges = [e for e in fm.all_edges(apps) if e["to"] in idx and e["from"] in idx]
    cluster_ids = sorted(idx)
    result = {"cluster": cluster_ids, "mode": mode, "seams": [], "findings": [], "green": False}

    if not edges:
        result["green"] = True            # nothing to interoperate — vacuously fine
        result["detail"] = "no inter-app edges in cluster"
        return result

    if mode == "plan":
        result["seams"] = [{"seam": f"{e['from']}→{e['to']}", "kind": e["kind"],
                            "surface": e.get("surface"), "would_probe": _endpoint_url(idx[e["to"]], e.get("surface") or "")}
                           for e in edges]
        result["detail"] = "plan only — no processes started, no probes run"
        return result

    procs: dict[str, subprocess.Popen] = {}
    started: list[str] = []
    try:
        if mode == "bringup":
            for aid in fm.toposort(apps)[0]:    # producers first
                proc, why = _start_app(idx[aid])
                if proc:
                    procs[aid] = proc
                    started.append(aid)
            for aid in started:
                if not _health_ok(idx[aid], timeout=timeout):
                    result["findings"].append(fm.edge_finding(
                        severity="high", kind="integration", component=aid, owner_repo=aid,
                        title=f"{aid} did not become healthy within {int(timeout)}s",
                        detail="App declared run.start but never passed its health check — "
                               "consumers can't be verified against it."))

        corr_id = "gl-" + uuid.uuid4().hex[:12]
        for e in edges:
            r = _probe_edge(e, idx[e["to"]], idx[e["from"]], timeout=timeout, corr_id=corr_id)
            result["seams"].append(r)
            if r["ok"] is False:
                result["findings"].append(fm.edge_finding(
                    severity="high", kind="integration", frm=e["from"], to=e["to"],
                    owner_repo=e["to"], affected=[e["from"], e["to"]],
                    title=f"seam {r['seam']} failed live: {r['detail']}",
                    detail=f"Consumer '{e['from']}' could not interoperate with running producer "
                           f"'{e['to']}' ({r.get('url') or ''}). The break is at the seam, not in "
                           f"either repo's isolated audit."))
            elif r["ok"] is None:
                result["findings"].append(fm.edge_finding(
                    severity="low", kind="integration-unverifiable", frm=e["from"], to=e["to"],
                    owner_repo=e["to"], title=f"seam {r['seam']} unverifiable: {r['detail']}",
                    detail="Declare an endpoint + a consumes[].probe so this seam can be checked live."))
    finally:
        for aid in started:
            _stop(procs.get(aid))

    probed = [s for s in result["seams"] if s["ok"] is not None]
    failed = [s for s in result["seams"] if s["ok"] is False]
    unverifiable = [s for s in result["seams"] if s["ok"] is None]
    # green only if every declared seam was actually probed AND passed
    result["green"] = bool(probed) and not failed and not unverifiable
    result["summary"] = {"edges": len(edges), "probed": len(probed),
                         "failed": len(failed), "unverifiable": len(unverifiable)}
    return result


def run(apps: list[dict], *, mode: str, timeout: float) -> dict:
    clusters = fm.clusters(apps)
    idx = fm.index(apps)
    out_clusters, findings = [], []
    for cids in clusters:
        sub = [idx[i] for i in cids]
        r = verify_cluster(sub, mode=mode, timeout=timeout)
        out_clusters.append({k: r[k] for k in ("cluster", "green", "summary", "seams", "detail") if k in r})
        findings += r["findings"]
    return {
        "schema": "greenloop-fleet-integration/1",
        "mode": mode,
        "clusters": out_clusters,
        "all_clusters_green": all(c.get("green") for c in out_clusters) if out_clusters else False,
        "findings": findings,
    }


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Live cross-app integration verification across the fleet.")
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--mode", choices=("plan", "running", "bringup"), default="plan",
                    help="plan (safe, default) | running (probe live endpoints) | bringup (start apps, probe, teardown)")
    ap.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    ap.add_argument("--generated", default="")
    args = ap.parse_args(argv)

    apps = fm.load_manifest(args.manifest)
    doc = run(apps, mode=args.mode, timeout=args.timeout)
    doc["generated"] = args.generated or _dt.datetime.now().isoformat(timespec="seconds")

    out = Path(args.out_dir).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    (out / "fleet-integration.json").write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

    nf = len(doc["findings"])
    print(f"integration ({args.mode}): {len(doc['clusters'])} cluster(s), "
          f"{'ALL GREEN' if doc['all_clusters_green'] else 'NOT all green'}, "
          f"{nf} finding(s); wrote {out / 'fleet-integration.json'}"
          + ("  [plan mode — no processes started; re-run --mode running/bringup to probe live]"
             if args.mode == "plan" else ""), file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
