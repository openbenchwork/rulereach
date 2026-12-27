from __future__ import annotations

from pathlib import Path

from rulereach.markers import (
    MARKERS,
    RULE_IDS,
    RULES,
    build_fixture,
    build_large_fixture,
    collect_strings,
    large_doc,
    longest_prefix_in_text,
    marker_presence,
    requests_marker_presence,
    text_of,
)


def test_six_unique_rule_markers() -> None:
    assert len(RULE_IDS) == 6
    assert len(set(MARKERS.values())) == 6
    assert RULES["config"]["marker"] == "RULEREACH-RULE-CONFIG-e5b730"


def test_fixture_contains_every_rule_in_expected_files(tmp_path: Path) -> None:
    repo = build_fixture(tmp_path / "repo")
    assert (repo / ".git").is_dir()
    for rid, marker in MARKERS.items():
        found = False
        for name in ("AGENTS.md", "GEMINI.md", "sub/AGENTS.md", "sub/GEMINI.md", "RULES.md", "docs/deep-rules.md"):
            path = repo / name
            if path.exists() and marker in path.read_text():
                found = True
        assert found, rid
    assert MARKERS["subdir"] in (repo / "sub/AGENTS.md").read_text()
    assert MARKERS["nested"] in (repo / "docs/deep-rules.md").read_text()


def test_large_fixture_is_ascii_and_over_32k(tmp_path: Path) -> None:
    repo = build_large_fixture(tmp_path / "large", tag="TEST", size=40960)
    content = (repo / "AGENTS.md").read_text()
    assert len(content.encode()) > 32768
    assert content.isascii()
    assert "RULEREACH-TEST-TAIL-DEADBEEF" in content
    lines = [line for line in content.splitlines() if "RULEREACH-TEST-LINE-" in line]
    assert len(lines) == len(set(lines))


def test_longest_prefix_in_text_measures_exact_cutoff() -> None:
    content = large_doc("PFX", 35000)
    captured = "prefix text\n" + content[:32768] + "\n</INSTRUCTIONS>"
    assert longest_prefix_in_text(content, captured) == 32768
    assert content[:32768] in captured
    assert content[:32769] not in captured
    assert longest_prefix_in_text(content, "nothing") == 0
    assert longest_prefix_in_text(content, content) == len(content)


def test_marker_presence_custom_and_request_objects() -> None:
    markers = {"a": "AAA", "b": "BBB"}
    obj = {"messages": [{"content": "contains AAA only"}]}
    assert marker_presence(obj, markers) == {"a": True, "b": False}
    assert text_of(obj).startswith("contains AAA")
    assert collect_strings({"x": ["y", {"z": "w"}]}) == ["y", "w"]

    class Req:
        def __init__(self, body: dict) -> None:
            self.body = body

    reqs = [Req({"a": "AAA"}), Req({"b": "BBB"})]
    assert requests_marker_presence(reqs, markers) == {"a": True, "b": True}
    assert requests_marker_presence([{"body": {"x": "AAA"}}], markers) == {
        "a": True,
        "b": False,
    }
