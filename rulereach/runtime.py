"""Process execution, tracing, and isolation helpers for rulereach."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .fake_model import DenyProxy, FakeModelServer


@dataclass
class StraceSummary:
    path: str
    non_loopback: list[str] = field(default_factory=list)
    loopback: list[str] = field(default_factory=list)
    connect_lines: int = 0


def parse_strace_file(path: str | Path) -> StraceSummary:
    """Parse AF_INET/AF_INET6 connect/sendto lines from an strace log."""
    p = Path(path)
    summary = StraceSummary(path=str(p))
    if not p.exists():
        return summary
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        if "connect(" not in line and "sendto(" not in line:
            continue
        if "AF_INET" not in line:
            continue
        summary.connect_lines += 1
        m = re.search(r'inet_addr\("([^"]+)"\)', line) or re.search(
            r'inet_pton\(AF_INET6, "([^"]+)"', line
        )
        addr = m.group(1) if m else "unknown"
        if addr in ("127.0.0.1", "::1"):
            summary.loopback.append(addr)
        else:
            summary.non_loopback.append(line.strip()[:240])
    return summary


@dataclass
class ProcResult:
    argv: list[str]
    returncode: int
    stdout: str
    stderr: str
    duration_s: float
    timed_out: bool = False
    strace: StraceSummary | None = None


class ExperimentRuntime:
    """Owns the workspace, deny proxy, and accumulated network evidence."""

    def __init__(self, workdir: str | Path, *, instrument: bool = True) -> None:
        self.workdir = Path(workdir).resolve()
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.instrument = instrument
        self.strace_dir = self.workdir / "strace"
        self.strace_dir.mkdir(parents=True, exist_ok=True)
        self.proxy_log = self.workdir / "blocked_egress.log"
        self.proxy: DenyProxy | None = None
        self.proc_results: list[ProcResult] = []
        self.fake_model_requests = 0
        self._trace_counter = 0
        self._strace_available = shutil.which("strace") is not None
        if self.instrument and not self._strace_available:
            raise RuntimeError("strace is required for instrumented runs (install strace)")

    def start(self) -> ExperimentRuntime:
        self.proxy = DenyProxy(self.proxy_log).start()
        return self

    def stop(self) -> None:
        if self.proxy is not None:
            self.proxy.stop()
            self.proxy = None

    def __enter__(self) -> ExperimentRuntime:
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    def proxy_env(self) -> dict[str, str]:
        assert self.proxy is not None
        return {
            "HTTP_PROXY": self.proxy.url,
            "HTTPS_PROXY": self.proxy.url,
            "ALL_PROXY": self.proxy.url,
            "http_proxy": self.proxy.url,
            "https_proxy": self.proxy.url,
            "all_proxy": self.proxy.url,
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
        }

    def run(
        self,
        argv: list[str],
        *,
        cwd: str | Path,
        env: dict[str, str],
        timeout: float = 45.0,
        label: str = "run",
    ) -> ProcResult:
        full_env = dict(env)
        # Scrub possibly leaky proxy env unless explicitly part of env.
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            if key not in full_env:
                full_env[key] = self.proxy_env()[key]
        full_env.setdefault("NO_PROXY", "127.0.0.1,localhost")
        full_env.setdefault("no_proxy", "127.0.0.1,localhost")
        full_env.setdefault("TZ", "UTC")
        full_env.setdefault("LANG", "C.UTF-8")

        command = list(argv)
        strace_path: Path | None = None
        if self.instrument:
            self._trace_counter += 1
            safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", label)[:80]
            strace_path = self.strace_dir / f"{self._trace_counter:04d}_{safe}.strace"
            command = [
                "strace",
                "-f",
                "-e",
                "trace=connect,sendto",
                "-o",
                str(strace_path),
                "--",
            ] + command
        start = time.monotonic()
        timed_out = False
        try:
            proc = subprocess.run(
                command,
                cwd=str(cwd),
                env=full_env,
                input="",
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            rc, out, err = proc.returncode, proc.stdout, proc.stderr
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            rc = 124
            out = exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            err = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        duration = time.monotonic() - start
        strace = parse_strace_file(strace_path) if strace_path is not None else None
        result = ProcResult(
            argv=list(argv),
            returncode=rc,
            stdout=out,
            stderr=err,
            duration_s=round(duration, 3),
            timed_out=timed_out,
            strace=strace,
        )
        self.proc_results.append(result)
        return result

    def record_fake_requests(self, server: FakeModelServer) -> None:
        self.fake_model_requests += len(server.requests)

    def blocked_egress(self) -> list[str]:
        if self.proxy is None:
            return []
        return list(self.proxy.blocked)

    def network_report(self) -> dict[str, Any]:
        non_loopback: list[str] = []
        loopback_count = 0
        instrumented = 0
        for r in self.proc_results:
            if r.strace is not None:
                instrumented += 1
                non_loopback.extend(r.strace.non_loopback)
                loopback_count += len(r.strace.loopback)
        blocked = self.blocked_egress()
        hosts: set[str] = set()
        for line in blocked:
            parts = line.split()
            if len(parts) >= 2:
                hosts.add(parts[1].split(":")[0])
        return {
            "instrumented_agent_invocations": instrumented,
            "strace_available": self._strace_available,
            "non_loopback_connections": len(non_loopback),
            "non_loopback_samples": non_loopback[:20],
            "loopback_connections": loopback_count,
            "fake_model_requests": self.fake_model_requests,
            "blocked_egress_attempts": len(blocked),
            "blocked_egress_hosts": sorted(hosts),
        }


def minimal_env(home: Path, path_entries: list[str], extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        "PATH": ":".join(path_entries),
        "HOME": str(home),
        "TMPDIR": str(home / "tmp"),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local/share"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_STATE_HOME": str(home / ".local/state"),
        "LANG": "C.UTF-8",
        "TZ": "UTC",
    }
    (home / "tmp").mkdir(parents=True, exist_ok=True)
    if extra:
        env.update(extra)
    return env


def clean_env_copy(env: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in env}
