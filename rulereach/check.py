"""Static discovery and live-capture audit for ``rulereach check``."""

from __future__ import annotations

import json
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from .agents import AGENTS, RUNTIME_DIR, build_adapters
from .markers import longest_prefix_in_text, text_of
from .runtime import ExperimentRuntime

INSTRUCTION_NAMES = {"AGENTS.md", "GEMINI.md", "CLAUDE.md"}
SKIP_DIRS = {".git", ".runtime", ".venv", "node_modules", "__pycache__", ".pytest_cache"}
OPENCODE_CONFIG_NAMES = ("opencode.json", "opencode.jsonc")


def _strip_jsonc_comments(text: str) -> str:
    """Remove // and /* */ comments outside strings, and trailing commas."""
    out: list[str] = []
    i = 0
    in_string = False
    escape = False
    while i < len(text):
        ch = text[i]
        if in_string:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < len(text) and text[i + 1] == "/":
            while i < len(text) and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < len(text) and text[i + 1] == "*":
            i += 2
            while i + 1 < len(text) and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    cleaned = "".join(out)
    cleaned = re.sub(r",(\s*[}\]])", r"\1", cleaned)
    return cleaned


def discover_config_instruction_files(repo: Path) -> list[Path]:
    """Find files referenced by repo-local OpenCode ``instructions`` arrays."""
    found: list[Path] = []
    roots = [repo] + ([repo / ".opencode"] if (repo / ".opencode").is_dir() else [])
    for root in roots:
        for name in OPENCODE_CONFIG_NAMES:
            cfg = root / name
            if not cfg.is_file():
                continue
            try:
                data = json.loads(_strip_jsonc_comments(cfg.read_text(encoding="utf-8")))
            except Exception:
                continue
            instructions = data.get("instructions")
            if not isinstance(instructions, list):
                continue
            for entry in instructions:
                if not isinstance(entry, str) or "://" in entry:
                    continue
                raw = entry
                if raw.startswith("~/") or raw == "~":
                    # Never read the host home directory; only files under repo.
                    cand = repo / raw[2:] if raw.startswith("~/") else repo
                else:
                    cand = Path(raw)
                    if not cand.is_absolute():
                        cand = (cfg.parent / cand).resolve()
                        if not cand.exists():
                            cand = (repo / raw).resolve()
                try:
                    cand = cand.resolve()
                except OSError:
                    continue
                if cand.is_file() and (cand == repo or repo in cand.parents):
                    if cand not in found:
                        found.append(cand)
    return found


def discover_instruction_files(repo: Path) -> list[Path]:
    files: list[Path] = []
    for path in sorted(repo.rglob("*")):
        try:
            rel_parts = path.relative_to(repo).parts
        except ValueError:
            rel_parts = path.parts
        if any(part in SKIP_DIRS for part in rel_parts):
            continue
        if path.is_file() and path.name in INSTRUCTION_NAMES:
            files.append(path.resolve())
    for path in discover_config_instruction_files(repo):
        if path not in files:
            files.append(path)
    return files


def extract_rule_units(content: str) -> list[dict[str, Any]]:
    """Split instruction text into named rule units with byte offsets."""
    raw = content.encode("utf-8")
    lines = content.splitlines(keepends=True)
    headings = [
        (i, line.strip())
        for i, line in enumerate(lines)
        if line.lstrip().startswith("#")
    ]
    units: list[dict[str, Any]] = []
    if len(headings) >= 2:
        boundaries = [i for i, _ in headings] + [len(lines)]
        for idx in range(len(headings)):
            start_line = boundaries[idx]
            end_line = boundaries[idx + 1]
            name = headings[idx][1].lstrip("#").strip() or headings[idx][1].strip()
            text = "".join(lines[start_line:end_line]).rstrip("\n")
            start_byte = len("".join(lines[:start_line]).encode("utf-8"))
            end_byte = len("".join(lines[:end_line]).encode("utf-8"))
            units.append(
                {
                    "name": name,
                    "text": text,
                    "start_byte": start_byte,
                    "end_byte": end_byte,
                }
            )
    else:
        pos = 0
        for line in lines:
            line_bytes = len(line.encode("utf-8"))
            stripped = line.strip()
            if stripped:
                units.append(
                    {
                        "name": stripped[:120],
                        "text": stripped,
                        "start_byte": pos,
                        "end_byte": pos + line_bytes,
                    }
                )
            pos += line_bytes
    if not units and raw:
        units.append(
            {
                "name": content.strip()[:120] or "(empty)",
                "text": content.strip(),
                "start_byte": 0,
                "end_byte": len(raw),
            }
        )
    return units


def analyze_file_against_capture(
    file_path: Path, repo: Path, captured_text: str
) -> dict[str, Any]:
    content = file_path.read_text(encoding="utf-8", errors="replace")
    raw_bytes = content.encode("utf-8")
    prefix_chars = longest_prefix_in_text(content, captured_text)
    # Very short accidental prefix matches (e.g. "# Co" in an unrelated system
    # prompt) are not evidence that the file was loaded at all.
    if prefix_chars < len(content) and prefix_chars < min(16, len(content)):
        prefix_chars = 0
    delivered_bytes = len(content[:prefix_chars].encode("utf-8"))
    total_bytes = len(raw_bytes)
    if total_bytes == 0:
        status = "loaded"
    elif delivered_bytes == 0:
        status = "omitted"
    elif delivered_bytes >= total_bytes:
        status = "loaded"
    else:
        status = "truncated"
    units = extract_rule_units(content)
    missing_rules: list[str] = []
    for unit in units:
        if status == "loaded":
            continue
        if status == "omitted":
            missing_rules.append(unit["name"])
        elif unit["end_byte"] > delivered_bytes:
            missing_rules.append(unit["name"])
    try:
        rel = str(file_path.resolve().relative_to(repo.resolve()))
    except ValueError:
        rel = file_path.name
    return {
        "file": rel,
        "status": status,
        "total_bytes": total_bytes,
        "delivered_bytes": delivered_bytes,
        "cutoff_byte": delivered_bytes if status == "truncated" else None,
        "missing_rules_count": len(missing_rules),
        "missing_rules": missing_rules,
        "rules_count": len(units),
    }


def check_repo(
    repo: str | Path,
    *,
    agents: list[str] | None = None,
    workdir: str | Path | None = None,
    timeout: float = 60.0,
) -> dict[str, Any]:
    repo_path = Path(repo).resolve()
    if not repo_path.is_dir():
        raise NotADirectoryError(f"not a directory: {repo_path}")
    selected = agents or list(AGENTS)
    files = discover_instruction_files(repo_path)
    config_files = discover_config_instruction_files(repo_path)

    if workdir is None:
        base = RUNTIME_DIR if RUNTIME_DIR.exists() else None
        work = Path(tempfile.mkdtemp(prefix="rulereach-check-", dir=str(base) if base else None))
        cleanup = True
    else:
        work = Path(workdir).resolve()
        if work.exists():
            shutil.rmtree(work)
        work.mkdir(parents=True)
        cleanup = False

    adapters = build_adapters()
    agent_results: dict[str, Any] = {}
    missing: list[dict[str, Any]] = []
    cutoffs: list[dict[str, Any]] = []
    with ExperimentRuntime(work / "runtime", instrument=False) as runtime:
        for name in selected:
            adapter = adapters.get(name)
            if adapter is None:
                agent_results[name] = {"available": False, "error": f"unknown agent {name}"}
                continue
            try:
                adapter.detect_version()
                requests, procs = adapter.audit_requests(
                    runtime,
                    repo_path,
                    extra_instructions=config_files,
                    timeout=timeout,
                )
            except Exception as exc:
                agent_results[name] = {
                    "available": False,
                    "error": str(exc),
                }
                continue
            captured_text = "\n".join(text_of(r.body) for r in requests)
            per_file: dict[str, Any] = {}
            for f in files:
                analysis = analyze_file_against_capture(f, repo_path, captured_text)
                per_file[analysis["file"]] = analysis
                if analysis["cutoff_byte"] is not None:
                    cutoffs.append(
                        {
                            "agent": name,
                            "file": analysis["file"],
                            "cutoff_byte": analysis["cutoff_byte"],
                        }
                    )
                for rule in analysis["missing_rules"]:
                    missing.append(
                        {
                            "agent": name,
                            "file": analysis["file"],
                            "rule": rule,
                            "reason": analysis["status"],
                        }
                    )
            agent_results[name] = {
                "available": True,
                "version": adapter.version,
                "request_count": len(requests),
                "exit_codes": [p.returncode for p in procs],
                "files": per_file,
            }
    if cleanup:
        shutil.rmtree(work, ignore_errors=True)
    return {
        "repo": str(repo_path),
        "agents": agent_results,
        "files": [
            str(f.resolve().relative_to(repo_path))
            for f in files
            if repo_path in f.resolve().parents or f.resolve() == repo_path
        ],
        "config_instruction_files": [
            str(f.resolve().relative_to(repo_path)) for f in config_files
        ],
        "cutoffs": cutoffs,
        "missing_count": len(missing),
        "missing": missing,
        "ok": len(missing) == 0,
    }
