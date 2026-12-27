# rulereach — pre-registered gate

Source: `proposals/batch-07-selected.md` (batch 07, project 69). Copied verbatim
before implementation. Criteria are not weakened; any change requires a new
pre-registration and invalidates earlier claims.

A project passes only if ALL success criteria pass (`reports/gate.json`) and NO
kill criterion triggers. On failure: no repo/push/tag/release; report NOT
RELEASED.

## Gate (verbatim from batch-07-selected.md)

- S1: Codex 0.153.4 cutoff at exactly 32,768 bytes and OpenCode 2.0.16 instruction-file omission reproduced.
- S2: 4 agents, 6 stages, >=80 valid cells; unsupported cells listed.
- S3: >=98% identical results over 3 runs.
- S4: capture agrees with `codex debug prompt-input` on 20/20 test repos.
- S5: isolation: 0 outbound connections beyond local fake model.
- Kill: fewer than 3 agents can be driven through summarisation; or neither known failure reproduces.
- Scripted local fake model only; no API keys/costs.

## Exact check commands

```bash
uv run python experiments/check_gate.py
# emits reports/gate.json from checked-in evidence in reports/
uv run pytest -q
uv run ruff check .
```

Evidence files read by `experiments/check_gate.py`:

- `reports/known_cases.json` — S1 (and kill: neither known failure reproduces)
- `reports/matrix.json` — S2 (4 agents × 6 stages × rule markers, unsupported cells listed)
- `reports/repeat.json` — S3 (3 runs, >=98% identical results)
- `reports/codex_crosscheck.json` — S4 (20/20 test repos vs `codex debug prompt-input`)
- `reports/network.json` — S5 (0 outbound connections beyond the local fake model)
- `reports/summarisation.json` — kill criterion (agents drivable through summarisation)

## Post-release (not gate criteria)

CI action, agent-release compatibility table, upstream reports. No upstream
issue/PR is filed automatically. Distribution/adoption is post-release only.
