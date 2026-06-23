// diagnostics_logic.ts — pure, vscode-free decision helpers for the diagnostic
// publishers. Kept free of the `vscode` module so they can be unit-tested with
// plain `node --test` (see test/diagnostics_logic.test.js). fleet.ts/extension.ts
// import these and do the vscode-specific glue (Diagnostic objects, messages).
import * as fs from "fs";

/**
 * Pick the file a cross-app/manifest finding should anchor to in the Problems
 * panel. A `manifest-missing` (or dangling) finding names a selran-app.json that
 * does NOT exist — anchoring to it and skipping (the old behavior) silently drops
 * exactly the findings that matter. Fall back to the owner's repo folder so the
 * finding still surfaces. `exists` is injectable for testing.
 */
export function chooseAnchorFile(
  ownerId: string | undefined,
  idToManifest: Map<string, string>,
  idToRepo: Map<string, string>,
  fallbackId: string | undefined,
  exists: (p: string) => boolean = (p) => fs.existsSync(p),
): string | undefined {
  const manifests = [
    ownerId ? idToManifest.get(ownerId) : undefined,
    fallbackId ? idToManifest.get(fallbackId) : undefined,
  ].filter((p): p is string => !!p);
  for (const m of manifests) if (exists(m)) return m;
  const repo = ownerId ? idToRepo.get(ownerId) : undefined; // manifest absent → anchor to the repo folder
  if (repo && exists(repo)) return repo;
  return undefined;
}

export interface AuditStatusSummary {
  hasFindingsList: boolean;
  listCount: number;
  openTotal: number;
  openCritical: number;
  openHigh: number;
}

/** Parse a .audit/status.json object into the few numbers we gate on. Tolerant
 *  of missing/garbage fields (a malformed status is exactly what we must catch). */
export function summarizeAuditStatus(raw: unknown): AuditStatusSummary {
  const obj = (raw && typeof raw === "object") ? (raw as Record<string, unknown>) : {};
  const open = (obj.open && typeof obj.open === "object") ? (obj.open as Record<string, unknown>) : {};
  const num = (v: unknown): number => (typeof v === "number" && isFinite(v) ? v : 0);
  const list = Array.isArray(obj.findings_list) ? (obj.findings_list as unknown[]) : undefined;
  const oc = num(open.critical), oh = num(open.high), om = num(open.medium), ol = num(open.low), oi = num(open.info);
  return {
    hasFindingsList: list !== undefined,
    listCount: list ? list.length : 0,
    openTotal: oc + oh + om + ol + oi,
    openCritical: oc,
    openHigh: oh,
  };
}

export interface CompletionMessage { text: string; mismatch: boolean; }

/**
 * Decide what to tell the user after an audit. The bug this guards: the engine
 * can write a status.json with open findings but no usable findings_list, the
 * SARIF then renders 0 results, and the extension would announce "complete — 0
 * findings" (a false green). Cross-check the rendered count against status.open.
 */
export function auditCompletionMessage(
  repoName: string,
  renderedCount: number,
  s: AuditStatusSummary | undefined,
): CompletionMessage {
  if (!s) {
    return {
      text: `Greenloop: ${repoName} — the audit produced no readable .audit/status.json. ` +
        `Result is unverified (not clean) — see the Greenloop output channel.`,
      mismatch: true,
    };
  }
  const underReported = (s.openTotal > 0) && (renderedCount === 0 || !s.hasFindingsList);
  if (underReported) {
    return {
      text: `Greenloop: ${repoName} — status.json reports ${s.openCritical} critical / ${s.openHigh} high open, ` +
        `but only ${renderedCount} could be shown` + (s.hasFindingsList ? "" : " (no findings_list emitted)") +
        `. The audit output is incomplete — do NOT treat this as clean.`,
      mismatch: true,
    };
  }
  return { text: `Greenloop: ${repoName} — audit complete · ${renderedCount} finding(s) in Problems.`, mismatch: false };
}
