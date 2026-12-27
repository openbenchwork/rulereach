from __future__ import annotations

import json
from pathlib import Path

import pytest

from rulereach.agents import AGENTS, PINNED_VERSIONS, build_adapters
from rulereach.check import check_repo
from rulereach.experiment import detect_versions, run_known_cases
from rulereach.markers import build_fixture, build_large_fixture
from rulereach.runtime import ExperimentRuntime

pytestmark = pytest.mark.live


def test_pinned_agent_versions() -> None:
    adapters = build_adapters()
    versions = detect_versions(adapters)
    for name in AGENTS:
        assert versions[name]["observed"] == PINNED_VERSIONS[name], versions[name]
        assert versions[name]["pinned_match"] is True


def test_known_failures_and_network_isolation(tmp_path: Path) -> None:
    adapters = build_adapters()
    workdir = tmp_path / "runtime"
    with ExperimentRuntime(workdir, instrument=True) as runtime:
        versions = detect_versions(adapters)
        known = run_known_cases(runtime, adapters, versions)
        network = runtime.network_report()
    assert known["codex_cutoff"]["cutoff_bytes"] == 32768
    assert known["codex_cutoff"]["debug_prompt_input_cutoff_bytes"] == 32768
    assert known["codex_cutoff"]["reproduced"] is True
    assert known["opencode_instructions_omission"]["control_agents_md_loaded"] is True
    assert known["opencode_instructions_omission"]["config_instructions_loaded"] is False
    assert known["both_reproduced"] is True
    assert network["non_loopback_connections"] == 0
    assert network["instrumented_agent_invocations"] > 0
    assert network["fake_model_requests"] > 0


def test_cli_check_large_codex_cutoff(tmp_path: Path) -> None:
    repo = build_large_fixture(tmp_path / "large", tag="LIVE", size=40000)
    result = check_repo(repo, agents=["codex"], workdir=tmp_path / "work")
    assert result["ok"] is False
    assert result["cutoffs"] == [{"agent": "codex", "file": "AGENTS.md", "cutoff_byte": 32768}]
    file_info = result["agents"]["codex"]["files"]["AGENTS.md"]
    assert file_info["status"] == "truncated"
    assert any("TAIL-DEADBEEF" in rule for rule in file_info["missing_rules"])


def test_cli_check_opencode_config_instruction_omission(tmp_path: Path) -> None:
    repo = build_fixture(
        tmp_path / "omit",
        native_files=False,
        with_subdir=False,
        with_nested_doc=False,
    )
    (repo / "opencode.json").write_text(json.dumps({"instructions": ["RULES.md"]}))
    result = check_repo(repo, agents=["opencode"], workdir=tmp_path / "work")
    assert result["ok"] is False
    rules = result["agents"]["opencode"]["files"]["RULES.md"]
    assert rules["status"] == "omitted"
    assert rules["missing_rules_count"] > 0


def test_all_agents_summarisation_and_subagent_stages(tmp_path: Path) -> None:
    adapters = build_adapters()
    for name in AGENTS:
        adapters[name].detect_version()
    with ExperimentRuntime(tmp_path / "runtime", instrument=False) as runtime:
        for name in AGENTS:
            summary = adapters[name].run_stage(runtime, "summarisation")
            assert summary.supported is True, (name, summary.reason)
            assert summary.compaction_detected is True, name
            assert summary.post_compaction_request_count >= 1, name
            assert summary.markers["root_head"] is True, name
            subagent = adapters[name].run_stage(runtime, "subagent")
            assert subagent.supported is True, (name, subagent.reason)
            assert subagent.subagent_detected is True, name
            assert subagent.child_request_count >= 1, name
            assert subagent.markers["root_head"] is True, name
