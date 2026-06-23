// fleet.ts — drive the bundled Python fleet scripts and turn their findings into
// VS Code diagnostics (Problems panel). The STATIC layer needs no LLM, no key.
import * as vscode from "vscode";
import * as cp from "child_process";
import * as path from "path";
import * as fs from "fs";
import * as os from "os";
import { chooseAnchorFile } from "./diagnostics_logic";

function pyDir(ctx: vscode.ExtensionContext): string {
  return path.join(ctx.extensionPath, "python");
}

function resolveRoot(): string | undefined {
  const cfg = vscode.workspace.getConfiguration("greenloop").get<string>("root");
  if (cfg && cfg.trim()) return cfg.trim();
  return vscode.workspace.workspaceFolders?.[0]?.uri.fsPath;
}

function run(py: string, script: string, args: string[], cwd: string): Promise<{ code: number; stdout: string; stderr: string }> {
  return new Promise((resolve) => {
    const child = cp.execFile(py, [script, ...args], { cwd, maxBuffer: 64 * 1024 * 1024 }, (err, stdout, stderr) => {
      const e = err as (cp.ExecException & { code?: number; signal?: string }) | null;
      // A process killed by a signal reports code=null/undefined; map that (and any
      // error with no numeric code) to a non-zero code so the stale-report guard in
      // runStaticCheck is not defeated by a crash being read as exit 0.
      const code = e ? (typeof e.code === "number" ? e.code : (e.signal ? 137 : 1)) : 0;
      resolve({ code, stdout: stdout || "", stderr: stderr || "" });
    });
    child.on("error", () => resolve({ code: -1, stdout: "", stderr: "spawn failed (is python3 installed / greenloop.pythonPath correct?)" }));
  });
}

const SEV: Record<string, vscode.DiagnosticSeverity> = {
  critical: vscode.DiagnosticSeverity.Error,
  high: vscode.DiagnosticSeverity.Error,
  medium: vscode.DiagnosticSeverity.Warning,
  low: vscode.DiagnosticSeverity.Information,
  info: vscode.DiagnosticSeverity.Hint,
};

interface FleetStatus {
  verdict_label?: string;
  verification_level?: string;
  fleet_green?: boolean;
  totals_open?: Record<string, number>;
  graph_confidence?: { score?: number };
  apps?: { id: string; repo_path: string }[];
}
interface CrossAppFinding {
  severity: string; kind: string; title: string; detail?: string;
  owner_repo?: string; affected?: string[];
  subject?: { type: string; from?: string; to?: string; component?: string };
}

/** Run discover→spec→contracts→rollup (no --audit): free, no model. */
export async function runStaticCheck(ctx: vscode.ExtensionContext): Promise<{ status: FleetStatus; outDir: string } | undefined> {
  const root = resolveRoot();
  if (!root) {
    vscode.window.showErrorMessage("Greenloop: open a folder (the fleet root) first.");
    return undefined;
  }
  const py = vscode.workspace.getConfiguration("greenloop").get<string>("pythonPath") || "python3";
  const outDir = path.join(ctx.globalStorageUri.fsPath, "fleet");
  fs.mkdirSync(outDir, { recursive: true });
  const r = await run(py, path.join(pyDir(ctx), "fleet_orchestrate.py"), ["--root", root, "--out-dir", outDir], root);
  output().appendLine(r.stderr.trim());
  // The orchestrator exits 0 (fleet green) or 1 (findings present) on success; >1 (or -1
  // spawn failure) is a real error. Honor it — otherwise a failed run silently falls through
  // to whatever stale fleet-status.json is left in the persistent output dir.
  if (r.code !== 0 && r.code !== 1) {
    vscode.window.showErrorMessage(
      `Greenloop: fleet static check failed (exit ${r.code}). Not showing a possibly-stale report — see the Greenloop output channel.`
    );
    output().show(true);
    return undefined;
  }
  const statusPath = path.join(outDir, "fleet-status.json");
  if (!fs.existsSync(statusPath)) {
    vscode.window.showErrorMessage("Greenloop: static check produced no report. See the Greenloop output channel.");
    output().show(true);
    return undefined;
  }
  let status: FleetStatus;
  try {
    status = JSON.parse(fs.readFileSync(statusPath, "utf8"));
  } catch (e) {
    vscode.window.showErrorMessage(`Greenloop: fleet-status.json is corrupt or unreadable (${(e as Error).message}).`);
    output().show(true);
    return undefined;
  }
  return { status, outDir };
}

/** Map cross-app + manifest findings onto each app's selran-app.json. */
export function publishStaticDiagnostics(dc: vscode.DiagnosticCollection, status: FleetStatus, outDir: string): number {
  dc.clear();
  const idToManifest = new Map<string, string>();
  const idToRepo = new Map<string, string>();
  for (const a of status.apps || []) {
    idToManifest.set(a.id, path.join(a.repo_path, "selran-app.json"));
    idToRepo.set(a.id, a.repo_path);
  }
  const firstId = status.apps?.[0]?.id;

  const contractsPath = path.join(outDir, "fleet-contracts.json");
  const byFile = new Map<string, vscode.Diagnostic[]>();
  let count = 0;
  if (fs.existsSync(contractsPath)) {
    let doc: { findings?: CrossAppFinding[] };
    try {
      doc = JSON.parse(fs.readFileSync(contractsPath, "utf8"));
    } catch (e) {
      output().appendLine(`Greenloop: fleet-contracts.json unreadable (${(e as Error).message}) — no cross-app findings shown.`);
      return count;
    }
    for (const f of doc.findings || []) {
      const ownerId = f.owner_repo || f.affected?.[0] || f.subject?.from || f.subject?.component;
      // Anchor to the owner's manifest if it exists; for manifest-missing/dangling findings
      // (whose manifest is absent by definition) fall back to the repo folder so they still
      // surface in Problems instead of being silently dropped.
      const file = chooseAnchorFile(ownerId, idToManifest, idToRepo, firstId);
      if (!file) continue;
      const d = new vscode.Diagnostic(
        new vscode.Range(0, 0, 0, 1),
        `[${f.kind}] ${f.title}${f.detail ? "\n" + f.detail : ""}`,
        SEV[f.severity] ?? vscode.DiagnosticSeverity.Warning
      );
      d.source = "greenloop-fleet";
      const arr = byFile.get(file) || [];
      arr.push(d); byFile.set(file, arr); count++;
    }
  }
  for (const [file, diags] of byFile) dc.set(vscode.Uri.file(file), diags);
  return count;
}

/** Convert a per-repo status.json to SARIF and surface as file:line diagnostics. */
export async function publishAuditDiagnostics(ctx: vscode.ExtensionContext, dc: vscode.DiagnosticCollection, repoPath: string): Promise<number> {
  dc.clear();  // drop the previous run's diagnostics so repeated audits don't accumulate stale Problems
  const py = vscode.workspace.getConfiguration("greenloop").get<string>("pythonPath") || "python3";
  const statusJson = path.join(repoPath, ".audit", "status.json");
  if (!fs.existsSync(statusJson)) return 0;
  // Unpredictable, private temp dir (0700) rather than a guessable os.tmpdir()/greenloop-<ts> path.
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "greenloop-"));
  const sarifPath = path.join(tmpDir, "audit.sarif");
  const sres = await run(py, path.join(pyDir(ctx), "greenloop-sarif.py"), ["--status", statusJson, "--out", sarifPath], repoPath);
  if (sres.code !== 0) output().appendLine(`Greenloop: SARIF generator exited ${sres.code}: ${sres.stderr.trim()}`);
  let raw: string | undefined;
  try {
    raw = fs.existsSync(sarifPath) ? fs.readFileSync(sarifPath, "utf8") : undefined;
  } finally {
    try { fs.rmSync(tmpDir, { recursive: true, force: true }); } catch { /* best-effort cleanup */ }
  }
  if (!raw) return 0;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  let sarif: any;
  try {
    sarif = JSON.parse(raw);
  } catch (e) {
    output().appendLine(`Greenloop: SARIF output unreadable (${(e as Error).message}).`);
    return 0;
  }
  const byFile = new Map<string, vscode.Diagnostic[]>();
  let count = 0;
  for (const run0 of sarif.runs || []) {
    for (const res of run0.results || []) {
      const loc = res.locations?.[0]?.physicalLocation;
      const rel = loc?.artifactLocation?.uri;
      if (!rel) continue;
      const line = Math.max(0, (loc?.region?.startLine ?? 1) - 1);
      const abs = path.isAbsolute(rel) ? rel : path.join(repoPath, rel);
      const sev = res.level === "error" ? vscode.DiagnosticSeverity.Error
        : res.level === "warning" ? vscode.DiagnosticSeverity.Warning : vscode.DiagnosticSeverity.Information;
      const d = new vscode.Diagnostic(new vscode.Range(line, 0, line, 1), res.message?.text || res.ruleId || "finding", sev);
      d.source = "greenloop";
      const arr = byFile.get(abs) || [];
      arr.push(d); byFile.set(abs, arr); count++;
    }
  }
  for (const [file, diags] of byFile) dc.set(vscode.Uri.file(file), diags);
  return count;
}

/** Read a repo's .audit/status.json (parsed) for the post-audit honesty check;
 *  undefined if absent or unparseable (both = "the engine wrote nothing usable"). */
export function readAuditStatus(repoPath: string): unknown {
  const statusJson = path.join(repoPath, ".audit", "status.json");
  if (!fs.existsSync(statusJson)) return undefined;
  try {
    return JSON.parse(fs.readFileSync(statusJson, "utf8"));
  } catch {
    return undefined;
  }
}

let _out: vscode.OutputChannel | undefined;
export function output(): vscode.OutputChannel {
  if (!_out) _out = vscode.window.createOutputChannel("Greenloop");
  return _out;
}
