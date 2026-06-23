// Tests for the pure diagnostic-decision helpers (compiled to out/ from
// src/diagnostics_logic.ts). Plain node:test — zero deps — runnable via `npm test`.
// These cover the false-green guard (#4) and the manifest-missing anchor (#6).
"use strict";
const test = require("node:test");
const assert = require("node:assert");
const path = require("node:path");

const { chooseAnchorFile, summarizeAuditStatus, auditCompletionMessage } =
  require(path.join(__dirname, "..", "out", "diagnostics_logic.js"));

test("chooseAnchorFile: existing owner manifest wins", () => {
  const man = new Map([["api", "/api/selran-app.json"]]);
  const repo = new Map([["api", "/api"]]);
  const f = chooseAnchorFile("api", man, repo, undefined, (p) => p === "/api/selran-app.json");
  assert.strictEqual(f, "/api/selran-app.json");
});

test("chooseAnchorFile: manifest-missing finding falls back to the repo folder (not dropped)", () => {
  const man = new Map([["ghost", "/ghost/selran-app.json"]]); // does not exist
  const repo = new Map([["ghost", "/ghost"]]);
  const f = chooseAnchorFile("ghost", man, repo, undefined, (p) => p === "/ghost");
  assert.strictEqual(f, "/ghost", "must anchor to the repo folder so it still surfaces");
});

test("chooseAnchorFile: nothing exists → undefined", () => {
  const f = chooseAnchorFile("x", new Map([["x", "/x/m.json"]]), new Map([["x", "/x"]]), undefined, () => false);
  assert.strictEqual(f, undefined);
});

test("summarizeAuditStatus: reads open counts and findings_list presence", () => {
  const s = summarizeAuditStatus({ open: { critical: 2, high: 1 }, findings_list: [{}, {}] });
  assert.strictEqual(s.hasFindingsList, true);
  assert.strictEqual(s.listCount, 2);
  assert.strictEqual(s.openTotal, 3);
  assert.strictEqual(s.openCritical, 2);
});

test("summarizeAuditStatus: tolerates a malformed / partial status", () => {
  const s = summarizeAuditStatus({ open: { critical: 1 } }); // no findings_list
  assert.strictEqual(s.hasFindingsList, false);
  assert.strictEqual(s.openCritical, 1);
  assert.strictEqual(summarizeAuditStatus(null).openTotal, 0);
});

test("auditCompletionMessage: open findings but no findings_list → false-green flagged", () => {
  const s = summarizeAuditStatus({ open: { critical: 2 } });
  const m = auditCompletionMessage("repo", 0, s);
  assert.strictEqual(m.mismatch, true);
  assert.match(m.text, /do NOT treat this as clean/);
});

test("auditCompletionMessage: open findings but 0 rendered → flagged", () => {
  const s = summarizeAuditStatus({ open: { high: 3 }, findings_list: [{}, {}, {}] });
  const m = auditCompletionMessage("repo", 0, s);
  assert.strictEqual(m.mismatch, true);
});

test("auditCompletionMessage: genuinely clean (0 open, list present, 0 rendered) → no mismatch", () => {
  const s = summarizeAuditStatus({ open: { critical: 0, high: 0 }, findings_list: [] });
  const m = auditCompletionMessage("repo", 0, s);
  assert.strictEqual(m.mismatch, false);
  assert.match(m.text, /audit complete/);
});

test("auditCompletionMessage: counts match → no mismatch", () => {
  const s = summarizeAuditStatus({ open: { high: 2 }, findings_list: [{}, {}] });
  assert.strictEqual(auditCompletionMessage("repo", 2, s).mismatch, false);
});

test("auditCompletionMessage: no status at all → flagged unverified", () => {
  assert.strictEqual(auditCompletionMessage("repo", 0, undefined).mismatch, true);
});

// ---- regression: round-2 audit findings ----

test("chooseAnchorFile: a KNOWN owner with a missing manifest does NOT mis-anchor onto another app", () => {
  const man = new Map([["ghost", "/ghost/selran-app.json"], ["api", "/api/selran-app.json"]]);
  const repo = new Map([["ghost", "/ghost"], ["api", "/api"]]);
  // ghost's manifest is absent; api's manifest exists. Must pick ghost's repo folder, NOT api's manifest.
  const f = chooseAnchorFile("ghost", man, repo, "api", (p) => p === "/api/selran-app.json" || p === "/ghost");
  assert.strictEqual(f, "/ghost");
});

test("chooseAnchorFile: unknown owner falls back to the first app's manifest", () => {
  const man = new Map([["api", "/api/selran-app.json"]]);
  const repo = new Map([["api", "/api"]]);
  const f = chooseAnchorFile(undefined, man, repo, "api", (p) => p === "/api/selran-app.json");
  assert.strictEqual(f, "/api/selran-app.json");
});

test("summarizeAuditStatus: tolerates the nested findings.open / findings.list shape", () => {
  const s = summarizeAuditStatus({ findings: { open: { critical: 1, high: 2 }, list: [{}, {}, {}] } });
  assert.strictEqual(s.openCritical, 1);
  assert.strictEqual(s.openHigh, 2);
  assert.strictEqual(s.openTotal, 3);
  assert.strictEqual(s.hasFindingsList, true);
  assert.strictEqual(s.listCount, 3);
});

test("summarizeAuditStatus: tolerates a top-level findings array as the list", () => {
  const s = summarizeAuditStatus({ findings: [{}, {}] });
  assert.strictEqual(s.hasFindingsList, true);
  assert.strictEqual(s.listCount, 2);
});

test("auditCompletionMessage: PARTIAL under-render (open 3, rendered 1) is flagged", () => {
  const s = summarizeAuditStatus({ open: { high: 3 }, findings_list: [{}, {}, {}] });
  const m = auditCompletionMessage("repo", 1, s);
  assert.strictEqual(m.mismatch, true);
  assert.match(m.text, /incomplete/);
});

test("auditCompletionMessage: rendered >= open total is clean", () => {
  const s = summarizeAuditStatus({ open: { high: 2 }, findings_list: [{}, {}] });
  assert.strictEqual(auditCompletionMessage("repo", 3, s).mismatch, false);
});
