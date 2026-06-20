#!/usr/bin/env python3
"""fleet_run.py — run the greenloop engine across a fleet of repos.

Deterministic orchestration glue for the greenloop-fleet skill. It REUSES the
per-repo engine and copies NO audit logic:

  - default mode: per repo it cuts a git worktree, runs the real driver
    `driver/devloop.py --repo <worktree>`, copies the audit artifacts back to the
    source repo (so fleet_rollup.py can read them), then removes the worktree.
  - --pr mode: per repo it shells out to `cli/autoloop run <repo> --host`, which
    does its own worktree -> loop -> push -> PR (use when you want a PR per app).

# INVARIANT — orchestration only.
# This script cuts worktrees, spawns the engine, copies artifacts back, and reads
# the run's cost. It must NEVER classify findings, parse audit results, or do any
# rollup/pattern detection — all analysis lives in the driver and in app-audit /
# audit-fix / fleet_rollup.py. If you're about to read or interpret finding data
# here, stop and re-read SKILL.md § "What it reuses — and what it does NOT".

# Exit codes inherited from driver/devloop.py: 0 = clean stop (green / stuck /
# budget — findings are NOT an error); 1 = agent error during a turn; 2 = repo
# not found. All three are survivable PER REPO — one bad repo never kills the
# sweep. "Did it go green?" is answered by status.json (open.critical/high == 0),
# NOT by exit 0. Phase-4 convergence re-queues repos whose stop_reason != green:*.

Safety rails (see the SKILL.md risk list):
  - bounded concurrency (default 3) so N Opus loops don't melt the machine;
  - a SOFT fleet budget ceiling: stop launching new repos once cumulative spend
    (read from each run's .devloop/last-run.json) crosses --fleet-budget. It is a
    SOFT ceiling — repos already in flight when the line is crossed still finish,
    so total spend can overshoot by up to (concurrency - 1) repo-costs;
  - --dry-run passes through to the driver for a safe no-spend rehearsal;
  - never operates in-place on a protected branch (the worktree always cuts a
    fresh claude/fleet-* branch; the driver/autoloop also refuse main/master).
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import shutil
import subprocess
import sys
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fleet_model as fm  # noqa: E402  (sibling module; path set above)

ROOT = Path(__file__).resolve().parents[3]          # …/selran-devloop
DRIVER = ROOT / "driver" / "devloop.py"
AUTOLOOP = ROOT / "cli" / "autoloop"
ARTIFACTS = (".audit", ".codemap", "AUDIT_LOG.md", "TECHNICAL_DEBT.md")  # copied back from the worktree
PROTECTED = {"main", "master"}


def _ts() -> str:
    return _dt.datetime.now().strftime("%Y%m%d-%H%M%S")


def _uid() -> str:
    # unique even when two runs on the same repo land in the same second
    return f"{_ts()}-{uuid.uuid4().hex[:8]}"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)


def _current_branch(repo: Path) -> str:
    cp = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    branch = cp.stdout.strip()
    if cp.returncode != 0 or not branch:
        raise RuntimeError(f"cannot read current branch of {repo}: {cp.stderr.strip() or 'no output'}")
    if branch == "HEAD":
        raise RuntimeError(f"{repo} is in detached-HEAD state; check out a branch or pass --base")
    return branch


def _read_cost(report: Path) -> float:
    try:
        data = json.loads(report.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0.0
    for k in ("cost_usd", "total_cost_usd", "cost", "spend_usd"):
        if isinstance(data.get(k), (int, float)):
            return float(data[k])
    return 0.0


def _repo_commit(repo: Path) -> str | None:
    cp = _git(repo, "rev-parse", "HEAD")
    return cp.stdout.strip() if cp.returncode == 0 else None


def dependency_fingerprints(apps: list[dict]) -> dict:
    """For each app: its own HEAD + the HEAD of every dependency at audit time.
    Persisted in the run summary so the NEXT pass can detect that a producer moved
    and force-re-queue its (possibly already-green) consumers."""
    idx = fm.index(apps)
    out: dict[str, dict] = {}
    for a in apps:
        out[a["id"]] = {
            "commit": _repo_commit(Path(a["repo_path"])),
            "deps": {d: _repo_commit(Path(idx[d]["repo_path"]))
                     for d in a.get("depends_on", []) if d in idx},
        }
    return out


def stale_consumers(apps: list[dict], prev_fps: dict, cur_fps: dict) -> list[str]:
    """Producer→consumer invalidation: a consumer whose audited-against dependency
    commit changed since the previous pass must be re-queued EVEN IF its own
    stop_reason was green — its green was verified against a now-stale producer."""
    stale: set[str] = set()
    for a in apps:
        aid = a["id"]
        prev = (prev_fps.get(aid) or {}).get("deps", {})
        cur = (cur_fps.get(aid) or {}).get("deps", {})
        for dep, c in cur.items():
            if prev.get(dep) and c and prev.get(dep) != c:
                stale.add(aid)
    return sorted(stale)


def _copy_back(src: Path, dst: Path) -> None:
    """Copy audit artifacts from the worktree back to the source repo. Raises on a
    failed copy so a silent miss isn't later mistaken for 'this repo wasn't audited'."""
    for name in ARTIFACTS:
        s = src / name
        if not s.exists():
            continue
        d = dst / name
        if s.is_dir():
            shutil.rmtree(d, ignore_errors=True)
            shutil.copytree(s, d)
            if not d.is_dir():
                raise OSError(f"failed to copy {s} -> {d}")
        else:
            d.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(s, d)
            if not d.exists():
                raise OSError(f"failed to copy {s} -> {d}")
    lr = src / ".devloop" / "last-run.json"
    if lr.exists():
        (dst / ".devloop").mkdir(parents=True, exist_ok=True)
        shutil.copy2(lr, dst / ".devloop" / "last-run.json")
        if not (dst / ".devloop" / "last-run.json").exists():
            raise OSError(f"failed to copy {lr}")


# Default scope for a fleet sweep. The driver's OWN default re-uses "the original
# scope of the latest AUDIT_LOG round", so on any repo with audit history that is a
# narrow change-scoped re-run. A fleet's first pass must be full, or history-bearing
# repos get silently shallow audits inside the sweep (the "atlas found 2 of 7" trap).
FULL_SCOPE = "entire codebase, all categories — full audit; do NOT narrow to a prior round's change-scope"


def run_one(repo_path: str, *, pr: bool, base: str | None, dry_run: bool, scope: str | None = None) -> dict:
    """Run the engine on ONE repo. Pure orchestration — never inspects findings.
    `scope` (when set) is passed to the driver's --scope, overriding its last-round
    default so a fleet sweep isn't silently narrowed to a prior change-scoped round."""
    repo = Path(repo_path).expanduser().resolve()
    res = {"repo_path": str(repo), "id": repo.name, "exit": None, "cost": 0.0, "error": None, "worktree": None}
    if not (repo / ".git").exists():
        res["error"] = "not a git repo"
        res["exit"] = 2
        return res

    try:
        base = base or _current_branch(repo)
    except RuntimeError as e:
        res["error"] = str(e)
        res["exit"] = 2
        return res
    # A repo *sitting on* a protected branch is fine: the worktree below cuts a
    # FRESH claude/fleet-* branch off `base`, so we never commit onto main/master.

    if pr:
        cmd = [str(AUTOLOOP), "run", str(repo), "--host"]
        if base:
            cmd += ["--base", base]
        if dry_run:
            cmd += ["--dry-run"]
        cp = subprocess.run(cmd, text=True)
        res["exit"] = cp.returncode
        res["cost"] = _read_cost(repo / ".devloop" / "last-run.json")
        return res

    # default: own worktree -> driver -> copy artifacts back -> remove worktree
    wt_parent = repo.parent / ".greenloop-fleet-worktrees"
    wt_parent.mkdir(exist_ok=True)
    uid = _uid()
    wt = wt_parent / f"{repo.name}-{uid}"
    branch = f"claude/fleet-{uid}"
    add = _git(repo, "worktree", "add", "-b", branch, str(wt), base)
    if add.returncode != 0:
        res["error"] = f"worktree add failed: {add.stderr.strip()}"
        res["exit"] = 2
        return res
    res["worktree"] = str(wt)
    try:
        report = wt / ".devloop" / "last-run.json"
        report.parent.mkdir(parents=True, exist_ok=True)
        cmd = [sys.executable, str(DRIVER), "--repo", str(wt), "--report", str(report)]
        if scope:
            cmd += ["--scope", scope]
        if dry_run:
            cmd += ["--dry-run"]
        cp = subprocess.run(cmd, text=True)
        res["exit"] = cp.returncode
        _copy_back(wt, repo)                       # preserve artifacts in the source repo for rollup
        res["cost"] = _read_cost(repo / ".devloop" / "last-run.json")
    except Exception as e:  # noqa: BLE001 — surface, don't crash the sweep
        res["error"] = f"{type(e).__name__}: {e}"
        if res["exit"] is None:
            res["exit"] = 1
    finally:
        _git(repo, "worktree", "remove", "--force", str(wt))
        _git(repo, "branch", "-D", branch)         # drop the throwaway branch (no-op if it has no unique commits)
    return res


def run_all(manifest: Path, *, concurrency: int, fleet_budget: float, base: str | None,
            pr: bool, dry_run: bool, scope: str | None = None, toposort_sched: bool = True) -> dict:
    apps = fm.normalize_all(json.loads(manifest.read_text(encoding="utf-8")))
    order, cycles = fm.toposort(apps)
    rank = {aid: i for i, aid in enumerate(order)}
    results: list[dict] = []
    spent = 0.0
    skipped: list[str] = []
    # Schedule producers/shared-roots BEFORE their consumers so downstream is
    # exercised against freshly-built upstream, not stale state (bounded concurrency
    # means it's a best-effort order, not a strict barrier).
    pending = sorted(apps, key=lambda a: rank.get(a["id"], 10**9)) if toposort_sched else list(apps)
    concurrency = max(1, concurrency)

    with ThreadPoolExecutor(max_workers=concurrency) as ex:
        futures: dict = {}

        def _submit_until_full() -> None:
            while pending and len(futures) < concurrency:
                app = pending.pop(0)
                futures[ex.submit(run_one, app["repo_path"], pr=pr, base=base, dry_run=dry_run, scope=scope)] = app

        _submit_until_full()
        while futures:
            done, _ = wait(list(futures), return_when=FIRST_COMPLETED)
            for fut in done:
                app = futures.pop(fut)
                try:
                    r = fut.result()
                except Exception as e:  # noqa: BLE001 — never let one repo kill the sweep
                    r = {"repo_path": app["repo_path"], "id": app["id"], "exit": 1, "cost": 0.0, "error": str(e)}
                r["id"] = app.get("id", r.get("id"))
                results.append(r)
                spent += r.get("cost", 0.0) or 0.0
                print(f"  [{r['id']}] exit={r['exit']} cost=${r['cost']:.2f} cumulative=${spent:.2f}"
                      + (f" ERROR: {r['error']}" if r.get("error") else ""), file=sys.stderr)
            # soft budget gate: stop launching new repos once we've crossed the ceiling
            # (in-flight repos still finish — see the module docstring).
            if fleet_budget and spent >= fleet_budget and pending:
                skipped = [a["id"] for a in pending]
                pending = []
            _submit_until_full()

    return {
        "schema": "greenloop-fleet-run/1",
        "scope": scope or "auto (driver default — change-scoped on history-bearing repos)",
        "schedule": "topological" if toposort_sched else "manifest",
        "order": order,
        "dependency_cycles": cycles,
        "ran": results,
        "skipped_for_budget": skipped,
        "total_cost": round(spent, 2),
        "fleet_budget": fleet_budget,
        "failures": [r["id"] for r in results if r.get("exit") not in (0, None)],
        # snapshot fingerprints so the NEXT pass can detect a moved producer and
        # force-re-queue its consumers (see stale_consumers / the `requeue` command).
        "fingerprints": dependency_fingerprints(apps),
    }


def run_changeset(manifest: Path, root_id: str, *, base: str | None, dry_run: bool,
                  scope: str | None = None, gate_integration: bool = True) -> dict:
    """Atomic cross-repo change-set. A contract change spans the producer AND all
    its transitive consumers, so the unit of change/verification is the dependency
    CLOSURE — not a single worktree. Run the engine over the whole closure
    (producers first), then GATE the set on a live cross-app integration check
    before declaring it converged. This prevents a half-migrated fleet (producer
    updated, consumers not) from reading green."""
    apps = fm.normalize_all(json.loads(manifest.read_text(encoding="utf-8")))
    idx = fm.index(apps)
    if root_id not in idx:
        return {"error": f"root '{root_id}' not in manifest", "closure": [], "converged": False}
    closure = fm.dependency_closure(apps, root_id)
    sub = [a for a in apps if a["id"] in closure]
    order, _ = fm.toposort(sub)
    ran: list[dict] = []
    for aid in order:                       # producers/root first, consumers after
        r = run_one(idx[aid]["repo_path"], pr=False, base=base, dry_run=dry_run, scope=scope)
        r["id"] = aid
        ran.append(r)
        print(f"  [changeset {root_id}] {aid} exit={r['exit']}"
              + (f" ERROR {r['error']}" if r.get("error") else ""), file=sys.stderr)
    result = {"root": root_id, "closure": sorted(closure), "order": order, "ran": ran,
              "run_ok": all(r.get("exit") in (0, None) for r in ran),
              "fingerprints": dependency_fingerprints(sub)}
    if dry_run:
        result["integration_gate"] = {"skipped": "dry-run"}
        result["converged"] = result["run_ok"]
    elif gate_integration:
        try:
            import fleet_integration as fi  # noqa: E402 — lazy sibling import
            gate = fi.verify_cluster(sub)
            result["integration_gate"] = gate
            result["converged"] = result["run_ok"] and bool(gate.get("green"))
        except Exception as e:  # noqa: BLE001 — surface, don't crash
            result["integration_gate"] = {"error": f"{type(e).__name__}: {e}"}
            result["converged"] = False
    else:
        result["integration_gate"] = {"skipped": "no-gate"}
        result["converged"] = result["run_ok"]
    return result


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Run the greenloop engine across a fleet.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p1 = sub.add_parser("one", help="run a single repo")
    p1.add_argument("repo_path")
    p1.add_argument("--pr", action="store_true")
    p1.add_argument("--base", default=None)
    p1.add_argument("--dry-run", action="store_true")

    p2 = sub.add_parser("all", help="run every repo in a fleet manifest")
    p2.add_argument("--manifest", required=True)
    p2.add_argument("--concurrency", type=int, default=3)
    p2.add_argument("--fleet-budget", type=float, default=200.0, help="USD soft ceiling for the whole sweep (0 = unlimited)")
    p2.add_argument("--base", default=None)
    p2.add_argument("--pr", action="store_true")
    p2.add_argument("--dry-run", action="store_true")
    p2.add_argument("--no-toposort", action="store_true",
                    help="schedule in manifest order instead of dependency (topological) order")
    p2.add_argument("--scope", choices=("full", "auto"), default="full",
                    help="full (default; recommended first pass): ignore each repo's prior change-scope and "
                         "audit the entire codebase — so a history-bearing repo isn't silently shallow. "
                         "auto: let each repo use its config/last-round scope (fine for convergence re-runs).")

    p3 = sub.add_parser("changeset",
                        help="atomically run a shared-root repo + all its transitive consumers, gated on integration")
    p3.add_argument("--manifest", required=True)
    p3.add_argument("--root", required=True, help="app id whose change ripples downstream")
    p3.add_argument("--base", default=None)
    p3.add_argument("--dry-run", action="store_true")
    p3.add_argument("--no-gate", action="store_true", help="skip the cross-app integration gate")
    p3.add_argument("--scope", choices=("full", "auto"), default="full",
                    help="full (default): full-scope audit of every repo in the closure. auto: config/last-round scope.")

    p4 = sub.add_parser("requeue",
                        help="print consumers to force-re-queue after a producer moved (producer→consumer invalidation)")
    p4.add_argument("--manifest", required=True)
    p4.add_argument("--prev", required=True, help="previous run summary JSON (carries fingerprints)")
    p4.add_argument("--cur", default=None, help="current run summary JSON (default: recompute fingerprints now)")

    args = ap.parse_args(argv)

    if args.cmd == "requeue":          # pure analysis — no engine needed
        apps = fm.normalize_all(json.loads(Path(args.manifest).read_text(encoding="utf-8")))
        prev = (json.loads(Path(args.prev).read_text(encoding="utf-8")) or {}).get("fingerprints", {})
        cur = ((json.loads(Path(args.cur).read_text(encoding="utf-8")) or {}).get("fingerprints", {})
               if args.cur else dependency_fingerprints(apps))
        stale = stale_consumers(apps, prev, cur)
        json.dump({"requeue": stale}, sys.stdout, indent=2)
        sys.stdout.write("\n")
        if stale:
            print(f"# {len(stale)} consumer(s) to re-queue (dependency moved): {', '.join(stale)}", file=sys.stderr)
        return 0

    if not DRIVER.exists():
        print(f"error: engine not found at {DRIVER}", file=sys.stderr)
        return 2

    if args.cmd == "one":
        r = run_one(args.repo_path, pr=args.pr, base=args.base, dry_run=args.dry_run)
        json.dump(r, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0 if r.get("exit") in (0, None) else 1

    if args.cmd == "changeset":
        r = run_changeset(Path(args.manifest), args.root, base=args.base, dry_run=args.dry_run,
                          scope=(FULL_SCOPE if args.scope == "full" else None), gate_integration=not args.no_gate)
        json.dump(r, sys.stdout, indent=2)
        sys.stdout.write("\n")
        if r.get("error"):
            print(f"error: {r['error']}", file=sys.stderr)
            return 2
        print(f"changeset {r['root']}: {'CONVERGED' if r.get('converged') else 'NOT converged'} "
              f"over {len(r['closure'])} repo(s): {', '.join(r['closure'])}", file=sys.stderr)
        return 0 if r.get("converged") else 1

    summary = run_all(Path(args.manifest), concurrency=args.concurrency, fleet_budget=args.fleet_budget,
                      base=args.base, pr=args.pr, dry_run=args.dry_run,
                      scope=(FULL_SCOPE if args.scope == "full" else None), toposort_sched=not args.no_toposort)
    json.dump(summary, sys.stdout, indent=2)
    sys.stdout.write("\n")
    if summary["skipped_for_budget"]:
        print(f"⚠️ soft budget ${summary['fleet_budget']} reached — skipped: {', '.join(summary['skipped_for_budget'])}",
              file=sys.stderr)
    if summary["dependency_cycles"]:
        print("⚠️ dependency cycles (no safe order): "
              + "; ".join(" → ".join(c) for c in summary["dependency_cycles"]), file=sys.stderr)
    return 1 if summary["failures"] else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
