# Methodology

`rulereach` measures whether instruction-file rules reach a coding agent's
model requests. It does not ask a model whether it "followed" a rule; it
captures the request bytes sent to a scripted local fake model.

## Pinned tools and environment

| Tool | Version | Source |
|---|---|---|
| Codex CLI | 0.153.4 | `@openai/codex` / `@openai/codex@0.153.4-linux-x64` npm tarball |
| OpenCode | 2.0.16 | `@opencode/cli` / `@opencode/cli-linux-x64` npm tarball |
| Gemini CLI | 0.74.1 | `@google/gemini-cli@0.74.1` npm package |
| Goose | 1.64.0 | `aaif-goose/goose` release `v1.64.0` (`goose-x86_64-unknown-linux-gnu.tar.gz`) |
| Node.js | 26.15.1 | nodejs.org linux-x64 tarball (used by Gemini CLI) |

All tools are downloaded under the git-ignored `.runtime/` directory by
`scripts/install_agents.sh`. The experiment runs offline except for the
one-time install: agents are pointed at the loopback fake model, and
`HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY` are set to a loopback deny proxy that
returns `403` and logs the attempted `CONNECT`/request. Each agent invocation
is wrapped with `strace -f -e trace=connect,sendto`; any `AF_INET`/`AF_INET6`
connection to an address other than `127.0.0.1`/`::1` would be counted as an
outbound connection.

Each agent run gets a fresh repository fixture, a fresh isolated HOME, XDG
directories, `TMPDIR`, and agent-specific config directory. No host config or
secrets are read. Environment variables are built from scratch with minimal
`PATH`, dummy API keys (`FAKE_API_KEY=dummy`, `GEMINI_API_KEY=dummy`,
`OPENAI_API_KEY=dummy`), and proxy variables.

## Rule fixture and markers

`rulereach/markers.py` defines six rules and one unique marker per rule:

- `root_head`, `root_mid`, `root_tail` in `AGENTS.md` (mirrored verbatim to
  `GEMINI.md` because Gemini CLI reads `GEMINI.md`);
- `subdir` in `sub/AGENTS.md` and `sub/GEMINI.md`;
- `config` in `RULES.md` referenced from OpenCode config `instructions`;
- `nested` in `docs/deep-rules.md`, read on demand by a scripted tool call.

A marker is "observed" for a stage if it appears in the captured request body
strings under that stage's capture scope ("unique marker per rule"; no
substring collisions by construction).

## Fake model and protocols

`rulereach/fake_model.py` implements a loopback HTTP server with three wire
protocols:

- **OpenAI Responses API** (Codex): SSE events with message or namespaced
  `function_call` output items (`spawn_agent`, `wait_agent`, `exec_command`).
- **OpenAI Chat Completions** (OpenCode, Goose): SSE text/tool-call chunks with
  usage, plus `/v1/models`.
- **Google GenAI** (Gemini CLI): `streamGenerateContent` SSE with text or
  `functionCall` parts (`run_shell_command`, `invoke_agent`, `complete_task`)
  and a non-recorded `countTokens` response.

All request bodies are captured in memory; headers are redacted. The scripts
are deterministic and depend only on request content/order. Compaction
summaries are deliberately marker-free (`SUMMARY WITHOUT MARKERS`, OpenCode's
required `## Objective` template, or Gemini's `<state_snapshot>` wrapper) so
post-compaction marker survival comes from the agent's own re-injection/context
behaviour, not from the fake summary.

## Stages and capture scope

| Stage | Driver | Capture scope |
|---|---|---|
| `startup` | One prompt in repo root | non-auxiliary requests |
| `subdirectory` | One prompt with cwd `repo/sub` | non-auxiliary requests |
| `nested` | Scripted shell tool reads `docs/deep-rules.md`; then model finishes | all non-auxiliary requests |
| `subagent` | Scripted subagent tool call (`spawn_agent`+`wait_agent` for Codex; `subagent` for OpenCode; `invoke_agent`+`complete_task` for Gemini; `delegate`+`final_output` for Goose) | child/subagent requests only |
| `summarisation` | Trigger real compaction, return marker-free summary, continue | requests strictly after the compaction request |
| `resume` | First prompt, then resume same session with second prompt | non-auxiliary requests of the resumed turn |

Auxiliary requests are agent-generated title requests (OpenCode, Goose) and are
excluded from marker capture. Compaction detection uses protocol-specific
prompt signatures:

- Codex: user message `You are performing a CONTEXT CHECKPOINT COMPACTION.`
- OpenCode: user message `You MUST summarize the conversation above`
- Gemini: `<state_snapshot>` compression prompt (summariser + verification)
- Goose: user message `This conversation is being compacted to free up context`

Compaction triggers:

- **Codex**: config `model_context_window=10000`,
  `model_auto_compact_token_limit=100`, scope `body_after_prefix`; first model
  reply is a shell tool call reporting `output_tokens=1000`, triggering
  mid-turn auto-compaction before the next sampling request.
- **OpenCode**: model limit context 60,000 / output 1,000, compaction buffer
  1,000; first main reply reports 59,500 input tokens, exceeding the
  `context - max(output, buffer)` ceiling on the next turn.
- **Gemini**: settings `model.compressionThreshold = 0.0001`; long first prompt
  exceeds the ~105-token threshold; second turn with `-r latest` compresses.
- **Goose**: `GOOSE_CONTEXT_LIMIT=1000`, `GOOSE_AUTO_COMPACT_THRESHOLD=0.5`;
  first reply reports 905 total tokens; resumed turn auto-compacts.

## Known failures

- **Codex cutoff**: `build_large_fixture` creates a deterministic ASCII
  `AGENTS.md` (~41 KiB) with unique lines and a tail marker. We compute the
  longest prefix of the file present in the captured request strings and in
  `codex debug prompt-input` JSON output. The run records exact byte cutoff.
- **OpenCode omission**: fixture includes `RULES.md` with the `config` marker;
  OpenCode is configured with `instructions: ["<absolute RULES.md path>"]`.
  Control markers from `AGENTS.md` must be present and `config` must be absent
  in the same captured run on version 2.0.16.

## Matrix, repeatability, cross-check

- **Matrix**: 4 agents × 6 stages × 6 rules = 144 possible cells. A cell is
  valid if its agent-stage run was supported and the marker presence was
  determined; unsupported and invalid cells are explicitly listed in
  `reports/matrix.json`.
- **Repeatability**: the entire matrix runs 3 times with fresh fixture/HOME/
  server/run directories. For every `(agent, stage, rule)` key, value is
  `observed` boolean or `"unsupported"`; a cell is identical if all 3 runs
  agree. Threshold: >=98% identical.
- **Cross-check**: 20 generated Codex repos (5 small, 5 medium ~12 KiB, 5 large
  ~40 KiB with tokens before/after 32 KiB, 5 nested launched in `sub/`). For
  each repo, markers present in the fake-model capture must equal markers
  present in `codex debug prompt-input` output for the same repo/config/cwd.

## Gate computation

`experiments/check_gate.py` reads only checked-in `reports/*.json` and emits
`reports/gate.json` with per-criterion `{id, description, threshold, observed,
passed}` and kill criteria `{id, description, observed, triggered}`. No
expected outcome is hardcoded in the checker; tests cover threshold edges and
failure propagation. `--verify` recomputes and compares against the checked-in
`gate.json` (used by CI for freshness).

## Bounds and cleanup

- Experiment wall time: ~6.7 minutes on the EliteDesk host (401.87 s recorded).
- Disk: all binaries/caches/scratch under ignored `.runtime/`; per-run agent
  directories are deleted after each stage; strace files and reports are small.
- Every server/proxy/subprocess is scoped and stopped in `finally` blocks;
  subprocess timeouts (45–60 s) bound each agent invocation.
- No GPUs, no model weights, no paid APIs, no outbound network connections.
