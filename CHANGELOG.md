# Changelog

## v0.1.0 — 2026-12-27

Initial release.

- Cross-agent request capture for Codex CLI 0.153.4, OpenCode 2.0.16,
  Gemini CLI 0.74.1 and Goose 1.64.0 against a scripted local fake model.
- Six stages: startup, subdirectory start, nested file read, subagent,
  summarisation/compaction, and resume; six unique rule markers; 144 valid
  cells in the evidence matrix.
- `rulereach check .` CLI: lists missing/omitted rules and truncation cutoff
  byte per agent; JSON output supported.
- Pre-registered gate passed (`reports/gate.json`):
  - S1: Codex 0.153.4 cutoff at exactly 32,768 bytes and OpenCode 2.0.16
    config-instructions omission reproduced.
  - S2: 4 agents × 6 stages × 6 rules = 144 valid cells, 0 unsupported.
  - S3: 144/144 cells identical over 3 full runs (100%).
  - S4: capture agrees with `codex debug prompt-input` on 20/20 repos.
  - S5: 0 non-loopback connections across 136 straced invocations; 234 egress
    attempts blocked by the loopback deny proxy.
  - Kill criteria not triggered: 4/4 agents driven through summarisation; both
    known failures reproduce.
- Apache-2.0 license, tests, docs, packaging (`uv build`), and CI (offline +
  live jobs).
