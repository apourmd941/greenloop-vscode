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
  if (ownerId) {
    const m = idToManifest.get(ownerId);
    if (m && exists(m)) return m;               // 1. the owner's own manifest
    const repo = idToRepo.get(ownerId);
    if (repo && exists(repo)) return repo;      // 2. manifest absent → the owner's repo FOLDER
    return undefined;                           //    never mis-anchor a known owner onto another app
  }
  // 3. only when the owner is unknown, fall back to the first app's manifest
  if (fallbackId) {
    const fm = idToManifest.get(fallbackId);
    if (fm && exists(fm)) return fm;
  }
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
  // Tolerate both the canonical top-level shape ({open, findings_list}) and the
  // nested {findings: {open, list}} / top-level `findings` array variants that
  // greenloop's own rollup accepts — otherwise a valid status reads as 0 open.
  const fField = obj.findings;
  const fObj = (fField && typeof fField === "object" && !Array.isArray(fField)) ? (fField as Record<string, unknown>) : {};
  const open = (obj.open && typeof obj.open === "object") ? (obj.open as Record<string, unknown>)
    : (fObj.open && typeof fObj.open === "object") ? (fObj.open as Record<string, unknown>)
      : {};
  const num = (v: unknown): number => (typeof v === "number" && isFinite(v) ? v : 0);
  const list = Array.isArray(obj.findings_list) ? (obj.findings_list as unknown[])
    : Array.isArray(fField) ? (fField as unknown[])
      : Array.isArray(fObj.list) ? (fObj.list as unknown[])
        : undefined;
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
  // Flag ANY under-render, not just zero: if status.json reports N open findings but
  // fewer than N reached the Problems panel (no findings_list, or locationless entries
  // dropped during SARIF conversion), the result is incomplete — never a clean "green".
  const underReported = s.openTotal > 0 && renderedCount < s.openTotal;
  if (underReported) {
    return {
      text: `Greenloop: ${repoName} — status.json reports ${s.openCritical} critical / ${s.openHigh} high open ` +
        `(${s.openTotal} total), but only ${renderedCount} reached Problems` +
        (s.hasFindingsList ? "" : " (no findings_list emitted)") +
        `. The audit output is incomplete — do NOT treat this as clean.`,
      mismatch: true,
    };
  }
  return { text: `Greenloop: ${repoName} — audit complete · ${renderedCount} finding(s) in Problems.`, mismatch: false };
}
