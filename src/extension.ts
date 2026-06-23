// extension.ts — Greenloop VS Code extension entry point.
import * as vscode from "vscode";
import * as path from "path";
import * as fs from "fs";
import { runStaticCheck, publishStaticDiagnostics, publishAuditDiagnostics, readAuditStatus, output } from "./fleet";
import { getProvider, runClaudeEngineAudit } from "./providers";
import { summarizeAuditStatus, auditCompletionMessage } from "./diagnostics_logic";

let staticDc: vscode.DiagnosticCollection;
let auditDc: vscode.DiagnosticCollection;

export function activate(ctx: vscode.ExtensionContext): void {
  staticDc = vscode.languages.createDiagnosticCollection("greenloop-fleet");
  auditDc = vscode.languages.createDiagnosticCollection("greenloop");
  ctx.subscriptions.push(staticDc, auditDc);

  ctx.subscriptions.push(
    vscode.commands.registerCommand("greenloop.fleetStaticCheck", () => fleetStaticCheck(ctx)),
    vscode.commands.registerCommand("greenloop.auditRepo", () => auditRepo(ctx)),
    vscode.commands.registerCommand("greenloop.showReport", () => showReport(ctx)),
  );
}

export function deactivate(): void { /* DiagnosticCollections disposed via subscriptions */ }

// Free, no model: cross-app + manifest checks → Problems panel.
async function fleetStaticCheck(ctx: vscode.ExtensionContext): Promise<void> {
  await vscode.window.withProgress(
    { location: vscode.ProgressLocation.Notification, title: "Greenloop: fleet static check (free)…" },
    async () => {
      const res = await runStaticCheck(ctx);
      if (!res) return;
      const n = publishStaticDiagnostics(staticDc, res.status, res.outDir);
      const v = res.status.verdict_label || (res.status.fleet_green ? "FLEET GREEN" : "NOT GREEN");
      const gc = res.status.graph_confidence?.score;
      vscode.window.showInformationMessage(
        `Greenloop: ${v} — ${n} cross-app/manifest finding(s) in Problems${gc !== undefined ? ` · graph-confidence ${gc}` : ""}.`,
        "Open Report"
      ).then((p) => { if (p) showReport(ctx); });
    }
  );
}

// AI-backed audit. Claude = real engine (file:line findings). Others = experimental triage.
async function auditRepo(ctx: vscode.ExtensionContext): Promise<void> {
  const repo = activeRepo();
  if (!repo) { vscode.window.showErrorMessage("Greenloop: open a repo folder (or a file in one) first."); return; }
  const provider = getProvider();

  if (provider.id !== "claude") {
    const go = await vscode.window.showWarningMessage(
      `Greenloop: provider "${provider.label}" cannot run the real code audit (no greenloop skill runtime / repo file access). ` +
      `It can only triage the static findings. Switch greenloop.provider to "claude" for the real audit.`,
      "Triage static findings anyway", "Cancel"
    );
    if (go !== "Triage static findings anyway") return;
    return triageWithProvider(ctx, repo);
  }

  await vscode.window.withProgress(
    { location: vscode.ProgressLocation.Notification, title: `Greenloop: auditing ${path.basename(repo)} via Claude…`, cancellable: true },
    async (_p, token) => {
      try {
        await runClaudeEngineAudit(repo, token);
      } catch (e) {
        vscode.window.showErrorMessage(`Greenloop audit failed: ${(e as Error).message}`);
        output().show(true);
        return;
      }
      const n = await publishAuditDiagnostics(ctx, auditDc, repo);
      // Cross-check the rendered count against status.json so a malformed/partial
      // audit output (open findings but no usable findings_list) can't be reported
      // as a clean "0 findings" — status.json never lies; the panel might be empty.
      const summary = summarizeAuditStatus(readAuditStatus(repo));
      const msg = auditCompletionMessage(path.basename(repo), n, summary);
      if (msg.mismatch) {
        vscode.window.showWarningMessage(msg.text);
        output().show(true);
      } else {
        vscode.window.showInformationMessage(msg.text);
      }
    }
  );
}

// Experimental: feed the static findings to the chosen model for prioritization/explanation.
async function triageWithProvider(ctx: vscode.ExtensionContext, repo: string): Promise<void> {
  const res = await runStaticCheck(ctx);
  if (!res) return;
  const contracts = path.join(res.outDir, "fleet-contracts.json");
  const findings = fs.existsSync(contracts) ? fs.readFileSync(contracts, "utf8") : "{}";
  const provider = getProvider();
  await vscode.window.withProgress(
    { location: vscode.ProgressLocation.Notification, title: `Greenloop: triaging findings via ${provider.label}…`, cancellable: true },
    async (_p, token) => {
      const prompt = "You are triaging cross-app fleet findings from greenloop (a code-audit tool). " +
        "Prioritize them, group recurring themes, and give the top 5 to fix first with why. Findings JSON:\n\n" + findings;
      try {
        const out = await provider.complete(prompt, token);
        const ch = output();
        ch.appendLine(`\n===== AI triage (${provider.label} — EXPERIMENTAL, not the Claude engine) =====`);
        ch.appendLine(out);
        ch.show(true);
      } catch (e) {
        vscode.window.showErrorMessage(`Greenloop triage failed: ${(e as Error).message}`);
      }
    }
  );
}

async function showReport(ctx: vscode.ExtensionContext): Promise<void> {
  const md = path.join(ctx.globalStorageUri.fsPath, "fleet", "AUDIT_FLEET.md");
  if (!fs.existsSync(md)) { vscode.window.showInformationMessage("Greenloop: run a fleet static check first."); return; }
  await vscode.commands.executeCommand("markdown.showPreview", vscode.Uri.file(md));
}

function activeRepo(): string | undefined {
  const active = vscode.window.activeTextEditor?.document.uri;
  if (active) {
    const wf = vscode.workspace.getWorkspaceFolder(active);
    if (wf) return wf.uri.fsPath;
  }
  return vscode.workspace.workspaceFolders?.[0]?.uri.fsPath;
}
