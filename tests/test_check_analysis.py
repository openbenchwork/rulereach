from __future__ import annotations

from pathlib import Path

from rulereach.check import (
    analyze_file_against_capture,
    discover_config_instruction_files,
    discover_instruction_files,
    extract_rule_units,
)
from rulereach.cli import main as cli_main
from rulereach.markers import build_fixture, build_large_fixture


def test_extract_rule_units_by_sections() -> None:
    content = "# Title\n\nintro\n\n## First\nrule one\n\n## Second\nrule two\n"
    units = extract_rule_units(content)
    assert [u["name"] for u in units] == ["Title", "First", "Second"]
    assert units[1]["start_byte"] < units[2]["start_byte"]
    assert units[-1]["end_byte"] == len(content.encode())


def test_extract_rule_units_by_lines_when_no_headings() -> None:
    content = "line one\n\nline two\nline three\n"
    units = extract_rule_units(content)
    assert [u["name"] for u in units] == ["line one", "line two", "line three"]


def test_analyze_file_loaded_truncated_omitted(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    file = repo / "AGENTS.md"
    content = "# One\n" + ("rule line " * 200) + "\n# Two\ntail rule\n"
    file.write_text(content)
    loaded = analyze_file_against_capture(file, repo, content)
    assert loaded["status"] == "loaded"
    assert loaded["cutoff_byte"] is None
    assert loaded["missing_rules"] == []

    truncated = analyze_file_against_capture(file, repo, content[:120])
    assert truncated["status"] == "truncated"
    assert truncated["cutoff_byte"] == 120
    assert truncated["missing_rules"]

    omitted = analyze_file_against_capture(file, repo, "unrelated prompt text # Co")
    assert omitted["status"] == "omitted"
    assert omitted["delivered_bytes"] == 0
    assert omitted["cutoff_byte"] is None
    assert len(omitted["missing_rules"]) == len(extract_rule_units(content))


def test_analyze_large_doc_reports_32768_cutoff(tmp_path: Path) -> None:
    repo = build_large_fixture(tmp_path / "large", tag="CLI", size=40960)
    content = (repo / "AGENTS.md").read_text()
    analysis = analyze_file_against_capture(repo / "AGENTS.md", repo, content[:32768])
    assert analysis["status"] == "truncated"
    assert analysis["cutoff_byte"] == 32768
    assert analysis["delivered_bytes"] == 32768
    assert any("TAIL-DEADBEEF" in rule for rule in analysis["missing_rules"])
    assert analysis["missing_rules_count"] == len(analysis["missing_rules"])


def test_discover_instruction_files_even_under_dot_runtime_parent(tmp_path: Path) -> None:
    # Regression: the skip check used absolute path parts, which skipped every
    # fixture created under the project's ignored .runtime directory.
    repo = build_fixture(tmp_path / ".runtime" / "fixture")
    repo.mkdir(parents=True, exist_ok=True)
    discovered = {p.name for p in discover_instruction_files(repo)}
    assert {"AGENTS.md", "GEMINI.md"} <= discovered
    assert any(p.parent.name == "sub" for p in discover_instruction_files(repo))


def test_discover_opencode_config_instructions_jsonc(tmp_path: Path) -> None:
    repo = build_fixture(tmp_path / "repo")
    cfg = repo / "opencode.jsonc"
    cfg.write_text(
        '{\n  // comment\n  "instructions": ["RULES.md", "https://example.com/x.md"],\n}\n'
    )
    found = discover_config_instruction_files(repo)
    assert (repo / "RULES.md").resolve() in found
    assert all("example.com" not in str(p) for p in found)


def test_cli_check_invalid_path_returns_2(tmp_path: Path, capsys) -> None:
    rc = cli_main(["check", str(tmp_path / "missing"), "--json"])
    assert rc == 2
    assert "error:" in capsys.readouterr().err


def test_cli_human_output_lists_cutoff(tmp_path: Path, capsys, monkeypatch) -> None:
    # Exercise the human renderer without launching agents.
    import rulereach.cli as cli

    fake_result = {
        "repo": "/tmp/example",
        "files": ["AGENTS.md"],
        "agents": {
            "codex": {
                "available": True,
                "version": "0.153.4",
                "files": {
                    "AGENTS.md": {
                        "status": "truncated",
                        "delivered_bytes": 32768,
                        "total_bytes": 40000,
                        "cutoff_byte": 32768,
                        "missing_rules": ["tail rule"],
                        "missing_rules_count": 1,
                        "rules_count": 2,
                    }
                },
            }
        },
        "cutoffs": [{"agent": "codex", "file": "AGENTS.md", "cutoff_byte": 32768}],
        "missing_count": 1,
        "missing": [],
        "ok": False,
    }
    monkeypatch.setattr(cli, "check_repo", lambda *a, **k: fake_result)
    rc = cli_main(["check", "."])
    out = capsys.readouterr().out
    assert rc == 1
    assert "cutoff at byte 32768" in out
    assert "missing: tail rule" in out
