"""Command line interface for rulereach."""

from __future__ import annotations

import argparse
import json
import sys

from . import __version__
from .agents import AGENTS
from .check import check_repo


def _print_human(result: dict) -> None:
    print(f"rulereach check: {result['repo']}")
    if not result["files"]:
        print("  no instruction files found (AGENTS.md, GEMINI.md, CLAUDE.md, config instructions)")
    for agent, info in result["agents"].items():
        if not info.get("available"):
            print(f"  [{agent}] unavailable: {info.get('error')}")
            continue
        print(f"  [{agent} {info.get('version')}]")
        for rel, analysis in info["files"].items():
            line = (
                f"    {rel}: {analysis['status']} "
                f"({analysis['delivered_bytes']}/{analysis['total_bytes']} bytes)"
            )
            if analysis["cutoff_byte"] is not None:
                line += f", cutoff at byte {analysis['cutoff_byte']}"
            print(line)
            if analysis["missing_rules"]:
                shown = analysis["missing_rules"][:10]
                for rule in shown:
                    print(f"      missing: {rule}")
                if len(analysis["missing_rules"]) > len(shown):
                    print(
                        f"      ... {len(analysis['missing_rules']) - len(shown)} more missing rules"
                    )
    if result["ok"]:
        print("OK: all discovered instruction rules reached every checked agent")
    else:
        print(
            f"FAIL: {result['missing_count']} missing rule observations across checked agents"
        )
        if result["cutoffs"]:
            for c in result["cutoffs"]:
                print(f"  cutoff: {c['agent']} {c['file']} byte {c['cutoff_byte']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="rulereach",
        description="Show which instruction-file rules actually reach coding-agent models.",
    )
    parser.add_argument("--version", action="version", version=f"rulereach {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser(
        "check",
        help="audit a repository for missing or truncated instruction rules",
    )
    check.add_argument("path", nargs="?", default=".", help="repository path (default: .)")
    check.add_argument(
        "--agent",
        action="append",
        choices=AGENTS,
        help="agent to check (repeatable; default: all four)",
    )
    check.add_argument("--json", action="store_true", help="emit JSON result")
    check.add_argument("--timeout", type=float, default=60.0)
    args = parser.parse_args(argv)
    if args.command == "check":
        try:
            result = check_repo(
                args.path, agents=args.agent, timeout=args.timeout
            )
        except Exception as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(result, indent=2, sort_keys=True))
        else:
            _print_human(result)
        return 0 if result["ok"] else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
