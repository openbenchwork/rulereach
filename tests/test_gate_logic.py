from __future__ import annotations

import copy
import json
from pathlib import Path

from experiments.check_gate import build_gate
from experiments.check_gate import main as gate_main


def _baseline() -> dict[str, object]:
    return {
        "known_cases.json": {
            "codex_cutoff": {
                "observed_version": "0.153.4",
                "cutoff_bytes": 32768,
                "debug_prompt_input_cutoff_bytes": 32768,
                "prefix_32768_present": True,
                "prefix_32769_present": False,
                "reproduced": True,
            },
            "opencode_instructions_omission": {
                "observed_version": "2.0.16",
                "control_agents_md_loaded": True,
                "config_instructions_loaded": False,
                "reproduced": True,
            },
            "codex_reproduced": True,
            "opencode_reproduced": True,
            "neither_reproduced": False,
        },
        "matrix.json": {
            "agents": ["codex", "opencode", "gemini", "goose"],
            "stages": [
                "startup",
                "subdirectory",
                "nested",
                "subagent",
                "summarisation",
                "resume",
            ],
            "valid_cells": 144,
            "total_possible_cells": 144,
            "agent_stage_combinations_valid": 24,
            "unsupported_cells": [],
        },
        "repeat.json": {
            "runs": 3,
            "cells_compared": 144,
            "identical_cells": 144,
            "identical_rate": 1.0,
            "mismatched_cells": [],
        },
        "codex_crosscheck.json": {
            "reference": "codex debug prompt-input",
            "codex_version": "0.153.4",
            "agree": 20,
            "total": 20,
            "repos": [],
        },
        "network.json": {
            "non_loopback_connections": 0,
            "instrumented_agent_invocations": 10,
            "fake_model_requests": 10,
            "loopback_connections": 20,
            "blocked_egress_attempts": 1,
            "blocked_egress_hosts": ["example.invalid"],
            "non_loopback_samples": [],
        },
        "summarisation.json": {
            "agents_drivable": 4,
            "agents": {},
        },
    }


def _write(tmp_path: Path, reports: dict[str, object]) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    for name, data in reports.items():
        (tmp_path / name).write_text(json.dumps(data))
    return tmp_path


def test_gate_passes_baseline(tmp_path: Path) -> None:
    gate = build_gate(_write(tmp_path, _baseline()))
    assert gate["gate_passed"] is True
    assert gate["all_success_passed"] is True
    assert gate["kill_triggered"] is False
    assert [c["id"] for c in gate["criteria"]] == ["S1", "S2", "S3", "S4", "S5"]


def test_gate_s1_requires_both_known_failures(tmp_path: Path) -> None:
    reports = _baseline()
    known = copy.deepcopy(reports["known_cases.json"])
    known["opencode_instructions_omission"]["reproduced"] = False
    known["opencode_reproduced"] = False
    reports["known_cases.json"] = known
    gate = build_gate(_write(tmp_path, reports))
    assert gate["criteria"][0]["passed"] is False
    assert gate["gate_passed"] is False


def test_gate_s2_threshold_is_80_cells(tmp_path: Path) -> None:
    reports = _baseline()
    matrix = copy.deepcopy(reports["matrix.json"])
    matrix["valid_cells"] = 79
    reports["matrix.json"] = matrix
    gate = build_gate(_write(tmp_path / "a", reports))
    assert gate["criteria"][1]["passed"] is False
    matrix["valid_cells"] = 80
    gate2 = build_gate(_write(tmp_path / "b", reports))
    assert gate2["criteria"][1]["passed"] is True


def test_gate_s3_threshold_is_98_percent(tmp_path: Path) -> None:
    reports = _baseline()
    repeat = copy.deepcopy(reports["repeat.json"])
    repeat["identical_cells"] = 141
    repeat["identical_rate"] = 141 / 144
    reports["repeat.json"] = repeat
    gate = build_gate(_write(tmp_path / "a", reports))
    assert gate["criteria"][2]["passed"] is False
    repeat["identical_cells"] = 142
    repeat["identical_rate"] = 142 / 144
    gate2 = build_gate(_write(tmp_path / "b", reports))
    assert gate2["criteria"][2]["passed"] is True


def test_gate_s4_requires_20_of_20(tmp_path: Path) -> None:
    reports = _baseline()
    cc = copy.deepcopy(reports["codex_crosscheck.json"])
    cc["agree"] = 19
    reports["codex_crosscheck.json"] = cc
    gate = build_gate(_write(tmp_path, reports))
    assert gate["criteria"][3]["passed"] is False


def test_gate_s5_rejects_non_loopback_connection(tmp_path: Path) -> None:
    reports = _baseline()
    net = copy.deepcopy(reports["network.json"])
    net["non_loopback_connections"] = 1
    reports["network.json"] = net
    gate = build_gate(_write(tmp_path, reports))
    assert gate["criteria"][4]["passed"] is False


def test_gate_kill_criteria(tmp_path: Path) -> None:
    reports = _baseline()
    summ = copy.deepcopy(reports["summarisation.json"])
    summ["agents_drivable"] = 2
    reports["summarisation.json"] = summ
    gate = build_gate(_write(tmp_path / "a", reports))
    assert gate["kill_criteria"][0]["triggered"] is True
    assert gate["gate_passed"] is False

    reports2 = _baseline()
    known = copy.deepcopy(reports2["known_cases.json"])
    known["codex_reproduced"] = False
    known["opencode_reproduced"] = False
    known["neither_reproduced"] = True
    reports2["known_cases.json"] = known
    gate2 = build_gate(_write(tmp_path / "b", reports2))
    assert gate2["kill_criteria"][1]["triggered"] is True
    assert gate2["gate_passed"] is False


def test_gate_cli_verify_and_write(tmp_path: Path) -> None:
    reports = _baseline()
    _write(tmp_path, reports)
    rc = gate_main(["--reports-dir", str(tmp_path)])
    assert rc == 0
    assert (tmp_path / "gate.json").exists()
    rc_verify = gate_main(["--reports-dir", str(tmp_path), "--verify"])
    assert rc_verify == 0
    gate = json.loads((tmp_path / "gate.json").read_text())
    gate["gate_passed"] = False
    (tmp_path / "gate.json").write_text(json.dumps(gate))
    rc_stale = gate_main(["--reports-dir", str(tmp_path), "--verify"])
    assert rc_stale == 1
