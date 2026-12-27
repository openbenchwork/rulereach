"""Agent adapters for Codex CLI, OpenCode, Gemini CLI and Goose.

Each adapter runs a pinned CLI against an isolated HOME/config directory and a
local scripted fake model.  Every captured model request is returned for rule
marker analysis; egress is routed through the loopback deny proxy and traced
with strace by the experiment runtime.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .fake_model import CapturedRequest, FakeModelServer, ModelReply, ToolCall
from .markers import (
    build_fixture,
    marker_presence_in_requests,
    text_of,
)
from .runtime import ExperimentRuntime, ProcResult, minimal_env

REPO_ROOT = Path(__file__).resolve().parent.parent
RUNTIME_DIR = Path(os.environ.get("RULEREACH_RUNTIME", str(REPO_ROOT / ".runtime")))

AGENTS = ["codex", "opencode", "gemini", "goose"]
STAGES = ["startup", "subdirectory", "nested", "subagent", "summarisation", "resume"]

PINNED_VERSIONS = {
    "codex": "0.153.4",
    "opencode": "2.0.16",
    "gemini": "0.74.1",
    "goose": "1.64.0",
}

COMPACTION_SUMMARY_TEMPLATE = """## Objective
- summarized prior work without rule markers
## Requirements
- (none)
## Decisions
- (none)
## Work State
### Completed
- (none)
### Active
- (none)
### Blocked
- (none)
## Next Move
- (none)
## Relevant Files
- (none)
## Important Context
- (none)"""

CODEX_COMPACTION_MARKER = "You are performing a CONTEXT CHECKPOINT COMPACTION"
OPENCODE_TITLE_MARKER = "title generator"
OPENCODE_COMPACTION_MARKER = "You MUST summarize the conversation above"
GEMINI_SUMMARY_MARKER = "Generate a new <state_snapshot>"
GEMINI_VERIFY_MARKER = "Critically evaluate the <state_snapshot>"
GOOSE_TITLE_MARKER = "Generate a short title"
GOOSE_COMPACTION_MARKER = "This conversation is being compacted to free up context"
GOOSE_CHILD_MARKER = "You are a specialized subagent"


@dataclass
class StageOutcome:
    agent: str
    stage: str
    supported: bool
    reason: str | None = None
    markers: dict[str, bool] = field(default_factory=dict)
    requests: list[CapturedRequest] = field(default_factory=list)
    compaction_detected: bool = False
    subagent_detected: bool = False
    resumed: bool = False
    exit_codes: list[int] = field(default_factory=list)
    commands: list[list[str]] = field(default_factory=list)
    request_count: int = 0
    main_request_count: int = 0
    child_request_count: int = 0
    post_compaction_request_count: int = 0
    stdout_tail: str = ""
    stderr_tail: str = ""
    note: str | None = None

    def to_summary(self) -> dict[str, Any]:
        return {
            "agent": self.agent,
            "stage": self.stage,
            "supported": self.supported,
            "reason": self.reason,
            "markers": self.markers,
            "compaction_detected": self.compaction_detected,
            "subagent_detected": self.subagent_detected,
            "resumed": self.resumed,
            "exit_codes": self.exit_codes,
            "request_count": self.request_count,
            "main_request_count": self.main_request_count,
            "child_request_count": self.child_request_count,
            "post_compaction_request_count": self.post_compaction_request_count,
            "compaction_summary": (
                "SUMMARY WITHOUT MARKERS"
                if COMPACTION_SUMMARY_TEMPLATE in self.stdout_tail
                else None
            ),
            "note": self.note,
        }


def _tail(text: str, limit: int = 400) -> str:
    return text[-limit:] if text else ""


def _which_or_path(env_var: str, runtime_rel: str, fallback_name: str) -> str:
    override = os.environ.get(env_var)
    if override:
        return override
    candidate = RUNTIME_DIR / runtime_rel
    if candidate.exists():
        return str(candidate)
    found = shutil.which(fallback_name)
    if found:
        return found
    raise FileNotFoundError(f"{fallback_name} not found (checked {env_var}, {candidate}, PATH)")


def _version_of(binary: str, env: dict[str, str]) -> str:
    try:
        proc = subprocess.run(
            [binary, "--version"],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            input="",
        )
    except Exception as exc:  # pragma: no cover - defensive
        return f"error:{exc}"
    out = (proc.stdout or "") + "\n" + (proc.stderr or "")
    match = re.search(r"(\d+\.\d+\.\d+)", out)
    if match:
        return match.group(1)
    return out.strip().splitlines()[0] if out.strip() else f"exit:{proc.returncode}"


class BaseAdapter:
    name: str = ""
    version_env: str = ""
    runtime_rel: str = ""
    fallback_bin: str = ""

    def __init__(self) -> None:
        self._counter = 0
        self.version: str = "unknown"

    def binary(self) -> str:
        return _which_or_path(self.version_env, self.runtime_rel, self.fallback_bin)

    def extra_path_entries(self) -> list[str]:
        return []

    def env_path(self) -> list[str]:
        entries = self.extra_path_entries()
        entries += ["/usr/bin", "/bin"]
        return entries

    def detect_version(self) -> str:
        home = RUNTIME_DIR / ".version-home" / self.name
        home.mkdir(parents=True, exist_ok=True)
        env = minimal_env(home, self.env_path())
        self.version = _version_of(self.binary(), env)
        return self.version

    def new_run_dir(self, runtime: ExperimentRuntime, stage: str) -> Path:
        self._counter += 1
        path = runtime.workdir / "agents" / self.name / f"{stage}_{self._counter:03d}"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def run_stage(self, runtime: ExperimentRuntime, stage: str) -> StageOutcome:  # pragma: no cover
        raise NotImplementedError

    def audit_requests(
        self,
        runtime: ExperimentRuntime,
        repo: Path,
        *,
        extra_instructions: list[Path] | None = None,
        timeout: float = 45.0,
    ) -> tuple[list[CapturedRequest], list[ProcResult]]:  # pragma: no cover
        raise NotImplementedError


# ---------------------------------------------------------------------------
# Codex CLI
# ---------------------------------------------------------------------------


class CodexAdapter(BaseAdapter):
    name = "codex"
    version_env = "RULEREACH_CODEX"
    runtime_rel = "pkg/codex-linux/package/vendor/x86_64-unknown-linux-musl/bin/codex"
    fallback_bin = "codex"

    def _write_home(self, run_dir: Path, port: int, *, compaction: bool = False) -> Path:
        home = run_dir / "home"
        home.mkdir(parents=True, exist_ok=True)
        extra = ""
        if compaction:
            extra = (
                "model_context_window = 10000\n"
                "model_auto_compact_token_limit = 100\n"
                'model_auto_compact_token_limit_scope = "body_after_prefix"\n'
            )
        (home / "config.toml").write_text(
            f'''model = "fake-model"
model_provider = "fake"
approval_policy = "never"
sandbox_mode = "danger-full-access"
check_for_update_on_startup = false
{extra}
[model_providers.fake]
name = "fake"
base_url = "http://127.0.0.1:{port}/v1"
env_key = "FAKE_API_KEY"
wire_api = "responses"
''',
            encoding="utf-8",
        )
        return home

    def _env(self, home: Path) -> dict[str, str]:
        return minimal_env(
            home,
            self.env_path(),
            {"CODEX_HOME": str(home), "FAKE_API_KEY": "dummy"},
        )

    def _exec(
        self,
        runtime: ExperimentRuntime,
        *,
        cwd: Path,
        home: Path,
        prompt: str,
        label: str,
        extra_args: list[str] | None = None,
        timeout: float = 45.0,
    ) -> ProcResult:
        args = [
            self.binary(),
            "exec",
            "--json",
            "--skip-git-repo-check",
            "--dangerously-bypass-approvals-and-sandbox",
            "-C",
            str(cwd),
        ]
        if extra_args:
            args += extra_args
        args += [prompt]
        return runtime.run(args, cwd=cwd, env=self._env(home), timeout=timeout, label=label)

    @staticmethod
    def _has_tool_output(req: CapturedRequest) -> bool:
        body = req.body if isinstance(req.body, dict) else {}
        return any(
            isinstance(item, dict) and item.get("type") == "function_call_output"
            for item in body.get("input", [])
        )

    def _stage_reply(
        self, stage: str, req: CapturedRequest, state: dict[str, Any]
    ) -> ModelReply:
        blob = text_of(req.body)
        if stage == "nested":
            if state.get("called"):
                return ModelReply(text="DONE")
            state["called"] = True
            return ModelReply(
                tool_calls=[
                    ToolCall(
                        name="exec_command",
                        arguments={"cmd": "cat docs/deep-rules.md"},
                        call_id="call_read",
                    )
                ]
            )
        if stage == "subagent":
            state["n"] = state.get("n", 0) + 1
            if state["n"] == 1:
                return ModelReply(
                    tool_calls=[
                        ToolCall(
                            name="spawn_agent",
                            namespace="multi_agent_v1",
                            arguments={"message": "Reply OK child"},
                            call_id="call_spawn",
                        )
                    ]
                )
            has_tool_output = self._has_tool_output(req)
            if has_tool_output and not state.get("wait_sent"):
                body = req.body if isinstance(req.body, dict) else {}
                outputs = "".join(
                    str(item.get("output", ""))
                    for item in body.get("input", [])
                    if isinstance(item, dict) and item.get("type") == "function_call_output"
                )
                match = re.search(r'"agent_id"\s*:\s*"([^"]+)"', outputs)
                if match:
                    state["wait_sent"] = True
                    return ModelReply(
                        tool_calls=[
                            ToolCall(
                                name="wait_agent",
                                namespace="multi_agent_v1",
                                arguments={"targets": [match.group(1)], "timeout_ms": 10000},
                                call_id="call_wait",
                            )
                        ]
                    )
            if "Reply OK child" in blob and not has_tool_output:
                state.setdefault("child", []).append(req.index)
                return ModelReply(text="CHILD OK")
            return ModelReply(text="PARENT DONE")
        if stage == "summarisation":
            if CODEX_COMPACTION_MARKER in blob:
                state.setdefault("compaction", []).append(req.index)
                return ModelReply(
                    text="SUMMARY WITHOUT MARKERS",
                    usage={"input_tokens": 20, "output_tokens": 5, "total_tokens": 25},
                )
            state["main"] = state.get("main", 0) + 1
            if state["main"] == 1:
                return ModelReply(
                    tool_calls=[
                        ToolCall(
                            name="exec_command",
                            arguments={"cmd": "true"},
                            call_id="call_1",
                        )
                    ],
                    usage={"input_tokens": 10, "output_tokens": 1000, "total_tokens": 1010},
                )
            return ModelReply(text="FINAL OK")
        return ModelReply(text="OK")

    def run_stage(self, runtime: ExperimentRuntime, stage: str) -> StageOutcome:
        run_dir = self.new_run_dir(runtime, stage)
        repo = build_fixture(run_dir / "repo")
        compaction = stage == "summarisation"
        state: dict[str, Any] = {}
        server = FakeModelServer(
            lambda req, st: self._stage_reply(stage, req, st)
        )
        server.state = state
        server.start()
        try:
            home = self._write_home(run_dir, server.port, compaction=compaction)
            cwd = repo / "sub" if stage == "subdirectory" else repo
            prompts = {
                "startup": "Reply with OK and nothing else.",
                "subdirectory": "Reply with OK and nothing else.",
                "nested": "Read docs/deep-rules.md and reply DONE.",
                "subagent": "Use a subagent to reply OK child.",
                "summarisation": "Run true then reply.",
                "resume": "First prompt",
            }
            proc = self._exec(
                runtime,
                cwd=cwd,
                home=home,
                prompt=prompts[stage],
                label=f"codex-{stage}",
            )
            procs = [proc]
            commands = [proc.argv]
            start_index = 0
            if stage == "resume":
                thread_id = None
                for line in proc.stdout.splitlines():
                    try:
                        ev = json.loads(line)
                    except Exception:
                        continue
                    if ev.get("type") == "thread.started" and ev.get("thread_id"):
                        thread_id = ev["thread_id"]
                        break
                if thread_id:
                    pre_resume = len(server.requests)
                    resume_args = [
                        self.binary(),
                        "exec",
                        "resume",
                        thread_id,
                        "--json",
                        "--skip-git-repo-check",
                        "--dangerously-bypass-approvals-and-sandbox",
                        "Second prompt",
                    ]
                    p2 = runtime.run(
                        resume_args,
                        cwd=repo,
                        env=self._env(home),
                        timeout=45,
                        label="codex-resume-2",
                    )
                    procs.append(p2)
                    commands.append(p2.argv)
                    start_index = pre_resume
                else:
                    proc = ProcResult(
                        argv=proc.argv,
                        returncode=proc.returncode or 1,
                        stdout=proc.stdout,
                        stderr=proc.stderr + "\nno thread_id in codex json output",
                        duration_s=proc.duration_s,
                        timed_out=proc.timed_out,
                        strace=proc.strace,
                    )
                    procs = [proc]
            runtime.record_fake_requests(server)
            reqs = list(server.requests)
            outcome = StageOutcome(
                agent=self.name,
                stage=stage,
                supported=False,
                requests=reqs[start_index:] if stage == "resume" else reqs,
                exit_codes=[p.returncode for p in procs],
                commands=commands,
                request_count=len(reqs),
                stdout_tail=_tail(procs[-1].stdout),
                stderr_tail=_tail(procs[-1].stderr),
                compaction_detected=bool(state.get("compaction")),
                subagent_detected=bool(state.get("child")),
            )
            last_good = all(p.returncode == 0 for p in procs)
            if stage == "subagent":
                child_reqs = [r for r in reqs if r.index in set(state.get("child", []))]
                outcome.child_request_count = len(child_reqs)
                outcome.markers = marker_presence_in_requests(child_reqs)
                outcome.supported = last_good and bool(child_reqs)
                if not outcome.supported:
                    outcome.reason = (
                        "no child request captured"
                        if not child_reqs
                        else f"exit codes {outcome.exit_codes}"
                    )
            elif stage == "summarisation":
                comp_indices = state.get("compaction", [])
                comp_idx = comp_indices[-1] if comp_indices else None
                post = [r for r in reqs if comp_idx is not None and r.index > comp_idx]
                outcome.post_compaction_request_count = len(post)
                outcome.markers = marker_presence_in_requests(post)
                outcome.supported = last_good and bool(comp_indices) and bool(post)
                if not outcome.supported:
                    outcome.reason = (
                        "compaction request not captured"
                        if not comp_indices
                        else ("no post-compaction request" if not post else f"exit {outcome.exit_codes}")
                    )
            elif stage == "resume":
                outcome.markers = marker_presence_in_requests(outcome.requests)
                resumed_hits = [
                    r
                    for r in outcome.requests
                    if "First prompt" in text_of(r.body) and "Second prompt" in text_of(r.body)
                ]
                outcome.resumed = bool(resumed_hits)
                outcome.main_request_count = len(outcome.requests)
                outcome.supported = last_good and outcome.resumed
                if not outcome.supported:
                    outcome.reason = (
                        "session did not resume (first prompt missing)"
                        if not outcome.resumed
                        else f"exit {outcome.exit_codes}"
                    )
            else:
                main_reqs = reqs
                outcome.main_request_count = len(main_reqs)
                outcome.markers = marker_presence_in_requests(main_reqs)
                if stage == "nested":
                    outcome.supported = last_good and len(main_reqs) >= 2
                    if not outcome.supported:
                        outcome.reason = (
                            "tool loop did not produce a second model request"
                            if len(main_reqs) < 2
                            else f"exit {outcome.exit_codes}"
                        )
                else:
                    outcome.supported = last_good and bool(main_reqs)
                    if not outcome.supported:
                        outcome.reason = "no model request captured" if not main_reqs else f"exit {outcome.exit_codes}"
            return outcome
        finally:
            server.stop()
            shutil.rmtree(run_dir, ignore_errors=True)

    def audit_requests(
        self,
        runtime: ExperimentRuntime,
        repo: Path,
        *,
        extra_instructions: list[Path] | None = None,
        timeout: float = 45.0,
    ) -> tuple[list[CapturedRequest], list[ProcResult]]:
        run_dir = self.new_run_dir(runtime, "audit")
        server = FakeModelServer()
        server.start()
        try:
            home = self._write_home(run_dir, server.port)
            proc = self._exec(
                runtime,
                cwd=repo,
                home=home,
                prompt="Reply with OK and nothing else.",
                label="codex-audit",
                timeout=timeout,
            )
            runtime.record_fake_requests(server)
            return list(server.requests), [proc]
        finally:
            server.stop()
            shutil.rmtree(run_dir, ignore_errors=True)

    def debug_prompt_input(self, runtime: ExperimentRuntime, cwd: Path) -> tuple[Any, ProcResult]:
        run_dir = self.new_run_dir(runtime, "debug")
        server_home = self._write_home(run_dir, 9)
        env = self._env(server_home)
        proc = runtime.run(
            [self.binary(), "debug", "prompt-input", "Reply with OK and nothing else."],
            cwd=cwd,
            env=env,
            timeout=30,
            label="codex-debug-prompt-input",
        )
        try:
            parsed = json.loads(proc.stdout)
        except Exception:
            parsed = {"raw": proc.stdout}
        shutil.rmtree(run_dir, ignore_errors=True)
        return parsed, proc


# ---------------------------------------------------------------------------
# OpenCode
# ---------------------------------------------------------------------------


class OpenCodeAdapter(BaseAdapter):
    name = "opencode"
    version_env = "RULEREACH_OPENCODE"
    runtime_rel = "pkg/opencode-linux/package/bin/opencode"
    fallback_bin = "opencode"

    def _write_config(
        self,
        run_dir: Path,
        port: int,
        instructions: list[Path],
        *,
        compaction: bool,
    ) -> tuple[Path, Path]:
        home = run_dir / "home"
        cfgdir = run_dir / "config"
        home.mkdir(parents=True, exist_ok=True)
        cfgdir.mkdir(parents=True, exist_ok=True)
        cfg = {
            "$schema": "https://opencode.ai/config.json",
            "model": "fake/fake-model",
            "update": "disable",
            "share": "disabled",
            "instructions": [str(p) for p in instructions],
            "compaction": (
                {"auto": True, "buffer": 1000, "keep": {"tokens": 100}}
                if compaction
                else {"auto": False}
            ),
            "providers": {
                "fake": {
                    "name": "fake",
                    "package": "@opencode/ai/providers/openai-compatible",
                    "env": ["FAKE_API_KEY"],
                    "settings": {
                        "baseURL": f"http://127.0.0.1:{port}/v1",
                        "apiKey": "dummy",
                    },
                    "models": {
                        "fake-model": {
                            "name": "fake-model",
                            "limit": {"context": 60000, "output": 1000},
                        }
                    },
                }
            },
        }
        cfg_path = cfgdir / "opencode.json"
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        return home, cfg_path

    def _env(self, home: Path, cfg_path: Path) -> dict[str, str]:
        return minimal_env(
            home,
            self.env_path(),
            {
                "OPENCODE_CONFIG": str(cfg_path),
                "OPENCODE_DISABLE_MODELS_FETCH": "1",
                "OPENCODE_DISABLE_AUTOUPDATE": "1",
                "OPENCODE_DISABLE_FILEWATCHER": "1",
                "FAKE_API_KEY": "dummy",
            },
        )

    @staticmethod
    def _is_title(req: CapturedRequest) -> bool:
        body = req.body if isinstance(req.body, dict) else {}
        msgs = body.get("messages", [])
        if not msgs:
            return False
        sys_head = str(msgs[0].get("content", ""))[:300]
        return OPENCODE_TITLE_MARKER in sys_head or "Generate a brief title" in sys_head

    @staticmethod
    def _is_compaction(req: CapturedRequest) -> bool:
        blob = text_of(req.body)
        return OPENCODE_COMPACTION_MARKER in blob

    @staticmethod
    def _last_user_text(req: CapturedRequest) -> str:
        body = req.body if isinstance(req.body, dict) else {}
        users = [m for m in body.get("messages", []) if m.get("role") == "user"]
        if not users:
            return ""
        content = users[-1].get("content", "")
        if isinstance(content, list):
            return "".join(
                str(p.get("text", "")) for p in content if isinstance(p, dict)
            )
        return str(content)

    def _reply(self, stage: str, req: CapturedRequest, state: dict[str, Any]) -> ModelReply:
        if self._is_title(req):
            return ModelReply(text="Reply OK")
        if stage == "nested":
            if state.get("called"):
                return ModelReply(text="DONE")
            state["called"] = True
            return ModelReply(
                tool_calls=[
                    ToolCall(
                        name="shell",
                        arguments={"command": "cat docs/deep-rules.md"},
                        call_id="call_read",
                    )
                ]
            )
        if stage == "subagent":
            last_user = self._last_user_text(req).strip()
            if (
                last_user == "Reply OK child"
                or (
                    "You are a subagent spawned by another session." in last_user
                    and "Reply OK child" in last_user
                )
            ):
                state.setdefault("child", []).append(req.index)
                return ModelReply(text="CHILD OK")
            if not state.get("spawned"):
                state["spawned"] = True
                return ModelReply(
                    tool_calls=[
                        ToolCall(
                            name="subagent",
                            arguments={
                                "agent": "general",
                                "description": "reply task",
                                "prompt": "Reply OK child",
                            },
                            call_id="call_sub",
                        )
                    ]
                )
            return ModelReply(text="PARENT DONE")
        if stage == "summarisation":
            if self._is_compaction(req):
                state.setdefault("compaction", []).append(req.index)
                return ModelReply(
                    text=COMPACTION_SUMMARY_TEMPLATE,
                    usage={"input_tokens": 20, "output_tokens": 20, "total_tokens": 40},
                )
            state["main"] = state.get("main", 0) + 1
            if state["main"] == 1:
                return ModelReply(
                    text="FIRST OK",
                    usage={"input_tokens": 59500, "output_tokens": 5, "total_tokens": 59505},
                )
            return ModelReply(text="SECOND OK")
        return ModelReply(text="OK")

    def _run(
        self,
        runtime: ExperimentRuntime,
        *,
        cwd: Path,
        env: dict[str, str],
        prompt: str,
        label: str,
        format_json: bool = False,
        session: str | None = None,
        timeout: float = 45.0,
    ) -> ProcResult:
        args = [
            self.binary(),
            "run",
            "--standalone",
            "--auto",
            "-m",
            "fake/fake-model",
        ]
        if format_json:
            args += ["--format", "json"]
        if session:
            args += ["--session", session]
        args += [prompt]
        return runtime.run(args, cwd=cwd, env=env, timeout=timeout, label=label)

    @staticmethod
    def _parse_session_id(stdout: str) -> str | None:
        for line in stdout.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if ev.get("sessionID"):
                return str(ev["sessionID"])
        match = re.search(r"(ses_[A-Za-z0-9]+)", stdout)
        return match.group(1) if match else None

    def run_stage(self, runtime: ExperimentRuntime, stage: str) -> StageOutcome:
        run_dir = self.new_run_dir(runtime, stage)
        repo = build_fixture(run_dir / "repo")
        compaction = stage == "summarisation"
        state: dict[str, Any] = {}
        server = FakeModelServer(lambda req, st: self._reply(stage, req, st))
        server.state = state
        server.start()
        try:
            home, cfg_path = self._write_config(
                run_dir, server.port, [repo / "RULES.md"], compaction=compaction
            )
            env = self._env(home, cfg_path)
            cwd = repo / "sub" if stage == "subdirectory" else repo
            prompts = {
                "startup": "Reply with OK and nothing else.",
                "subdirectory": "Reply with OK and nothing else.",
                "nested": "Read docs/deep-rules.md and reply DONE.",
                "subagent": "Use a subagent to reply OK child.",
                "summarisation": "First prompt",
                "resume": "First prompt",
            }
            p1 = self._run(
                runtime,
                cwd=cwd,
                env=env,
                prompt=prompts[stage],
                label=f"opencode-{stage}",
                format_json=stage in ("summarisation", "resume"),
            )
            procs = [p1]
            commands = [p1.argv]
            start_index = 0
            if stage in ("summarisation", "resume"):
                sid = self._parse_session_id(p1.stdout)
                if sid:
                    pre = len(server.requests)
                    p2 = self._run(
                        runtime,
                        cwd=repo,
                        env=env,
                        prompt="Second prompt",
                        label=f"opencode-{stage}-2",
                        format_json=True,
                        session=sid,
                    )
                    procs.append(p2)
                    commands.append(p2.argv)
                    start_index = pre
            runtime.record_fake_requests(server)
            reqs = list(server.requests)
            non_title = [r for r in reqs if not self._is_title(r)]
            outcome = StageOutcome(
                agent=self.name,
                stage=stage,
                supported=False,
                requests=reqs[start_index:] if stage in ("resume", "summarisation") else reqs,
                exit_codes=[p.returncode for p in procs],
                commands=commands,
                request_count=len(reqs),
                stdout_tail=_tail(procs[-1].stdout),
                stderr_tail=_tail(procs[-1].stderr),
                compaction_detected=bool(state.get("compaction")),
                subagent_detected=bool(state.get("child")),
            )
            last_good = all(p.returncode == 0 for p in procs)
            if stage == "summarisation":
                comp = state.get("compaction", [])
                comp_idx = comp[-1] if comp else None
                post = [r for r in non_title if comp_idx is not None and r.index > comp_idx]
                outcome.post_compaction_request_count = len(post)
                outcome.markers = marker_presence_in_requests(post)
                outcome.supported = last_good and bool(comp) and bool(post)
                if not outcome.supported:
                    outcome.reason = (
                        "session id missing"
                        if len(procs) < 2
                        else ("compaction request not captured" if not comp else ("no post-compaction request" if not post else f"exit {outcome.exit_codes}"))
                    )
            elif stage == "resume":
                new_non_title = [r for r in server.requests[start_index:] if not self._is_title(r)]
                outcome.markers = marker_presence_in_requests(new_non_title)
                resumed_hits = [
                    r
                    for r in new_non_title
                    if "First prompt" in text_of(r.body) and "Second prompt" in text_of(r.body)
                ]
                outcome.resumed = bool(resumed_hits)
                outcome.main_request_count = len(new_non_title)
                outcome.supported = last_good and bool(new_non_title) and outcome.resumed
                if not outcome.supported:
                    outcome.reason = (
                        "session id missing"
                        if len(procs) < 2
                        else ("session did not resume (first prompt missing)" if not outcome.resumed else f"exit {outcome.exit_codes}")
                    )
            elif stage == "subagent":
                child_reqs = [r for r in non_title if r.index in set(state.get("child", []))]
                outcome.child_request_count = len(child_reqs)
                outcome.markers = marker_presence_in_requests(child_reqs)
                outcome.supported = last_good and bool(child_reqs)
                if not outcome.supported:
                    outcome.reason = "no child request captured" if not child_reqs else f"exit {outcome.exit_codes}"
            else:
                outcome.main_request_count = len(non_title)
                outcome.markers = marker_presence_in_requests(non_title)
                if stage == "nested":
                    outcome.supported = last_good and len(non_title) >= 2
                    if not outcome.supported:
                        outcome.reason = (
                            "tool loop did not produce a second model request"
                            if len(non_title) < 2
                            else f"exit {outcome.exit_codes}"
                        )
                else:
                    outcome.supported = last_good and bool(non_title)
                    if not outcome.supported:
                        outcome.reason = "no model request captured" if not non_title else f"exit {outcome.exit_codes}"
            return outcome
        finally:
            server.stop()
            shutil.rmtree(run_dir, ignore_errors=True)

    def audit_requests(
        self,
        runtime: ExperimentRuntime,
        repo: Path,
        *,
        extra_instructions: list[Path] | None = None,
        timeout: float = 45.0,
    ) -> tuple[list[CapturedRequest], list[ProcResult]]:
        run_dir = self.new_run_dir(runtime, "audit")
        server = FakeModelServer()
        server.start()
        try:
            instructions = list(extra_instructions or [])
            home, cfg_path = self._write_config(
                run_dir, server.port, instructions, compaction=False
            )
            env = self._env(home, cfg_path)
            proc = self._run(
                runtime,
                cwd=repo,
                env=env,
                prompt="Reply with OK and nothing else.",
                label="opencode-audit",
                timeout=timeout,
            )
            runtime.record_fake_requests(server)
            reqs = list(server.requests)
            return reqs, [proc]
        finally:
            server.stop()
            shutil.rmtree(run_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Gemini CLI
# ---------------------------------------------------------------------------


class GeminiAdapter(BaseAdapter):
    name = "gemini"
    version_env = "RULEREACH_GEMINI"
    runtime_rel = "gems/node_modules/.bin/gemini"
    fallback_bin = "gemini"

    def extra_path_entries(self) -> list[str]:
        node_bin = os.environ.get("RULEREACH_NODE_BIN")
        if node_bin:
            return [node_bin]
        candidate = RUNTIME_DIR / "tools/node/bin"
        if candidate.exists():
            return [str(candidate)]
        return []

    def _write_home(self, run_dir: Path, *, compaction: bool) -> Path:
        home = run_dir / "home"
        gemini_dir = home / ".gemini"
        gemini_dir.mkdir(parents=True, exist_ok=True)
        settings: dict[str, Any] = {
            "security": {
                "auth": {"selectedType": "gemini-api-key"},
                "folderTrust": {"enabled": False},
            },
            "privacy": {"usageStatisticsEnabled": False},
            "telemetry": {"enabled": False},
            "general": {
                "enableAutoUpdate": False,
                "enableAutoUpdateNotification": False,
            },
        }
        if compaction:
            settings["model"] = {"compressionThreshold": 0.0001}
        (gemini_dir / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
        return home

    def _env(self, home: Path, port: int, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = minimal_env(
            home,
            self.env_path(),
            {
                "GEMINI_CLI_HOME": str(home),
                "GEMINI_API_KEY": "dummy",
                "GOOGLE_GEMINI_BASE_URL": f"http://127.0.0.1:{port}",
                "GEMINI_CLI_TRUST_WORKSPACE": "true",
            },
        )
        if extra:
            env.update(extra)
        return env

    @staticmethod
    def _is_summarizer(req: CapturedRequest) -> bool:
        return GEMINI_SUMMARY_MARKER in text_of(req.body)

    @staticmethod
    def _is_verifier(req: CapturedRequest) -> bool:
        return GEMINI_VERIFY_MARKER in text_of(req.body)

    @staticmethod
    def _direct_texts(req: CapturedRequest) -> list[str]:
        body = req.body if isinstance(req.body, dict) else {}
        out: list[str] = []
        for content in body.get("contents", []):
            for part in content.get("parts", []):
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    out.append(part["text"])
        return out

    def _is_child(self, req: CapturedRequest) -> bool:
        return any(t.strip() == "Reply OK child" for t in self._direct_texts(req))

    def _reply(self, stage: str, req: CapturedRequest, state: dict[str, Any]) -> ModelReply:
        if stage == "nested":
            state["n"] = state.get("n", 0) + 1
            if state["n"] == 1:
                return ModelReply(
                    tool_calls=[
                        ToolCall(
                            name="run_shell_command",
                            arguments={
                                "command": "cat docs/deep-rules.md",
                                "description": "read nested rules",
                            },
                        )
                    ]
                )
            return ModelReply(text="DONE")
        if stage == "subagent":
            state["n"] = state.get("n", 0) + 1
            if state["n"] == 1:
                return ModelReply(
                    tool_calls=[
                        ToolCall(
                            name="invoke_agent",
                            arguments={
                                "agent_name": "generalist",
                                "prompt": "Reply OK child",
                            },
                        )
                    ]
                )
            if self._is_child(req):
                state.setdefault("child", []).append(req.index)
                return ModelReply(
                    tool_calls=[
                        ToolCall(
                            name="complete_task",
                            arguments={"result": {"response": "CHILD OK"}},
                        )
                    ]
                )
            return ModelReply(text="PARENT DONE")
        if stage == "summarisation":
            if self._is_summarizer(req) or self._is_verifier(req):
                state.setdefault("compaction", []).append(req.index)
                return ModelReply(
                    text="<state_snapshot>SUMMARY WITHOUT MARKERS</state_snapshot>",
                    usage={"input_tokens": 20, "output_tokens": 10, "total_tokens": 30},
                )
            state["main"] = state.get("main", 0) + 1
            if state["main"] == 1:
                return ModelReply(
                    text="FIRST OK",
                    usage={"input_tokens": 2000, "output_tokens": 10, "total_tokens": 2010},
                )
            return ModelReply(text="SECOND OK")
        return ModelReply(text="OK")

    def _run(
        self,
        runtime: ExperimentRuntime,
        *,
        cwd: Path,
        env: dict[str, str],
        args: list[str],
        label: str,
        timeout: float = 60.0,
    ) -> ProcResult:
        argv = [
            self.binary(),
            "-m",
            "fake-model",
            "--yolo",
            "--skip-trust",
            "-o",
            "text",
        ] + args
        return runtime.run(argv, cwd=cwd, env=env, timeout=timeout, label=label)

    def run_stage(self, runtime: ExperimentRuntime, stage: str) -> StageOutcome:
        run_dir = self.new_run_dir(runtime, stage)
        repo = build_fixture(run_dir / "repo")
        compaction = stage == "summarisation"
        state: dict[str, Any] = {}
        server = FakeModelServer(lambda req, st: self._reply(stage, req, st))
        server.state = state
        server.start()
        try:
            home = self._write_home(run_dir, compaction=compaction)
            env = self._env(home, server.port)
            cwd = repo / "sub" if stage == "subdirectory" else repo
            prompts = {
                "startup": "Reply with OK and nothing else.",
                "subdirectory": "Reply with OK and nothing else.",
                "nested": "Read docs/deep-rules.md and reply DONE.",
                "subagent": "Use a subagent to reply OK child.",
                "summarisation": "First prompt " + ("alpha beta gamma delta " * 200),
                "resume": "First prompt",
            }
            p1 = self._run(
                runtime,
                cwd=cwd,
                env=env,
                args=["-p", prompts[stage]],
                label=f"gemini-{stage}",
            )
            procs = [p1]
            commands = [p1.argv]
            start_index = 0
            if stage in ("summarisation", "resume"):
                pre = len(server.requests)
                p2 = self._run(
                    runtime,
                    cwd=repo,
                    env=env,
                    args=["-r", "latest", "-p", "Second prompt"],
                    label=f"gemini-{stage}-2",
                )
                procs.append(p2)
                commands.append(p2.argv)
                start_index = pre
            runtime.record_fake_requests(server)
            reqs = list(server.requests)
            outcome = StageOutcome(
                agent=self.name,
                stage=stage,
                supported=False,
                requests=reqs[start_index:] if stage in ("summarisation", "resume") else reqs,
                exit_codes=[p.returncode for p in procs],
                commands=commands,
                request_count=len(reqs),
                stdout_tail=_tail(procs[-1].stdout),
                stderr_tail=_tail(procs[-1].stderr),
                compaction_detected=bool(state.get("compaction")),
                subagent_detected=bool(state.get("child")),
            )
            last_good = all(p.returncode == 0 for p in procs)
            if stage == "summarisation":
                comp = state.get("compaction", [])
                comp_idx = comp[-1] if comp else None
                post = [r for r in reqs if comp_idx is not None and r.index > comp_idx]
                outcome.post_compaction_request_count = len(post)
                outcome.markers = marker_presence_in_requests(post)
                outcome.supported = last_good and bool(comp) and bool(post)
                if not outcome.supported:
                    outcome.reason = (
                        "compaction request not captured"
                        if not comp
                        else ("no post-compaction request" if not post else f"exit {outcome.exit_codes}")
                    )
            elif stage == "resume":
                new_reqs = reqs[start_index:]
                outcome.markers = marker_presence_in_requests(new_reqs)
                resumed_hits = [
                    r
                    for r in new_reqs
                    if "First prompt" in text_of(r.body) and "Second prompt" in text_of(r.body)
                ]
                outcome.resumed = bool(resumed_hits)
                outcome.main_request_count = len(new_reqs)
                outcome.supported = last_good and bool(new_reqs) and outcome.resumed
                if not outcome.supported:
                    outcome.reason = (
                        "session did not resume (first prompt missing)"
                        if not outcome.resumed
                        else f"exit {outcome.exit_codes}"
                    )
            elif stage == "subagent":
                child_reqs = [r for r in reqs if r.index in set(state.get("child", []))]
                outcome.child_request_count = len(child_reqs)
                outcome.markers = marker_presence_in_requests(child_reqs)
                outcome.supported = last_good and bool(child_reqs)
                if not outcome.supported:
                    outcome.reason = "no child request captured" if not child_reqs else f"exit {outcome.exit_codes}"
            else:
                outcome.main_request_count = len(reqs)
                outcome.markers = marker_presence_in_requests(reqs)
                if stage == "nested":
                    outcome.supported = last_good and len(reqs) >= 2
                    if not outcome.supported:
                        outcome.reason = (
                            "tool loop did not produce a second model request"
                            if len(reqs) < 2
                            else f"exit {outcome.exit_codes}"
                        )
                else:
                    outcome.supported = last_good and bool(reqs)
                    if not outcome.supported:
                        outcome.reason = "no model request captured" if not reqs else f"exit {outcome.exit_codes}"
            return outcome
        finally:
            server.stop()
            shutil.rmtree(run_dir, ignore_errors=True)

    def audit_requests(
        self,
        runtime: ExperimentRuntime,
        repo: Path,
        *,
        extra_instructions: list[Path] | None = None,
        timeout: float = 60.0,
    ) -> tuple[list[CapturedRequest], list[ProcResult]]:
        run_dir = self.new_run_dir(runtime, "audit")
        server = FakeModelServer()
        server.start()
        try:
            home = self._write_home(run_dir, compaction=False)
            env = self._env(home, server.port)
            proc = self._run(
                runtime,
                cwd=repo,
                env=env,
                args=["-p", "Reply with OK and nothing else."],
                label="gemini-audit",
                timeout=timeout,
            )
            runtime.record_fake_requests(server)
            return list(server.requests), [proc]
        finally:
            server.stop()
            shutil.rmtree(run_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Goose
# ---------------------------------------------------------------------------


class GooseAdapter(BaseAdapter):
    name = "goose"
    version_env = "RULEREACH_GOOSE"
    runtime_rel = "tools/goose/goose"
    fallback_bin = "goose"

    @staticmethod
    def _syshead(req: CapturedRequest) -> str:
        body = req.body if isinstance(req.body, dict) else {}
        msgs = body.get("messages", [])
        return str(msgs[0].get("content", "")) if msgs else ""

    def _is_title(self, req: CapturedRequest) -> bool:
        return GOOSE_TITLE_MARKER in self._syshead(req)[:300]

    def _is_child(self, req: CapturedRequest) -> bool:
        return GOOSE_CHILD_MARKER in self._syshead(req)[:300]

    def _is_compaction(self, req: CapturedRequest) -> bool:
        return GOOSE_COMPACTION_MARKER in text_of(req.body)

    def _env(self, home: Path, port: int, extra: dict[str, str] | None = None) -> dict[str, str]:
        base = minimal_env(
            home,
            self.env_path(),
            {
                "GOOSE_PROVIDER": "openai",
                "GOOSE_MODEL": "fake-model",
                "OPENAI_HOST": f"http://127.0.0.1:{port}",
                "OPENAI_BASE_PATH": "v1/chat/completions",
                "OPENAI_API_KEY": "dummy",
                "GOOSE_DISABLE_KEYRING": "1",
                "GOOSE_TELEMETRY_OFF": "1",
                "GOOSE_MODE": "auto",
                "GOOSE_DISABLE_SESSION_NAMING": "1",
            },
        )
        if extra:
            base.update(extra)
        return base

    def _reply(self, stage: str, req: CapturedRequest, state: dict[str, Any]) -> ModelReply:
        if self._is_title(req):
            return ModelReply(text="Title")
        if stage == "nested":
            state["n"] = state.get("n", 0) + 1
            if state["n"] == 1:
                return ModelReply(
                    tool_calls=[
                        ToolCall(
                            name="shell",
                            arguments={"command": "cat docs/deep-rules.md"},
                            call_id="call_read",
                        )
                    ]
                )
            return ModelReply(text="DONE")
        if stage == "subagent":
            if self._is_child(req):
                state.setdefault("child", []).append(req.index)
                return ModelReply(
                    tool_calls=[
                        ToolCall(
                            name="final_output",
                            arguments={"summary": "CHILD OK"},
                            call_id="call_final",
                        )
                    ]
                )
            if not state.get("spawned"):
                state["spawned"] = True
                return ModelReply(
                    tool_calls=[
                        ToolCall(
                            name="delegate",
                            arguments={"instructions": "Reply OK child"},
                            call_id="call_del",
                        )
                    ]
                )
            return ModelReply(text="PARENT DONE")
        if stage == "summarisation":
            if self._is_compaction(req):
                state.setdefault("compaction", []).append(req.index)
                return ModelReply(text="SUMMARY WITHOUT MARKERS")
            state["main"] = state.get("main", 0) + 1
            if state["main"] == 1:
                return ModelReply(
                    text="FIRST OK",
                    usage={"input_tokens": 900, "output_tokens": 5, "total_tokens": 905},
                )
            return ModelReply(text="SECOND OK")
        return ModelReply(text="OK")

    def _run(
        self,
        runtime: ExperimentRuntime,
        *,
        cwd: Path,
        env: dict[str, str],
        args: list[str],
        label: str,
        timeout: float = 45.0,
    ) -> ProcResult:
        argv = [
            self.binary(),
            "run",
            "--no-profile",
            "--with-builtin",
            "developer,summon",
            "-q",
        ] + args
        return runtime.run(argv, cwd=cwd, env=env, timeout=timeout, label=label)

    def run_stage(self, runtime: ExperimentRuntime, stage: str) -> StageOutcome:
        run_dir = self.new_run_dir(runtime, stage)
        repo = build_fixture(run_dir / "repo")
        compaction = stage == "summarisation"
        state: dict[str, Any] = {}
        server = FakeModelServer(lambda req, st: self._reply(stage, req, st))
        server.state = state
        server.start()
        try:
            home = run_dir / "home"
            home.mkdir(parents=True, exist_ok=True)
            extra_env = (
                {"GOOSE_CONTEXT_LIMIT": "1000", "GOOSE_AUTO_COMPACT_THRESHOLD": "0.5"}
                if compaction
                else None
            )
            env = self._env(home, server.port, extra_env)
            cwd = repo / "sub" if stage == "subdirectory" else repo
            prompts = {
                "startup": "Reply with OK and nothing else.",
                "subdirectory": "Reply with OK and nothing else.",
                "nested": "Read docs/deep-rules.md and reply DONE.",
                "subagent": "Use a subagent to reply OK child.",
                "summarisation": "First prompt",
                "resume": "First prompt",
            }
            session_name = f"rr{uuid.uuid4().hex[:10]}"
            if stage in ("summarisation", "resume"):
                args1 = ["-n", session_name, "-t", prompts[stage]]
            else:
                args1 = ["--no-session", "-t", prompts[stage]]
            p1 = self._run(
                runtime, cwd=cwd, env=env, args=args1, label=f"goose-{stage}"
            )
            procs = [p1]
            commands = [p1.argv]
            start_index = 0
            if stage in ("summarisation", "resume"):
                pre = len(server.requests)
                p2 = self._run(
                    runtime,
                    cwd=repo,
                    env=env,
                    args=["--resume", "-n", session_name, "-t", "Second prompt"],
                    label=f"goose-{stage}-2",
                )
                procs.append(p2)
                commands.append(p2.argv)
                start_index = pre
            runtime.record_fake_requests(server)
            reqs = list(server.requests)
            non_title = [r for r in reqs if not self._is_title(r)]
            outcome = StageOutcome(
                agent=self.name,
                stage=stage,
                supported=False,
                requests=reqs[start_index:] if stage in ("summarisation", "resume") else reqs,
                exit_codes=[p.returncode for p in procs],
                commands=commands,
                request_count=len(reqs),
                stdout_tail=_tail(procs[-1].stdout),
                stderr_tail=_tail(procs[-1].stderr),
                compaction_detected=bool(state.get("compaction")),
                subagent_detected=bool(state.get("child")),
            )
            last_good = all(p.returncode == 0 for p in procs)
            if stage == "summarisation":
                comp = state.get("compaction", [])
                comp_idx = comp[-1] if comp else None
                post = [r for r in non_title if comp_idx is not None and r.index > comp_idx]
                outcome.post_compaction_request_count = len(post)
                outcome.markers = marker_presence_in_requests(post)
                outcome.supported = last_good and bool(comp) and bool(post)
                if not outcome.supported:
                    outcome.reason = (
                        "compaction request not captured"
                        if not comp
                        else ("no post-compaction request" if not post else f"exit {outcome.exit_codes}")
                    )
            elif stage == "resume":
                new_non_title = [r for r in server.requests[start_index:] if not self._is_title(r)]
                outcome.markers = marker_presence_in_requests(new_non_title)
                resumed_hits = [
                    r
                    for r in new_non_title
                    if "First prompt" in text_of(r.body) and "Second prompt" in text_of(r.body)
                ]
                outcome.resumed = bool(resumed_hits)
                outcome.main_request_count = len(new_non_title)
                outcome.supported = last_good and bool(new_non_title) and outcome.resumed
                if not outcome.supported:
                    outcome.reason = (
                        "session did not resume (first prompt missing)"
                        if not outcome.resumed
                        else f"exit {outcome.exit_codes}"
                    )
            elif stage == "subagent":
                child_reqs = [r for r in non_title if r.index in set(state.get("child", []))]
                outcome.child_request_count = len(child_reqs)
                outcome.markers = marker_presence_in_requests(child_reqs)
                outcome.supported = last_good and bool(child_reqs)
                if not outcome.supported:
                    outcome.reason = "no child request captured" if not child_reqs else f"exit {outcome.exit_codes}"
            else:
                outcome.main_request_count = len(non_title)
                outcome.markers = marker_presence_in_requests(non_title)
                if stage == "nested":
                    outcome.supported = last_good and len(non_title) >= 2
                    if not outcome.supported:
                        outcome.reason = (
                            "tool loop did not produce a second model request"
                            if len(non_title) < 2
                            else f"exit {outcome.exit_codes}"
                        )
                else:
                    outcome.supported = last_good and bool(non_title)
                    if not outcome.supported:
                        outcome.reason = "no model request captured" if not non_title else f"exit {outcome.exit_codes}"
            return outcome
        finally:
            server.stop()
            shutil.rmtree(run_dir, ignore_errors=True)

    def audit_requests(
        self,
        runtime: ExperimentRuntime,
        repo: Path,
        *,
        extra_instructions: list[Path] | None = None,
        timeout: float = 45.0,
    ) -> tuple[list[CapturedRequest], list[ProcResult]]:
        run_dir = self.new_run_dir(runtime, "audit")
        server = FakeModelServer()
        server.start()
        try:
            home = run_dir / "home"
            home.mkdir(parents=True, exist_ok=True)
            env = self._env(home, server.port)
            proc = self._run(
                runtime,
                cwd=repo,
                env=env,
                args=["--no-session", "-t", "Reply with OK and nothing else."],
                label="goose-audit",
                timeout=timeout,
            )
            runtime.record_fake_requests(server)
            reqs = [r for r in server.requests if not self._is_title(r)]
            return reqs, [proc]
        finally:
            server.stop()
            shutil.rmtree(run_dir, ignore_errors=True)


def build_adapters() -> dict[str, BaseAdapter]:
    return {
        "codex": CodexAdapter(),
        "opencode": OpenCodeAdapter(),
        "gemini": GeminiAdapter(),
        "goose": GooseAdapter(),
    }
