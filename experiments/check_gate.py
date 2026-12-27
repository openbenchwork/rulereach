#!/usr/bin/env python3
"""Evaluate the pre-registered rulereach gate from checked-in reports.

All values are derived from reports written by experiments/run_experiment.py
(real agent runs and checked-in evidence); no expected outcome is hardcoded.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REPORTS = ROOT / "reports"


def load_report(reports_dir: Path, name: str) -> Any:
    path = reports_dir / name
    if not path.exists():
        raise FileNotFoundError(f"missing evidence report: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def build_gate(reports_dir: Path) -> dict[str, Any]:
    known = load_report(reports_dir, "known_cases.json")
    matrix = load_report(reports_dir, "matrix.json")
    repeat = load_report(reports_dir, "repeat.json")
    crosscheck = load_report(reports_dir, "codex_crosscheck.json")
    network = load_report(reports_dir, "network.json")
    summarisation = load_report(reports_dir, "summarisation.json")

    # ---- S1 ----
    codex = known["codex_cutoff"]
    opencode = known["opencode_instructions_omission"]
    s1_passed = bool(
        codex.get("reproduced") and opencode.get("reproduced")
    )
    s1 = {
        "id": "S1",
        "description": (
            "Codex 0.153.4 cutoff at exactly 32,768 bytes and OpenCode 2.0.16 "
            "instruction-file omission reproduced."
        ),
        "threshold": (
            "codex_cutoff_bytes == 32768 on codex-cli 0.153.4 AND "
            "opencode config instructions omitted on opencode 2.0.16 with AGENTS.md control loaded"
        ),
        "observed": {
            "codex_observed_version": codex.get("observed_version"),
            "codex_cutoff_bytes": codex.get("cutoff_bytes"),
            "codex_debug_prompt_input_cutoff_bytes": codex.get("debug_prompt_input_cutoff_bytes"),
            "codex_prefix_32768_present": codex.get("prefix_32768_present"),
            "codex_prefix_32769_present": codex.get("prefix_32769_present"),
            "codex_reproduced": bool(codex.get("reproduced")),
            "opencode_observed_version": opencode.get("observed_version"),
            "opencode_control_agents_md_loaded": bool(
                opencode.get("control_agents_md_loaded")
            ),
            "opencode_config_instructions_loaded": bool(
                opencode.get("config_instructions_loaded")
            ),
            "opencode_reproduced": bool(opencode.get("reproduced")),
        },
        "passed": s1_passed,
    }

    # ---- S2 ----
    agents = list(matrix.get("agents", []))
    stages = list(matrix.get("stages", []))
    valid_cells = int(matrix.get("valid_cells", 0))
    unsupported = matrix.get("unsupported_cells", [])
    required_agents = {"codex", "opencode", "gemini", "goose"}
    required_stages = {
        "startup",
        "subdirectory",
        "nested",
        "subagent",
        "summarisation",
        "resume",
    }
    s2_passed = bool(
        len(agents) >= 4
        and required_agents.issubset(set(agents))
        and len(stages) >= 6
        and required_stages.issubset(set(stages))
        and valid_cells >= 80
        and isinstance(unsupported, list)
    )
    s2 = {
        "id": "S2",
        "description": "4 agents, 6 stages, >=80 valid cells; unsupported cells listed.",
        "threshold": (
            "agents >= 4 (codex, opencode, gemini, goose), stages >= 6, "
            "valid_cells >= 80, unsupported_cells list present"
        ),
        "observed": {
            "agents": agents,
            "agent_count": len(agents),
            "stages": stages,
            "stage_count": len(stages),
            "valid_cells": valid_cells,
            "total_possible_cells": matrix.get("total_possible_cells"),
            "agent_stage_combinations_valid": matrix.get(
                "agent_stage_combinations_valid"
            ),
            "unsupported_cells": unsupported,
            "unsupported_count": len(unsupported) if isinstance(unsupported, list) else None,
        },
        "passed": s2_passed,
    }

    # ---- S3 ----
    identical_rate = float(repeat.get("identical_rate", 0.0))
    s3_passed = bool(int(repeat.get("runs", 0)) >= 3 and identical_rate >= 0.98)
    s3 = {
        "id": "S3",
        "description": ">=98% identical results over 3 runs.",
        "threshold": "runs >= 3 and identical_rate >= 0.98",
        "observed": {
            "runs": repeat.get("runs"),
            "cells_compared": repeat.get("cells_compared"),
            "identical_cells": repeat.get("identical_cells"),
            "identical_rate": identical_rate,
            "mismatched_cells": repeat.get("mismatched_cells", []),
        },
        "passed": s3_passed,
    }

    # ---- S4 ----
    agree = int(crosscheck.get("agree", 0))
    total = int(crosscheck.get("total", 0))
    s4_passed = bool(agree == 20 and total == 20)
    s4 = {
        "id": "S4",
        "description": "capture agrees with `codex debug prompt-input` on 20/20 test repos.",
        "threshold": "agree == 20 and total == 20",
        "observed": {
            "agree": agree,
            "total": total,
            "reference": crosscheck.get("reference"),
            "codex_version": crosscheck.get("codex_version"),
            "disagreeing_repos": [
                r.get("repo") for r in crosscheck.get("repos", []) if not r.get("agree")
            ],
        },
        "passed": s4_passed,
    }

    # ---- S5 ----
    non_loopback = int(network.get("non_loopback_connections", -1))
    instrumented = int(network.get("instrumented_agent_invocations", 0))
    fake_requests = int(network.get("fake_model_requests", 0))
    s5_passed = bool(
        non_loopback == 0 and instrumented > 0 and fake_requests > 0
    )
    s5 = {
        "id": "S5",
        "description": "isolation: 0 outbound connections beyond local fake model.",
        "threshold": (
            "non_loopback_connections == 0, instrumented_agent_invocations > 0, "
            "fake_model_requests > 0"
        ),
        "observed": {
            "non_loopback_connections": non_loopback,
            "instrumented_agent_invocations": instrumented,
            "fake_model_requests": fake_requests,
            "loopback_connections": network.get("loopback_connections"),
            "blocked_egress_attempts": network.get("blocked_egress_attempts"),
            "blocked_egress_hosts": network.get("blocked_egress_hosts"),
            "non_loopback_samples": network.get("non_loopback_samples"),
        },
        "passed": s5_passed,
    }

    criteria = [s1, s2, s3, s4, s5]

    # ---- Kill criteria ----
    drivable = int(summarisation.get("agents_drivable", 0))
    kill_summarisation = {
        "id": "K1",
        "description": "fewer than 3 agents can be driven through summarisation",
        "observed": {
            "agents_drivable": drivable,
            "agents": summarisation.get("agents", {}),
        },
        "triggered": bool(drivable < 3),
    }
    neither = bool(known.get("neither_reproduced"))
    if "neither_reproduced" not in known:
        neither = bool(
            not known.get("codex_reproduced")
            and not known.get("opencode_reproduced")
        )
    kill_known = {
        "id": "K2",
        "description": "neither known failure reproduces",
        "observed": {
            "codex_reproduced": bool(known.get("codex_reproduced")),
            "opencode_reproduced": bool(known.get("opencode_reproduced")),
            "neither_reproduced": neither,
        },
        "triggered": neither,
    }
    kill_criteria = [kill_summarisation, kill_known]

    all_success_passed = all(c["passed"] for c in criteria)
    kill_triggered = any(k["triggered"] for k in kill_criteria)
    return {
        "project": "rulereach",
        "gate_source": "proposals/batch-07-selected.md",
        "criteria": criteria,
        "kill_criteria": kill_criteria,
        "all_success_passed": all_success_passed,
        "kill_triggered": kill_triggered,
        "gate_passed": bool(all_success_passed and not kill_triggered),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reports-dir", default=str(DEFAULT_REPORTS))
    parser.add_argument(
        "--verify",
        action="store_true",
        help="verify existing reports/gate.json equals the freshly computed gate",
    )
    args = parser.parse_args(argv)
    reports_dir = Path(args.reports_dir)
    gate = build_gate(reports_dir)
    gate_path = reports_dir / "gate.json"
    if args.verify:
        if not gate_path.exists():
            print(f"MISSING gate file: {gate_path}", file=sys.stderr)
            return 1
        existing = json.loads(gate_path.read_text(encoding="utf-8"))
        if existing != gate:
            print(f"STALE gate.json: {gate_path} does not match recomputed gate", file=sys.stderr)
            return 1
        print(f"gate.json verified ({gate_path})")
        return 0 if gate["gate_passed"] else 1
    gate_path.parent.mkdir(parents=True, exist_ok=True)
    gate_path.write_text(
        json.dumps(gate, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    status = "PASS" if gate["gate_passed"] else "FAIL"
    print(f"gate {status}: all_success_passed={gate['all_success_passed']} kill_triggered={gate['kill_triggered']}")
    for c in gate["criteria"]:
        print(f"  {c['id']}: {'PASS' if c['passed'] else 'FAIL'} — {c['description']}")
    for k in gate["kill_criteria"]:
        print(f"  kill {k['id']}: {'TRIGGERED' if k['triggered'] else 'not triggered'} — {k['description']}")
    return 0 if gate["gate_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
