# Greenloop for VS Code

A front-end for [greenloop](https://github.com/apourmd941/selran-devloop) — "the loop that runs
until green" — inside VS Code.

## What it does

| Command | What it runs | Needs a model? |
|---|---|---|
| **Greenloop: Fleet Static Check** | The bundled pure-Python fleet checks (discover → contracts → manifest validation → roll-up) over your folder of apps → findings in the **Problems panel** | **No** — free, no LLM, no key |
| **Greenloop: Audit This Repo** | The real greenloop deep audit (file:line findings → Problems panel) | **Yes — Claude** (shells to the `claude` CLI / your Claude Code) |
| **Greenloop: Open Fleet Report** | Opens `AUDIT_FLEET.md` | No |

## The provider model (important)

greenloop is two layers:

1. **Static fleet checks** — pure Python, *no model*. Cross-app contract drift, version skew,
   manifest defects, dangling edges, shared-DB disagreement, graph confidence. Works for anyone,
   free, offline.
2. **The deep audit/fix** — greenloop's actual methodology (skills + convergent loop). This is
   **Claude-native**: it runs by shelling to the `claude` CLI, which executes the real
   `app-audit`/`audit-fix` skills with file access.

`greenloop.provider` selects the backend for AI work:

- **`claude`** (default) — runs the **real engine**. Requires Claude Code installed (`claude` on PATH).
- **`vscode-lm`** — uses the **VS Code Language Model API** (Copilot or any model you have). **Experimental:** no greenloop skill runtime and no repo file access, so it can only *triage/explain* the static findings, **not** perform the deep code audit.
- **`openai`** — your `OPENAI_API_KEY` (env var, never stored in settings). Same experimental triage-only limitation.

> Only the **Claude** path produces real file:line audit findings. The others summarize/prioritize
> the static findings and are labelled experimental everywhere.

## Requirements

- **Python 3** on PATH (for the static layer) — set `greenloop.pythonPath` if needed.
- For the real audit: **Claude Code** (`claude` CLI).
- The bundled fleet scripts live in `python/` and are the source-of-truth greenloop scripts
  (re-synced from the plugin via `./sync-python.sh` before packaging).

## Develop

```
cd vscode-extension
npm install
npm run compile      # or: npm run watch
# then press F5 in VS Code to launch an Extension Development Host
```

## Publish (you, the author)

```
./sync-python.sh                 # refresh bundled python from the plugin
npm run compile
npx @vscode/vsce package         # -> greenloop-x.y.z.vsix
npx @vscode/vsce publish         # needs an Azure DevOps publisher account (publisher: "selran")
```

## License

Selran Personal Use License v1.0 (see `LICENSE`). © 2026 Selran / Aidin Eslampour.
