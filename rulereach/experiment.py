"""Full bounded experiment: known failures, matrix, repeatability, cross-check."""

from __future__ import annotations

import hashlib
import json
import shutil
import time
from pathlib import Path
from typing import Any

from .agents import (
    AGENTS,
    PINNED_VERSIONS,
    STAGES,
    BaseAdapter,
    StageOutcome,
    build_adapters,
)
from .markers import (
    MARKERS,
    RULE_IDS,
    RULES,
    build_fixture,
    build_large_fixture,
    longest_prefix_in_text,
    marker_presence,
    requests_marker_presence,
    text_of,
)
from .runtime import ExperimentRuntime


def _git_init(root: Path) -> None:
    import subprocess

    subprocess.run(
        ["git", "init", "-q"],
        cwd=root,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def detect_versions(adapters: dict[str, BaseAdapter]) -> dict[str, Any]:
    versions: dict[str, Any] = {}
    for name in AGENTS:
        adapters[name].detect_version()
        observed = adapters[name].version
        expected = PINNED_VERSIONS[name]
        versions[name] = {
            "expected": expected,
            "observed": observed,
            "pinned_match": observed == expected,
        }
    return versions


def run_known_cases(
    runtime: ExperimentRuntime,
    adapters: dict[str, BaseAdapter],
    versions: dict[str, Any],
) -> dict[str, Any]:
    base = runtime.workdir / "known_cases"
    base.mkdir(parents=True, exist_ok=True)

    # ---- S1a: Codex 0.153.4 cutoff at exactly 32,768 bytes ----
    codex = adapters["codex"]
    codex_repo = build_large_fixture(base / "codex_large", tag="CUTOFF", size=40960)
    content = (codex_repo / "AGENTS.md").read_text(encoding="utf-8")
    requests, procs = codex.audit_requests(runtime, codex_repo)
    captured_text = "\n".join(text_of(r.body) for r in requests)
    cutoff = longest_prefix_in_text(content, captured_text)
    debug_obj, debug_proc = codex.debug_prompt_input(runtime, codex_repo)
    debug_text = text_of(debug_obj)
    debug_cutoff = longest_prefix_in_text(content, debug_text)
    tail_marker = "RULEREACH-CUTOFF-TAIL-DEADBEEF"
    codex_version = versions["codex"]["observed"]
    codex_reproduced = bool(
        codex_version == "0.153.4"
        and cutoff == 32768
        and debug_cutoff == 32768
        and len(content.encode()) > 32768
        and content[:32768] in captured_text
        and content[:32769] not in captured_text
        and tail_marker not in captured_text
        and all(p.returncode == 0 for p in procs)
        and debug_proc.returncode == 0
    )
    codex_case = {
        "issue": "openai/codex#7138",
        "supporting_issue": "Mr-DooSun/fastapi-agent-blueprint#413",
        "pinned_version": "0.153.4",
        "observed_version": codex_version,
        "file_bytes": len(content.encode()),
        "cutoff_bytes": cutoff,
        "debug_prompt_input_cutoff_bytes": debug_cutoff,
        "prefix_32768_present": content[:32768] in captured_text,
        "prefix_32769_present": content[:32769] in captured_text,
        "tail_marker_present": tail_marker in captured_text,
        "exit_codes": [p.returncode for p in procs] + [debug_proc.returncode],
        "reproduced": codex_reproduced,
    }

    # ---- S1b: OpenCode 2.0.16 config instructions omission ----
    opencode = adapters["opencode"]
    oc_repo = build_fixture(base / "opencode_omission")
    rules_file = oc_repo / "RULES.md"
    oc_requests, oc_procs = opencode.audit_requests(
        runtime, oc_repo, extra_instructions=[rules_file]
    )
    oc_markers = requests_marker_presence(oc_requests)
    control_loaded = bool(
        oc_markers.get("root_head")
        and oc_markers.get("root_mid")
        and oc_markers.get("root_tail")
    )
    config_loaded = bool(oc_markers.get("config"))
    oc_version = versions["opencode"]["observed"]
    oc_reproduced = bool(
        oc_version == "2.0.16"
        and rules_file.exists()
        and rules_file.stat().st_size > 0
        and control_loaded
        and not config_loaded
        and all(p.returncode == 0 for p in oc_procs)
    )
    opencode_case = {
        "issue": "anomalyco/opencode#51341",
        "pinned_version": "2.0.16",
        "observed_version": oc_version,
        "instructions_file": "RULES.md",
        "instructions_file_exists": rules_file.exists(),
        "control_agents_md_loaded": control_loaded,
        "config_instructions_loaded": config_loaded,
        "markers": oc_markers,
        "request_count": len(oc_requests),
        "exit_codes": [p.returncode for p in oc_procs],
        "reproduced": oc_reproduced,
    }

    return {
        "codex_cutoff": codex_case,
        "opencode_instructions_omission": opencode_case,
        "codex_reproduced": codex_reproduced,
        "opencode_reproduced": oc_reproduced,
        "both_reproduced": bool(codex_reproduced and oc_reproduced),
        "neither_reproduced": bool(not codex_reproduced and not oc_reproduced),
    }


def _outcome_to_run(outcome: StageOutcome) -> dict[str, Any]:
    return {
        "agent": outcome.agent,
        "stage": outcome.stage,
        "supported": outcome.supported,
        "reason": outcome.reason,
        "markers": {rid: bool(outcome.markers.get(rid, False)) for rid in RULE_IDS},
        "compaction_detected": outcome.compaction_detected,
        "subagent_detected": outcome.subagent_detected,
        "resumed": outcome.resumed,
        "exit_codes": outcome.exit_codes,
        "request_count": outcome.request_count,
        "main_request_count": outcome.main_request_count,
        "child_request_count": outcome.child_request_count,
        "post_compaction_request_count": outcome.post_compaction_request_count,
    }


def run_matrix_once(
    runtime: ExperimentRuntime,
    adapters: dict[str, BaseAdapter],
    versions: dict[str, Any],
    *,
    pass_label: str,
) -> tuple[dict[str, Any], list[StageOutcome]]:
    outcomes: list[StageOutcome] = []
    runs: list[dict[str, Any]] = []
    cells: list[dict[str, Any]] = []
    unsupported: list[dict[str, Any]] = []
    for agent in AGENTS:
        for stage in STAGES:
            outcome = adapters[agent].run_stage(runtime, stage)
            outcomes.append(outcome)
            runs.append(_outcome_to_run(outcome))
            if outcome.supported:
                for rid in RULE_IDS:
                    cells.append(
                        {
                            "agent": agent,
                            "stage": stage,
                            "rule": rid,
                            "marker": MARKERS[rid],
                            "observed": bool(outcome.markers.get(rid, False)),
                            "valid": True,
                            "support": "supported",
                        }
                    )
            else:
                unsupported.append(
                    {
                        "agent": agent,
                        "stage": stage,
                        "reason": outcome.reason or "unsupported",
                        "rules": list(RULE_IDS),
                    }
                )
                for rid in RULE_IDS:
                    cells.append(
                        {
                            "agent": agent,
                            "stage": stage,
                            "rule": rid,
                            "marker": MARKERS[rid],
                            "observed": None,
                            "valid": False,
                            "support": "unsupported",
                        }
                    )
    valid_cells = sum(1 for c in cells if c["valid"])
    agent_stage_valid = len({(r["agent"], r["stage"]) for r in runs if r["supported"]})
    matrix = {
        "agents": list(AGENTS),
        "stages": list(STAGES),
        "rules": [
            {"id": rid, "marker": MARKERS[rid], "description": RULES[rid]["description"]}
            for rid in RULE_IDS
        ],
        "cell_definition": (
            "one (agent, stage, rule) observation: whether that rule's unique "
            "marker reached a captured model request under the stage's capture scope"
        ),
        "valid_cells": valid_cells,
        "total_possible_cells": len(AGENTS) * len(STAGES) * len(RULE_IDS),
        "agent_stage_combinations_valid": agent_stage_valid,
        "agent_stage_combinations_total": len(AGENTS) * len(STAGES),
        "unsupported_cells": unsupported,
        "cells": cells,
        "runs": runs,
        "versions": versions,
    }
    # Round-trip through JSON so comparisons use the checked-in representation.
    matrix = json.loads(json.dumps(matrix, sort_keys=True))
    return matrix, outcomes


def summarisation_report(matrix: dict[str, Any]) -> dict[str, Any]:
    per_agent: dict[str, Any] = {}
    drivable = 0
    for agent in AGENTS:
        run = next(
            r
            for r in matrix["runs"]
            if r["agent"] == agent and r["stage"] == "summarisation"
        )
        ok = bool(run["supported"] and run["compaction_detected"])
        if ok:
            drivable += 1
        per_agent[agent] = {
            "supported": run["supported"],
            "compaction_detected": run["compaction_detected"],
            "post_compaction_request_count": run["post_compaction_request_count"],
            "drivable_through_summarisation": ok,
            "reason": run["reason"],
        }
    return {
        "agents": per_agent,
        "agents_drivable": drivable,
        "agents_required_min": 3,
        "drivable_count_meets_kill_threshold": drivable >= 3,
    }


def run_repeat(
    runtime: ExperimentRuntime,
    adapters: dict[str, BaseAdapter],
    versions: dict[str, Any],
    *,
    runs: int = 3,
) -> tuple[dict[str, Any], dict[str, Any]]:
    matrices: list[dict[str, Any]] = []
    for i in range(runs):
        matrix, _ = run_matrix_once(
            runtime, adapters, versions, pass_label=f"repeat-{i + 1}"
        )
        matrices.append(matrix)
    first = matrices[0]
    value_maps: list[dict[tuple[str, str, str], Any]] = []
    for matrix in matrices:
        value_map: dict[tuple[str, str, str], Any] = {}
        for cell in matrix["cells"]:
            key = (cell["agent"], cell["stage"], cell["rule"])
            value_map[key] = cell["observed"] if cell["valid"] else "unsupported"
        value_maps.append(value_map)
    all_keys = sorted(value_maps[0].keys())
    identical = sum(
        1 for key in all_keys if len({vm.get(key) for vm in value_maps}) == 1
    )
    rate = identical / len(all_keys) if all_keys else 0.0
    repeat = {
        "runs": runs,
        "cells_compared": len(all_keys),
        "identical_cells": identical,
        "identical_rate": rate,
        "threshold": 0.98,
        "passed": bool(runs >= 3 and rate >= 0.98),
        "per_run": [
            {
                "run": i + 1,
                "valid_cells": m["valid_cells"],
                "supported_agent_stages": m["agent_stage_combinations_valid"],
            }
            for i, m in enumerate(matrices)
        ],
        "mismatched_cells": [
            {
                "agent": key[0],
                "stage": key[1],
                "rule": key[2],
                "values": [vm.get(key) for vm in value_maps],
            }
            for key in all_keys
            if len({vm.get(key) for vm in value_maps}) > 1
        ],
    }
    return first, repeat


def _crosscheck_repo(base: Path, i: int) -> tuple[Path, Path, dict[str, str], str]:
    """Build one of 20 cross-check repos; returns repo, cwd, markers, variant."""
    repo = base / f"repo_{i:02d}"
    repo.mkdir(parents=True, exist_ok=True)
    tag = f"X{i:02d}"
    markers = {
        "head": f"RULEREACH-{tag}-HEAD-{hashlib.sha1((tag + 'head').encode()).hexdigest()[:8]}",
        "mid": f"RULEREACH-{tag}-MID-{hashlib.sha1((tag + 'mid').encode()).hexdigest()[:8]}",
        "tail": f"RULEREACH-{tag}-TAIL-{hashlib.sha1((tag + 'tail').encode()).hexdigest()[:8]}",
    }
    cwd = repo
    if i < 5:
        variant = "small"
        text = (
            f"# Rules {tag}\n\n{markers['head']}: head rule\n\n"
            f"{markers['mid']}: middle rule\n\n"
            f"{markers['tail']}: tail rule\n"
        )
        (repo / "AGENTS.md").write_text(text, encoding="utf-8")
    elif i < 10:
        variant = "medium"
        filler = "".join(
            f"{tag}-MEDIUM-{n:04d}-{hashlib.sha1(f'{tag}:{n}'.encode()).hexdigest()[:10]}\n"
            for n in range(300)
        )
        text = (
            f"# Rules {tag}\n\n{markers['head']}: head rule\n\n"
            + filler
            + f"\n{markers['mid']}: middle rule\n\n"
            + filler
            + f"\n{markers['tail']}: tail rule\n"
        )
        (repo / "AGENTS.md").write_text(text, encoding="utf-8")
    elif i < 15:
        variant = "large"
        head = f"# Large Rules {tag}\n\n{markers['head']}: head rule\n\n"
        lines = [head]
        current = len(head)
        n = 0
        while current < 39000:
            line = (
                f"{tag}-LARGE-{n:05d}-"
                f"{hashlib.sha1(f'{tag}:large:{n}'.encode()).hexdigest()[:12]}\n"
            )
            if current >= 29500 and f"{markers['mid']}: middle rule" not in "".join(lines):
                line = f"{markers['mid']}: middle rule\n" + line
            lines.append(line)
            current += len(line)
            n += 1
        lines.append(f"\n{markers['tail']}: tail rule beyond cutoff\n")
        (repo / "AGENTS.md").write_text("".join(lines), encoding="utf-8")
    else:
        variant = "nested"
        text = (
            f"# Rules {tag}\n\n{markers['head']}: head rule\n\n"
            f"{markers['mid']}: middle rule\n\n"
            f"{markers['tail']}: tail rule\n"
        )
        (repo / "AGENTS.md").write_text(text, encoding="utf-8")
        sub = repo / "sub"
        sub.mkdir()
        nested_marker = f"RULEREACH-{tag}-NESTED-{hashlib.sha1((tag + 'nested').encode()).hexdigest()[:8]}"
        markers["nested"] = nested_marker
        (sub / "AGENTS.md").write_text(
            f"# Sub Rules {tag}\n\n{nested_marker}: nested rule\n", encoding="utf-8"
        )
        cwd = sub
    _git_init(repo)
    return repo, cwd, markers, variant


def run_codex_crosscheck(
    runtime: ExperimentRuntime,
    adapters: dict[str, BaseAdapter],
) -> dict[str, Any]:
    adapter = adapters["codex"]
    base = runtime.workdir / "crosscheck"
    base.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []
    for i in range(20):
        repo, cwd, markers, variant = _crosscheck_repo(base, i)
        requests, procs = adapter.audit_requests(runtime, cwd)
        debug_obj, debug_proc = adapter.debug_prompt_input(runtime, cwd)
        capture_markers = requests_marker_presence(requests, markers)
        debug_markers = marker_presence(debug_obj, markers)
        agree = capture_markers == debug_markers
        entry: dict[str, Any] = {
            "repo": f"repo_{i:02d}",
            "variant": variant,
            "cwd": "sub" if cwd != repo else ".",
            "markers": markers,
            "capture_markers": capture_markers,
            "debug_markers": debug_markers,
            "agree": agree,
            "capture_exit_codes": [p.returncode for p in procs],
            "debug_exit_code": debug_proc.returncode,
        }
        if variant == "large":
            content = (repo / "AGENTS.md").read_text(encoding="utf-8")
            captured_text = "\n".join(text_of(r.body) for r in requests)
            debug_text = text_of(debug_obj)
            entry["capture_cutoff_bytes"] = longest_prefix_in_text(content, captured_text)
            entry["debug_cutoff_bytes"] = longest_prefix_in_text(content, debug_text)
        results.append(entry)
    agree_count = sum(1 for r in results if r["agree"])
    return {
        "reference": "codex debug prompt-input",
        "codex_version": adapter.version,
        "repos": results,
        "agree": agree_count,
        "total": len(results),
        "passed": bool(agree_count == 20 and len(results) == 20),
    }


def write_report(reports_dir: Path, name: str, data: Any) -> None:
    reports_dir.mkdir(parents=True, exist_ok=True)
    path = reports_dir / name
    path.write_text(
        json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def run_experiment(
    reports_dir: str | Path = "reports",
    workdir: str | Path = ".runtime/experiment",
    *,
    instrument: bool = True,
) -> dict[str, Any]:
    reports_dir = Path(reports_dir)
    workdir = Path(workdir)
    if workdir.exists():
        shutil.rmtree(workdir)
    started = time.monotonic()
    adapters = build_adapters()
    with ExperimentRuntime(workdir, instrument=instrument) as runtime:
        versions = detect_versions(adapters)
        known = run_known_cases(runtime, adapters, versions)
        matrix, repeat = run_repeat(runtime, adapters, versions, runs=3)
        crosscheck = run_codex_crosscheck(runtime, adapters)
        summarisation = summarisation_report(matrix)
        network = runtime.network_report()
        duration = round(time.monotonic() - started, 2)

    versions_report = {
        "agents": versions,
        "all_pinned_versions_match": all(
            v["pinned_match"] for v in versions.values()
        ),
    }
    network["isolation_passed"] = bool(
        network["non_loopback_connections"] == 0
        and network["instrumented_agent_invocations"] > 0
        and network["fake_model_requests"] > 0
    )
    write_report(reports_dir, "known_cases.json", known)
    write_report(reports_dir, "matrix.json", matrix)
    write_report(reports_dir, "repeat.json", repeat)
    write_report(reports_dir, "codex_crosscheck.json", crosscheck)
    write_report(reports_dir, "summarisation.json", summarisation)
    write_report(reports_dir, "network.json", network)
    write_report(reports_dir, "versions.json", versions_report)
    write_report(
        reports_dir,
        "run_summary.json",
        {
            "duration_seconds": duration,
            "matrix_valid_cells": matrix["valid_cells"],
            "repeat_identical_rate": repeat["identical_rate"],
            "known_both_reproduced": known["both_reproduced"],
            "crosscheck_agree": crosscheck["agree"],
            "summarisation_agents_drivable": summarisation["agents_drivable"],
            "non_loopback_connections": network["non_loopback_connections"],
        },
    )
    return {
        "known_cases": known,
        "matrix": matrix,
        "repeat": repeat,
        "codex_crosscheck": crosscheck,
        "summarisation": summarisation,
        "network": network,
        "versions": versions_report,
    }
