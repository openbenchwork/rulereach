#!/usr/bin/env python3
"""Regenerate all checked-in reports from real pinned agent runs."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from rulereach.experiment import run_experiment  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reports-dir", default=str(ROOT / "reports"))
    parser.add_argument("--workdir", default=str(ROOT / ".runtime" / "experiment"))
    parser.add_argument(
        "--no-strace",
        action="store_true",
        help="skip strace instrumentation (not valid for gate S5 evidence)",
    )
    args = parser.parse_args(argv)
    result = run_experiment(
        reports_dir=args.reports_dir,
        workdir=args.workdir,
        instrument=not args.no_strace,
    )
    summary = {
        "known_both_reproduced": result["known_cases"]["both_reproduced"],
        "valid_cells": result["matrix"]["valid_cells"],
        "unsupported_cells": len(result["matrix"]["unsupported_cells"]),
        "repeat_identical_rate": result["repeat"]["identical_rate"],
        "crosscheck_agree": result["codex_crosscheck"]["agree"],
        "summarisation_drivable": result["summarisation"]["agents_drivable"],
        "non_loopback_connections": result["network"]["non_loopback_connections"],
        "blocked_egress_attempts": result["network"]["blocked_egress_attempts"],
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
