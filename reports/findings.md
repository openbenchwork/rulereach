# Findings — rulereach v0.1.0 snapshot

Snapshot date: 2026-12-27. All numbers below are generated from the pinned
experiment in `experiments/run_experiment.py` and stored in checked-in
`reports/*.json`; `reports/gate.json` is computed by
`experiments/check_gate.py`.

## Pinned versions

| Agent | Version | Version match |
|---|---|---|
| Codex CLI | 0.153.4 | yes |
| OpenCode | 2.0.16 | yes |
| Gemini CLI | 0.74.1 | yes |
| Goose | 1.64.0 | yes |

## Gate summary

- **S1 (known failures): PASS.** Codex 0.153.4 truncates `AGENTS.md` at
  **exactly 32,768 bytes**: a 41,062-byte file's first 32,768 bytes are present
  in the captured model request, byte 32,769 and the tail marker are absent,
  and `codex debug prompt-input` gives the same 32,768-byte cutoff. OpenCode
  2.0.16 loads the `AGENTS.md` control rules but does not load `RULES.md`
  referenced by config `instructions` (control loaded, config marker absent).
  These reproduce `openai/codex#7138` / `fastapi-agent-blueprint#413` and
  `anomalyco/opencode#51341` respectively on the named versions.
- **S2 (coverage): PASS.** 4 agents × 6 stages × 6 rules = **144 valid cells**;
  all 24 agent-stage combinations were supported (0 unsupported cells listed).
- **S3 (repeatability): PASS.** Three full matrix runs gave **144/144
  identical cells (100%)**.
- **S4 (independent check): PASS.** Fake-model capture agreed with
  `codex debug prompt-input` on **20/20** generated repos (small, medium,
  large/truncated, nested subdirectory starts; all 5 large repos matched
  cutoff 32,768 bytes in both).
- **S5 (isolation): PASS.** Across **136 straced agent invocations**, there
  were **0 non-loopback socket connections** and **203 captured fake-model
  requests**. The loopback deny proxy refused and logged **234 egress
  attempts** from Codex/Goose (`chatgpt.com`, `ab.chatgpt.com`, `github.com`,
  `api.github.com`, `models.dev`); none left the host.
- **Kill criteria: not triggered.** 4/4 agents were driven through real
  summarisation/compaction (one post-compaction request captured per agent),
  and both known failures reproduce.

## Matrix pattern (bounded fixture)

Across all four agents in the six stages, marker observations were consistent:

| Stage | root_head / root_mid / root_tail | subdir | config | nested |
|---|---|---|---|---|
| startup | present | absent | absent (OpenCode config bug; others have no config ref) | absent |
| subdirectory | present | present | absent | absent |
| nested | present | absent | absent | present |
| subagent (child requests) | present | absent | absent | absent |
| summarisation (post-compaction) | present | absent | absent | absent |
| resume | present | absent | absent | absent |

Key bounded observations:

1. **Root rules reach all four agents at startup and survive the tested
   single compaction.** Codex, OpenCode, Gemini CLI and Goose all re-supply
   root instruction content in post-compaction requests (via rebuilt initial
   context/system prompt), even though the scripted compaction summary itself
   contains no rule markers.
2. **Subdirectory starts load nested `sub/AGENTS.md` in all four agents**
   while retaining root rules (as seen in the `subdirectory` stage).
3. **Subagents receive root rules in all four agents** (child model requests
   contained the root markers for Codex `spawn_agent` child, OpenCode
   `subagent` child, Gemini `invoke_agent`/`generalist` child, Goose
   `delegate` child).
4. **Config-referenced instructions do not reach OpenCode 2.0.16** (S1b),
   and because no other agent is given that config path in the fixture, the
   `config` marker is absent everywhere in the matrix — the difference is its
   cause (config parser path never wired) rather than agent family.
5. **On-demand nested reads reach the model** in all four agents when the
   scripted model calls a shell tool to read `docs/deep-rules.md`.

## Honesty and prior-art status

- Reproduced issues are reproductions of **already reported** issues, not new
  maintainer-confirmed bugs. `openai/codex#7138` was closed as not planned;
  `anomalyco/opencode#51341` is a reported issue on 2.0.16; later releases may
  differ.
- The Cursor forum report ("nested AGENTS.md rules vanish after summarisation")
  motivated the summarisation stage but Cursor is **out of scope** and not
  tested. Our root-rule survival observation is specific to the bounded
  fixture/agents above and should not be generalized to nested rules or Cursor.
- Closest prior art: `codex debug prompt-input` (Codex-only, reused as S4
  reference), AgentInstructions (docs/source comparison table),
  `arxiv.org/abs/2606.15828` (AGENTS.md text analysis, not runtime loading).
  No cross-agent per-stage request-capture tool was found in the proposal's
  bounded search; this is a bounded search claim, not proof of absence.

## Limitations

- Scripted fake model: measures delivery of rule text, not model compliance or
  real tool-choice behaviour.
- Pinned CLI snapshot only (2026-12-27); protocols/config schemas of future
  versions may change and break adapters.
- Single compaction with marker-free summary; does not cover multi-compaction,
  nested-rule summarisation loss, or model-initiated summarisation.
- Root `AGENTS.md` content is mirrored to `GEMINI.md` for Gemini CLI.
- Isolation evidence relies on Linux `strace` plus a loopback deny proxy; CI
  installs `strace`.
- `rulereach check` launches agents at repo root only and may list non-native
  instruction files (e.g. `GEMINI.md` for Codex) as omitted; this is shown
  per-agent so users can interpret native vs non-native sources.
