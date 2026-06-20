// providers.ts — backend abstraction for the AI-backed work.
//
// HONESTY: only the `claude` provider runs greenloop's ACTUAL methodology — it
// shells to the `claude` CLI, which executes the real app-audit/audit-fix skills
// (file-reading, multi-agent reviewers, convergent loop) in the repo. The
// `vscode-lm` (Copilot et al.) and `openai` providers are generic chat models with
// no greenloop skill runtime and no repo file access here: they can TRIAGE/explain
// the static findings, not perform the deep code audit. They are labelled
// experimental everywhere so results are never mistaken for the Claude engine.
import * as vscode from "vscode";
import * as cp from "child_process";

export type ProviderId = "claude" | "vscode-lm" | "openai";

export interface Provider {
  id: ProviderId;
  label: string;
  experimental: boolean;
  /** Generic completion (used for finding triage/explanation across all backends). */
  complete(prompt: string, token: vscode.CancellationToken): Promise<string>;
}

export function getProviderId(): ProviderId {
  return (vscode.workspace.getConfiguration("greenloop").get<ProviderId>("provider")) || "claude";
}

export function getProvider(): Provider {
  switch (getProviderId()) {
    case "vscode-lm": return vscodeLmProvider;
    case "openai": return openaiProvider;
    default: return claudeProvider;
  }
}

// --- Claude: shells to the `claude` CLI (the user's own session/subscription) ---
const claudeProvider: Provider = {
  id: "claude",
  label: "Claude (real greenloop engine)",
  experimental: false,
  complete(prompt, _token) {
    return new Promise((resolve, reject) => {
      cp.execFile("claude", ["-p", prompt], { maxBuffer: 64 * 1024 * 1024 }, (err, stdout, stderr) => {
        if (err && !stdout) reject(new Error(stderr || "claude CLI failed (is Claude Code installed and on PATH?)"));
        else resolve(stdout || "");
      });
    });
  },
};

/** Run the REAL deep audit in `repoPath` via the Claude engine; writes .audit/status.json. */
export function runClaudeEngineAudit(repoPath: string, token: vscode.CancellationToken): Promise<string> {
  return new Promise((resolve, reject) => {
    const prompt = "Run a greenloop deep audit (the app-audit skill) on this repository and write " +
      "the machine-readable summary to .audit/status.json with a findings_list. Do not fix anything.";
    const child = cp.execFile("claude", ["-p", prompt], { cwd: repoPath, maxBuffer: 64 * 1024 * 1024 },
      (err, stdout, stderr) => (err && !stdout ? reject(new Error(stderr || "claude CLI failed")) : resolve(stdout || "")));
    token.onCancellationRequested(() => child.kill());
  });
}

// --- VS Code Language Model API: Copilot or any model the user has, with consent ---
const vscodeLmProvider: Provider = {
  id: "vscode-lm",
  label: "VS Code Language Model (Copilot/others) — experimental",
  experimental: true,
  async complete(prompt, token) {
    const lm = (vscode as unknown as { lm?: typeof vscode.lm }).lm;
    if (!lm || typeof lm.selectChatModels !== "function") {
      throw new Error("VS Code Language Model API unavailable — update VS Code or install a chat model provider (e.g. Copilot).");
    }
    const models = await lm.selectChatModels();
    if (!models.length) throw new Error("No chat models available in VS Code. Sign in to Copilot or another model provider.");
    const resp = await models[0].sendRequest([vscode.LanguageModelChatMessage.User(prompt)], {}, token);
    let text = "";
    for await (const chunk of resp.text) text += chunk;
    return text;
  },
};

// --- OpenAI: user's own key from the OPENAI_API_KEY env var (never stored in settings) ---
const openaiProvider: Provider = {
  id: "openai",
  label: "OpenAI — experimental",
  experimental: true,
  async complete(prompt, _token) {
    const key = process.env.OPENAI_API_KEY;
    if (!key) throw new Error("Set OPENAI_API_KEY in your environment to use the OpenAI provider.");
    const model = vscode.workspace.getConfiguration("greenloop").get<string>("openaiModel") || "gpt-4o";
    const resp = await fetch("https://api.openai.com/v1/chat/completions", {
      method: "POST",
      headers: { "content-type": "application/json", authorization: `Bearer ${key}` },
      body: JSON.stringify({ model, messages: [{ role: "user", content: prompt }] }),
    });
    if (!resp.ok) throw new Error(`OpenAI API ${resp.status}: ${await resp.text()}`);
    const data = (await resp.json()) as { choices?: { message?: { content?: string } }[] };
    return data.choices?.[0]?.message?.content || "";
  },
};
