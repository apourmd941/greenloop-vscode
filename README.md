# Greenloop — Cross-App Code Audit

**From [Selran](mailto:aidin.eslampour@selran.ai). The loop that runs until green — now in VS Code.**

Greenloop audits a *folder of apps that must work together*, not just one repo. It finds the bugs
that live in the **seams between apps** — the ones where every individual repo looks green but the
system is broken — and surfaces them right in the **Problems panel**. The cross-app checks are
**free and run with no AI model at all**; an optional **AI deep audit** runs the full greenloop
methodology via Claude (with experimental Copilot/OpenAI triage).

> Greenloop is two layers: a **free, offline, pure-static** cross-app checker, and an **AI-backed
> deep audit**. You can use the static layer forever without any model or API key.

---

## Summary

- 🟢 **Fleet Static Check (free, no model, offline)** — scans your folder of apps and reports
  cross-app contract drift, manifest defects, and shared-resource conflicts in the Problems panel.
- 🤖 **AI Deep Audit** — runs greenloop's real per-repo audit (10 categories) via Claude and shows
  file:line findings. Copilot/OpenAI can *triage* findings (experimental).
- 🔗 **Cross-app aware** — models the *connections* between apps (typed, versioned contracts), which
  a single-repo linter structurally cannot see.
- 🔒 **Private by design** — the static layer never sends your code anywhere; it's local Python.

---

## What it checks

### Static fleet checks — free, no AI (the `Greenloop: Fleet Static Check` command)

For a folder of apps, greenloop builds a typed dependency graph and checks every producer→consumer
seam. It **flags what it can verify and explicitly marks what it can't** — it never guesses a pass.

**Inter-app contracts**
- **Version skew** — a consumer requires `^1.0.0` but the producer ships `2.0.0`.
- **API surface / route drift** — a consumer calls a route the producer no longer exposes.
- **Event-schema mismatch** — a subscriber expects a topic/version the publisher doesn't emit.
- **Port / wiring mismatch** — a consumer targets a port the producer doesn't bind.
- **Dangling edges** — a dependency target that isn't a real app (typo / rename / undeclared external).
- **Orchestrator conformance** — an app's orchestrator-client version disagrees with the orchestrator.
- **Reserved-port policy** — an app binds a reserved port range it shouldn't.

**Shared resources**
- **Shared-database schema disagreement** — apps sharing a database that disagree on `schema_version`.
- **Shared-secret trust boundaries** — secrets held by multiple apps (rotate-once-affects-many).

**Manifest schema validation** (the "an app silently vanishes from discovery" class)
- Missing `id`/`name`, an invalid `id` slug, an invalid `egress` enum, wrong field types, and
  **typo'd known fields** (`consume` → did you mean `consumes`?), plus **manifest-less repos**.

**Graph health**
- **Dependency cycles** (which make a safe build/fix order impossible), reported, never hidden.
- A **graph-confidence score** so DAG reasoning is never trusted more than the declarations justify.
- **Recurring patterns** clustered across apps (same finding class in N apps).
- A **fleet-green verdict**: green only when every repo is green **and** no open cross-app issue
  **and** the cross-app layer actually ran — never "N green repos = a green system."

### AI deep audit — Claude engine (the `Greenloop: Audit This Repo` command)

Runs greenloop's per-repo audit across **ten categories**, with file:line findings in the Problems
panel: **schema integrity, data flow, security, error handling, concurrency, resource bounds, spec
compliance, operational readiness, test coverage, and diagnosability.**

---

## Commands

| Command | What it runs | Needs a model? |
|---|---|---|
| **Greenloop: Fleet Static Check** | bundled pure-Python cross-app + manifest checks → Problems panel | **No — free, offline** |
| **Greenloop: Audit This Repo** | the real greenloop deep audit (Claude) → file:line findings | **Yes — Claude** |
| **Greenloop: Open Fleet Report** | opens the generated `AUDIT_FLEET.md` | No |

## How to use

1. Open a **folder that contains several apps** (each ideally with a `selran-app.json` manifest).
2. Run **`Greenloop: Fleet Static Check`** (Command Palette → `⇧⌘P`). Findings appear in the
   **Problems** panel; run **`Greenloop: Open Fleet Report`** for the full verdict.
3. For a deep per-repo audit, set `greenloop.provider` to `claude` and run
   **`Greenloop: Audit This Repo`** on a repo (needs Claude Code installed).

## Providers (for the AI layer)

`greenloop.provider`:
- **`claude`** (default) — runs the **real engine** by shelling to the `claude` CLI. Requires
  [Claude Code](https://claude.com/claude-code).
- **`vscode-lm`** — VS Code Language Model API (Copilot or any model you have). **Experimental:**
  no greenloop skill runtime and no repo file access, so it only *triages* the static findings.
- **`openai`** — your `OPENAI_API_KEY` (env var, never stored in settings). Same experimental limit.

> Only the **Claude** path produces real file:line audit findings. Copilot/OpenAI summarize and
> prioritize the static findings and are labelled experimental everywhere.

## Requirements

- **Python 3** on PATH (for the free static layer) — override with `greenloop.pythonPath`.
- For the AI deep audit: **Claude Code** (`claude` on PATH).

## Develop & release (maintainer)

```
npm install && npm run compile      # then F5 in VS Code to run the Extension Dev Host
```

Releases are automated: push a tag matching `package.json` (e.g. `v0.1.0`) and the **Release**
GitHub Action builds the `.vsix`, attaches it to a GitHub Release, and — once the `VSCE_PAT`
repo secret is set — publishes to the VS Code Marketplace. One-time: create the `selran`
publisher, generate an Azure DevOps PAT (scope *Marketplace → Manage*), add it as the `VSCE_PAT`
secret. See `.github/workflows/release.yml`.

## License — personal, non-commercial

Greenloop is released under the **Selran Personal Use License v1.0** (see `LICENSE`). You may
install and use it for **personal, non-commercial purposes**. **Commercial use, redistribution, and
rebranding require prior written permission** — contact **aidin.eslampour@selran.ai**.

© 2026 Selran — Aidin Eslampour. All rights reserved. *Selran Greenloop — © Selran, Aidin Eslampour.*
