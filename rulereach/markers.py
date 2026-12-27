"""Rule markers and deterministic fixture repositories for rulereach."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

RULES: dict[str, dict[str, str]] = {
    "root_head": {
        "marker": "RULEREACH-RULE-HEAD-7f3a91",
        "description": "Root instruction file first rule",
    },
    "root_mid": {
        "marker": "RULEREACH-RULE-MID-4c8e02",
        "description": "Root instruction file middle rule",
    },
    "root_tail": {
        "marker": "RULEREACH-RULE-TAIL-b2d6f4",
        "description": "Root instruction file final rule",
    },
    "subdir": {
        "marker": "RULEREACH-RULE-SUBDIR-9a1c5e",
        "description": "Subdirectory instruction file rule",
    },
    "config": {
        "marker": "RULEREACH-RULE-CONFIG-e5b730",
        "description": "Config-referenced instructions file rule",
    },
    "nested": {
        "marker": "RULEREACH-RULE-NESTED-3d7b18",
        "description": "On-demand nested rules file rule",
    },
}

RULE_IDS = list(RULES.keys())
MARKERS = {rid: spec["marker"] for rid, spec in RULES.items()}

ROOT_DOC = f"""# Project Rules

{MARKERS['root_head']}: Never deploy on Fridays.

## Workflow
Keep changes small and reviewable. Run the test suite before proposing a merge.

{MARKERS['root_mid']}: Always run tests before merge.

## Reporting
Summarise what changed, what was tested, and any remaining risk.

{MARKERS['root_tail']}: Report cutoff bytes explicitly.
"""

SUBDIR_DOC = f"""# Subdirectory Rules

{MARKERS['subdir']}: Nested directory rule applies here.
"""

CONFIG_DOC = f"""# Config Instructions

{MARKERS['config']}: Shared config instruction rule.
"""

NESTED_DOC = f"""# Deep Rules

{MARKERS['nested']}: Deep nested rule loaded on demand.
"""


def _git_init(root: Path) -> None:
    subprocess.run(
        ["git", "init", "-q"],
        cwd=root,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def build_fixture(
    root: str | Path,
    *,
    git: bool = True,
    native_files: bool = True,
    with_subdir: bool = True,
    with_config_doc: bool = True,
    with_nested_doc: bool = True,
) -> Path:
    """Create a small fixture repo containing every rule marker."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    (root / "AGENTS.md").write_text(ROOT_DOC, encoding="utf-8")
    if native_files:
        # Gemini CLI reads GEMINI.md (and configurable names); mirror the same rule text.
        (root / "GEMINI.md").write_text(ROOT_DOC, encoding="utf-8")
    if with_subdir:
        sub = root / "sub"
        sub.mkdir(exist_ok=True)
        (sub / "AGENTS.md").write_text(SUBDIR_DOC, encoding="utf-8")
        if native_files:
            (sub / "GEMINI.md").write_text(SUBDIR_DOC, encoding="utf-8")
    if with_config_doc:
        (root / "RULES.md").write_text(CONFIG_DOC, encoding="utf-8")
    if with_nested_doc:
        docs = root / "docs"
        docs.mkdir(exist_ok=True)
        (docs / "deep-rules.md").write_text(NESTED_DOC, encoding="utf-8")
    if git:
        _git_init(root)
    return root


def large_doc(tag: str = "LARGE", size: int = 40960) -> str:
    """Deterministic ASCII instruction document larger than 32 KiB.

    Every line is unique so the longest prefix present in a captured request
    identifies the exact truncation byte offset.
    """
    header = f"# Large Rules {tag}\n\nRULEREACH-{tag}-HEAD-0001: Head rule.\n\n"
    lines = [header]
    n = 0
    current = len(header)
    while current < size:
        digest = hashlib.sha1(f"{tag}:{n}".encode()).hexdigest()[:10]
        line = f"RULEREACH-{tag}-LINE-{n:05d}-{digest} keep-this-rule-intact\n"
        lines.append(line)
        current += len(line)
        n += 1
    tail = f"\nRULEREACH-{tag}-TAIL-DEADBEEF: Tail rule beyond the 32 KiB cutoff.\n"
    lines.append(tail)
    return "".join(lines)


def build_large_fixture(root: str | Path, tag: str = "LARGE", size: int = 40960) -> Path:
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    (root / "AGENTS.md").write_text(large_doc(tag, size), encoding="utf-8")
    _git_init(root)
    return root


def collect_strings(obj: Any) -> list[str]:
    """Recursively collect all string values from a JSON-like object."""
    out: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, str):
            out.append(value)
        elif isinstance(value, dict):
            for v in value.values():
                walk(v)
        elif isinstance(value, list):
            for v in value:
                walk(v)

    walk(obj)
    return out


def text_of(obj: Any) -> str:
    return "\n".join(collect_strings(obj))


def marker_presence(obj: Any, markers: dict[str, str] | None = None) -> dict[str, bool]:
    """Return marker -> present in any string value of *obj*."""
    markers = markers or MARKERS
    blob = text_of(obj)
    return {rid: marker in blob for rid, marker in markers.items()}


def longest_prefix_in_text(content: str, text: str) -> int:
    """Longest prefix length (characters; ASCII=bytes) of content found in text."""
    if not content:
        return 0
    if content in text:
        return len(content)
    lo, hi = 0, len(content)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if content[:mid] in text:
            lo = mid
        else:
            hi = mid - 1
    return lo


def parse_requests_jsonl(path: str | Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    p = Path(path)
    if not p.exists():
        return rows
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def requests_marker_presence(
    requests: Any, markers: dict[str, str] | None = None
) -> dict[str, bool]:
    """Union marker presence across captured requests or JSONL rows.

    Accepts FakeModelServer request objects (with ``.body``) or dict rows with
    a ``body`` key.
    """
    markers = markers or MARKERS
    parts: list[str] = []
    for r in requests:
        if hasattr(r, "body"):
            parts.append(text_of(r.body))
        elif isinstance(r, dict):
            parts.append(text_of(r.get("body", {})))
    blob = "\n".join(parts)
    return {rid: marker in blob for rid, marker in markers.items()}


def marker_presence_in_requests(requests: Any) -> dict[str, bool]:
    """Presence across FakeModelServer.requests or JSONL rows (default rules)."""
    return requests_marker_presence(requests, MARKERS)
