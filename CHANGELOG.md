# Changelog

## 0.1.0 — initial release

- **Fleet Static Check** (free, no AI model, offline): cross-app contract checks (version skew,
  surface/route drift, event-schema mismatch, port/wiring, dangling edges, orchestrator
  conformance, reserved-port policy), shared-database schema disagreement, manifest-schema
  validation, dependency-cycle detection, graph confidence, and a fleet-green verdict — all surfaced
  in the Problems panel.
- **AI Deep Audit** via Claude (the real greenloop engine, 10 audit categories) → file:line findings.
- **Experimental** Copilot (`vscode-lm`) and OpenAI providers for triaging the static findings.
- **Open Fleet Report** command.

From Selran. Personal, non-commercial use (see LICENSE).
