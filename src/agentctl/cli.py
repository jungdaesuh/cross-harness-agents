#!/usr/bin/env python3
"""agentctl: run one headless coding-agent CLI (Codex, Grok, OpenCode, Claude Code,
Antigravity) as a leaf worker.

Each run gets a detached window in tmux session ``$AGENTCTL_TMUX_SESSION`` (default
``agents``) that renders the live event stream for a human, and one run directory under
``$AGENTCTL_RUNS_DIR`` (default ``$XDG_STATE_HOME/agentctl/runs`` or
``~/.local/state/agentctl/runs``) that records the raw stream, the final message,
usage and the outcome. A finished run's window stays open (remain-on-exit) until the
caller's ``wait``, which closes the windows of the finished runs it reports, or
``close``. The core owns the run lifecycle, tmux, rendering and status; each harness
adapter owns only that CLI's flags, environment, event format, final-message extraction
and outcome rules. The ``exit`` file is written last and is the only completion signal.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import errno
import fcntl
import functools
import hashlib
import importlib.resources
import json
import math
import os
import re
import selectors
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib.resources.abc import Traversable
from pathlib import Path
from types import FrameType
from typing import BinaryIO, Literal, Protocol, TextIO

VERSION = "1.6.0"

# Fixed core constants (infrastructure is externalized via env; behavior is not).
STALL_AFTER_S = 600.0
DEFAULT_TIMEOUT_S = 3600.0
POLL_S = 1.0
GRACE_S = 10.0
LAUNCH_TIMEOUT_S = 20.0
RECENT_WINDOW_S = 24 * 3600.0
# A resume re-sends the session's whole history as input on every turn. Above this many
# input tokens on the session's last recorded turn, `start --resume` warns on stderr.
RESUME_INPUT_WARN = 1_000_000
PREVIEW_LINES = 3
PREVIEW_CHARS = 160
# Wall-clock limit of each zero-cost check a start runs before launching (auth, listings).
CHECK_TIMEOUT_S = 60.0

# Run-directory layout (SSOT for every file name the core reads or writes).
SPEC_FILE = "spec.json"
PROMPT_FILE = "prompt.txt"
SCHEMA_FILE = "schema.json"
EVENTS_FILE = "events.jsonl"
STDERR_FILE = "stderr.log"
FINAL_FILE = "final.md"
RESULT_FILE = "result.json"
EXIT_FILE = "exit"
PID_FILE = "pid"
EXEC_PID_FILE = "exec.pid"
STOP_FILE = "stop-requested"
ENV_FIFO = "env.fifo"
TMP_DIR = "tmp"
# Leave room for `/claude-socks-<16 hex>.sock` and a terminating NUL on Linux.
CLAUDE_TMPDIR_MAX_BYTES = 72

# Always-writable temp roots that harness sandboxes treat as writable.
SYSTEM_TEMP_ROOTS = (Path("/tmp"), Path("/var/tmp"), Path("/dev/shm"))
UNIT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
TMUX_RUN_OPTION = "@agentctl_run"

type Json = None | bool | int | float | str | list[Json] | dict[str, Json]
type Mode = Literal["read-only", "write"]
type EventKind = Literal[
    "session",
    "message",
    "thinking",
    "command_start",
    "command_end",
    "tool_start",
    "tool_end",
    "note",
    "error",
    "usage",
    "done",
]
type Outcome = Literal["ok", "failed", "cancelled", "incomplete"]
type FinalState = Literal[
    "ok", "failed", "cancelled", "incomplete", "timeout", "stopped"
]
type ViewState = Literal[
    "running",
    "ok",
    "failed",
    "cancelled",
    "incomplete",
    "timeout",
    "stopped",
    "died",
]

MODES: tuple[Mode, ...] = ("read-only", "write")

# Task classes a start may name with --task instead of a model and effort, easiest first: the
# five standard complexity tiers (mechanical to hard), "hardest" for the single
# hardest unit, and two lane purposes, "smoke" (a connectivity check) and "review" (a second
# opinion).
TASK_CLASSES: Mapping[str, str] = {
    "smoke": "connectivity check: a fixed reply, no repository work",
    "mechanical": "short read-only pass over named inputs: extraction, classification, "
    "inventory, path checks",
    "literal": "multistep literal work: run checks and report them, apply a spelled-out "
    "edit, audit against explicit rules",
    "routine": "well-specified judgment over small named inputs",
    "standard": "non-trivial investigation of one subsystem, or a risky single-file change",
    "hard": "cross-module analysis, subtle numerics or concurrency, multi-file change",
    "hardest": "the single hardest unit: an unresolved scientific, cross-system or disputed "
    "question, a theorem-grade problem, or hard work that Sol 6.2 at xhigh fell short on",
    "review": "independent second-opinion review of a diff, plan or document",
}


@dataclass(frozen=True, slots=True)
class Setting:
    model: str
    effort: str

    def __str__(self) -> str:
        return f"{self.model}/{self.effort}"


@dataclass(frozen=True, slots=True)
class Route:
    """A task class's setting on one harness and the next setting up, taken once after a
    result fails its check or from the start when a miss would be costly; ``step_up``
    None means no higher setting is routed here (escalate in the calling harness)."""

    first: Setting
    step_up: Setting | None


# Harnesses that require ``--task CLASS`` on every start unless overridden explicitly;
# OpenCode and Grok take explicit ``--model`` and ``--effort`` or user-configured routes in
# ``~/.config/agentctl/routes.json``.
REQUIRED_TASK_HARNESSES: frozenset[str] = frozenset({"codex", "claude", "agy"})

# Routes per harness, chosen 2026-11-28 from published and local evidence
# (references/adapters.md, "Codex task routes"). Every model the harness offers is a
# candidate; each class takes the setting with the best measured result for its cost, and
# no model is refused. Other harnesses take --model and --effort or custom routes.json.
TASK_ROUTES: Mapping[str, Mapping[str, Route]] = {
    "codex": {
        "smoke": Route(Setting("gpt-6-luna", "low"), None),
        "mechanical": Route(Setting("gpt-6-luna", "high"), Setting("gpt-6.1-terra", "low")),
        "literal": Route(Setting("gpt-6.1-terra", "medium"), Setting("gpt-6.2-sol", "medium")),
        "routine": Route(Setting("gpt-6.2-sol", "low"), Setting("gpt-6.2-sol", "medium")),
        "standard": Route(Setting("gpt-6.2-sol", "medium"), Setting("gpt-6.2-sol", "high")),
        "hard": Route(Setting("gpt-6.2-sol", "high"), Setting("gpt-6.2-sol", "xhigh")),
        "hardest": Route(Setting("gpt-6.2-astra", "high"), Setting("gpt-6.2-astra", "xhigh")),
        "review": Route(Setting("gpt-6.2-sol", "high"), Setting("gpt-6.1-sol", "max")),
    },
    # The Claude worker tiers: Haiku for short mechanical passes, Sonnet
    # for literal work, Opus at rising effort for judgment, and Fable 5.2, the strongest Claude
    # model, for the hardest tier only because it draws on a separate higher-cost pool.
    "claude": {
        "smoke": Route(Setting("haiku", "low"), None),
        "mechanical": Route(Setting("haiku", "medium"), Setting("haiku", "high")),
        "literal": Route(Setting("sonnet", "medium"), Setting("opus", "low")),
        "routine": Route(Setting("opus", "low"), Setting("opus", "medium")),
        "standard": Route(Setting("opus", "medium"), Setting("opus", "high")),
        "hard": Route(Setting("opus", "high"), Setting("opus", "xhigh")),
        "hardest": Route(Setting("fable", "high"), Setting("fable", "max")),
        "review": Route(Setting("opus", "high"), Setting("opus", "xhigh")),
    },
    # Gemini 4: Hydrogen, Google's fast model at half Neon's token price, for mechanical and
    # literal work; Neon, the strongest, at rising effort for judgment. Carbon scores like Neon at
    # high in over twice the time at a higher price, so no route uses it.
    "agy": {
        "smoke": Route(Setting("gemini-4-hydrogen", "low"), None),
        "mechanical": Route(Setting("gemini-4-hydrogen", "low"), Setting("gemini-4-hydrogen", "medium")),
        "literal": Route(Setting("gemini-4-hydrogen", "medium"), Setting("gemini-4-hydrogen", "high")),
        "routine": Route(Setting("gemini-4-neon", "low"), Setting("gemini-4-neon", "medium")),
        "standard": Route(Setting("gemini-4-neon", "medium"), Setting("gemini-4-neon", "high")),
        "hard": Route(Setting("gemini-4-neon", "high"), Setting("gemini-4-neon", "xhigh")),
        "hardest": Route(Setting("gemini-4-neon", "xhigh"), None),
        "review": Route(Setting("gemini-4-neon", "high"), Setting("gemini-4-neon", "xhigh")),
    },
}


class AgentctlError(Exception):
    """A refusal or failure the caller must see; the CLI prints it and exits 2."""


# --------------------------------------------------------------------------- model


@dataclass(frozen=True, slots=True)
class Usage:
    """Token usage. ``input`` counts every prompt token (cached ones included);
    ``cached_input`` is the part served from the provider cache."""

    input: int = 0
    cached_input: int = 0
    output: int = 0
    reasoning: int = 0
    cost_usd: float | None = None

    def __add__(self, other: Usage) -> Usage:
        cost = (
            None
            if self.cost_usd is None and other.cost_usd is None
            else (self.cost_usd or 0.0) + (other.cost_usd or 0.0)
        )
        return Usage(
            self.input + other.input,
            self.cached_input + other.cached_input,
            self.output + other.output,
            self.reasoning + other.reasoning,
            cost,
        )


@dataclass(frozen=True, slots=True)
class Event:
    """One normalized harness event. ``partial`` marks a streaming delta (Grok) that
    continues the previous event of the same kind rather than standing alone. A
    ``done`` event carries the harness stop reason in ``text``; when it carries usage,
    that usage is the authoritative run total. ``call`` is the harness's id of the tool
    call a start or end event belongs to, where an adapter needs to pair them."""

    kind: EventKind
    text: str | None = None
    name: str | None = None
    exit_code: int | None = None
    session_id: str | None = None
    usage: Usage | None = None
    partial: bool = False
    call: str | None = None


@dataclass(frozen=True, slots=True)
class RunRequest:
    harness: str
    model: str
    effort: str
    mode: Mode
    unit: str
    cwd: Path
    prompt: str
    schema: str | None = None
    timeout_s: float | None = DEFAULT_TIMEOUT_S
    resume: str | None = None
    allow_unconfined_write: bool = False
    allow_training_data: bool = False
    task: str | None = None
    task_step_up: bool = False
    route_overrides: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RunSpec:
    """Everything an adapter may use to build a run; persisted as spec.json."""

    harness: str
    model: str
    effort: str
    mode: Mode
    unit: str
    cwd: Path
    run_dir: Path
    run_uuid: str
    binary: str
    created_at: str
    schema: str | None = None
    timeout_s: float | None = None
    resume: str | None = None
    allow_unconfined_write: bool = False
    allow_training_data: bool = False
    resume_prior_input: int | None = None
    short_tmpdir: Path | None = None
    # The task class whose route chose model and effort (None: the caller named both),
    # whether its step-up setting was used, and which of the two the caller overrode.
    task: str | None = None
    task_step_up: bool = False
    route_overrides: tuple[str, ...] = ()

    @property
    def tmpdir(self) -> Path:
        """The exact TMPDIR used for child startup and process ownership."""
        return self.short_tmpdir or self.run_dir / TMP_DIR

    @property
    def prompt_path(self) -> Path:
        return self.run_dir / PROMPT_FILE

    @property
    def schema_path(self) -> Path | None:
        return self.run_dir / SCHEMA_FILE if self.schema is not None else None

    @property
    def runs_root(self) -> Path:
        """The runs directory: every run directory is a direct child of it."""
        return self.run_dir.parent


class Adapter(Protocol):
    """Harness knowledge. Instances are stateless and shared; per-run state lives in
    the RunSpec and the event list."""

    @property
    def name(self) -> str: ...
    @property
    def efforts(self) -> frozenset[str]: ...
    @property
    def supports_schema(self) -> bool: ...
    @property
    def write_confinement_gap(self) -> str | None:
        """None: the harness confines shell writes to the workspace in write mode.
        Otherwise the verified reason it cannot (write runs then need an explicit opt-in)."""

    def stdin_path(self, spec: RunSpec) -> Path:
        """The child's stdin: the prompt file, another per-run file ``prepare`` wrote, or
        /dev/null. Always a regular file or /dev/null, so stdin reaches EOF."""
        ...

    def resolve_binary(self) -> str: ...
    def preflight(self, request: RunRequest, binary: str) -> None: ...
    def prepare(self, spec: RunSpec) -> None: ...
    def verify_run(self, spec: RunSpec, env: Mapping[str, str]) -> None:
        """Zero-cost checks that need the run's own files and its exact child environment
        ``env``; raise AgentctlError to refuse the start. Called after ``prepare`` and
        before spec.json exists; the core removes a refused run directory."""
        ...

    def build_argv(self, spec: RunSpec) -> list[str]: ...
    def env_overrides(self, spec: RunSpec) -> Mapping[str, str | None]: ...
    def inherited_env(self, spec: RunSpec) -> frozenset[str]:
        """Caller variables the harness needs beyond ``BASE_CHILD_ENV`` (credentials,
        config homes). Only names; values travel through the FIFO, never to disk."""
        ...

    def veto(
        self, spec: RunSpec, events: Sequence[Event], record: dict[str, Json]
    ) -> str | None:
        """Why the run must end now, judged from one decoded stdout record and the run's
        events so far (that record's included), else None. The supervisor then ends the
        harness group and records the run as ``failed``."""
        ...

    def parse_record(self, record: dict[str, Json]) -> list[Event]: ...
    def final_message(self, spec: RunSpec, events: Sequence[Event]) -> str | None: ...
    def outcome(
        self, spec: RunSpec, events: Sequence[Event], exit_code: int | None
    ) -> Outcome: ...


# ------------------------------------------------------------------ JSON accessors


def jget(obj: Json, *path: str) -> Json:
    cur = obj
    for key in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
    return cur


def jstr(value: Json) -> str | None:
    return value if isinstance(value, str) else None


def jint(value: Json) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def jnum(value: Json) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def jlist(value: Json) -> list[Json]:
    return value if isinstance(value, list) else []


def first_lines(
    text: str | None, lines: int = PREVIEW_LINES, chars: int = PREVIEW_CHARS
) -> str:
    kept = [ln for ln in (text or "").splitlines() if ln.strip()][:lines]
    return " | ".join(ln if len(ln) <= chars else ln[:chars] + "…" for ln in kept)


# A JSON `\uD800`-`\uDFFF` escape (half of a UTF-16 pair split by a JavaScript harness)
# decodes to a lone surrogate, which no UTF-8 sink (terminal, final.md) can encode.
SURROGATE_ESCAPE_RE = re.compile(r"\\u[dD][89a-fA-F]")
LONE_SURROGATE_RE = re.compile("[\ud800-\udfff]")


def without_lone_surrogates(value: Json) -> Json:
    """``value`` with every lone surrogate replaced by U+FFFD."""
    if isinstance(value, str):
        return LONE_SURROGATE_RE.sub("\ufffd", value)
    if isinstance(value, list):
        return [without_lone_surrogates(v) for v in value]
    if isinstance(value, dict):
        return object_without_lone_surrogates(value)
    return value


def object_without_lone_surrogates(record: dict[str, Json]) -> dict[str, Json]:
    return {
        LONE_SURROGATE_RE.sub("\ufffd", k): without_lone_surrogates(v)
        for k, v in record.items()
    }


def stdout_record(line: str) -> dict[str, Json] | str | None:
    """One stdout line decoded: its JSON object (always UTF-8 encodable: lone surrogates
    become U+FFFD), the note text for a line that is not a JSON object, or None if blank."""
    stripped = line.strip()
    if not stripped:
        return None
    try:
        record: Json = json.loads(stripped)
    except json.JSONDecodeError:
        return f"non-JSON stdout: {first_lines(stripped, 1)}"
    if not isinstance(record, dict):
        return f"non-object JSON stdout: {first_lines(stripped, 1)}"
    if SURROGATE_ESCAPE_RE.search(stripped):
        return object_without_lone_surrogates(record)
    return record


def record_events(
    adapter: Adapter, decoded: dict[str, Json] | str | None
) -> list[Event]:
    """The events of one ``stdout_record`` result: a non-JSON line becomes a note."""
    if decoded is None:
        return []
    if isinstance(decoded, str):
        return [Event("note", text=decoded)]
    return adapter.parse_record(decoded)


def parse_stdout_line(adapter: Adapter, line: str) -> list[Event]:
    return record_events(adapter, stdout_record(line))


def total_usage(events: Sequence[Event]) -> Usage:
    total = Usage()
    for event in events:
        if event.usage is not None:
            total = event.usage if event.kind == "done" else total + event.usage
    return total


def session_of(events: Sequence[Event]) -> str | None:
    return next(
        (e.session_id for e in events if e.kind == "session" and e.session_id), None
    )


TOOL_KINDS: frozenset[EventKind] = frozenset(
    {"command_start", "command_end", "tool_start", "tool_end"}
)


def closing_message(
    events: Sequence[Event], *, preserve_before_tools: bool = False
) -> str | None:
    """Assistant text after the last tool, or all segments when preserve_before_tools.
    Consecutive deltas concatenate; tools separate retained segments by a blank line.
    The default preserves clients whose earlier text is only progress commentary."""
    pieces: list[str] = []
    continuing = False
    for event in events:
        if event.kind in TOOL_KINDS:
            if not preserve_before_tools:
                pieces = []
            continuing = False
        elif event.kind == "message" and event.text is not None:
            if event.partial and continuing:
                pieces[-1] += event.text
            else:
                pieces.append(event.text)
            continuing = event.partial
    text = "\n\n".join(p for p in pieces if p.strip()).strip()
    return text or None


def last_done(events: Sequence[Event]) -> Event | None:
    return next((e for e in reversed(events) if e.kind == "done"), None)


def has_error(events: Sequence[Event]) -> bool:
    return any(e.kind == "error" for e in events)


# ``Event.name`` of a message that carries the harness's own structured output (the JSON
# text of the object a ``--schema`` run returned), as opposed to model text.
STRUCTURED_OUTPUT = "structured_output"
# ``Event.name`` of a tool_end for an action the harness's permission layer refused.
DENIED = "denied"
# ``Event.name`` of a note reporting that one hook ran; its text starts "<hook event> ".
HOOK_RESPONSE = "hook_response"


def structured_output(events: Sequence[Event]) -> str | None:
    return next(
        (
            e.text
            for e in reversed(events)
            if e.kind == "message" and e.name == STRUCTURED_OUTPUT
        ),
        None,
    )


def has_denial(events: Sequence[Event]) -> bool:
    return any(e.kind == "tool_end" and e.name == DENIED for e in events)


# ------------------------------------------------------------------------- Codex


class CodexAdapter:
    """codex-cli 0.158.0 (re-verified 2026-09-29 by a live leaf run: rollout shows
    delegation disabled, no MCP or web tools, only exec calls). Leaf = profile ``-p leaf`` + its required values repeated
    as ``-c`` (a trusted project's .codex/config.toml outranks a profile, not ``-c``) +
    ``--disable multi_agent_v2`` + ``--ignore-rules``; read-only = ``-s read-only``
    (kernel-enforced only with --ignore-rules); write = ``-s workspace-write`` with /tmp
    excluded (the per-run $TMPDIR outside the workspace stays writable). The owner's
    hooks run outside that sandbox, so a write-mode start refuses a workspace that holds
    the programs they run (``refuse_exposed_workspace``)."""

    name = "codex"
    efforts = frozenset({"low", "medium", "high", "xhigh", "max"})
    supports_schema = True
    write_confinement_gap: str | None = None
    profile = "leaf"
    last_message_file = "codex-last-message.md"
    # Profile keys whose absence would silently make a run non-leaf.
    required_profile_values: tuple[tuple[tuple[str, ...], object], ...] = (
        (("agents", "enabled"), False),
        (("features", "memories"), False),
        (("features", "plugins"), False),
        (("features", "apps"), False),
        (("features", "goals"), False),
        (("skills", "include_instructions"), False),
        (("web_search",), "disabled"),  # the base config may enable live search
    )

    def stdin_path(self, spec: RunSpec) -> Path:
        return spec.prompt_path

    def resolve_binary(self) -> str:
        return resolve_on_path("codex", ())

    def verify_run(self, spec: RunSpec, env: Mapping[str, str]) -> None:
        refuse_exposed_workspace(spec, env, self.safety_hook_commands())

    def veto(
        self, spec: RunSpec, events: Sequence[Event], record: dict[str, Json]
    ) -> str | None:
        return None

    @staticmethod
    def codex_home() -> Path:
        return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")

    def safety_hook_commands(self) -> list[str]:
        """The commands of the owner's hooks that a leaf runs: those of $CODEX_HOME/hooks.json
        on the events a leaf keeps (CODEX_SAFETY_HOOK_EVENTS) that the leaf profile does not
        switch off."""
        states = nested(self.load_profile(), ("hooks", "state"))
        entries = states if isinstance(states, dict) else {}
        return [
            command
            for key, event, hook in codex_hooks(self.codex_home() / "hooks.json")
            if event in CODEX_SAFETY_HOOK_EVENTS
            and not (
                isinstance(entry := entries.get(key), dict)
                and entry.get("enabled") is False
            )
            and (command := jstr(jget(hook, "command"))) is not None
        ]

    def profile_path(self) -> Path:
        return self.codex_home() / f"{self.profile}.config.toml"

    def load_profile(self) -> dict[str, object]:
        profile_path = self.profile_path()
        if not profile_path.is_file():
            raise AgentctlError(
                f"codex leaf profile {profile_path} is missing; `-p {self.profile}` would silently "
                "fall back to the base config (full access, delegation on). Refusing."
            )
        profile: dict[str, object] = tomllib.loads(profile_path.read_text())
        return profile

    def preflight(self, request: RunRequest, binary: str) -> None:
        profile_path = self.profile_path()
        profile = self.load_profile()
        for path, expected in self.required_profile_values:
            if nested(profile, path) != expected:
                raise AgentctlError(
                    f"codex leaf profile {profile_path} must set {'.'.join(path)} = "
                    f"{json.dumps(expected)}; refusing a non-leaf run."
                )
        check_hook_states(profile, profile_path, self.codex_home() / "hooks.json")
        # The listing sees the run's own config layers: same leaf flags, same workspace
        # (whose trusted .codex/config.toml can add servers or re-enable profile-disabled ones).
        listing = subprocess.run(
            [binary, *self.leaf_config_args(profile), "mcp", "list", "--json"],
            cwd=request.cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if listing.returncode != 0:
            reason = " ".join(listing.stderr.strip().splitlines()[-2:])
            raise AgentctlError(
                f"`codex mcp list --json` exited {listing.returncode} ({reason}); cannot prove "
                "the leaf config disables every MCP server. Refusing."
            )
        servers: Json = json.loads(listing.stdout)
        if not isinstance(servers, list):
            raise AgentctlError(
                "`codex mcp list --json` did not print a JSON list. Refusing."
            )
        enabled: list[str] = []
        for entry in servers:
            name = jstr(jget(entry, "name"))
            if name is None:
                raise AgentctlError(
                    "`codex mcp list --json` printed a server without a name. Refusing."
                )
            if jget(entry, "enabled") is not False:
                enabled.append(name)
        if enabled:
            tables = " ".join(
                f"[mcp_servers.{toml_key(n)}] enabled = false" for n in sorted(enabled)
            )
            raise AgentctlError(
                f"a codex leaf run in {request.cwd} would load MCP server(s) {', '.join(sorted(enabled))}. "
                f"Add {tables} to {profile_path}; a server the workspace's own .codex/config.toml "
                "defines or enables overrides the profile, so remove it there. Refusing."
            )

    def leaf_config_args(self, profile: Mapping[str, object]) -> list[str]:
        """``-p leaf``, the profile's values repeated as ``-c`` (a trusted project's
        .codex/config.toml outranks a profile but not ``-c``), and the multi-agent switch;
        shared by the run argv and the preflight listing. See ``profile_overrides``."""
        overrides = [
            arg
            for key, value in profile_overrides(profile, ())
            for arg in ("-c", f"{key}={toml_value(value)}")
        ]
        return ["-p", self.profile, *overrides, "--disable", "multi_agent_v2"]

    def prepare(self, spec: RunSpec) -> None:
        return None

    def build_argv(self, spec: RunSpec) -> list[str]:
        sandbox = (
            ["-s", "read-only"]
            if spec.mode == "read-only"
            else [
                # $TMPDIR is the private per-run dir outside the workspace, so it stays
                # writable (mktemp, pytest, uv, pip); the shared /tmp does not.
                "-s",
                "workspace-write",
                "-c",
                "sandbox_workspace_write.exclude_slash_tmp=true",
            ]
        )
        leaf_and_model = [
            *self.leaf_config_args(self.load_profile()),
            "--ignore-rules",
            "-m",
            spec.model,
            "-c",
            f"model_reasoning_effort={spec.effort}",
            "-c",
            "model_reasoning_summary=auto",
            *sandbox,
            "-C",
            str(spec.cwd),
            "--skip-git-repo-check",
        ]
        schema = ["--output-schema", str(spec.schema_path)] if spec.schema_path else []
        output = ["-o", str(spec.run_dir / self.last_message_file)]
        if spec.resume is None:
            return [
                spec.binary,
                "exec",
                "--json",
                *leaf_and_model,
                *schema,
                *output,
                "-",
            ]
        return [
            spec.binary,
            "exec",
            *leaf_and_model,
            "resume",
            spec.resume,
            "--json",
            *schema,
            *output,
            "-",
        ]

    def env_overrides(self, spec: RunSpec) -> Mapping[str, str | None]:
        return {}

    def inherited_env(self, spec: RunSpec) -> frozenset[str]:
        # ChatGPT-plan auth lives in $CODEX_HOME/auth.json; no key variable is needed.
        return frozenset({"CODEX_HOME"})

    def parse_record(self, record: dict[str, Json]) -> list[Event]:
        kind = jstr(record.get("type"))
        item = record.get("item")
        item_type = jstr(jget(item, "type"))
        match kind:
            case "thread.started":
                return [Event("session", session_id=jstr(record.get("thread_id")))]
            case "turn.completed":
                usage = record.get("usage")
                return [
                    Event(
                        "done",
                        text="completed",
                        usage=Usage(
                            jint(jget(usage, "input_tokens")) or 0,
                            jint(jget(usage, "cached_input_tokens")) or 0,
                            jint(jget(usage, "output_tokens")) or 0,
                            jint(jget(usage, "reasoning_output_tokens")) or 0,
                        ),
                    )
                ]
            case "turn.failed":
                return [
                    Event(
                        "error",
                        text=jstr(jget(record, "error", "message")) or "turn failed",
                    )
                ]
            case "error":
                return [Event("error", text=jstr(record.get("message")) or "error")]
            case "item.started":
                if item_type == "command_execution":
                    return [
                        Event(
                            "command_start",
                            name=codex_command(jstr(jget(item, "command"))),
                        )
                    ]
                if item_type == "mcp_tool_call":
                    return [
                        Event(
                            "tool_start",
                            name=mcp_name(item),
                            text=first_lines(json.dumps(jget(item, "arguments")), 1),
                        )
                    ]
                if item_type in (None, "agent_message", "reasoning", "error"):
                    return []
                return [Event("tool_start", name=item_type)]
            case "item.completed":
                return self._completed_item(item, item_type)
            case _:
                return []

    @staticmethod
    def _completed_item(item: Json, item_type: str | None) -> list[Event]:
        match item_type:
            case "agent_message":
                return [Event("message", text=jstr(jget(item, "text")) or "")]
            case "reasoning":
                return [Event("thinking", text=jstr(jget(item, "text")) or "")]
            case "error":
                return [Event("note", text=jstr(jget(item, "message")) or "")]
            case "command_execution":
                return [
                    Event(
                        "command_end",
                        name=codex_command(jstr(jget(item, "command"))),
                        exit_code=jint(jget(item, "exit_code")),
                        text=jstr(jget(item, "aggregated_output")),
                    )
                ]
            case "mcp_tool_call":
                detail = jstr(jget(item, "error", "message")) or jstr(
                    jget(item, "error")
                )
                return [
                    Event(
                        "tool_end",
                        name=jstr(jget(item, "status")) or "completed",
                        text=detail or mcp_name(item),
                    )
                ]
            case None:
                return []
            case _:
                return [
                    Event(
                        "tool_end",
                        name=jstr(jget(item, "status")) or "completed",
                        text=item_type,
                    )
                ]

    def final_message(self, spec: RunSpec, events: Sequence[Event]) -> str | None:
        written = spec.run_dir / self.last_message_file
        if written.is_file() and written.read_text().strip():
            return written.read_text()
        return next(
            (e.text for e in reversed(events) if e.kind == "message" and e.text), None
        )

    def outcome(
        self, spec: RunSpec, events: Sequence[Event], exit_code: int | None
    ) -> Outcome:
        if exit_code != 0 or has_error(events):
            return "failed"
        # Exit 0 also covers a refusal or a turn that ends without an answer; an empty
        # final message is not success. A refusal worded as text still reads ok.
        if (
            last_done(events) is None
            or not (self.final_message(spec, events) or "").strip()
        ):
            return "incomplete"
        return "ok"


def codex_command(command: str | None) -> str:
    """Strip Codex's ``<shell> -lc '<cmd>'`` wrapper for display."""
    if command is None:
        return ""
    try:
        parts = shlex.split(command)
    except ValueError:
        return command
    if len(parts) == 3 and parts[1] in ("-lc", "-c"):
        return parts[2]
    return command


def mcp_name(item: Json) -> str:
    return f"{jstr(jget(item, 'server')) or '?'}.{jstr(jget(item, 'tool')) or '?'}"


def nested(table: object, path: tuple[str, ...]) -> object:
    cur = table
    for key in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
    return cur


BARE_TOML_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def toml_key(segment: str) -> str:
    return segment if BARE_TOML_KEY_RE.match(segment) else json.dumps(segment)


def toml_value(value: object) -> str:
    """``value`` as a TOML literal (a JSON string is a valid TOML basic string)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float, str)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(toml_value(v) for v in value) + "]"
    raise AgentctlError(f"codex leaf profile value {value!r} has no `-c` form")


def profile_overrides(
    table: Mapping[str, object], prefix: tuple[str, ...]
) -> list[tuple[str, object]]:
    """(dotted key, value) for each leaf value of the Codex leaf profile, in file order.
    Excluded: ``hooks`` (its state keys embed a path that ``-c`` cannot address; they
    stay profile-only and project-overridable) and every ``mcp_servers`` value except
    ``enabled`` (server env and headers may hold secrets; argv and spec.json must not)."""
    pairs: list[tuple[str, object]] = []
    for key, value in table.items():
        path = (*prefix, key)
        if path == ("hooks",):
            continue
        if isinstance(value, dict):
            pairs.extend(profile_overrides(value, path))
        elif path[0] != "mcp_servers" or path[2:] == ("enabled",):
            if not all(BARE_TOML_KEY_RE.match(part) for part in path):
                raise AgentctlError(
                    f"codex leaf profile key {'.'.join(path)!r} cannot be repeated as `-c` "
                    "(non-bare key); refusing a run a project config could override."
                )
            pairs.append((".".join(path), value))
    return pairs


# Hooks a leaf keeps: PreToolUse (secret-file and destructive-command guard) and
# UserPromptSubmit (credential guard).
CODEX_SAFETY_HOOK_EVENTS = frozenset({"pre_tool_use", "user_prompt_submit"})


def codex_hooks(hooks_path: Path) -> Iterator[tuple[str, str, Json]]:
    """Each hook of a Codex hooks.json: its hook-state key
    (``<hooks.json>:<event>:<group>:<hook>``), its event in the key's snake-case spelling,
    and the hook entry. Nothing when the file is missing."""
    if not hooks_path.is_file():
        return
    table = jget(json.loads(hooks_path.read_text()), "hooks")
    for event, groups in table.items() if isinstance(table, dict) else []:
        snake = re.sub(r"(?<!^)(?=[A-Z])", "_", event).lower()
        for gi, group in enumerate(groups if isinstance(groups, list) else []):
            hooks = jget(group, "hooks")
            for hi, hook in enumerate(hooks if isinstance(hooks, list) else []):
                yield f"{hooks_path}:{snake}:{gi}:{hi}", snake, hook


def codex_hook_keys(hooks_path: Path) -> dict[str, str]:
    """Codex hook-state keys (``<hooks.json>:<event>:<group>:<hook>``) -> snake-case event."""
    return {key: event for key, event, _ in codex_hooks(hooks_path)}


def check_hook_states(
    profile: dict[str, object], profile_path: Path, hooks_path: Path
) -> None:
    """Fail closed unless the profile's hook-state entries match hooks.json: every
    non-safety hook disabled, and no entry pointing at a hook that no longer exists."""
    states = nested(profile, ("hooks", "state"))
    entries = states if isinstance(states, dict) else {}
    current = codex_hook_keys(hooks_path)
    stale = sorted(str(k) for k in entries if k not in current)
    if stale:
        raise AgentctlError(
            f"codex leaf profile {profile_path} has hook-state entries that no longer match "
            f"{hooks_path}: {', '.join(stale)}. Re-derive them from hooks.json. Refusing."
        )
    enabled = sorted(
        key
        for key, event in current.items()
        if event not in CODEX_SAFETY_HOOK_EVENTS
        and not (
            isinstance(entry := entries.get(key), dict)
            and entry.get("enabled") is False
        )
    )
    if enabled:
        tables = " ".join(f'[hooks.state."{k}"] enabled = false' for k in enabled)
        raise AgentctlError(
            f"codex leaf profile {profile_path} leaves non-safety hook(s) enabled: "
            f"{', '.join(enabled)}. Add: {tables}"
        )


# -------------------------------------------------------------------------- Grok


GROK_DISALLOWED_TOOLS = (
    "Agent",
    "spawn_subagent",
    "workflow",
    "scheduler_create",
    "scheduler_delete",
    "scheduler_list",
    "update_goal",
    "image_gen",
    "image_edit",
    "image_to_video",
    "reference_to_video",
    "ask_user_question",
)
GROK_CLAUDE_CELLS = ("SKILLS", "AGENTS", "RULES", "MCPS", "HOOKS")
# AI command-line tools a leaf must never start: every harness agentctl drives, plus oracle.
NESTED_AGENT_CLIS = ("claude", "codex", "grok", "agy", "opencode", "oracle")
# Grok `--deny 'Bash(...)'` rules are checked against every chained segment: a bare
# prefix (`grok ...`) and a path glob (`/x/bin/grok ...`). Pattern-level only: a
# command substitution or an interpreter (`python -c`) can still reach a nested CLI.
GROK_NESTED_CLI_DENY = tuple(
    rule
    for cli in NESTED_AGENT_CLIS
    for rule in (f"Bash({cli})", f"Bash(*/{cli})", f"Bash(*/{cli} *)")
)
GROK_SHELL_TOOL = "run_terminal_command"


class GrokAdapter:
    """grok 1.0.41. Leaf = ``--no-subagents`` + disallowed delegation tools +
    ``GROK_WORKFLOWS=0`` + the five ``GROK_CLAUDE_*_ENABLED=false`` cells + an empty
    per-run HOME (real GROK_HOME kept for auth/session history). Read-only =
    ``--sandbox read-only`` (bubblewrap; needs TMPDIR outside the workspace)."""

    name = "grok"
    efforts = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})
    supports_schema = True
    write_confinement_gap: str | None = (
        "grok `--sandbox workspace` also grants writes to ~/.grok and temp dirs, and "
        "writes outside the cwd were not tested live"
    )
    home_dir = "home"

    def stdin_path(self, spec: RunSpec) -> Path:
        return Path(os.devnull)  # the prompt travels as --prompt-file

    def resolve_binary(self) -> str:
        return resolve_on_path("grok", ())

    def verify_run(self, spec: RunSpec, env: Mapping[str, str]) -> None:
        return None

    def veto(
        self, spec: RunSpec, events: Sequence[Event], record: dict[str, Json]
    ) -> str | None:
        return None

    @staticmethod
    def grok_home() -> Path:
        return Path(os.environ.get("GROK_HOME") or Path.home() / ".grok")

    def preflight(self, request: RunRequest, binary: str) -> None:
        catalog_path = self.grok_home() / "models_cache.json"
        catalog: Json = None
        if catalog_path.is_file():
            try:
                catalog = json.loads(catalog_path.read_text())
            except (OSError, json.JSONDecodeError) as exc:
                raise AgentctlError(
                    "cannot read the Grok model catalog; effort support is unverified"
                ) from exc
        refusal = grok_effort_refusal(request.model, request.effort, catalog)
        if refusal is not None:
            raise AgentctlError(refusal)

    def prepare(self, spec: RunSpec) -> None:
        (spec.run_dir / self.home_dir).mkdir(mode=0o700)

    def build_argv(self, spec: RunSpec) -> list[str]:
        session = (
            ["--session-id", spec.run_uuid]
            if spec.resume is None
            else ["--resume", spec.resume]
        )
        schema = ["--json-schema", spec.schema] if spec.schema is not None else []
        return [
            spec.binary,
            "--prompt-file",
            str(spec.prompt_path),
            "-m",
            spec.model,
            "--reasoning-effort",
            spec.effort,
            "--output-format",
            "streaming-json",
            "--cwd",
            str(spec.cwd),
            *session,
            "--sandbox",
            "read-only" if spec.mode == "read-only" else "workspace",
            "--always-approve",
            "--no-subagents",
            "--no-plan",
            "--disable-web-search",
            "--disallowed-tools",
            ",".join(GROK_DISALLOWED_TOOLS),
            *(arg for rule in GROK_NESTED_CLI_DENY for arg in ("--deny", rule)),
            *schema,
        ]

    def env_overrides(self, spec: RunSpec) -> Mapping[str, str | None]:
        return {
            "HOME": str(spec.run_dir / self.home_dir),
            "GROK_HOME": str(self.grok_home()),
            **{f"GROK_CLAUDE_{cell}_ENABLED": "false" for cell in GROK_CLAUDE_CELLS},
            "GROK_MEMORY": "0",
            "GROK_WORKFLOWS": "0",
            "GROK_DISABLE_AUTOUPDATER": "1",
            "GROK_SANDBOX": None,
        }

    def inherited_env(self, spec: RunSpec) -> frozenset[str]:
        return frozenset({"XAI_API_KEY"})

    def parse_record(self, record: dict[str, Json]) -> list[Event]:
        match jstr(record.get("type")):
            case "thought":
                return [
                    Event("thinking", text=jstr(record.get("data")) or "", partial=True)
                ]
            case "text":
                return [
                    Event("message", text=jstr(record.get("data")) or "", partial=True)
                ]
            case "tool_call":
                raw_input = record.get("rawInput")
                if jstr(record.get("toolName")) == GROK_SHELL_TOOL:
                    return [
                        Event(
                            "command_start", name=jstr(jget(raw_input, "command")) or ""
                        )
                    ]
                return [
                    Event(
                        "tool_start",
                        name=jstr(record.get("toolName")) or "tool",
                        text=tool_target(raw_input),
                    )
                ]
            case "tool_call_update":
                return grok_update(record)
            case "usage":
                return [Event("usage", usage=grok_usage(record.get("usage"), None))]
            case "end":
                return [
                    Event("session", session_id=jstr(record.get("sessionId"))),
                    Event(
                        "done",
                        text=jstr(record.get("stopReason")),
                        usage=grok_usage(
                            record.get("usage"), jnum(record.get("total_cost_usd"))
                        ),
                    ),
                ]
            case "error":
                return [Event("error", text=jstr(record.get("message")) or "error")]
            case _:
                return []

    def final_message(self, spec: RunSpec, events: Sequence[Event]) -> str | None:
        return closing_message(events, preserve_before_tools=True)

    def outcome(
        self, spec: RunSpec, events: Sequence[Event], exit_code: int | None
    ) -> Outcome:
        done = last_done(events)
        if exit_code != 0 or has_error(events):
            return "failed"
        match done.text if done is not None else None:
            case "end_turn":
                return "ok"
            case "cancelled":
                return "cancelled"
            case "refusal":
                return "failed"
            case _:
                return "incomplete"


def grok_effort_refusal(model: str, effort: str, catalog: Json) -> str | None:
    """Reject unsupported model/effort pairs from the local catalog, without inference.
    The known 4.7 limits also apply when the cache is absent; other IDs stay compatible."""
    levels = jget(catalog, "models", model, "info", "reasoning_efforts")
    supported = [
        value for entry in (levels if isinstance(levels, list) else [])
        if (value := jstr(jget(entry, "value"))) is not None
    ]
    if model in ("grok-4.7", "grok-4.7-build-fast") and not supported:
        supported = ["low", "medium", "high", "xhigh"]
    if supported and effort not in supported:
        return (
            f"grok model {model!r} supports effort {', '.join(supported)}, not "
            f"{effort!r}. Refusing."
        )
    return None


def tool_target(tool_input: Json) -> str:
    """The file, pattern or URL a tool call names, for display (Grok, Claude, Antigravity)."""
    for key in ("target_file", "file_path", "Path", "path", "pattern", "query", "url"):
        value = jstr(jget(tool_input, key))
        if value:
            return value
    return ""


def grok_update(record: dict[str, Json]) -> list[Event]:
    status = jstr(record.get("status"))
    if status not in ("completed", "failed"):
        return []  # in_progress updates carry a placeholder exit_code of 0
    raw = record.get("rawOutput")
    if jstr(jget(raw, "type")) == "Bash":
        return [
            Event(
                "command_end",
                name=jstr(jget(raw, "command")) or "",
                exit_code=jint(jget(raw, "exit_code")),
                text=re.sub(
                    r"^exit: -?\d+\n", "", jstr(jget(raw, "output_for_prompt")) or ""
                ),
            )
        ]
    content = record.get("content")
    shown = next(
        (
            t
            for c in (content if isinstance(content, list) else [])
            if (t := jstr(jget(c, "content", "text")))
        ),
        None,
    )
    detail = (
        jstr(jget(raw, "message"))
        or shown
        or jstr(jget(raw, "error"))
        or jstr(jget(raw, "type"))
    )
    return [Event("tool_end", name=status, text=detail or "")]


def grok_usage(usage: Json, cost: float | None) -> Usage:
    uncached = jint(jget(usage, "input_tokens")) or 0
    read = jint(jget(usage, "cache_read_input_tokens")) or 0
    written = jint(jget(usage, "cache_creation_input_tokens")) or 0
    return Usage(
        uncached + read + written,
        read,
        jint(jget(usage, "output_tokens")) or 0,
        jint(jget(usage, "reasoning_tokens")) or 0,
        cost,
    )


# ---------------------------------------------------------------------- OpenCode


# Model ids whose terms allow training on prompts/completions: contributor tiers,
# free tiers (`-free`, OpenRouter `:free`, `free` as a separate token), big-pickle.
TRAINING_MODEL_RE = re.compile(r"contributor|big-pickle|(?:^|[-:/_.])free(?:$|[-:/_.])")
# Secret-file names a leaf may not read, in OpenCode's read-permission form (last match
# wins): dotenv files and their variants, except the committed `.example` template. The
# Claude leaf renders the same table as Read deny rules (``claude_secret_read_rules``).
SECRET_FILE_READS: Mapping[str, str] = {
    "*": "allow",
    "*.env": "deny",
    "*.env.*": "deny",
    "*.env.example": "allow",
}


# Read-only shell: deny-all with one exact, write-free command. A bare "bash": "deny"
# removes the bash tool from the request, and OpenCode Zen's free tier then rejects the
# request as not coming from OpenCode (403, verified 2026-09-28). With this rule only the
# literal command `pwd` runs; `touch`, `pwd > f`, `pwd; touch f` and `pwd && echo > f`
# were all denied live (fixtures/opencode/readonly-probe-v3-pwd-only.jsonl).
OPENCODE_READ_ONLY_BASH: dict[str, Json] = {"*": "deny", "pwd": "allow"}


def opencode_leaf_config(mode: Mode) -> dict[str, Json]:
    """Per-run OpenCode config. Read-only denies every tool except read/glob/grep/list/
    todowrite and every shell command except the literal `pwd` (no pattern allowlist:
    patterns are not a sandbox). Write allows edits inside the workspace and bash (not
    path-confined)."""
    if mode == "read-only":
        agent: dict[str, Json] = {
            "mode": "primary",
            "description": "agentctl leaf, read-only: no delegation, no skills, no edits, no shell writes.",
            "permission": {
                "*": "deny",
                "read": dict(SECRET_FILE_READS),
                "glob": "allow",
                "grep": "allow",
                "list": "allow",
                "todowrite": "allow",
                "bash": dict(OPENCODE_READ_ONLY_BASH),
                "external_directory": "deny",
                "doom_loop": "deny",
            },
        }
    else:
        agent = {
            "mode": "primary",
            "description": "agentctl leaf, write: no delegation, no skills; edits confined to the "
            "workspace; bash is NOT path-confined.",
            "permission": {
                "*": "allow",
                "task": "deny",
                "skill": "deny",
                "question": "deny",
                "webfetch": "deny",
                "websearch": "deny",
                "external_directory": "deny",
                "doom_loop": "deny",
                "read": dict(SECRET_FILE_READS),
                "bash": {
                    "*": "allow",
                    "*agentctl*": "deny",
                    **{
                        pattern: "deny"
                        for cli in NESTED_AGENT_CLIS
                        for pattern in (f"{cli}*", f"*/{cli}*")
                    },
                },
            },
        }
    return {
        "$schema": "https://opencode.ai/config.json",
        "share": "disabled",
        "autoupdate": False,
        "snapshot": False,
        "lsp": False,
        "formatter": False,
        "mcp": {},
        "agent": {opencode_agent(mode): agent},
    }


# Credential variables per OpenCode provider (the `env` field of each provider in the
# models.dev catalog OpenCode caches at ~/.cache/opencode/models.json). Static fallback for
# providers when the cache is absent or lacks the provider; `opencode auth login`
# credentials still work.
OPENCODE_PROVIDER_KEYS: Mapping[str, tuple[str, ...]] = {
    "opencode": ("OPENCODE_API_KEY",),
    "openrouter": ("OPENROUTER_API_KEY",),
    "nvidia": ("NVIDIA_API_KEY",),
    "anthropic": ("ANTHROPIC_API_KEY",),
    "openai": ("OPENAI_API_KEY",),
    "xai": ("XAI_API_KEY",),
    "google": ("GOOGLE_API_KEY", "GOOGLE_GENERATIVE_AI_API_KEY", "GEMINI_API_KEY"),
    "moonshotai": ("MOONSHOT_API_KEY",),
    "moonshotai-cn": ("MOONSHOT_API_KEY",),
    "kimi-code-plan-global": ("KIMI_API_KEY",),
    "kimi-code-plan-cn": ("KIMI_API_KEY",),
    "huggingface": ("HF_TOKEN",),
    "gitlab": ("GITLAB_TOKEN",),
    "sakana": ("SAKANA_API_KEY",),
    "thinkingmachines": ("TINKER_API_KEY",),
    "deepseek": ("DEEPSEEK_API_KEY",),
    "groq": ("GROQ_API_KEY",),
    "mistral": ("MISTRAL_API_KEY",),
    "togetherai": ("TOGETHER_API_KEY",),
    "fireworks-ai": ("FIREWORKS_API_KEY",),
    "amazon-bedrock": (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_REGION",
        "AWS_BEARER_TOKEN_BEDROCK",
    ),
    "google-vertex": (
        "GOOGLE_VERTEX_PROJECT",
        "GOOGLE_VERTEX_LOCATION",
        "GOOGLE_APPLICATION_CREDENTIALS",
    ),
    "azure": ("AZURE_RESOURCE_NAME", "AZURE_API_KEY"),
}
ENV_VAR_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
OPENCODE_BLOCKED_ENV_PREFIXES = (
    "OPENCODE_",
    "LD_",
    "DYLD_",
    "PYTHON",
    "NODE_",
    "SSH_",
    "TMUX",
    "XDG_",
)
OPENCODE_BLOCKED_ENV_EXACT = frozenset(
    {"PATH", "HOME", "SHELL", "USER", "LOGNAME", "TMPDIR", "TERM", "TZ", "LANG", "LC_ALL", "IFS"}
)


def opencode_models_cache_path() -> Path:
    cache_home = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return cache_home / "opencode" / "models.json"


def opencode_provider_env_keys(
    provider: str, cache_path: Path | None = None
) -> frozenset[str]:
    """Credential variable names for ``provider``, reading safe entries from OpenCode's
    cached models.json and unioning with ``OPENCODE_PROVIDER_KEYS``. Process-control and
    harness-override names are filtered out even if present in the cache."""
    keys = set(OPENCODE_PROVIDER_KEYS.get(provider, ()))
    path = opencode_models_cache_path() if cache_path is None else cache_path
    if path.is_file():
        try:
            catalog: Json = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            catalog = None
        for entry in jlist(jget(catalog, provider, "env")):
            name = jstr(entry)
            if (
                name is not None
                and ENV_VAR_NAME_RE.match(name)
                and not name.startswith(OPENCODE_BLOCKED_ENV_PREFIXES)
                and name not in OPENCODE_BLOCKED_ENV_EXACT
            ):
                keys.add(name)
    return frozenset(keys)


def opencode_agent(mode: Mode) -> str:
    return "leaf-ro" if mode == "read-only" else "leaf-rw"


def parse_opencode_models_verbose(stdout: str) -> dict[str, dict[str, Json]]:
    """Parse ``opencode models [provider] --verbose`` output (``provider/model`` header
    lines followed by JSON objects)."""
    catalog: dict[str, dict[str, Json]] = {}
    decoder = json.JSONDecoder()
    idx = 0
    length = len(stdout)
    while idx < length:
        while idx < length and stdout[idx].isspace():
            idx += 1
        if idx >= length:
            break
        newline = stdout.find("\n", idx)
        if newline == -1:
            break
        header = stdout[idx:newline].strip()
        idx = newline + 1
        while idx < length and stdout[idx].isspace():
            idx += 1
        if idx >= length or stdout[idx] != "{":
            continue
        try:
            obj, end = decoder.raw_decode(stdout, idx)
        except json.JSONDecodeError:
            continue
        idx = end
        if "/" in header and isinstance(obj, dict):
            catalog[header] = obj
    return catalog


def opencode_model_refusal(
    model: str, effort: str, catalog: Mapping[str, Mapping[str, Json]]
) -> str | None:
    """Why OpenCode would reject or silently ignore ``model`` / ``effort``, from
    ``opencode models <provider> --verbose``; None when launchable."""
    entry = catalog.get(model)
    if entry is None:
        provider = model.partition("/")[0]
        return (
            f"opencode does not list {model!r} (`opencode models {provider}` shows "
            "available models; check provider credentials if empty). Refusing."
        )
    variants = entry.get("variants")
    if isinstance(variants, dict) and variants:
        if effort not in variants:
            supported = ", ".join(variants)
            return (
                f"opencode model {model!r} offers effort {supported}, not {effort!r}. "
                "Refusing."
            )
        return None
    if effort != "none":
        return f"opencode model {model!r} defines no variants; pass --effort none. Refusing."
    return None


class OpenCodeAdapter:
    """opencode 1.18.31. Leaf = per-run config (task/skill/mcp disabled) via
    OPENCODE_CONFIG, OPENCODE_CONFIG_CONTENT, empty OPENCODE_CONFIG_DIR,
    OPENCODE_DISABLE_PROJECT_CONFIG=1, OPENCODE_DISABLE_CLAUDE_CODE=1, and
    OPENCODE_DISABLE_EXTERNAL_SKILLS=1. Denied tools are removed from the tool list."""

    name = "opencode"
    efforts = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})
    supports_schema = False
    write_confinement_gap: str | None = (
        "opencode bash is not path-confined in write mode (`echo hi > ../x` succeeded live)"
    )
    config_file = "opencode.json"
    config_dir = "opencode-config"
    no_variant_file = "opencode-no-variant"

    def stdin_path(self, spec: RunSpec) -> Path:
        return spec.prompt_path

    def resolve_binary(self) -> str:
        return resolve_on_path("opencode", (Path.home() / ".opencode" / "bin",))

    def verify_run(self, spec: RunSpec, env: Mapping[str, str]) -> None:
        provider = spec.model.partition("/")[0]
        try:
            listing = subprocess.run(
                [spec.binary, "models", provider, "--verbose"],
                cwd=spec.cwd,
                env=dict(env),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=CHECK_TIMEOUT_S,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise AgentctlError(
                f"`opencode models {provider} --verbose` failed in the leaf environment: {exc}"
            ) from exc
        if listing.returncode != 0:
            reason = first_lines(listing.stderr or listing.stdout, 1)
            raise AgentctlError(
                f"`opencode models {provider} --verbose` exited {listing.returncode}"
                + (f" ({reason})" if reason else "")
                + "; cannot confirm the model or its variants. Refusing."
            )
        catalog = parse_opencode_models_verbose(listing.stdout)
        refusal = opencode_model_refusal(spec.model, spec.effort, catalog)
        if refusal is not None:
            raise AgentctlError(refusal)
        variants = catalog[spec.model].get("variants")
        if not (isinstance(variants, dict) and variants):
            (spec.run_dir / self.no_variant_file).write_text("1\n")

    def veto(
        self, spec: RunSpec, events: Sequence[Event], record: dict[str, Json]
    ) -> str | None:
        if (
            spec.resume is not None
            and (sid := jstr(record.get("sessionID"))) is not None
            and sid != spec.resume
        ):
            return f"asked to resume session {spec.resume}, opencode ran {sid}"
        return None

    def preflight(self, request: RunRequest, binary: str) -> None:
        provider, sep, model_id = request.model.partition("/")
        if not sep or not provider or not model_id:
            raise AgentctlError(
                f"opencode model {request.model!r} must have the form provider/model "
                "(e.g. opencode/deepseek-v4.1-flash-free or openrouter/...)"
            )
        marker = TRAINING_MODEL_RE.search(request.model)
        if marker is not None and not request.allow_training_data:
            raise AgentctlError(
                f"model {request.model!r} ({marker.group(0)!r}) trains on prompts and completions; use it "
                "only on public or synthetic inputs and pass --allow-training-data to confirm."
            )

    def prepare(self, spec: RunSpec) -> None:
        (spec.run_dir / self.config_dir).mkdir(mode=0o700, exist_ok=True)
        (spec.run_dir / self.config_file).write_text(
            json.dumps(opencode_leaf_config(spec.mode), indent=2) + "\n"
        )

    def build_argv(self, spec: RunSpec) -> list[str]:
        session = ["-s", spec.resume] if spec.resume is not None else []
        variant = (
            []
            if (spec.run_dir / self.no_variant_file).is_file()
            else ["--variant", spec.effort]
        )
        return [
            spec.binary,
            "run",
            "--pure",
            "--format",
            "json",
            "--thinking",
            "--agent",
            opencode_agent(spec.mode),
            "-m",
            spec.model,
            *variant,
            "--dir",
            str(spec.cwd),
            "--title",
            spec.unit,
            *session,
        ]

    def env_overrides(self, spec: RunSpec) -> Mapping[str, str | None]:
        return {
            "OPENCODE_CONFIG": str(spec.run_dir / self.config_file),
            "OPENCODE_CONFIG_CONTENT": json.dumps(opencode_leaf_config(spec.mode)),
            "OPENCODE_CONFIG_DIR": str(spec.run_dir / self.config_dir),
            "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
            "OPENCODE_DISABLE_CLAUDE_CODE": "1",
            "OPENCODE_DISABLE_EXTERNAL_SKILLS": "1",
            "OPENCODE_PERMISSION": None,
        }

    def inherited_env(self, spec: RunSpec) -> frozenset[str]:
        provider = spec.model.partition("/")[0]
        return opencode_provider_env_keys(provider)

    def parse_record(self, record: dict[str, Json]) -> list[Event]:
        part = record.get("part")
        session = (
            [Event("session", session_id=sid)]
            if (
                jstr(record.get("type")) == "step_start"
                and (sid := jstr(record.get("sessionID"))) is not None
            )
            else []
        )
        match jstr(record.get("type")):
            case "step_start":
                return session
            case "text":
                return [Event("message", text=jstr(jget(part, "text")) or "")]
            case "reasoning":
                text = jstr(jget(part, "text")) or ""
                return [Event("thinking", text=text)] if text else []
            case "tool_use":
                return opencode_tool(part)
            case "step_finish":
                tokens = jget(part, "tokens")
                fresh = jint(jget(tokens, "input")) or 0
                read = jint(jget(tokens, "cache", "read")) or 0
                written = jint(jget(tokens, "cache", "write")) or 0
                usage = Usage(
                    fresh + read + written,
                    read,
                    jint(jget(tokens, "output")) or 0,
                    jint(jget(tokens, "reasoning")) or 0,
                    jnum(jget(part, "cost")),
                )
                return [
                    Event("usage", usage=usage),
                    Event("done", text=jstr(jget(part, "reason"))),
                ]
            case "error":
                message = (
                    jstr(jget(record, "error", "data", "message"))
                    or jstr(jget(record, "error", "name"))
                    or "error"
                )
                return [Event("error", text=message)]
            case _:
                return []

    def final_message(self, spec: RunSpec, events: Sequence[Event]) -> str | None:
        return closing_message(events)

    def outcome(
        self, spec: RunSpec, events: Sequence[Event], exit_code: int | None
    ) -> Outcome:
        resumed_elsewhere = (
            spec.resume is not None and session_of(events) != spec.resume
        )
        if exit_code != 0 or has_error(events) or resumed_elsewhere:
            return "failed"
        done = last_done(events)
        # Exit 0 with a last step that did not stop (e.g. an auto-rejected permission) or no
        # closing text is a silent stop, not success.
        if done is None or done.text != "stop" or not closing_message(events):
            return "incomplete"
        return "ok"


def opencode_tool(part: Json) -> list[Event]:
    tool = jstr(jget(part, "tool")) or "tool"
    state = jget(part, "state")
    status = jstr(jget(state, "status")) or "completed"
    error = jstr(jget(state, "error"))
    if tool == "bash":
        command = jstr(jget(state, "input", "command")) or ""
        return [
            Event("command_start", name=command),
            Event(
                "command_end",
                name=command,
                exit_code=jint(jget(state, "metadata", "exit")),
                text=error or jstr(jget(state, "output")),
            ),
        ]
    target = (
        jstr(jget(state, "input", "filePath"))
        or jstr(jget(state, "input", "pattern"))
        or jstr(jget(state, "title"))
        or ""
    )
    return [
        Event("tool_start", name=tool, text=target),
        Event("tool_end", name=status, text=error or jstr(jget(state, "title")) or ""),
    ]


# ------------------------------------------------------------------- Claude Code


CLAUDE_READ_ONLY_TOOLS = ("Bash", "Read", "Grep", "Glob")
CLAUDE_WRITE_TOOLS = (*CLAUDE_READ_ONLY_TOOLS, "Edit", "Write")
CLAUDE_SCHEMA_TOOL = "StructuredOutput"  # added to the session by --json-schema
# The session's required permission mode, and the settings file's preflight sentinel.
CLAUDE_PERMISSION_MODE = "dontAsk"
CLAUDE_AUTH_METHOD = "claude.ai"  # the subscription login in $HOME/.claude
# The caller's zsh re-exports TMPDIR from ~/.zshenv in every Bash command (verified).
CLAUDE_SHELL = "/bin/bash"
CLAUDE_INITIALIZE_ID = "agentctl-initialize"
# What Claude Code's sandbox helper does first inside bubblewrap. A host that strips
# capabilities from the programs bubblewrap starts (Ubuntu's bwrap-userns-restrict AppArmor
# profile) fails at the write (verified before and after the host fix of 2026-11-14).
CLAUDE_NESTED_USERNS_CHECK = (
    "import os; os.unshare(os.CLONE_NEWUSER); "
    "open('/proc/self/setgroups', 'w').write('deny')"
)
# How Claude Code answers every command once its required sandbox is gone: "Sandbox is
# required but failed to initialize: ..." or "Sandbox is required (sandbox.failIfUnavailable)
# and stopped being available in this session: ..." (Claude Code docs, sandboxing.md,
# "Commands are refused with Sandbox is required").
CLAUDE_SANDBOX_GONE = "Sandbox is required"
# Variables that would switch the leaf's account, billing or config directory, or make it
# believe it runs inside another Claude Code session. The allowlist already drops them;
# unsetting them by name keeps a future inherited_env change from letting one through.
CLAUDE_UNSET_ENV = (
    "CLAUDE_CONFIG_DIR",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
    "ANTHROPIC_PROFILE",
    "CLAUDECODE",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_MESSAGING_SOCKET",
    "CLAUDE_CODE_MESSAGING_TOKEN",
    "CLAUDE_CODE_SAFE_MODE",
    "CLAUDE_CODE_SIMPLE",
)
# result.terminal_reason (else result.subtype) of a run a turn or budget cap cut short.
CLAUDE_INCOMPLETE_REASONS = frozenset(
    {"max_turns", "error_max_turns", "error_max_budget_usd"}
)
# A failed Bash call's tool_result text; the stream has no numeric exit field.
CLAUDE_EXIT_CODE_RE = re.compile(r"\AExit code (-?\d+)\n?")
# The owner's safety hooks a Claude leaf keeps, by event and by the script each runs, as the
# Codex leaf keeps CODEX_SAFETY_HOOK_EVENTS: the delete and secret-file guard and the
# optional global-rules guard before every tool call, the credential guard on the prompt. Every other
# owner hook stays off (--setting-sources "" loads none of the owner's settings).
CLAUDE_SAFETY_HOOKS: Mapping[str, tuple[str, ...]] = {
    "PreToolUse": ("pre_tool_use.py", "guard_global_rules.py"),
    "UserPromptSubmit": ("user_prompt_submit.py",),
}
CLAUDE_OPTIONAL_SAFETY_SCRIPTS = frozenset({"guard_global_rules.py"})
# Handler fields under which a hook cannot guard a call (Claude Code docs, hooks.md, handler
# fields): `async` and `asyncRewake` run it in the background, so the action goes ahead
# before its decision; `if` skips it for calls its rule does not match.
CLAUDE_UNGUARDING_HOOK_FIELDS = ("async", "asyncRewake", "if")
# Matchers under which a matcher group fires on every occurrence of its event (hooks.md:
# "If you omit the matcher or use "*""; the owner's entries use "", verified to fire for
# every tool; other matchers are regular expressions, of which only the plain universal one
# is recognized here).
CLAUDE_MATCH_ALL = (None, "", "*", ".*")


def claude_secret_read_rules() -> list[str]:
    """SECRET_FILE_READS as Claude Code Read rules: each denied name shape (a bare name
    matches at any depth under the cwd), then each allowed one as a `!` carve-out, which
    reaches only the cwd-relative rules listed before it in the same file."""
    denied = [f"Read({p})" for p, rule in SECRET_FILE_READS.items() if rule == "deny"]
    carved = [
        f"Read(!{p})"
        for p, rule in SECRET_FILE_READS.items()
        if rule == "allow" and p != "*"
    ]
    return [*denied, *carved]


# A word of a shell command that sets a variable for it, such as `HOME=/x`.
ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")


def hook_script(command: str) -> str | None:
    """The script a hook command runs: its first word ending in ``.py`` that is not a
    ``NAME=value`` assignment (a name that only appears later, as an argument, does not
    count). None when it has none."""
    return next(
        (
            word
            for word in shlex.split(command)
            if word.endswith(".py") and not ASSIGNMENT_RE.match(word)
        ),
        None,
    )


def runs_script(command: str, script: str) -> bool:
    """Whether the script a hook command runs is ``script``, by file name."""
    first = hook_script(command)
    return first is not None and Path(first).name == script


def safety_script(hook: Json, scripts: Sequence[str]) -> str | None:
    """Which of ``scripts`` a hook entry's command runs, else None. Messages name a hook
    by this known name only: a command's own words can hold a credential."""
    command = jstr(jget(hook, "command")) or ""
    return next((script for script in scripts if runs_script(command, script)), None)


def claude_safety_hooks(
    owner: Json,
    source: Path,
    safety_hooks: Mapping[str, tuple[str, ...]] = CLAUDE_SAFETY_HOOKS,
    optional_scripts: frozenset[str] = CLAUDE_OPTIONAL_SAFETY_SCRIPTS,
) -> dict[str, Json]:
    """The owner's configured safety-hook entries from the ``hooks`` table of ``owner``
    (read from ``source``), copied with their groups' matchers and ``onFailure: "block"``
    added. Optional hook scripts listed in ``optional_scripts`` may be absent. Refuses
    when a required hook is missing, or a retained hook is set up so that it cannot
    guard every call (a background or conditional handler, or a PreToolUse matcher that
    leaves tools out): a leaf would then run unguarded, and the veto's count of one
    response per hook per call would not hold. Only event and script names reach the
    message; the file may hold credentials."""
    table: dict[str, Json] = {}
    missing: list[str] = []
    unfit: list[str] = []
    for event, scripts in safety_hooks.items():
        groups = jget(owner, "hooks", event)
        kept: list[Json] = []
        found: set[str] = set()
        for group in groups if isinstance(groups, list) else []:
            hooks = jget(group, "hooks")
            safety: list[Json] = []
            for h in hooks if isinstance(hooks, list) else []:
                script = safety_script(h, scripts)
                if script is None:
                    continue
                safety.append(h)
                found.add(script)
                if any(jget(h, field) for field in CLAUDE_UNGUARDING_HOOK_FIELDS):
                    unfit.append(
                        f"{event} {script} (runs in the background or only for some "
                        "calls)"
                    )
                elif (
                    event == "PreToolUse"
                    and jget(group, "matcher") not in CLAUDE_MATCH_ALL
                ):
                    unfit.append(f"{event} {script} (its matcher leaves tools out)")
            if safety and isinstance(group, dict):
                # Unset, a hook that fails to start, crashes or times out lets the action
                # go ahead (Claude Code docs, "Block the action when a hook fails").
                blocking: list[Json] = [
                    {**h, "onFailure": "block"} for h in safety if isinstance(h, dict)
                ]
                kept.append({**group, "hooks": blocking})
        missing.extend(
            f"{event} {script}" for script in scripts
            if script not in found and script not in optional_scripts
        )
        table[event] = kept
    if missing:
        raise AgentctlError(
            f"{source} has no hook entry for {', '.join(missing)}; a Claude leaf keeps the "
            "owner's safety hooks and does not run without them. Refusing."
        )
    if unfit:
        raise AgentctlError(
            f"{source} has safety hook(s) that would not guard every call: "
            f"{', '.join(unfit)}. A Claude leaf does not run with a guard that is skipped "
            "or decides late. Refusing."
        )
    return table


def unstartable_hooks(commands: Sequence[str], env: Mapping[str, str]) -> list[str]:
    """The hook commands that could not start in ``env``: a leading ``env`` or the program
    (the first word after the leading ``env`` and ``NAME=value`` words) is not on its PATH,
    there is no program, or an absolute path the command names does not exist. A hook that
    cannot start blocks nothing, so callers refuse on these. Callers must not print a
    command: it can hold a credential."""
    unstartable: list[str] = []
    for command in commands:
        words = shlex.split(command)
        programs: list[str] = []
        for word in words:
            if ASSIGNMENT_RE.match(word):
                continue
            programs.append(word)
            if word != "env":
                break
        if (
            not programs
            or programs[-1] == "env"
            or any(shutil.which(p, path=env.get("PATH")) is None for p in programs)
            or any(w.startswith("/") and not Path(w).exists() for w in words)
        ):
            unstartable.append(command)
    return unstartable


LINK_LIMIT = 40  # links the kernel follows in one path lookup before it gives up


def link_walk(path: Path) -> Iterator[Path]:
    """Every location a lookup of absolute ``path`` passes, links followed one at a time:
    each folder on the way, each link before it is followed and the place its text starts
    from, and the target. The walk ends at a part that does not exist or is not a folder,
    and at the link limit. A leading "//" is read as "/", as Linux reads it. Known
    differences from the kernel, each walking further than it would: a folder without
    search permission and a path too long for the kernel are still walked; and the walk of
    "/" itself passes nothing."""
    pending = list(reversed(path.parts[1:]))
    here = Path(os.sep)
    links = 0
    while pending:
        part = pending.pop()
        here = here.parent if part == ".." else here / part
        yield here
        if here.is_symlink():
            if links == LINK_LIMIT:
                return
            links += 1
            target = Path(os.readlink(here))
            pending.extend(reversed(target.parts[1:] if target.anchor else target.parts))
            here = Path(os.sep) if target.anchor else here.parent
            yield here
        elif not here.is_dir():
            return


def passes_through(path: Path, root: Path) -> bool:
    """Whether a lookup of absolute ``path`` passes a location inside ``root`` (already
    resolved). A process that can write in ``root`` can then change what ``path`` leads to,
    even when it leads out of ``root`` today: a link inside ``root`` can be replaced."""
    return any(is_within(location, root) for location in link_walk(path))


def workspace_exposure(
    cwd: Path, binary: str, env: Mapping[str, str], hooks: Sequence[str]
) -> list[str]:
    """What a harness runs outside its sandbox although workspace ``cwd`` decides what it
    is. A write-mode leaf can replace any of these from inside the sandbox. Verified
    2026-11-15 (runs sb3-*): stand-ins for uv and python3 in a workspace folder that came
    first on PATH were run by the owner's safety hooks, outside the sandbox.

    Counted when a lookup of the path passes through the workspace: each PATH entry of
    ``env`` (an empty or relative entry is the working folder; an absent PATH has none),
    the harness ``binary``, and every word of a hook command in ``hooks`` that is written
    as a path, which means it begins with "/", "./" or "../". Also counted: a hook whose
    script (``hook_script``) is not a word of its own holding an absolute path, because a
    relative script is read from the working folder.

    A hook command is not interpreted beyond that. Not looked at: a program or file named
    by a bare relative word, a value attached to an option or an assignment, and what a
    hook script loads. The owner's safety hooks are assumed to name everything they run by
    an absolute path in a word of its own. Never prints a hook command."""
    root = cwd.resolve()
    entries = env["PATH"].split(os.pathsep) if "PATH" in env else []
    exposed = [
        f"PATH entry {entry!r}" for entry in entries if passes_through(root / entry, root)
    ]
    if passes_through(root / binary, root):
        exposed.append(f"the harness binary {binary}")
    named = 0
    for command in hooks:
        written = {
            word
            for word in shlex.split(command)
            if word.startswith(("/", "./", "../"))
        }
        named += sum(passes_through(root / word, root) for word in written)
        script = hook_script(command)
        named += script is not None and not script.startswith("/")
    if named:
        exposed.append(f"{named} path(s) of the owner's safety hook commands")
    return exposed


def refuse_exposed_workspace(
    spec: RunSpec, env: Mapping[str, str], hooks: Sequence[str]
) -> None:
    """Refuse a write-mode run whose workspace holds what its harness runs outside the
    sandbox (``workspace_exposure``; ``hooks`` are the owner's hook commands the leaf
    keeps). A write-mode leaf can write anywhere in its workspace, and the harness runs
    those hooks and its own helper programs, found through PATH, outside the sandbox.
    Read-only needs no check: its workspace is read-only inside the sandbox. Shown live
    for Claude Code, Antigravity and Codex (runs sb3-*, cx1-codex-shim-*)."""
    if spec.mode != "write":
        return
    exposed = workspace_exposure(spec.cwd, spec.binary, env, hooks)
    if exposed:
        raise AgentctlError(
            f"the workspace {spec.cwd} holds {', '.join(exposed)}. A write-mode leaf could "
            f"replace a program there, and {spec.harness} or the owner's safety hooks would "
            "run it outside the sandbox (verified). Start the leaf with a PATH that has no "
            "entry inside the workspace, or in read-only mode. Refusing."
        )


def hook_commands(table: Json) -> list[str]:
    """Every command in a hooks table: ``{event: [{"hooks": [{"command": ...}]}]}``, also
    nested one level under a named entry (agy's ``{name: {event: [...]}}``)."""
    commands: list[str] = []
    for value in table.values() if isinstance(table, dict) else []:
        if isinstance(value, dict):
            commands.extend(hook_commands(value))
        for group in value if isinstance(value, list) else []:
            hooks = jget(group, "hooks")
            for hook in hooks if isinstance(hooks, list) else [group]:
                command = jstr(jget(hook, "command"))
                if command is not None:
                    commands.append(command)
    return commands


def claude_sandbox(mode: Mode, cwd: Path) -> dict[str, Json]:
    """Claude Code's Bash sandbox for a leaf in workspace ``cwd`` (bubblewrap on Linux): no
    network, no Unix sockets, no nested user namespace, and writable only the workspace and
    the per-user temp folder under the run's TMPDIR; read-only takes the workspace out as
    well (all verified live). Nothing runs outside it: Claude Code does not start without
    it, ignores a request to retry a command unsandboxed, and has no excluded command.
    Sandboxed commands still pass the permission flow, so read-only keeps Claude Code's
    read-only command set as a second layer."""
    return {
        "enabled": True,
        "failIfUnavailable": True,
        "allowUnsandboxedCommands": False,
        "autoAllowBashIfSandboxed": False,
        "network": {"strictAllowlist": True, "allowedDomains": []},
        "filesystem": {"denyWrite": [str(cwd)] if mode == "read-only" else []},
    }


def claude_leaf_settings(
    mode: Mode, safety_hooks: Mapping[str, Json], cwd: Path
) -> dict[str, Json]:
    """Per-run Claude Code settings (``--settings``) for a leaf in workspace ``cwd``.
    ``permissions.defaultMode`` is the preflight sentinel: a session started without
    --permission-mode reports dontAsk only if Claude Code loaded this file, which it drops
    silently when one key is malformed. ``hooks`` holds the owner's safety hooks; the keys
    after it repeat what --setting-sources "" and the leaf environment already turn off."""
    permissions: dict[str, Json] = {
        "deny": [
            *(
                rule
                for cli in NESTED_AGENT_CLIS
                for rule in (
                    f"Bash({cli})",
                    f"Bash({cli} *)",
                    f"Bash(*/{cli})",
                    f"Bash(*/{cli} *)",
                )
            ),
            "Bash(*agentctl*)",
            "WebFetch",
            "WebSearch",
            *claude_secret_read_rules(),
        ],
        "disableBypassPermissionsMode": "disable",
    }
    if mode == "write":
        permissions["blockWritesOutsideWorkingDirectories"] = True
    permissions["defaultMode"] = CLAUDE_PERMISSION_MODE
    return {
        "permissions": permissions,
        "sandbox": claude_sandbox(mode, cwd),
        "hooks": dict(safety_hooks),
        "disableWorkflows": True,
        "autoMemoryEnabled": False,
        "disableAgentView": True,
        "crossSessionInbound": "refuse",
    }


class ClaudeAdapter:
    """claude 2.1.323 (spec of 2026-11-13), sandbox verified on 2.1.325. Leaf =
    ``--setting-sources "" --disable-slash-commands --strict-mcp-config`` + CLAUDE.md and
    auto memory off by environment + an explicit ``--tools`` list + the per-run settings
    file (deny rules, the owner's safety hooks, the Bash sandbox) + ``dontAsk`` with no
    allow rules. Not ``--safe-mode``: it also drops the safety hooks (verified). Every Bash
    command runs inside Claude Code's sandbox (``claude_sandbox``); a host where it cannot
    work is refused before the run, and a sandbox that fails later fails the run. Hooks and
    Claude Code's own helper programs run outside it, so a write-mode start refuses a
    workspace that holds any of them (``workspace_exposure``). That check did not pass
    review, so write mode is not claimed as a boundary and keeps its write gap."""

    name = "claude"
    efforts = frozenset({"low", "medium", "high", "xhigh", "max"})
    supports_schema = True
    write_confinement_gap: str | None = (
        "the Bash sandbox keeps ordinary shell writes and network inside the workspace "
        "(verified), but the owner's safety hooks and Claude Code's helper programs run "
        "outside it, and the start check that keeps a write-mode leaf from replacing them "
        "did not pass review"
    )
    settings_file = "claude-settings.json"

    def stdin_path(self, spec: RunSpec) -> Path:
        return spec.prompt_path

    def resolve_binary(self) -> str:
        return resolve_on_path("claude", (Path.home() / ".local" / "bin",))

    def preflight(self, request: RunRequest, binary: str) -> None:
        return None

    @staticmethod
    def owner_settings() -> Path:
        """The owner's Claude Code settings, the source of configured safety hooks."""
        hook_cfg = load_config().claude_hooks
        if hook_cfg is not None:
            return hook_cfg.source
        return Path.home() / ".claude" / "settings.json"

    def prepare(self, spec: RunSpec) -> None:
        hook_cfg = load_config().claude_hooks
        if hook_cfg is None:
            safety_hooks: dict[str, Json] = {}
        else:
            source = self.owner_settings()
            if not source.is_file():
                raise AgentctlError(
                    f"{source} is missing: it holds the safety hooks a Claude leaf keeps. Refusing."
                )
            owner: Json = json.loads(source.read_text())
            safety_hooks = claude_safety_hooks(
                owner, source, hook_cfg.hooks, hook_cfg.optional
            )
        settings = claude_leaf_settings(spec.mode, safety_hooks, spec.cwd)
        (spec.run_dir / self.settings_file).write_text(
            json.dumps(settings, indent=2) + "\n"
        )

    def leaf_args(self, spec: RunSpec) -> list[str]:
        """Model, effort and the leaf switch: shared by the run and its initialize check."""
        tools = (
            CLAUDE_READ_ONLY_TOOLS if spec.mode == "read-only" else CLAUDE_WRITE_TOOLS
        )
        allowed = (
            [] if spec.mode == "read-only" else ["--allowedTools", "Bash,Edit,Write"]
        )
        return [
            "--model",
            spec.model,
            "--effort",
            spec.effort,
            "--setting-sources",
            "",
            "--disable-slash-commands",
            "--strict-mcp-config",
            "--settings",
            str(spec.run_dir / self.settings_file),
            "--tools",
            ",".join(tools),
            *allowed,
        ]

    def build_argv(self, spec: RunSpec) -> list[str]:
        session = (
            ["--session-id", spec.run_uuid]
            if spec.resume is None
            else ["--resume", spec.resume]
        )
        schema = ["--json-schema", spec.schema] if spec.schema is not None else []
        return [
            spec.binary,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-partial-messages",
            "--include-hook-events",  # the stream then shows each safety hook run
            *session,
            *self.leaf_args(spec),
            "--permission-mode",
            CLAUDE_PERMISSION_MODE,
            "--permission-prompts",
            "none",
            *schema,
        ]

    def env_overrides(self, spec: RunSpec) -> Mapping[str, str | None]:
        return {
            "SHELL": CLAUDE_SHELL,
            "CLAUDE_CODE_SHELL": CLAUDE_SHELL,
            "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
            # Outranks every other effort source, the --effort flag included.
            "CLAUDE_CODE_EFFORT_LEVEL": spec.effort,
            "DISABLE_AUTOUPDATER": "1",
            # What --safe-mode turned off and --setting-sources "" does not cover alone.
            "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
            "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
            **{name: None for name in CLAUDE_UNSET_ENV},
        }

    def inherited_env(self, spec: RunSpec) -> frozenset[str]:
        # The login is $HOME/.claude/.credentials.json; HOME is in the base set.
        return frozenset()

    def verify_run(self, spec: RunSpec, env: Mapping[str, str]) -> None:
        self.require_startable_hooks(spec, env)
        self.require_unexposed_programs(spec, env)
        self.require_sandbox(env)
        self.require_login(spec, env)
        self.require_settings_loaded(spec, env)

    def require_unexposed_programs(self, spec: RunSpec, env: Mapping[str, str]) -> None:
        """The start check of ``refuse_exposed_workspace``, on the safety hooks this run's
        settings file holds."""
        settings: Json = json.loads((spec.run_dir / self.settings_file).read_text())
        refuse_exposed_workspace(spec, env, hook_commands(jget(settings, "hooks")))

    @staticmethod
    def require_sandbox(env: Mapping[str, str]) -> None:
        """Claude Code's sandbox starts a helper inside bubblewrap that needs capabilities
        in a nested user namespace. On a host that denies them Claude Code still starts and
        then refuses every command, so the same step is tried here first, at no cost."""
        bwrap = shutil.which("bwrap", path=env.get("PATH"))
        if bwrap is None:
            raise AgentctlError(
                "bubblewrap (bwrap) is not on the leaf PATH, so Claude Code's sandbox, which "
                "a leaf requires, cannot start. Refusing."
            )
        check = subprocess.run(
            [
                bwrap,
                "--dev-bind",
                "/",
                "/",
                "--unshare-user",
                "--",
                sys.executable,
                "-c",
                CLAUDE_NESTED_USERNS_CHECK,
            ],
            env=dict(env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=CHECK_TIMEOUT_S,
            check=False,
        )
        if check.returncode != 0:
            reason = (check.stderr.strip().splitlines() or ["no message"])[-1]
            raise AgentctlError(
                f"a program started by {bwrap} cannot use a nested user namespace ({reason}). "
                "Claude Code's sandbox helper needs one, so a leaf could run no command. "
                "The host fix is in references/adapters.md, Claude Code. Refusing."
            )

    def require_startable_hooks(self, spec: RunSpec, env: Mapping[str, str]) -> None:
        settings: Json = json.loads((spec.run_dir / self.settings_file).read_text())
        unstartable = unstartable_hooks(hook_commands(jget(settings, "hooks")), env)
        if unstartable:
            hook_cfg = load_config().claude_hooks
            hook_map = hook_cfg.hooks if hook_cfg is not None else CLAUDE_SAFETY_HOOKS
            known = [s for scripts in hook_map.values() for s in scripts]
            named = sorted(
                {
                    s
                    for command in unstartable
                    for s in known
                    if runs_script(command, s)
                }
                or {
                    Path(script).name
                    for command in unstartable
                    if (script := hook_script(command)) is not None
                }
                or {"custom hook"}
            )
            raise AgentctlError(
                f"{len(unstartable)} safety hook command(s) cannot start in the leaf "
                "environment (program not on PATH or a named path missing): "
                f"{', '.join(named)}. A hook that cannot start blocks nothing. Refusing."
            )

    def require_login(self, spec: RunSpec, env: Mapping[str, str]) -> None:
        status = subprocess.run(
            [spec.binary, "auth", "status", "--json"],
            cwd=spec.cwd,
            env=dict(env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=CHECK_TIMEOUT_S,
            check=False,
        )
        # The output names the account (e-mail, organization): read two fields, echo nothing.
        report: Json = json.loads(status.stdout)
        logged_in = jget(report, "loggedIn") is True
        method = jstr(jget(report, "authMethod"))
        if not logged_in or method != CLAUDE_AUTH_METHOD:
            raise AgentctlError(
                f"`claude auth status` (exit {status.returncode}) reports loggedIn={logged_in}, "
                f"authMethod={method!r} in the leaf environment; a leaf needs the "
                f"{CLAUDE_AUTH_METHOD} subscription login in $HOME/.claude (`claude auth login`). "
                "Refusing."
            )

    def require_settings_loaded(self, spec: RunSpec, env: Mapping[str, str]) -> None:
        """The zero-cost initialize request with the run's own leaf flags and settings
        file but no --permission-mode: only the settings file can make it report dontAsk.
        Its model list also rejects an effort the requested model does not support."""
        request = {
            "type": "control_request",
            "request_id": CLAUDE_INITIALIZE_ID,
            "request": {"subtype": "initialize"},
        }
        done = subprocess.run(
            [
                spec.binary,
                "--input-format",
                "stream-json",
                "--output-format",
                "stream-json",
                "--verbose",
                "--no-session-persistence",
                *self.leaf_args(spec),
            ],
            cwd=spec.cwd,
            env=dict(env),
            input=json.dumps(request) + "\n",
            capture_output=True,
            text=True,
            timeout=CHECK_TIMEOUT_S,
            check=False,
        )
        response = claude_initialize_response(done.stdout)
        mode = jstr(jget(response, "current_permission_mode"))
        if mode != CLAUDE_PERMISSION_MODE:
            reason = first_lines(done.stderr, 1)
            raise AgentctlError(
                f"the initialize check (exit {done.returncode}{': ' + reason if reason else ''}) "
                f"reports permission mode {mode!r}, not {CLAUDE_PERMISSION_MODE!r}: Claude Code "
                f"did not load {spec.run_dir / self.settings_file}, so its deny rules would not "
                "apply. Refusing."
            )
        refusal = claude_effort_refusal(
            spec.model, spec.effort, jget(response, "models")
        )
        if refusal is not None:
            raise AgentctlError(refusal)

    def veto(
        self, spec: RunSpec, events: Sequence[Event], record: dict[str, Json]
    ) -> str | None:
        """The init record (before any model request) must show the leaf, preceded by the
        safety hook run on the prompt (hook events come before init, verified), and every
        tool call that executed must have been preceded by one PreToolUse response per
        safety hook (``claude_guard_shortfall``). A sandbox that did not initialize, or
        stopped being available, ends the run: Claude Code refuses every command from then
        on."""
        if jstr(record.get("type")) == "user":
            settings_path = spec.run_dir / self.settings_file
            # Saved fixture replays may have no per-run settings; use the historical count.
            each: int | None = None
            if settings_path.is_file():
                settings = json.loads(settings_path.read_text())
                each = len(hook_commands({"PreToolUse": jget(settings, "hooks", "PreToolUse")}))
                if each == 0:
                    return claude_sandbox_failure(record)
            return claude_sandbox_failure(record) or claude_guard_shortfall(events, each)
        if (jstr(record.get("type")), jstr(record.get("subtype"))) != (
            "system",
            "init",
        ):
            return None
        tools = record.get("tools")
        listed = (
            {t for t in tools if isinstance(t, str)}
            if isinstance(tools, list)
            else set()
        )
        expected = {
            *(
                CLAUDE_READ_ONLY_TOOLS
                if spec.mode == "read-only"
                else CLAUDE_WRITE_TOOLS
            ),
            *([CLAUDE_SCHEMA_TOOL] if spec.schema is not None else []),
        }
        session = jstr(record.get("session_id"))
        wanted = spec.resume or spec.run_uuid
        problems: list[str] = []
        if listed != expected:
            problems.append(f"tools {sorted(listed)}, expected {sorted(expected)}")
        if jstr(record.get("permissionMode")) != CLAUDE_PERMISSION_MODE:
            problems.append(f"permission mode {record.get('permissionMode')!r}")
        if record.get("mcp_servers") != []:
            problems.append("MCP servers loaded")
        if session != wanted:
            problems.append(f"session {session}, expected {wanted}")
        if record.get("skills") != [] or record.get("slash_commands") != []:
            problems.append("skills or slash commands loaded")
        plugins = record.get("plugins")
        foreign = [
            jstr(jget(p, "name")) or "?"
            for p in (plugins if isinstance(plugins, list) else [])
            if jget(p, "path") != "builtin"  # the four built-ins load in every leaf
        ]
        if foreign:
            problems.append(f"plugins loaded: {', '.join(foreign)}")
        settings_path = spec.run_dir / self.settings_file
        if settings_path.is_file():
            settings = json.loads(settings_path.read_text())
            expected_prompt = len(
                hook_commands({"UserPromptSubmit": jget(settings, "hooks", "UserPromptSubmit")})
            )
        else:
            expected_prompt = len(CLAUDE_SAFETY_HOOKS["UserPromptSubmit"])
        if expected_prompt and hook_responses(events, "UserPromptSubmit") < expected_prompt:
            problems.append(
                "no UserPromptSubmit safety hook ran: the per-run hooks are off"
            )
        return "leaf check on init: " + "; ".join(problems) if problems else None

    def parse_record(self, record: dict[str, Json]) -> list[Event]:
        match jstr(record.get("type")):
            case "system":
                return claude_system(record)
            case "assistant":
                return claude_assistant(record)
            case "user":
                return claude_tool_results(record)
            case "result":
                return claude_result(record)
            case _:
                # stream_event token deltas keep events.jsonl fresh (idle time) but repeat
                # the assistant blocks; rate_limit_event reports subscription headroom.
                return []

    def final_message(self, spec: RunSpec, events: Sequence[Event]) -> str | None:
        if spec.schema is not None:
            return structured_output(events)
        return closing_message(events)

    def outcome(
        self, spec: RunSpec, events: Sequence[Event], exit_code: int | None
    ) -> Outcome:
        # result.subtype alone misleads: an unknown model ends with subtype "success",
        # is_error true and terminal_reason "api_error" (verified).
        done = last_done(events)
        if done is None:
            return "incomplete" if exit_code == 0 else "failed"
        if done.text in CLAUDE_INCOMPLETE_REASONS:
            return "incomplete"
        if exit_code != 0 or has_error(events):
            return "failed"
        if (
            done.text != "completed"
            or not (self.final_message(spec, events) or "").strip()
        ):
            return "incomplete"
        return "ok"


def claude_initialize_response(stdout: str) -> Json:
    """``response.response`` of the control_response answering agentctl's initialize."""
    for line in stdout.splitlines():
        record = stdout_record(line)
        if (
            isinstance(record, dict)
            and jstr(record.get("type")) == "control_response"
            and jget(record, "response", "request_id") == CLAUDE_INITIALIZE_ID
        ):
            return jget(record, "response", "response")
    return None


def claude_effort_refusal(model: str, effort: str, models: Json) -> str | None:
    """Reject known unsupported efforts using aliases and their exact resolved IDs.
    Unlisted IDs remain launchable for compatibility; their effort is unverified,
    just as catalog support never establishes the effective effort of a model call."""
    for entry in models if isinstance(models, list) else []:
        if model not in (jget(entry, "value"), jget(entry, "resolvedModel")):
            continue
        levels = jget(entry, "supportedEffortLevels")
        supported = (
            [v for v in levels if isinstance(v, str)]
            if isinstance(levels, list)
            else []
        )
        if effort in supported:
            return None
        return (
            f"claude model {model!r} supports effort {', '.join(supported) or 'none'}, not "
            f"{effort!r}; Claude Code would run it at another level. Refusing."
        )
    return None


def claude_guard_shortfall(events: Sequence[Event], each: int | None = None) -> str | None:
    """Why a stretch of the run's tool calls shows a silent guard, else None. Every safety
    hook retained in the generated settings counts in ``each``; None is the historical
    full-guard count for fixture replay without run settings. Every safety
    hook matches every tool (``claude_safety_hooks`` refuses otherwise), so each executed
    call was preceded by one PreToolUse response per hook. Hook events carry no tool id, so
    the count is taken per stretch, which ends when no started call is open. Calls made one
    at a time are judged one by one; calls open together share a count, so a silent guard
    on one of them can hide behind a sibling that was blocked or denied after its guards
    answered. A whole-run count would let any earlier such call hide a later one. Starts
    and ends are paired by call id: a result whose start was never seen closes nothing.
    Answers that arrive while no call is open count for the stretch the next start opens.
    A closing stretch keeps nothing: handing its surplus on would let one call's answers
    cover the next call whenever the owner lists a hook twice. So the count assumes what
    every observed run shows, that a call's answers follow its start record; answers that
    arrived before it while another call was open would be lost, and the run would end."""
    if each is None:
        each = len(CLAUDE_SAFETY_HOOKS["PreToolUse"])
    open_calls: set[str | None] = set()
    answered = executed = 0
    for event in events:
        if event.kind in ("command_start", "tool_start"):
            open_calls.add(event.call)
        elif (
            event.kind == "note"
            and event.name == HOOK_RESPONSE
            and (event.text or "").startswith("PreToolUse ")
        ):
            answered += 1
        elif event.kind in ("command_end", "tool_end"):
            executed += event.kind == "command_end" or event.name == "completed"
            if answered < executed * each:
                return (
                    f"{executed} tool call(s) executed with {answered} of the "
                    f"{executed * each} PreToolUse safety hook response(s) they need: an "
                    "owner guard did not run"
                )
            open_calls.discard(event.call)
            if not open_calls:
                answered = executed = 0
    return None


def hook_responses(events: Sequence[Event], hook_event: str) -> int:
    """How many responses of hooks on ``hook_event`` the run has reported so far."""
    return sum(
        e.kind == "note"
        and e.name == HOOK_RESPONSE
        and (e.text or "").startswith(f"{hook_event} ")
        for e in events
    )


def claude_system(record: dict[str, Json]) -> list[Event]:
    match jstr(record.get("subtype")):
        case "init":
            return [Event("session", session_id=jstr(record.get("session_id")))]
        case "hook_response":
            # Only with --include-hook-events: one per hook run, before init for
            # UserPromptSubmit, between a tool_use and its result for PreToolUse.
            event = jstr(record.get("hook_event")) or "?"
            code = jint(record.get("exit_code"))
            said = first_lines(jstr(record.get("stderr")), 1)
            return [
                Event(
                    "note",
                    name=HOOK_RESPONSE,
                    text=f"{event} hook {jstr(record.get('hook_name'))} exit {code}"
                    + (f": {said}" if said else ""),
                )
            ]
        case "api_retry":
            attempt = f"{jint(record.get('attempt'))}/{jint(record.get('max_retries'))}"
            error = jint(record.get("error_status")) or jstr(record.get("error"))
            return [Event("note", text=f"api retry {attempt}: {error}")]
        case _:
            # status, thinking_tokens (counts only: thinking text is never streamed), and
            # permission_denied, which the matching tool_result repeats.
            return []


def claude_assistant(record: dict[str, Json]) -> list[Event]:
    """One assistant record holds one content block of a model response."""
    content = jget(record, "message", "content")
    events: list[Event] = []
    for block in content if isinstance(content, list) else []:
        match jstr(jget(block, "type")):
            case "text":
                events.append(Event("message", text=jstr(jget(block, "text")) or ""))
            case "tool_use":
                tool = jstr(jget(block, "name")) or "tool"
                tool_input = jget(block, "input")
                call = jstr(jget(block, "id"))
                events.append(
                    Event(
                        "command_start",
                        name=jstr(jget(tool_input, "command")) or "",
                        call=call,
                    )
                    if tool == "Bash"
                    else Event(
                        "tool_start",
                        name=tool,
                        text=tool_target(tool_input),
                        call=call,
                    )
                )
            case _:
                pass  # thinking blocks carry only a signature
    return events


def claude_tool_results(record: dict[str, Json]) -> list[Event]:
    content = jget(record, "message", "content")
    meta = record.get("tool_result_meta")
    rejected = {
        jstr(jget(m, "id"))
        for m in (meta if isinstance(meta, list) else [])
        if jget(m, "permission_decision", "decision") == "reject"
    }
    shell = record.get("tool_use_result")
    events: list[Event] = []
    for block in content if isinstance(content, list) else []:
        if jstr(jget(block, "type")) != "tool_result":
            continue
        text = claude_result_text(jget(block, "content"))
        call = jstr(jget(block, "tool_use_id"))
        failed = jget(block, "is_error") is True
        exit_line = CLAUDE_EXIT_CODE_RE.match(text) if failed else None
        if jstr(jget(block, "tool_use_id")) in rejected:
            events.append(Event("tool_end", name=DENIED, text=text, call=call))
        elif exit_line is not None:
            events.append(
                Event(
                    "command_end",
                    exit_code=int(exit_line.group(1)),
                    text=text[exit_line.end() :],
                    call=call,
                )
            )
        elif isinstance(shell, dict) and "stdout" in shell and not failed:
            # Exit 1 of grep-like commands comes back as a success with an interpretation.
            interpreted = jstr(shell.get("returnCodeInterpretation"))
            events.append(
                Event(
                    "command_end",
                    exit_code=None if interpreted else 0,
                    text="\n".join(
                        t
                        for t in (
                            interpreted,
                            jstr(shell.get("stdout")),
                            jstr(shell.get("stderr")),
                        )
                        if t
                    ),
                    call=call,
                )
            )
        else:
            events.append(
                Event(
                    "tool_end",
                    name="error" if failed else "completed",
                    text=text,
                    call=call,
                )
            )
    return events


def claude_sandbox_failure(record: dict[str, Json]) -> str | None:
    """Claude Code's own message, when a tool result of ``record`` says its sandbox did not
    initialize or stopped being available; None otherwise. Only an error result that begins
    with the message counts: a command that prints the same words succeeds, or fails with
    its exit code first."""
    content = jget(record, "message", "content")
    for block in content if isinstance(content, list) else []:
        if (
            jstr(jget(block, "type")) == "tool_result"
            and jget(block, "is_error") is True
        ):
            text = claude_result_text(jget(block, "content"))
            if text.startswith(CLAUDE_SANDBOX_GONE):
                return first_lines(text, 1)
    return None


def claude_result_text(content: Json) -> str:
    if isinstance(content, str):
        return content
    blocks = content if isinstance(content, list) else []
    return "\n".join(t for b in blocks if (t := jstr(jget(b, "text"))))


def claude_result(record: dict[str, Json]) -> list[Event]:
    """The terminal record. ``usage`` and ``model_usage_since_last_result`` cover this run
    only; ``total_cost_usd`` and ``modelUsage`` cover the whole session on a resume
    (fixtures p04/p06: 0.00177 + 0.00126 = 0.00303)."""
    usage = record.get("usage")
    fresh = jint(jget(usage, "input_tokens")) or 0
    read = jint(jget(usage, "cache_read_input_tokens")) or 0
    written = jint(jget(usage, "cache_creation_input_tokens")) or 0
    per_model = record.get("model_usage_since_last_result")
    costs = [
        c
        for v in (per_model.values() if isinstance(per_model, dict) else [])
        if (c := jnum(jget(v, "costUSD"))) is not None
    ]
    subtype = jstr(record.get("subtype"))
    reason = jstr(record.get("terminal_reason")) or subtype
    events: list[Event] = []
    if (structured := record.get("structured_output")) is not None:
        events.append(
            Event("message", name=STRUCTURED_OUTPUT, text=json.dumps(structured))
        )
    if record.get("is_error") is True or jstr(record.get("stop_reason")) == "refusal":
        errors = record.get("errors")
        detail = "; ".join(
            e
            for e in (errors if isinstance(errors, list) else [])
            if isinstance(e, str)
        ) or jstr(record.get("result"))
        status = jint(record.get("api_error_status"))
        events.append(
            Event(
                "error",
                text=f"{subtype}/{reason}"
                + (f" (HTTP {status})" if status is not None else "")
                + f": {detail or jstr(record.get('stop_reason'))}",
            )
        )
    denials = record.get("permission_denials")
    if isinstance(denials, list) and denials:
        events.append(Event("note", text=f"permission denials: {len(denials)}"))
    events.append(
        Event(
            "done",
            text=reason,
            usage=Usage(
                fresh + read + written,
                read,
                jint(jget(usage, "output_tokens")) or 0,
                jint(jget(usage, "output_tokens_details", "thinking_tokens")) or 0,
                sum(costs) if costs else None,
            ),
        )
    )
    return events


# ------------------------------------------------------------------- Antigravity


AGY_HOME = "agy-home"  # under the runs directory; conversations live in it
# Both modes have a shell: it runs inside agy's terminal sandbox, which mounts the workspace
# read-only for a read-only leaf (``agy_leaf_settings``).
AGY_READ_ONLY_TOOLS = (
    "view_file",
    "list_dir",
    "find_by_name",
    "grep_search",
    "run_command",
    "command_status",
)
AGY_WRITE_TOOLS = (
    *AGY_READ_ONLY_TOOLS,
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
)
# A schema run needs the finish tool; any other run must not have it (it turns the answer
# into "{}" plus text, verified).
AGY_SCHEMA_TOOL = "finish"
# Commands run inside agy's terminal sandbox without a prompt, and a request to run one
# outside it needs a review that a headless run cannot give (verified: refused, and the
# turn ends). agy reports this mode in its init record only where the sandbox can start;
# elsewhere it reports request-review (verified with a copy of the binary that has no
# AppArmor profile), and the init check then fails the run before any model request.
AGY_PERMISSION_MODE = "proceed-in-sandbox"
# SSH_* switches agy to the token file under $HOME, which the leaf home lacks (verified);
# the others select other auth or billing paths.
AGY_UNSET_ENV = (
    "SSH_CONNECTION",
    "SSH_CLIENT",
    "SSH_TTY",
    "GEMINI_API_KEY",
    "AGY_ADC_AUTH",
    "AGY_LLM_GATEWAY_MODELS",
)
AGY_CANCELLED = frozenset({"CANCELED", "INTERRUPTED", "interrupted"})
AGY_COMMAND_RE = re.compile(
    r"Command exited with code (-?\d+)\.\s*(?:Command output:\n)?(.*)\Z", re.DOTALL
)
# What agy 1.5.8 creates in a fresh HOME's .gemini/config, plus agentctl's agents/ and
# hooks file.
AGY_CONFIG_ENTRIES = frozenset(
    {"agents", ".migrated", "config.json", "mcp_config.json", "projects", "hooks.json"}
)
AGY_DEFAULT_PLUGINS: Json = {"plugins": {"swarm": {"enabled": True}}}
# Named owner safety entries retained from ~/.gemini/config/hooks.json; the
# context-handoff entry stays out.
AGY_SAFETY_HOOKS = ("global-rules-guard", "command-guard")
AGY_OPTIONAL_SAFETY_HOOKS = frozenset({"global-rules-guard"})
# Matchers under which an agy PreToolUse group fires for every tool (agy docs, hooks.md,
# "Matcher": `"" or "*": Match all tools`).
AGY_MATCH_ALL = ("", "*")
# Workspace customization folders agy reads in the folder it starts in and in each parent up
# to the repository root (agy docs, customization-discovery.md: "Scan depth"; ".agent/,
# _agents/, and _agent/" are recognized beside .agents/).
AGY_CUSTOMIZATION_DIRS = (".agents", ".agent", "_agents", "_agent")
# Entries of those folders that a leaf must not meet. Hooks, MCP server commands (they start
# even with mcp(*) denied) and plugins, which can bundle both, make agy run commands (agy
# docs, settings.md "Hooks", "MCP servers", "Plugins"; customization-discovery.md "Discovery
# manifests"). Verified 2026-11-14: a read-only leaf in a repo with .agents/hooks.json and
# mcp_config.json ran the hooks on five events and the server command (run
# main-custom-agy2-20261114T081411Z). Custom agents replace the leaf's own agent: a workspace
# agent wins over a same-named one in the home config folder (customization-discovery.md
# "Which customization wins"), and the name is its frontmatter's, not its file's. Verified
# 2026-11-14: other.md declaring `name: leaf-ro` gave a read-only leaf shell, write and
# subagent tools (run main-shadow-agy2-20261114T082819Z). The name is YAML, which this
# module does not parse, so any workspace agents folder is refused, and so is the agents
# manifest, which can load agents from elsewhere in the repository ("Discovery manifests":
# skills.json, rules.json, agents.json and plugins.json).
AGY_REFUSED_CUSTOMIZATIONS = (
    "hooks.json",
    "mcp_config.json",
    "plugins",
    "plugins.json",
    "agents",
    "agents.json",
)


def agy_refused_customizations(cwd: Path) -> list[Path]:
    """What in a workspace would run commands in an agy leaf started in ``cwd`` or replace
    its agent: each AGY_REFUSED_CUSTOMIZATIONS entry of an AGY_CUSTOMIZATION_DIRS folder in
    ``cwd`` or a parent up to the repository root (the nearest folder holding .git, a
    directory or a file; ``cwd`` alone outside a repository), and a root .gemini/config.json.
    That file can name a personal customization folder, one more place agy loads all of the
    above from (customization-discovery.md, "Personal folders in a shared repository"); its
    key is JSON, where an escape spells it in a way a text match misses, so the file's
    presence is enough. Instruction-only customizations (AGENTS.md, GEMINI.md, rules,
    skills) add text, not commands or tools, and are not listed."""
    root = next((d for d in (cwd, *cwd.parents) if (d / ".git").exists()), None)
    levels = (
        [cwd]
        if root is None
        else [d for d in (cwd, *cwd.parents) if is_within(d, root)]
    )
    found = [
        level / folder / entry
        for level in levels
        for folder in AGY_CUSTOMIZATION_DIRS
        for entry in AGY_REFUSED_CUSTOMIZATIONS
        if (level / folder / entry).exists()
    ]
    personal = levels[-1] / ".gemini" / "config.json"
    if personal.exists():
        found.append(personal)
    return found


def agy_safety_hooks(
    owner: Json,
    source: Path,
    real_home: Path,
    safety_hooks: Sequence[str] = AGY_SAFETY_HOOKS,
    optional_hooks: frozenset[str] = AGY_OPTIONAL_SAFETY_HOOKS,
) -> str:
    """The owner's configured AGY safety-hook entries, preserving config and pinning
    command HOME. Guards derive protected paths from HOME, which otherwise points at the
    leaf home. Entries in ``optional_hooks`` may be absent. Refuse if a required guard is
    missing, or a present entry is disabled or lacks a PreToolUse command matching every
    tool. Other owner hooks are excluded."""
    entries: dict[str, Json] = {}
    for name in safety_hooks:
        if isinstance(owner, dict) and name not in owner and name in optional_hooks:
            continue
        entry = jget(owner, name)
        groups = jget(entry, "PreToolUse")
        guarding = [
            group
            for group in (groups if isinstance(groups, list) else [])
            if jget(group, "matcher") in AGY_MATCH_ALL
            and hook_commands({"PreToolUse": [group]})
        ]
        if not isinstance(entry, dict) or entry.get("enabled") is False or not guarding:
            raise AgentctlError(
                f"{source} has no enabled {name!r} hook entry with a PreToolUse "
                'command for every tool (matcher "" or "*"); an agy leaf keeps the owner\'s '
                "safety guards and does not run without them. Refusing."
            )
        entries[name] = entry
    pin = f"env HOME={shlex.quote(str(real_home))} "

    def pinned(value: Json) -> Json:
        if isinstance(value, dict):
            return {
                k: pin + v if k == "command" and isinstance(v, str) else pinned(v)
                for k, v in value.items()
            }
        if isinstance(value, list):
            return [pinned(v) for v in value]
        return value

    return json.dumps(pinned(entries), indent=2) + "\n"


def agy_agent(mode: Mode, schema: bool) -> str:
    return ("leaf-ro" if mode == "read-only" else "leaf-rw") + (
        "-schema" if schema else ""
    )


def agy_agent_file(mode: Mode, schema: bool) -> str:
    """An agy custom agent: exactly these tools (unknown names declare nothing), no
    subagents, MCP servers or skills, and its own command execution policy off."""
    base = AGY_READ_ONLY_TOOLS if mode == "read-only" else AGY_WRITE_TOOLS
    tools = (base[0], *((AGY_SCHEMA_TOOL,) if schema else ()), *base[1:])
    kind = "read-only" if mode == "read-only" else "write-mode"
    return "\n".join(
        [
            "---",
            f"name: {agy_agent(mode, schema)}",
            f"description: Headless {kind} leaf worker launched by agentctl. Never delegates.",
            "tools:",
            *(f"  - {tool}" for tool in tools),
            "mainAgent: true",
            "subagent: false",
            "model: inherit",
            "commandExecutionPolicy: off",
            "mcpServers: []",
            "skills: []",
            "---",
            "",
            (
                "You are a leaf worker running one unit of work for another agent. Work only "
                "with the tools you have. Never start other agents or AI command-line tools."
            ),
            "",
        ]
    )


AGY_AGENT_FILES: Mapping[str, str] = {
    f"{agy_agent(mode, schema)}.md": agy_agent_file(mode, schema)
    for mode in MODES
    for schema in (False, True)
}


def agy_leaf_settings(mode: Mode) -> dict[str, Json]:
    """Per-run agy ``--settings`` (agy refuses to start on an unknown key or a malformed
    value, verified). Every shell command runs inside agy's terminal sandbox: no network,
    the leaf HOME's config read-only, the rest of the host read-only or hidden, and writable
    only the workspace, the run's TMPDIR and the conversation's own folder (verified from
    the sandbox's mount table). There is no command allow rule, because one also lets a
    command leave the sandbox without a prompt (verified with ``command(*)``: the retry
    outside the sandbox reached the network). Read-only denies ``write_file(*)``, which
    mounts the workspace read-only in the sandbox as well (verified: ``touch`` and ``git log
    --output=`` fail on a read-only file system). Write mode auto-approves workspace edits.
    The nested-CLI denies are command patterns: an interpreter or ``bash -c`` gets past them
    (verified), into a sandbox without network."""
    blocked = (*NESTED_AGENT_CLIS, "agentctl", "agentctl.py")
    alternatives = "|".join(re.escape(cli) for cli in blocked)
    deny: list[Json] = [
        *(["write_file(*)"] if mode == "read-only" else []),
        "mcp(*)",
        "read_url(*)",
        "execute_url(*)",
        *(f"command({cli})" for cli in blocked),
        f"command(regex:\\S*/({alternatives}))",
        "command(regex:python3?(\\.[0-9]+)? \\S*agentctl(\\.py)?)",
    ]
    return {
        "agentMode": "" if mode == "read-only" else "accept-edits",
        "toolPermission": AGY_PERMISSION_MODE,
        "allowNonWorkspaceAccess": False,
        "disableSlashCommands": True,
        "enableTerminalSandbox": True,
        "permissions": {"allow": [], "deny": deny},
    }


def agy_home_files(hooks: str) -> dict[Path, str]:
    """The files agentctl owns in the leaf HOME, by path under it: the agent files and
    ``hooks`` as .gemini/config/hooks.json."""
    config = Path(".gemini") / "config"
    return {
        **{config / "agents" / name: text for name, text in AGY_AGENT_FILES.items()},
        config / "hooks.json": hooks,
    }


# What agy itself keeps in a HOME's .gemini beside the config folder. Anything else there
# (AGENTS.md, GEMINI.md, skills/) is personal customization every leaf would load
# (customization-discovery.md, "Where Antigravity looks").
AGY_GEMINI_ENTRIES = frozenset({"config", "antigravity-cli"})


def agy_home_dirs(home: Path) -> tuple[Path, ...]:
    """The folders agentctl writes through in the leaf HOME, outermost first."""
    config = home / ".gemini" / "config"
    return (home, home / ".gemini", config, config / "agents")


def ensure_agy_home(home: Path, hooks: str) -> None:
    """Create the shared agy leaf HOME and (re)write agentctl's files in it (agents, and
    ``hooks`` as its hooks.json). Safe under concurrent starts: an flock serializes the
    writers and every file is replaced atomically, so an agy starting meanwhile never
    reads a partial file. Refuses, before writing anything, when a folder it writes
    through is a symbolic link or a file: a write-mode leaf, whose HOME this is, could have
    pointed it at the owner's own config folder."""
    redirected = [
        d
        for d in agy_home_dirs(home)
        if d.is_symlink() or (d.exists() and not d.is_dir())
    ]
    if redirected:
        raise AgentctlError(
            f"the agy leaf HOME has {', '.join(str(d) for d in redirected)} as a link or a "
            "file where agentctl writes its files through a folder. Inspect and remove it. "
            "Refusing."
        )
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(home / ".agentctl.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for relative, text in agy_home_files(hooks).items():
            path = home / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.is_symlink() or not path.is_file() or path.read_text() != text:
                write_atomic(path, text)


def agy_home_problems(home: Path, hooks: str) -> list[str]:
    """What in the shared agy leaf HOME would reach a leaf beyond agentctl's files (agents,
    and exactly ``hooks`` as hooks.json) and agy's own defaults: other hooks, agents,
    plugins, MCP servers, instruction files, skills or user settings, which a write-mode
    leaf (whose HOME this is) can create. Empty when the HOME is as the two left it."""
    gemini = home / ".gemini"
    config = gemini / "config"
    agents = config / "agents"
    problems = [
        f"{d} is not a plain directory that can be listed"
        for d in agy_home_dirs(home)
        if d.is_symlink() or not d.is_dir() or not os.access(d, os.R_OK | os.X_OK)
    ]
    if problems:
        return problems
    stray = sorted(p.name for p in gemini.iterdir() if p.name not in AGY_GEMINI_ENTRIES)
    if stray:
        problems.append(f"{gemini} also holds {', '.join(stray)}")
    foreign = sorted(p.name for p in agents.iterdir() if p.name not in AGY_AGENT_FILES)
    if foreign:
        problems.append(f"{agents} also holds {', '.join(foreign)}")
    for relative, text in agy_home_files(hooks).items():
        path = home / relative
        if path.is_symlink() or not path.is_file() or path.read_text() != text:
            problems.append(f"{path} is not agentctl's file")
    extra = sorted(p.name for p in config.iterdir() if p.name not in AGY_CONFIG_ENTRIES)
    if extra:
        problems.append(f"{config} also holds {', '.join(extra)}")
    plugins = config / "config.json"
    if plugins.is_file() and json.loads(plugins.read_text() or "{}") not in (
        {},
        AGY_DEFAULT_PLUGINS,
    ):
        problems.append(f"{plugins} changes agy's default plugin set")
    servers = config / "mcp_config.json"
    if servers.is_file() and jget(
        json.loads(servers.read_text() or "{}"), "mcpServers"
    ):
        problems.append(f"{servers} defines MCP servers")
    settings = gemini / "antigravity-cli" / "settings.json"
    if settings.exists():
        problems.append(f"{settings} holds user settings")
    skills = gemini / "antigravity-cli" / "skills"  # the CLI loads skills from here too
    if skills.exists():
        problems.append(f"{skills} holds skills every leaf would load")
    return problems


class AgyAdapter:
    """agy 1.5.8 (Antigravity CLI; spec of 2026-11-13), sandbox verified on 1.5.9. Leaf =
    HOME set to one stable leaf home under the runs directory (no owner hooks, MCP servers,
    skills, plugins or settings) holding agentctl's agent files (no delegation, MCP, skill,
    web or question tools declared) + a per-run ``--settings`` + ``--disable-slash-commands``.
    Shell commands run only inside agy's terminal sandbox (``agy_leaf_settings``); a host
    where it cannot start fails the run at init. Read-only = no write tool, and the
    workspace read-only inside the sandbox. Write mode is not a boundary: agy runs hooks
    outside the sandbox and loads a workspace hooks file as soon as one appears."""

    name = "agy"
    efforts = frozenset({"low", "medium", "high", "xhigh", "max"})
    supports_schema = True
    write_confinement_gap: str | None = (
        "a write-mode leaf can create a hooks file in its workspace (.agents/hooks.json), "
        "and agy loads it during the run and runs its commands outside the terminal sandbox "
        "(both verified); deny rules on the customization folders did not prevent it. "
        "Ordinary shell writes and network stay inside the sandbox"
    )
    settings_file = "agy-settings.json"
    stdin_file = "prompt.jsonl"
    log_file = "agy.log"

    @staticmethod
    def leaf_home(spec: RunSpec) -> Path:
        """Stable across runs: a resume finds its conversation only in the same HOME."""
        return spec.runs_root / AGY_HOME

    def stdin_path(self, spec: RunSpec) -> Path:
        return spec.run_dir / self.stdin_file

    def resolve_binary(self) -> str:
        return resolve_on_path("agy", (Path.home() / ".local" / "bin",))

    def preflight(self, request: RunRequest, binary: str) -> None:
        if request.schema is not None:
            schema: Json = json.loads(request.schema)
            if jget(schema, "type") != "object":
                raise AgentctlError(
                    'agy structured output needs a JSON Schema whose root is {"type": "object"}'
                )
        # No flag or setting keeps workspace hooks, MCP servers or agents out of a leaf.
        refused = agy_refused_customizations(request.cwd)
        if refused:
            raise AgentctlError(
                f"the workspace carries agy customizations a leaf must not load: "
                f"{', '.join(str(p) for p in refused)}. agy would run its hooks, MCP servers "
                "and plugins in the leaf, outside the terminal sandbox and read-only "
                "included, and a workspace agent can replace the leaf's own (both verified). "
                "Refusing; start the leaf in a workspace without them."
            )

    @staticmethod
    def leaf_hooks() -> str:
        """The leaf's hooks.json text, from configured safety hooks else '{}'."""
        hook_cfg = load_config().agy_hooks
        if hook_cfg is None:
            return "{}\n"
        source = hook_cfg.source
        if not source.is_file():
            raise AgentctlError(
                f"{source} is missing: it holds the {hook_cfg.hooks!r} hooks an agy leaf "
                "keeps. Refusing."
            )
        owner: Json = json.loads(source.read_text())
        return agy_safety_hooks(
            owner, source, Path.home(), hook_cfg.hooks, hook_cfg.optional
        )

    def prepare(self, spec: RunSpec) -> None:
        ensure_agy_home(self.leaf_home(spec), self.leaf_hooks())
        (spec.run_dir / self.settings_file).write_text(
            json.dumps(agy_leaf_settings(spec.mode), indent=2) + "\n"
        )
        # agy's log names the signed-in Google account: readable by the owner only.
        (spec.run_dir / self.log_file).touch(mode=0o600)
        # One stream-json user message: the prompt never reaches argv.
        message = {
            "event": "user",
            "message": {"content": spec.prompt_path.read_text()},
        }
        self.stdin_path(spec).write_text(json.dumps(message) + "\n")

    def build_argv(self, spec: RunSpec) -> list[str]:
        schema = (
            ["--json-schema", str(spec.schema_path)]
            if spec.schema_path is not None
            else []
        )
        conversation = (
            ["--conversation", spec.resume] if spec.resume is not None else []
        )
        return [
            spec.binary,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--model",
            spec.model,
            "--effort",
            spec.effort,
            "--agent",
            agy_agent(spec.mode, spec.schema is not None),
            "--settings",
            str(spec.run_dir / self.settings_file),
            "--disable-slash-commands",
            "--log-file",
            str(spec.run_dir / self.log_file),
            *schema,
            *conversation,
        ]

    def env_overrides(self, spec: RunSpec) -> Mapping[str, str | None]:
        return {
            "HOME": str(self.leaf_home(spec)),
            **{name: None for name in AGY_UNSET_ENV},
        }

    def inherited_env(self, spec: RunSpec) -> frozenset[str]:
        # The login is the keyring (Secret Service on the session bus) when no SSH_* is set.
        return frozenset({"DBUS_SESSION_BUS_ADDRESS"})

    def verify_run(self, spec: RunSpec, env: Mapping[str, str]) -> None:
        home = self.leaf_home(spec)
        hooks = self.leaf_hooks()
        problems = agy_home_problems(home, hooks)
        if problems:
            raise AgentctlError(
                f"the agy leaf HOME {home} holds more than agentctl and agy put there: "
                f"{'; '.join(problems)}. A leaf would load it; inspect and remove it. Refusing."
            )
        unstartable = unstartable_hooks(hook_commands(json.loads(hooks)), env)
        if unstartable:
            raise AgentctlError(
                "an agy safety hook cannot start in the leaf environment (its "
                "program is not on PATH or a path it names does not exist). A hook that "
                "cannot start blocks nothing. Refusing."
            )
        # Zero-cost and run in the leaf environment: proves its login and the model id.
        listing = subprocess.run(
            [spec.binary, "models"],
            cwd=spec.cwd,
            env=dict(env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=CHECK_TIMEOUT_S,
            check=False,
        )
        if listing.returncode != 0:
            signed_out = "sign in" in (listing.stdout + listing.stderr).lower()
            raise AgentctlError(
                f"`agy models` exited {listing.returncode} in the leaf environment"
                + (
                    " (not signed in: the leaf uses the keyring login, without SSH_*)"
                    if signed_out
                    else ""
                )
                + "; cannot confirm the login or the model. Refusing."
            )
        refusal = agy_model_refusal(spec.model, spec.effort, listing.stdout)
        if refusal is not None:
            raise AgentctlError(refusal)

    def veto(
        self, spec: RunSpec, events: Sequence[Event], record: dict[str, Json]
    ) -> str | None:
        """The init record (first line) must show the leaf agent, the sandboxed permission
        mode, and on a resume the requested conversation: agy silently starts a fresh one
        for a missing id."""
        if jstr(record.get("event")) != "init":
            return None
        conversation = jstr(record.get("conversation_id"))
        agent = jstr(jget(record, "init", "agent"))
        wanted = agy_agent(spec.mode, spec.schema is not None)
        mode = jstr(jget(record, "init", "permission_mode"))
        problems: list[str] = []
        if spec.resume is not None and conversation != spec.resume:
            problems.append(
                f"asked to resume conversation {spec.resume}, agy started {conversation}"
            )
        if agent != wanted:
            problems.append(f"agent {agent!r}, expected {wanted!r}")
        if mode != AGY_PERMISSION_MODE:
            problems.append(
                f"permission mode {mode!r}, expected {AGY_PERMISSION_MODE!r} (agy reports "
                "another mode when its terminal sandbox cannot start on the host: "
                "references/adapters.md, Antigravity)"
            )
        return "leaf check on init: " + "; ".join(problems) if problems else None

    def parse_record(self, record: dict[str, Json]) -> list[Event]:
        match jstr(record.get("event")):
            case "init":
                return [
                    Event("session", session_id=jstr(record.get("conversation_id")))
                ]
            case "step_update":
                return agy_step(record.get("step_update"))
            case "result":
                return agy_result(record.get("result"))
            case _:
                return []

    def final_message(self, spec: RunSpec, events: Sequence[Event]) -> str | None:
        if spec.schema is not None:
            return structured_output(events)
        # result.denied_actions arrive after the answer text: they must not hide it.
        return closing_message(
            [e for e in events if not (e.kind == "tool_end" and e.name == DENIED)]
        )

    def outcome(
        self, spec: RunSpec, events: Sequence[Event], exit_code: int | None
    ) -> Outcome:
        resumed_elsewhere = (
            spec.resume is not None and session_of(events) != spec.resume
        )
        if exit_code != 0 or has_error(events) or resumed_elsewhere:
            return "failed"
        done = last_done(events)
        if done is None:
            return "incomplete"  # e.g. empty stdin: init only, exit 0 (verified)
        if done.text in AGY_CANCELLED:
            return "cancelled"
        # A soft denial ends the turn with SUCCESS and exit 0 (verified): incomplete.
        if (
            done.text != "SUCCESS"
            or has_denial(events)
            or not (self.final_message(spec, events) or "").strip()
        ):
            return "incomplete"
        return "ok"


def agy_model_refusal(model: str, effort: str, listing: str) -> str | None:
    """Why agy would reject ``--model model --effort effort``, from `agy models`, whose
    ids are ``<base>-<effort>``; None when that id is listed."""
    ids = {line.partition("\t")[0].strip() for line in listing.splitlines()} - {""}
    if f"{model}-{effort}" in ids:
        return None
    offered = sorted(
        i.removeprefix(f"{model}-")
        for i in ids
        if i.startswith(f"{model}-")
        and i.removeprefix(f"{model}-") in AgyAdapter.efforts
    )
    if offered:
        return f"agy model {model!r} offers effort {', '.join(offered)}, not {effort!r}. Refusing."
    if model in ids:
        return (
            f"agy model {model!r} already names an effort; pass its base id with --effort "
            "(`agy models` lists <base>-<effort>). Refusing."
        )
    return f"`agy models` does not list {model!r} at any effort. Refusing."


def agy_step(step: Json) -> list[Event]:
    state = jstr(jget(step, "state"))
    events: list[Event] = []
    match jstr(jget(step, "step_type")):
        case "agent_response":
            delta = jstr(jget(step, "text_delta"))
            if delta:
                events.append(Event("message", text=delta, partial=True))
        case "tool":
            events.extend(agy_tool(step, state))
        case "finish":
            events.append(Event("tool_start", name=AGY_SCHEMA_TOOL))
        case _:
            pass  # user_input, system_message, checkpoint, unknown (injected notices)
    usage = jget(step, "usage")
    if state == "DONE" and isinstance(usage, dict):
        # Per model call; result.usage instead is cumulative over the whole conversation.
        events.append(
            Event(
                "usage",
                usage=Usage(
                    jint(usage.get("input_tokens")) or 0,
                    jint(usage.get("cache_read_tokens")) or 0,
                    jint(usage.get("output_tokens")) or 0,
                    jint(usage.get("thinking_tokens")) or 0,
                ),
            )
        )
    return events


def agy_tool(step: Json, state: str | None) -> list[Event]:
    tool = (
        jstr(jget(step, "tool_name")) or jstr(jget(step, "tool_info", "name")) or "tool"
    )
    parameters = jget(step, "tool_info", "parameters")
    command = jstr(jget(parameters, "CommandLine")) or ""
    if state == "ACTIVE":
        if tool == "run_command":
            return [Event("command_start", name=command)]
        return [Event("tool_start", name=tool, text=tool_target(parameters))]
    error = jstr(jget(step, "tool_info", "error", "message"))
    output = jstr(jget(step, "tool_info", "output")) or ""
    if tool == "run_command":
        # No structured exit code: the output text carries it. A soft-denied call has
        # neither output nor error (only result.denied_actions tells).
        ran = AGY_COMMAND_RE.search(output)
        return [
            Event(
                "command_end",
                name=command,
                exit_code=int(ran.group(1)) if ran else None,
                text=error or (ran.group(2) if ran else output),
            )
        ]
    return [
        Event(
            "tool_end",
            name="error" if state == "ERROR" else "completed",
            text=error or output,
        )
    ]


def agy_result(result: Json) -> list[Event]:
    status = jstr(jget(result, "status")) or ""
    finished = jstr(jget(result, "finished_reason"))
    events: list[Event] = []
    if status in ("ERROR", "INVALID") or finished == "error":
        events.append(Event("error", text=jstr(jget(result, "error")) or status))
    denied = jget(result, "denied_actions")
    for action in denied if isinstance(denied, list) else []:
        events.append(
            Event(
                "tool_end",
                name=DENIED,
                text=f"{jstr(jget(action, 'action'))} ({jstr(jget(action, 'display_name'))})",
            )
        )
    if (structured := jget(result, "structured_output")) is not None:
        events.append(
            Event("message", name=STRUCTURED_OUTPUT, text=json.dumps(structured))
        )
    events.append(Event("done", text=finished or status))
    return events


ADAPTERS: Mapping[str, Adapter] = {
    adapter.name: adapter
    for adapter in (
        CodexAdapter(),
        GrokAdapter(),
        OpenCodeAdapter(),
        ClaudeAdapter(),
        AgyAdapter(),
    )
}


def resolve_on_path(program: str, extra_dirs: Sequence[Path]) -> str:
    found = shutil.which(program) or next(
        (str(d / program) for d in extra_dirs if (d / program).is_file()), None
    )
    if found is None:
        raise AgentctlError(f"{program} is not installed or not on PATH")
    return str(Path(found).resolve())


# --------------------------------------------------------------------- run setup


def xdg_config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config").expanduser()


def xdg_state_home() -> Path:
    return Path(
        os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    ).expanduser()


@dataclass(frozen=True, slots=True)
class ClaudeHooksConfig:
    """Configured host safety hooks copied into Claude Code leaf runs."""

    source: Path
    hooks: Mapping[str, tuple[str, ...]]
    optional: frozenset[str]


@dataclass(frozen=True, slots=True)
class AgyHooksConfig:
    """Configured host safety hooks copied into Antigravity leaf runs."""

    source: Path
    hooks: tuple[str, ...]
    optional: frozenset[str]


@dataclass(frozen=True, slots=True)
class AgentctlConfig:
    """Optional user defaults read from ``~/.config/agentctl/config.json``."""

    runs_dir: str | None = None
    tmux_session: str | None = None
    claude_hooks: ClaudeHooksConfig | None = None
    agy_hooks: AgyHooksConfig | None = None


def config_file_path() -> tuple[Path, bool]:
    """Return ``(path, required)`` for the core agentctl config file."""
    configured = os.environ.get("AGENTCTL_CONFIG_FILE")
    if configured:
        return Path(configured).expanduser(), True
    return xdg_config_home() / "agentctl" / "config.json", False


def _parse_str_list(raw: Json, label: str, source: Path) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise AgentctlError(f"{source}: {label} must be a list of non-empty strings")
    items: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise AgentctlError(f"{source}: {label} must be a list of non-empty strings")
        items.append(item)
    return tuple(items)


def _parse_hook_event_map(
    raw: Json, label: str, source: Path
) -> dict[str, tuple[str, ...]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise AgentctlError(f"{source}: {label} must be an object mapping events to script names")
    return {
        event: _parse_str_list(scripts, f"{label}.{event}", source)
        for event, scripts in raw.items()
    }


def _parse_claude_hooks_config(entry: Json, source: Path) -> ClaudeHooksConfig | None:
    if entry is None:
        return None
    if not isinstance(entry, dict):
        raise AgentctlError(f"{source}: claude_hooks must be an object")
    unknown = sorted(set(entry) - {"source", "required", "optional"})
    if unknown:
        raise AgentctlError(
            f"{source}: unsupported key(s) in claude_hooks: {', '.join(unknown)}"
        )
    raw_src = entry.get("source")
    if raw_src is not None and (not isinstance(raw_src, str) or not raw_src.strip()):
        raise AgentctlError(f"{source}: claude_hooks.source must be a non-empty path string")
    hook_source = (
        Path(raw_src).expanduser()
        if isinstance(raw_src, str)
        else Path.home() / ".claude" / "settings.json"
    )
    required = _parse_hook_event_map(entry.get("required"), "claude_hooks.required", source)
    optional = _parse_hook_event_map(entry.get("optional"), "claude_hooks.optional", source)
    required_scripts = {s for scripts in required.values() for s in scripts}
    optional_scripts = {s for scripts in optional.values() for s in scripts}
    overlap = sorted(required_scripts & optional_scripts)
    if overlap:
        raise AgentctlError(
            f"{source}: claude_hooks lists script(s) in both required and optional: "
            f"{', '.join(overlap)}"
        )
    combined: dict[str, list[str]] = {e: list(s) for e, s in required.items()}
    for event, scripts in optional.items():
        bucket = combined.setdefault(event, [])
        for script in scripts:
            if script not in bucket:
                bucket.append(script)
    if not any(combined.values()):
        raise AgentctlError(
            f"{source}: claude_hooks must name at least one hook script in required or optional"
        )
    return ClaudeHooksConfig(
        hook_source,
        {e: tuple(s) for e, s in combined.items() if s},
        frozenset(optional_scripts),
    )


def _parse_hook_name_list(raw: Json, label: str, source: Path) -> tuple[str, ...]:
    if raw is None:
        return ()
    return _parse_str_list(raw, label, source)


def _parse_agy_hooks_config(entry: Json, source: Path) -> AgyHooksConfig | None:
    if entry is None:
        return None
    if not isinstance(entry, dict):
        raise AgentctlError(f"{source}: agy_hooks must be an object")
    unknown = sorted(set(entry) - {"source", "required", "optional"})
    if unknown:
        raise AgentctlError(
            f"{source}: unsupported key(s) in agy_hooks: {', '.join(unknown)}"
        )
    raw_src = entry.get("source")
    if raw_src is not None and (not isinstance(raw_src, str) or not raw_src.strip()):
        raise AgentctlError(f"{source}: agy_hooks.source must be a non-empty path string")
    hook_source = (
        Path(raw_src).expanduser()
        if isinstance(raw_src, str)
        else Path.home() / ".gemini" / "config" / "hooks.json"
    )
    required = _parse_hook_name_list(entry.get("required"), "agy_hooks.required", source)
    optional = _parse_hook_name_list(entry.get("optional"), "agy_hooks.optional", source)
    overlap = sorted(set(required) & set(optional))
    if overlap:
        raise AgentctlError(
            f"{source}: agy_hooks lists hook(s) in both required and optional: "
            f"{', '.join(overlap)}"
        )
    hooks = tuple(dict.fromkeys([*required, *optional]))
    if not hooks:
        raise AgentctlError(
            f"{source}: agy_hooks must name at least one hook entry in required or optional"
        )
    return AgyHooksConfig(hook_source, hooks, frozenset(optional))


def parse_agentctl_config(data: Json, source: Path) -> AgentctlConfig:
    if not isinstance(data, dict):
        raise AgentctlError(f"{source} must be a JSON object")
    unknown = sorted(set(data) - {"runs_dir", "tmux_session", "claude_hooks", "agy_hooks"})
    if unknown:
        raise AgentctlError(f"{source}: unsupported key(s): {', '.join(unknown)}")
    raw_runs = data.get("runs_dir")
    if raw_runs is not None and (not isinstance(raw_runs, str) or not raw_runs.strip()):
        raise AgentctlError(f"{source}: runs_dir must be a non-empty string")
    raw_session = data.get("tmux_session")
    if raw_session is not None and (not isinstance(raw_session, str) or not raw_session.strip()):
        raise AgentctlError(f"{source}: tmux_session must be a non-empty string")
    return AgentctlConfig(
        runs_dir=raw_runs if isinstance(raw_runs, str) else None,
        tmux_session=raw_session if isinstance(raw_session, str) else None,
        claude_hooks=_parse_claude_hooks_config(data.get("claude_hooks"), source),
        agy_hooks=_parse_agy_hooks_config(data.get("agy_hooks"), source),
    )


def load_config() -> AgentctlConfig:
    """Load optional defaults and safety-hook opt-ins from ``config.json``."""
    path, required = config_file_path()
    if not path.is_file():
        if required:
            raise AgentctlError(f"config file {path} does not exist")
        return AgentctlConfig()
    try:
        data: Json = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise AgentctlError(f"cannot read config file {path}: {exc}") from exc
    return parse_agentctl_config(data, path)


def runs_dir() -> Path:
    configured = os.environ.get("AGENTCTL_RUNS_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    cfg_dir = load_config().runs_dir
    if cfg_dir is not None:
        return Path(cfg_dir).expanduser().resolve()
    return (xdg_state_home() / "agentctl" / "runs").resolve()


def tmux_session() -> str:
    return os.environ.get("AGENTCTL_TMUX_SESSION") or load_config().tmux_session or "agents"


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def is_within(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


@dataclass(frozen=True, slots=True)
class RoutedSetting:
    """The setting a start runs with, and the task route behind it when the start named one."""

    setting: Setting
    task: str | None = None
    step_up: bool = False
    overrides: tuple[str, ...] = ()


def routes_config_path() -> tuple[Path, bool]:
    """Return ``(path, required)`` for custom task routes."""
    configured = os.environ.get("AGENTCTL_ROUTES_FILE")
    if configured:
        return Path(configured).expanduser(), True
    return xdg_config_home() / "agentctl" / "routes.json", False


def _parse_route_setting(
    entry: Json, harness: str, label: str, source: Path
) -> Setting:
    if not isinstance(entry, dict):
        raise AgentctlError(f"{source}: {label} must be an object")
    model = jstr(entry.get("model"))
    effort = jstr(entry.get("effort"))
    if not model:
        raise AgentctlError(f"{source}: {label}.model must be a non-empty string")
    if effort is None or effort not in ADAPTERS[harness].efforts:
        allowed = ", ".join(sorted(ADAPTERS[harness].efforts))
        raise AgentctlError(
            f"{source}: {label}.effort {effort!r} must be one of {allowed}"
        )
    return Setting(model, effort)


def parse_routes_config(data: Json, source: Path) -> dict[str, dict[str, Route]]:
    """Validate and decode user-defined routes from ``routes.json``."""
    if not isinstance(data, dict):
        raise AgentctlError(f"{source}: routes config must be a JSON object")
    parsed: dict[str, dict[str, Route]] = {}
    for harness, classes in data.items():
        if harness == "$schema":
            continue
        if harness not in ADAPTERS:
            raise AgentctlError(f"{source}: unknown harness {harness!r}")
        if not isinstance(classes, dict):
            raise AgentctlError(f"{source}: {harness} routes must be an object")
        harness_routes: dict[str, Route] = {}
        for task, entry in classes.items():
            if task not in TASK_CLASSES:
                raise AgentctlError(f"{source}: {harness} has unknown task class {task!r}")
            if not isinstance(entry, dict):
                raise AgentctlError(f"{source}: {harness}.{task} must be an object")
            unknown = set(entry) - {"model", "effort", "step_up"}
            if unknown:
                raise AgentctlError(
                    f"{source}: {harness}.{task} has unexpected key(s): "
                    f"{', '.join(sorted(unknown))}"
                )
            first = _parse_route_setting(entry, harness, f"{harness}.{task}", source)
            raw_step_up = entry.get("step_up")
            step_up: Setting | None = None
            if raw_step_up is not None:
                if not isinstance(raw_step_up, dict):
                    raise AgentctlError(
                        f"{source}: {harness}.{task}.step_up must be an object"
                    )
                extra = set(raw_step_up) - {"model", "effort"}
                if extra:
                    raise AgentctlError(
                        f"{source}: {harness}.{task}.step_up has unexpected key(s): "
                        f"{', '.join(sorted(extra))}"
                    )
                step_up = _parse_route_setting(
                    raw_step_up, harness, f"{harness}.{task}.step_up", source
                )
            harness_routes[task] = Route(first, step_up)
        parsed[harness] = harness_routes
    return parsed


def load_task_routes() -> dict[str, dict[str, Route]]:
    """Return built-in TASK_ROUTES merged with optional ``routes.json`` overrides."""
    merged: dict[str, dict[str, Route]] = {
        harness: dict(routes) for harness, routes in TASK_ROUTES.items()
    }
    path, required = routes_config_path()
    if not path.exists():
        if required:
            raise AgentctlError(
                f"routes file {path} (AGENTCTL_ROUTES_FILE) does not exist"
            )
        return merged
    try:
        data: Json = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise AgentctlError(f"cannot read routes file {path}: {exc}") from exc
    for harness, routes in parse_routes_config(data, path).items():
        merged.setdefault(harness, {}).update(routes)
    return merged


def route_setting(
    harness: str,
    task: str | None,
    model: str | None,
    effort: str | None,
    step_up: bool,
    routes: Mapping[str, Mapping[str, Route]] | None = None,
) -> RoutedSetting:
    """Resolve a start's model and effort. Required-route harnesses need ``--task``;
    other harnesses take explicit ``--model``/``--effort`` or custom routes from
    ``~/.config/agentctl/routes.json``."""
    effective = load_task_routes() if routes is None else routes
    harness_routes = effective.get(harness) or {}
    if task is None:
        if step_up:
            raise AgentctlError("--step-up needs --task")
        if harness in REQUIRED_TASK_HARNESSES:
            raise AgentctlError(
                f"a {harness} start needs --task CLASS, so the model fits the work "
                f"(`agentctl routes --harness {harness}` lists the classes); add --effort, or "
                "--model with --effort, only for a setting the user named"
            )
        if model is None or effort is None:
            if harness_routes:
                raise AgentctlError(
                    f"pass --task CLASS, or both --model and --effort "
                    f"(`agentctl routes --harness {harness}` lists configured classes)"
                )
            raise AgentctlError(f"pass both --model and --effort ({harness} has no task routes)")
        return RoutedSetting(Setting(model, effort))
    if not harness_routes:
        remedy = (
            "drop --task"
            if model is not None and effort is not None
            else "drop --task and pass --model and --effort"
        )
        available = ", ".join(sorted(name for name, r in effective.items() if r))
        raise AgentctlError(
            f"{harness} has no task routes (they exist for: {available}; "
            f"configure custom ones in ~/.config/agentctl/routes.json): {remedy}"
        )
    route = harness_routes.get(task)
    if route is None:
        raise AgentctlError(
            f"{harness} has no {task!r} route: "
            f"`agentctl routes --harness {harness}` lists its classes"
        )
    chosen = route.step_up if step_up else route.first
    if chosen is None:
        raise AgentctlError(
            f"{harness} task {task!r} has no step-up route: escalate in the calling harness"
        )
    if model is not None and effort is None:
        raise AgentctlError(
            "with --task, --model also needs --effort: a route's effort belongs to its model"
        )
    return RoutedSetting(
        Setting(
            chosen.model if model is None else model,
            chosen.effort if effort is None else effort,
        ),
        task,
        step_up,
        tuple(name for name, value in (("model", model), ("effort", effort)) if value is not None),
    )


def route_notice(harness: str, routed: RoutedSetting) -> str | None:
    """The stderr line a routed start prints: the setting its task class chose. A start that
    names its own model prints nothing, as before task routes existed."""
    if routed.task is None:
        return None
    step = " (step-up)" if routed.step_up else ""
    overridden = f"; the caller set {' and '.join(routed.overrides)}" if routed.overrides else ""
    return f"agentctl: task {routed.task}{step} -> {harness}:{routed.setting}{overridden}"


def validate_request(request: RunRequest, adapter: Adapter, runs: Path) -> None:
    """Core refusals that hold for every harness."""
    if not UNIT_RE.match(request.unit):
        raise AgentctlError(f"unit {request.unit!r} must match {UNIT_RE.pattern}")
    if request.mode not in MODES:
        raise AgentctlError(f"mode must be one of {', '.join(MODES)}")
    if request.effort not in adapter.efforts:
        raise AgentctlError(
            f"{adapter.name} effort must be one of {', '.join(sorted(adapter.efforts))}"
        )
    if not request.cwd.is_dir():
        raise AgentctlError(f"workspace {request.cwd} is not a directory")
    if is_within(runs.resolve(), request.cwd):
        raise AgentctlError(
            f"workspace {request.cwd} contains the runs directory {runs}; the child's TMPDIR "
            "would be inside the workspace, which sandboxes treat as writable. Refusing."
        )
    temp_root = next(
        (r for r in SYSTEM_TEMP_ROOTS if is_within(request.cwd, r.resolve())), None
    )
    if temp_root is not None:
        raise AgentctlError(
            f"workspace {request.cwd} is under {temp_root}, which harness sandboxes treat as "
            "writable even in read-only mode. Use a workspace outside system temp dirs."
        )
    if request.schema is not None and not adapter.supports_schema:
        raise AgentctlError(
            f"{adapter.name} has no headless structured-output flag; drop --schema"
        )
    if request.schema is not None:
        try:
            json.loads(request.schema)
        except json.JSONDecodeError as exc:
            raise AgentctlError(f"--schema is not valid JSON: {exc}") from exc
    if (
        request.mode == "write"
        and adapter.write_confinement_gap
        and not request.allow_unconfined_write
    ):
        raise AgentctlError(
            f"{adapter.name} cannot confine shell writes to the workspace: "
            f"{adapter.write_confinement_gap}. Pass --allow-unconfined-write to accept that."
        )
    if request.timeout_s is not None and not (
        math.isfinite(request.timeout_s) and request.timeout_s > 0
    ):
        raise AgentctlError("--timeout must be a positive, finite number of seconds")
    if request.resume is not None:
        busy = [
            v.run_dir
            for v in list_runs(runs, include_all=True)
            if v.state == "running"
            and v.spec.harness == request.harness
            and request.resume in (v.spec.resume, v.session_id, v.spec.run_uuid)
        ]
        if busy:
            raise AgentctlError(
                f"session {request.resume} is already active in {busy[0]}; resumes of one "
                "session must be serialized."
            )


def create_run(
    request: RunRequest,
    adapter: Adapter,
    binary: str,
    runs: Path,
    environ: Mapping[str, str] = os.environ,
) -> RunSpec:
    """Validate, create the run directory, write per-run files, verify them against the
    child environment derived from ``environ`` (the caller's), then write spec.json."""
    runs = runs.resolve()
    with resume_lock(runs, request):
        validate_request(request, adapter, runs)
        prior_input = resumed_session_input(runs, request)
        adapter.preflight(request, binary)
        return write_new_run(request, adapter, binary, runs, prior_input, environ)


@contextlib.contextmanager
def resume_lock(runs: Path, request: RunRequest) -> Iterator[None]:
    """For a resume, hold an exclusive lock on its session from the busy check until
    spec.json exists, so concurrent resumes of one session serialize: the later start
    sees the earlier run as active and is refused. A fresh session needs no lock."""
    if request.resume is None:
        yield
        return
    session = hashlib.sha256(
        f"{request.harness}\0{request.resume}".encode()
    ).hexdigest()
    with runs_lock(runs / ".locks" / f"resume-{session[:32]}.lock", None):
        yield


def launch_lock(runs: Path, session: str) -> Path:
    """The lock file that serializes opening windows in tmux session ``session`` among
    starts sharing the runs directory ``runs``."""
    digest = hashlib.sha256(session.encode()).hexdigest()
    return runs / ".locks" / f"tmux-{digest[:32]}.lock"


@contextlib.contextmanager
def runs_lock(path: Path, timeout_s: float | None) -> Iterator[None]:
    """Hold the exclusive flock on ``path`` for the block; agentctl processes take it in
    turn. With ``timeout_s`` None wait as long as it takes; otherwise give up after that
    many seconds with an AgentctlError naming the file. Closing the file releases the
    lock on every path out of the block."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as handle:
        if timeout_s is None:
            fcntl.flock(handle, fcntl.LOCK_EX)
        else:
            deadline = time.monotonic() + timeout_s
            while not try_lock(handle):
                if time.monotonic() > deadline:
                    raise AgentctlError(
                        f"another agentctl start holds the lock {path}; "
                        f"gave up after {timeout_s:g} s"
                    )
                time.sleep(0.05)
        yield


def try_lock(handle: TextIO) -> bool:
    """Take the exclusive flock on ``handle`` if nobody holds it; whether it was taken."""
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def resumed_session_input(runs: Path, request: RunRequest) -> int | None:
    """Input tokens of the latest finished agentctl run of the session a start resumes
    (from its ``result.json``): the history the next turn re-sends. None for a fresh start
    or for a session agentctl never recorded."""
    if request.resume is None:
        return None
    for view in list_runs(runs, include_all=True):
        if (
            view.state not in ("running", "died")
            and view.spec.harness == request.harness
            and request.resume
            in (view.session_id, view.spec.resume, view.spec.run_uuid)
        ):
            return view.usage.input
    return None


def large_resume_notice(spec: RunSpec) -> str | None:
    """One stderr line for a resume whose session already re-sends more than
    RESUME_INPUT_WARN input tokens per turn, else None. It only informs: a fresh session
    briefed by pointer carries the same facts for its fixed context alone."""
    if spec.resume_prior_input is None or spec.resume_prior_input <= RESUME_INPUT_WARN:
        return None
    return (
        f"agentctl: large resume: session {spec.resume} re-sent "
        f"{spec.resume_prior_input:,} input tokens on its last turn, above "
        f"{RESUME_INPUT_WARN:,}; every resume re-sends the whole history, so consider a "
        "fresh session briefed by pointer."
    )


def claude_tmp_roots() -> tuple[Path, ...]:
    """Prefer explicit short-path override or XDG_RUNTIME_DIR, falling back to /var/tmp."""
    candidates: list[Path] = []
    for var in ("AGENTCTL_SHORT_TMP_ROOT", "XDG_RUNTIME_DIR"):
        raw = os.environ.get(var)
        if raw:
            candidates.append(Path(raw).expanduser())
    candidates.append(Path("/var/tmp"))
    return tuple(candidates)


def short_tmp_name(spec: RunSpec) -> str:
    key = os.fsencode(spec.run_dir) + b"\0" + spec.run_uuid.encode()
    return ".agentctl-c-" + hashlib.sha256(key).hexdigest()[:20]


def create_run_tmp(spec: RunSpec) -> RunSpec:
    """Reserve private scratch. Long Claude runs use a short physical path with a
    backlink in the run directory. The child receives the physical spelling."""
    if spec.harness != "claude" or len(os.fsencode(spec.tmpdir)) <= CLAUDE_TMPDIR_MAX_BYTES:
        spec.tmpdir.mkdir(mode=0o700)
        return spec
    for root in claude_tmp_roots():
        tmpdir = root / short_tmp_name(spec)
        if (
            len(os.fsencode(tmpdir)) > CLAUDE_TMPDIR_MAX_BYTES
            or root.resolve() != root
            or is_within(tmpdir, spec.cwd)
        ):
            continue
        try:
            parent = root.stat()
            if parent.st_uid not in (0, os.getuid()) or (
                parent.st_mode & 0o022
                and not (parent.st_uid == 0 and parent.st_mode & stat.S_ISVTX)
            ):
                continue
            tmpdir.mkdir(mode=0o700)
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            continue
        try:
            spec.tmpdir.symlink_to(tmpdir, target_is_directory=True)
        except BaseException:
            tmpdir.rmdir()
            raise
        return dataclasses.replace(spec, short_tmpdir=tmpdir)
    raise AgentctlError("Claude needs a short, private temporary directory for its sandbox bridge")


def write_new_run(
    request: RunRequest,
    adapter: Adapter,
    binary: str,
    runs: Path,
    prior_input: int | None,
    environ: Mapping[str, str],
) -> RunSpec:
    runs.mkdir(parents=True, exist_ok=True)
    run_dir = new_run_dir(runs, request.unit)
    spec = RunSpec(
        harness=adapter.name,
        model=request.model,
        effort=request.effort,
        mode=request.mode,
        unit=request.unit,
        cwd=request.cwd,
        run_dir=run_dir,
        run_uuid=str(uuid.uuid4()),
        binary=binary,
        created_at=utc_now(),
        schema=request.schema,
        timeout_s=request.timeout_s,
        resume=request.resume,
        allow_unconfined_write=request.allow_unconfined_write,
        allow_training_data=request.allow_training_data,
        resume_prior_input=prior_input,
        task=request.task,
        task_step_up=request.task_step_up,
        route_overrides=request.route_overrides,
    )
    try:
        spec = create_run_tmp(spec)
        spec.prompt_path.write_text(request.prompt)
        if spec.schema_path is not None and spec.schema is not None:
            spec.schema_path.write_text(spec.schema)
        adapter.prepare(spec)
        adapter.verify_run(
            spec,
            child_environment(
                environ, spec, adapter.inherited_env(spec), adapter.env_overrides(spec)
            ),
        )
        record = {
            "agentctl_version": VERSION,
            **{
                k: (str(v) if isinstance(v, Path) else v)
                for k, v in dataclasses.asdict(spec).items()
                if k != "short_tmpdir" or v is not None
            },
            "write_confinement": (
                "workspace"
                if adapter.write_confinement_gap is None
                else f"unconfined: {adapter.write_confinement_gap}"
            ),
            "argv": adapter.build_argv(spec),
            "env_overrides": dict(adapter.env_overrides(spec)),
            "inherited_env": sorted(adapter.inherited_env(spec)),
            "stdin": str(adapter.stdin_path(spec)),
        }
        write_atomic(run_dir / SPEC_FILE, json.dumps(record, indent=2) + "\n")
    # A refused or failed setup leaves no run directory behind; the cause propagates.
    except BaseException:
        shutil.rmtree(run_dir, ignore_errors=True)
        if spec.short_tmpdir is not None:
            shutil.rmtree(spec.short_tmpdir, ignore_errors=True)
        raise
    return spec


def new_run_dir(runs: Path, unit: str) -> Path:
    """Create and return ``<unit>-<UTC stamp>[-n]``; mkdir is the claim, so concurrent
    starts of one unit in the same second each get their own directory."""
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    for n in range(1, 1000):
        candidate = runs / (f"{unit}-{stamp}" + ("" if n == 1 else f"-{n}"))
        try:
            candidate.mkdir()
        except FileExistsError:
            continue
        return candidate
    raise AgentctlError(f"999 runs of unit {unit!r} already exist for {stamp}")


def load_spec(
    run_dir: Path, *, inspect_only: bool = False
) -> tuple[RunSpec, dict[str, Json]]:
    """Read a run record. Only its original directory may supervise or stop a short-path run."""
    record: Json = json.loads((run_dir / SPEC_FILE).read_text())
    if not isinstance(record, dict):
        raise AgentctlError(f"{run_dir / SPEC_FILE} is not a JSON object")

    def text(key: str) -> str:
        value = jstr(record.get(key))
        if value is None:
            raise AgentctlError(f"{run_dir / SPEC_FILE} lacks {key!r}")
        return value

    mode_text = text("mode")
    if mode_text not in MODES:
        raise AgentctlError(f"{run_dir / SPEC_FILE} has unknown mode {mode_text!r}")
    short_tmpdir = jstr(record.get("short_tmpdir"))
    spec = RunSpec(
        harness=text("harness"),
        model=text("model"),
        effort=text("effort"),
        mode="read-only" if mode_text == "read-only" else "write",
        unit=text("unit"),
        cwd=Path(text("cwd")),
        run_dir=Path(text("run_dir")),
        run_uuid=text("run_uuid"),
        binary=text("binary"),
        created_at=text("created_at"),
        schema=jstr(record.get("schema")),
        timeout_s=jnum(record.get("timeout_s")),
        resume=jstr(record.get("resume")),
        allow_unconfined_write=record.get("allow_unconfined_write") is True,
        allow_training_data=record.get("allow_training_data") is True,
        resume_prior_input=jint(record.get("resume_prior_input")),
        short_tmpdir=Path(short_tmpdir) if short_tmpdir is not None else None,
        task=jstr(record.get("task")),
        task_step_up=record.get("task_step_up") is True,
        route_overrides=tuple(
            name for name in jlist(record.get("route_overrides")) if isinstance(name, str)
        ),
    )
    if spec.short_tmpdir is not None and (
        spec.harness != "claude"
        or not spec.short_tmpdir.is_absolute()
        or spec.short_tmpdir.name != short_tmp_name(spec)
        or len(os.fsencode(spec.short_tmpdir)) > CLAUDE_TMPDIR_MAX_BYTES
        or (not inspect_only and spec.short_tmpdir.parent not in claude_tmp_roots())
    ):
        raise AgentctlError(f"{run_dir / SPEC_FILE} has an invalid Claude temporary directory")
    if spec.short_tmpdir is not None and not inspect_only and spec.run_dir != run_dir.resolve():
        raise AgentctlError(f"{run_dir} is a copy or relocation of the original run directory")
    return spec, record


def write_atomic(path: Path, text: str) -> None:
    """Replace ``path`` with ``text`` in one rename. The temporary file is created new
    (O_EXCL) under a name nobody can predict, so a link planted beside ``path`` is never
    written through."""
    handle, tmp = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    with os.fdopen(handle, "w") as out:
        out.write(text)
    os.replace(tmp, path)


# ---------------------------------------------------------------------- renderer


class Renderer:
    """Writes normalized events to a terminal; streaming deltas continue one line."""

    def __init__(self, out: TextIO) -> None:
        self.out = out
        self.color = out.isatty()
        self.detached = False
        self.open_partial: EventKind | None = None
        self.shown_session: str | None = None
        self.note_prefix: str | None = None
        self.suppressed_notes = 0

    def paint(self, code: str, text: str) -> str:
        return f"\x1b[{code}m{text}\x1b[0m" if self.color else text

    def emit(self, text: str) -> None:
        """Write to the terminal; once it is gone (window closed, EIO) stop rendering
        and let recording continue."""
        if self.detached:
            return
        try:
            self.out.write(text)
            self.out.flush()
        except OSError:
            self.detached = True

    def line(self, text: str) -> None:
        self.close_partial()
        self.flush_notes()
        self.emit(text + "\n")

    def flush_notes(self) -> None:
        if self.suppressed_notes:
            count, self.suppressed_notes = self.suppressed_notes, 0
            self.emit(self.paint("2", f"note: (+{count} similar)") + "\n")

    def close_partial(self) -> None:
        if self.open_partial is not None:
            self.emit("\n")
            self.open_partial = None

    def event(self, event: Event) -> None:
        event = dataclasses.replace(
            event,
            text=inert(event.text),
            name=inert(event.name),
            session_id=inert(event.session_id),
        )
        if event.partial:
            if self.open_partial != event.kind:
                self.close_partial()
                label = "message: " if event.kind == "message" else "thinking: "
                self.emit(self.paint("1" if event.kind == "message" else "2", label))
                self.open_partial = event.kind
            self.emit(
                self.paint("2", event.text or "")
                if event.kind == "thinking"
                else event.text or ""
            )
            return
        if event.kind == "session" and event.session_id == self.shown_session:
            return
        if event.kind == "note":
            prefix = (event.text or "").partition(":")[0]
            if prefix == self.note_prefix:
                self.suppressed_notes += 1
                return
            self.line(self.format(event) or "")
            self.note_prefix = prefix
            return
        rendered = self.format(event)
        if rendered is not None:
            self.note_prefix = None
            self.shown_session = (
                event.session_id if event.kind == "session" else self.shown_session
            )
            self.line(rendered)

    def format(self, event: Event) -> str | None:
        match event.kind:
            case "session":
                return self.paint("2", f"session {event.session_id}")
            case "message":
                return self.paint("1", "message: ") + (event.text or "")
            case "thinking":
                return (
                    self.paint("2", "thinking: " + first_lines(event.text, 1))
                    if event.text
                    else None
                )
            case "command_start":
                return self.paint("33", "$ ") + first_lines(event.name, 1)
            case "command_end":
                code = "32" if event.exit_code == 0 else "31"
                return self.paint(code, f"  ↳ exit {event.exit_code}") + self.paint(
                    "2", "  " + first_lines(event.text)
                )
            case "tool_start":
                return self.paint("35", f"⚙ {event.name}") + self.paint(
                    "2", f" {event.text or ''}"
                )
            case "tool_end":
                code = "31" if event.name in ("failed", "error", DENIED) else "2"
                return self.paint(
                    code, f"  ↳ {event.name}: {first_lines(event.text, 1)}"
                )
            case "note":
                return self.paint("2", f"note: {first_lines(event.text, 1)}")
            case "error":
                return self.paint("31", f"error: {event.text}")
            case "usage":
                return None
            case "done":
                if event.usage is None and event.text not in FINAL_STOP_REASONS:
                    return self.paint("2", f"── step end: {event.text}")
                usage = format_usage(event.usage) if event.usage else ""
                return self.paint("32", f"✔ {event.text or 'done'}") + self.paint(
                    "2", f"  {usage}"
                )


FINAL_STOP_REASONS = frozenset({"stop", "end_turn", "completed", "SUCCESS"})
# C0/C1 controls except tab and newline: harness text is untrusted (model output, file
# contents a command printed), and ESC/CSI/OSC sequences would drive the viewer's
# terminal (OSC 52 clipboard writes, title changes, screen clears, overwrites via CR).
TERMINAL_CONTROL_RE = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def inert(text: str | None) -> str | None:
    """``text`` with every terminal control character shown as a ``\\xNN`` escape."""
    if text is None:
        return None
    return TERMINAL_CONTROL_RE.sub(lambda m: f"\\x{ord(m.group()):02x}", text)


def format_usage(usage: Usage) -> str:
    cost = f" ${usage.cost_usd:.4f}" if usage.cost_usd is not None else ""
    return f"in {usage.input} (cached {usage.cached_input}) out {usage.output}{cost}"


# -------------------------------------------------------------------- execution


@dataclass(frozen=True, slots=True)
class RunResult:
    state: FinalState
    exit_code: int | None
    session_id: str | None
    usage: Usage
    started_at: str
    ended_at: str
    duration_s: float
    event_count: int
    last_event_at: str | None
    notes: tuple[str, ...]


# Caller variables every harness inherits: process basics, locale, XDG directories, TLS
# trust and proxies. Anything else (credentials included) reaches a harness only when its
# adapter names it in ``inherited_env``: a leaf's shell tool can print its environment.
BASE_CHILD_ENV = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "COLORTERM", "TZ", "LANG", "LANGUAGE",
    "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME",
    "XDG_CONFIG_DIRS", "XDG_DATA_DIRS",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NIX_SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
})  # fmt: skip


def child_environment(
    base: Mapping[str, str],
    spec: RunSpec,
    inherited: frozenset[str],
    overrides: Mapping[str, Json],
) -> dict[str, str]:
    """The harness environment: allowlisted caller variables, then the adapter's
    overrides (None unsets), then the per-run TMPDIR."""
    env = {
        k: v
        for k, v in base.items()
        if (k in BASE_CHILD_ENV or k.startswith("LC_") or k in inherited)
        and (k not in overrides or overrides[k] is not None)
    }
    env.update({k: v for k, v in overrides.items() if isinstance(v, str)})
    env["TMPDIR"] = str(spec.tmpdir)
    return env


def signal_group(pgid: int, sig: signal.Signals) -> None:
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        return


def group_alive(pgid: int) -> bool:
    """True while any non-zombie process is in process group ``pgid``."""
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            fields = (entry / "stat").read_text().rpartition(")")[2].split()
        except (FileNotFoundError, ProcessLookupError):
            continue
        if int(fields[2]) == pgid and fields[0] not in ("Z", "X"):
            return True
    return False


def holds_run_tmpdir(pid: int, tmpdir: Path) -> bool:
    """Whether process ``pid`` has exactly ``TMPDIR=<tmpdir>``, a run's private temp dir, in
    its environment. False for a process that is gone, a zombie (empty environment),
    another user's or a non-dumpable one."""
    try:
        environ = Path(f"/proc/{pid}/environ").read_bytes()
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return False
    return b"TMPDIR=" + os.fsencode(tmpdir) in environ.split(b"\0")


def processes_of_run(tmpdir: Path) -> list[int]:
    """Live processes of this user whose environment holds exactly ``TMPDIR=<tmpdir>``,
    the run's private temp dir: the harness and everything it started, including
    children that left its process group (setsid, daemons). Blind to a process that
    replaced TMPDIR before exec or made itself unreadable (not dumpable)."""
    return [
        int(entry.name)
        for entry in Path("/proc").iterdir()
        if entry.name.isdigit()
        and int(entry.name) != os.getpid()
        and holds_run_tmpdir(int(entry.name), tmpdir)
    ]


def signal_run_process(pid: int, tmpdir: Path, sig: signal.Signals) -> None:
    """Send ``sig`` to ``pid`` only while it is a process of the run. The pidfd pins one
    process: if the pid was reused after the scan, either the environment check fails or
    the signal goes to the pinned process, which is already gone, and is dropped."""
    try:
        pidfd = os.pidfd_open(pid)
    except ProcessLookupError:
        return
    try:
        if holds_run_tmpdir(pid, tmpdir):
            with contextlib.suppress(ProcessLookupError):
                signal.pidfd_send_signal(pidfd, sig)
    finally:
        os.close(pidfd)


def end_run_processes(tmpdir: Path) -> str | None:
    """End what ``processes_of_run`` finds: SIGTERM, then SIGKILL after the grace period.
    None when nothing was left; otherwise what was found and how it ended."""
    found = processes_of_run(tmpdir)
    if not found:
        return None
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in processes_of_run(tmpdir):
            signal_run_process(pid, tmpdir, sig)
        deadline = time.monotonic() + GRACE_S
        while processes_of_run(tmpdir) and time.monotonic() < deadline:
            time.sleep(0.2)
        if not processes_of_run(tmpdir):
            return f"pids {found} ended by {sig.name}"
    return f"pids {processes_of_run(tmpdir)} still alive after SIGKILL"


def terminate_group(pgid: int, until: Callable[[], bool]) -> str:
    """SIGTERM the group, SIGKILL it after the grace period; return how it ended."""
    signal_group(pgid, signal.SIGTERM)
    for sig, patience in ((None, GRACE_S), (signal.SIGKILL, GRACE_S)):
        if sig is not None:
            signal_group(pgid, sig)
        deadline = time.monotonic() + patience
        while not until() and time.monotonic() < deadline:
            time.sleep(0.1)
        if until():
            return "SIGTERM" if sig is None else "SIGKILL"
    return "still alive after SIGKILL"


def claim_run(run_dir: Path) -> None:
    """Take exclusive ownership of a run for this supervisor; refuse a run that is
    finished or already owned. ``exec.pid`` appears complete or not at all: the record
    is written to a temp file and published with link(2), which fails if it exists."""
    if (run_dir / EXIT_FILE).exists():
        raise AgentctlError(f"{run_dir} already finished; it is never re-run")
    record = f"{os.getpid()} {process_start_ticks(os.getpid())}\n"
    tmp = run_dir / f".{EXEC_PID_FILE}.{os.getpid()}.tmp"
    try:
        tmp.write_text(record)
        os.link(tmp, run_dir / EXEC_PID_FILE)
    except FileExistsError as exc:
        raise AgentctlError(
            f"{run_dir} is already owned by another supervisor"
        ) from exc
    finally:
        tmp.unlink(missing_ok=True)


def write_exit_once(path: Path, text: str) -> None:
    """Publish ``exit`` atomically and exactly once (link fails if it exists)."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text)
    try:
        os.link(tmp, path)
    finally:
        tmp.unlink()


@dataclass(slots=True)
class Stream:
    """Mutable per-run accumulator owned by one supervisor thread."""

    events: list[Event] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    line_count: int = 0
    last_event_at: str | None = None
    # Invocation-local progress only; native counters reset between responses.
    claude_thinking_estimate: int | None = None


def execute(
    run_dir: Path,
    adapter: Adapter,
    environ: Callable[[], Mapping[str, str]],
    out: TextIO,
) -> RunResult:
    """Own the run (exclusively), obtain the caller environment, run the recorded argv,
    stream and record events, then write final.md, result.json and, last and exactly
    once, ``exit``. A supervisor failure kills the harness group and is recorded as
    ``failed`` before it is re-raised."""
    spec, record = load_spec(run_dir)
    claim_run(run_dir)
    renderer = Renderer(out)
    stop_marker = run_dir / STOP_FILE

    def request_stop(_signum: int, _frame: FrameType | None) -> None:
        stop_marker.touch()

    # Held until `exit` is published: SIGTERM/SIGHUP/SIGINT (a closed window, Ctrl-C) turn
    # into a stop request, never into a supervisor death that leaves the run without `exit`.
    previous_handlers = {
        sig: signal.signal(sig, request_stop)
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
    }
    try:
        result, failure = run_and_publish(
            run_dir, spec, record, adapter, environ, renderer, stop_marker
        )
    finally:
        for sig, previous in previous_handlers.items():
            signal.signal(sig, previous)
    if failure is not None:
        raise failure
    renderer.line("")
    renderer.line(
        renderer.paint("1", f"{result.state}  exit {result.exit_code}")
        + renderer.paint(
            "2", f"  {format_usage(result.usage)}  final: {run_dir / FINAL_FILE}"
        )
    )
    renderer.line(
        renderer.paint(
            "2",
            f"Window stays open for scrollback; `agentctl close {run_dir}` removes it.",
        )
    )
    return result


def run_and_publish(
    run_dir: Path,
    spec: RunSpec,
    record: Mapping[str, Json],
    adapter: Adapter,
    environ: Callable[[], Mapping[str, str]],
    renderer: Renderer,
    stop_marker: Path,
) -> tuple[RunResult, BaseException | None]:
    """Spawn and supervise the harness, then publish final.md, result.json and ``exit``.
    Returns the result and the supervisor failure (already recorded) to re-raise."""
    started_wall, started = utc_now(), time.monotonic()
    stream = Stream()
    termination: FinalState | None = None
    stream_incomplete = False
    proc: subprocess.Popen[bytes] | None = None
    env: dict[str, str] = {}
    failure: BaseException | None = None
    try:
        renderer.line(
            renderer.paint(
                "1;36",
                f"agentctl leaf  unit={spec.unit}  "
                f"{spec.harness}:{spec.model}/{spec.effort}  {spec.mode}",
            )
        )
        renderer.line(renderer.paint("2", f"run dir: {run_dir}"))
        recorded_argv = record.get("argv")
        argv = (
            [a for a in recorded_argv if isinstance(a, str)]
            if isinstance(recorded_argv, list)
            else []
        )
        overrides = record.get("env_overrides")
        inherited = record.get("inherited_env")
        env = child_environment(
            environ(),
            spec,
            frozenset(
                n
                for n in (inherited if isinstance(inherited, list) else [])
                if isinstance(n, str)
            ),
            overrides if isinstance(overrides, dict) else {},
        )
        stdin_path = adapter.stdin_path(spec)
        with (
            open(run_dir / EVENTS_FILE, "ab") as events_out,
            open(run_dir / STDERR_FILE, "ab") as err,
            open(stdin_path, "rb") as stdin,
        ):
            try:
                proc = subprocess.Popen(
                    argv,
                    stdin=stdin,
                    stdout=subprocess.PIPE,
                    stderr=err,
                    cwd=spec.cwd,
                    env=env,
                    start_new_session=True,
                )
            except OSError as exc:
                stream.notes.append(f"spawn failed: {exc}")
            if proc is not None:
                write_pid(run_dir / PID_FILE, proc.pid)
                termination, stream_incomplete = supervise(
                    proc,
                    spec,
                    adapter,
                    stream,
                    events_out,
                    renderer,
                    stop_marker,
                    started,
                )
    # Any supervisor failure (KeyboardInterrupt included) must still kill the harness group and
    # publish a failed result before it is re-raised below; nothing is swallowed.
    except BaseException as exc:  # noqa: BLE001
        failure = exc
        stream.notes.append(f"supervisor error: {type(exc).__name__}: {exc}")
        if proc is not None and (proc.poll() is None or group_alive(proc.pid)):
            live = proc
            stream.notes.append(
                "harness group ended by "
                + terminate_group(
                    live.pid,
                    lambda: live.poll() is not None and not group_alive(live.pid),
                )
            )
        escaped = end_run_processes(spec.short_tmpdir or run_dir / TMP_DIR)
        if escaped is not None:
            stream.notes.append(f"processes of the run outside its group: {escaped}")
    exit_code = proc.returncode if proc is not None else None
    if stream_incomplete:
        stream.notes.append(
            "stdout stayed open after the harness exited (escaped descendant); "
            "the stream may be incomplete"
        )
    stream.notes.extend(
        e.text or ""
        for e in stream.events
        if e.kind == "note" and (e.text or "").startswith("non-")
    )
    state: FinalState = "failed"
    final: str | None = None
    if failure is None and proc is not None:
        try:
            outcome = adapter.outcome(spec, stream.events, exit_code)
            final = adapter.final_message(spec, stream.events)
            state = termination or ("incomplete" if stream_incomplete else outcome)
            if (
                state == "timeout"
                and spec.harness == "claude"
                and not any(e.kind == "done" and e.usage is not None for e in stream.events)
                and stream.claude_thinking_estimate is not None
            ):
                stream.notes.append(
                    f"Claude thinking progress at timeout: {stream.claude_thinking_estimate} "
                    "estimated tokens from the last streamed update"
                )
        # e.g. an unreadable final-message file: still publish a failed result, then re-raise.
        except BaseException as exc:  # noqa: BLE001
            failure = exc
            final = None
            stream.notes.append(f"finalization error: {type(exc).__name__}: {exc}")
    result = RunResult(
        state=state,
        exit_code=exit_code,
        session_id=session_of(stream.events),
        usage=total_usage(stream.events),
        started_at=started_wall,
        ended_at=utc_now(),
        duration_s=round(time.monotonic() - started, 3),
        event_count=stream.line_count,
        last_event_at=stream.last_event_at,
        notes=tuple(stream.notes),
    )
    identity = run_identity(spec)
    if spec.harness == "opencode" and result.session_id is not None and identity.model is None:
        identity = opencode_exported_identity(spec, env, result.session_id)
    (run_dir / FINAL_FILE).write_text(final or "")
    write_atomic(
        run_dir / RESULT_FILE,
        json.dumps(
            {
                **dataclasses.asdict(result),
                "stop_reason": (d.text if (d := last_done(stream.events)) else None),
                "harness": spec.harness,
                "model": spec.model,
                "effort": spec.effort,
                "task": spec.task,
                **identity.as_json(spec),
                "mode": spec.mode,
                "unit": spec.unit,
                "final_path": str(run_dir / FINAL_FILE),
                "has_final_message": bool(final),
            },
            indent=2,
        )
        + "\n",
    )
    write_exit_once(
        run_dir / EXIT_FILE, f"{exit_code if exit_code is not None else 'none'}\n"
    )
    return result, failure


def supervise(
    proc: subprocess.Popen[bytes],
    spec: RunSpec,
    adapter: Adapter,
    stream: Stream,
    events_out: BinaryIO,
    renderer: Renderer,
    stop_marker: Path,
    started: float,
) -> tuple[FinalState | None, bool]:
    """Read stdout and enforce stop, timeout and adapter vetoes until the harness has
    exited and its stdout is drained, then end whatever is left in its process group.
    Returns (termination, stream_incomplete); a veto terminates as ``failed``."""
    if proc.stdout is None:
        raise AgentctlError("harness stdout was not captured")
    fd = proc.stdout.fileno()
    selector = selectors.DefaultSelector()
    selector.register(fd, selectors.EVENT_READ)
    pending = b""
    stdout_open = True
    termination: FinalState | None = None
    kill_at: float | None = None
    exited_at: float | None = None
    stream_incomplete = False

    def consume(raw: bytes) -> str | None:
        """Record and render one stdout line; return the adapter's veto of it, if any."""
        events_out.write(raw if raw.endswith(b"\n") else raw + b"\n")
        events_out.flush()
        stream.line_count += 1
        stream.last_event_at = utc_now()
        decoded = stdout_record(raw.decode("utf-8", errors="replace"))
        if (
            spec.harness == "claude"
            and isinstance(decoded, dict)
            and decoded.get("type") == "system"
            and decoded.get("subtype") == "thinking_tokens"
            and (estimate := jint(decoded.get("estimated_tokens"))) is not None
            and estimate > 0
        ):
            stream.claude_thinking_estimate = estimate
        for event in record_events(adapter, decoded):
            stream.events.append(event)
            renderer.event(event)
        return (
            adapter.veto(spec, stream.events, decoded)
            if isinstance(decoded, dict)
            else None
        )

    try:
        while True:
            if stdout_open:
                if selector.select(timeout=POLL_S):
                    chunk = os.read(fd, 65536)
                    if chunk:
                        pending += chunk
                        *complete, pending = pending.split(b"\n")
                        for raw in complete:
                            vetoed = consume(raw + b"\n")
                            if vetoed is not None and termination is None:
                                termination = "failed"  # ended below, like a stop
                                stream.notes.append(
                                    f"ended by the {adapter.name} adapter: {vetoed}"
                                )
                                renderer.line(
                                    renderer.paint(
                                        "31", f"agentctl: ending the run: {vetoed}"
                                    )
                                )
                    else:
                        stdout_open = False
                        selector.unregister(fd)
            else:
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=POLL_S)
            now = time.monotonic()
            parent_running = proc.poll() is None
            if parent_running or group_alive(proc.pid):
                if termination is None and stop_marker.exists():
                    termination = "stopped"
                elif (
                    termination is None
                    and spec.timeout_s is not None
                    and now - started > spec.timeout_s
                ):
                    termination = "timeout"
                if termination is not None and kill_at is None:
                    signal_group(proc.pid, signal.SIGTERM)
                    kill_at = now + GRACE_S
                elif kill_at is not None and now >= kill_at:
                    signal_group(proc.pid, signal.SIGKILL)
                    kill_at = float("inf")
            if parent_running:
                continue
            if not stdout_open:
                break
            exited_at = exited_at if exited_at is not None else now
            if now - exited_at > GRACE_S:
                signal_group(
                    proc.pid, signal.SIGKILL
                )  # stray group members still holding stdout
                stream_incomplete = True
                break
    finally:
        selector.close()
        if pending.strip():
            consume(pending)
        proc.stdout.close()
    if group_alive(
        proc.pid
    ):  # e.g. a background job a shell tool started; never outlives the run
        stream.notes.append(
            "processes left in the harness group after it exited were ended by "
            + terminate_group(proc.pid, lambda: not group_alive(proc.pid))
        )
    escaped = end_run_processes(spec.tmpdir)
    if (
        escaped is not None
    ):  # e.g. an agy run_command child, which runs in its own session
        stream.notes.append(f"processes of the run outside its group: {escaped}")
    return termination, stream_incomplete


# ------------------------------------------------------------ tmux + env handoff


# A tmux client that starts the server seeds the server's global environment with its
# own; keep secrets out of it by giving every client only these (non-secret) variables.
TMUX_CLIENT_ENV = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "SHELL",
    "TMUX",
    "TMUX_TMPDIR",
    "XDG_RUNTIME_DIR",
)


# How long one tmux command run through `tmux()` may take. A healthy server answers in
# milliseconds, but this host's server has hung before, and a hung command must not hang
# a start (which holds the launch lock), `wait` or `close`. The shell lines that start a
# pane call tmux directly and are not bounded by it.
TMUX_TIMEOUT_S = 10.0
# The exit status `tmux()` reports for a command that did not answer in time (as
# timeout(1) does; tmux itself exits 0 or 1). Its outcome is unknown: the server may
# have carried the command out before it stopped answering.
TMUX_NO_ANSWER = 124
# The exit status `tmux()` reports when no tmux is installed (as a shell does).
TMUX_MISSING = 127


def tmux(*args: str) -> subprocess.CompletedProcess[str]:
    """Run one tmux client command. Without tmux on PATH the result is a failure with
    status ``TMUX_MISSING``; after ``TMUX_TIMEOUT_S`` the client is killed and the result
    has status ``TMUX_NO_ANSWER`` and a message that says so."""
    env = {k: os.environ[k] for k in TMUX_CLIENT_ENV if k in os.environ}
    if shutil.which("tmux", path=env.get("PATH")) is None:
        return subprocess.CompletedProcess(
            ["tmux", *args], TMUX_MISSING, "", "tmux is not installed"
        )
    try:
        return subprocess.run(
            ["tmux", *args],
            capture_output=True,
            text=True,
            check=False,
            env=env,
            timeout=TMUX_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            ["tmux", *args],
            TMUX_NO_ANSWER,
            "",
            f"tmux did not answer within {TMUX_TIMEOUT_S:g} s",
        )


def launch_window(spec: RunSpec, session: str, environ: Mapping[str, str]) -> None:
    """Open a detached window running ``_exec`` and hand it the caller's environment
    through a FIFO (kept off argv, disk and the tmux server environment). The session
    check and the open run under a lock that agentctl starts sharing the runs directory
    take in turn (``launch_lock``; released before the handoff, on every path), so no
    other start creates the session in between; a start that cannot get it within
    ``LAUNCH_TIMEOUT_S`` fails, naming the lock file. The lock cannot stop the session
    ending (its last window closing) or a person creating it by hand: a refused open is
    retried once, under the lock, with the command that then fits (``new-window`` if
    the session exists, else ``new-session``); both at that instant still fail the
    start. An open tmux did not answer is not retried, and its outcome is unknown."""
    fifo = spec.run_dir / ENV_FIFO
    os.mkfifo(fifo, 0o600)
    prelude = (
        'tmux set-option -w -t "$TMUX_PANE" remain-on-exit on; '
        f'tmux set-option -w -t "$TMUX_PANE" {TMUX_RUN_OPTION} "$1"; '
        'exec "$2" "$3" _exec "$1" --env-from-fifo'
    )
    command = [
        "/bin/sh",
        "-c",
        prelude,
        "agentctl",
        str(spec.run_dir),
        sys.executable,
        str(Path(__file__).resolve()),
    ]
    new_window = ("new-window", "-d", "-t", f"={session}:", "-n", spec.unit, *command)
    new_session = ("new-session", "-d", "-s", session, "-n", spec.unit, *command)

    def open_window() -> tuple[bool, subprocess.CompletedProcess[str]]:
        """(whether an open was sent, the last tmux result)."""
        checked = tmux("has-session", "-t", f"={session}")
        if checked.returncode == TMUX_NO_ANSWER:
            return False, checked
        return True, tmux(*(new_window if checked.returncode == 0 else new_session))

    try:
        with runs_lock(launch_lock(spec.runs_root, session), LAUNCH_TIMEOUT_S):
            sent, opened = open_window()
            if opened.returncode not in (0, TMUX_NO_ANSWER):
                sent, opened = open_window()
        if opened.returncode == TMUX_NO_ANSWER:
            raise AgentctlError(
                f"{opened.stderr.strip()}; "
                + (
                    "the window may or may not have been opened "
                    f"(`tmux list-windows -t ={session}` shows it)"
                    if sent
                    else "no window was opened"
                )
            )
        if opened.returncode != 0:
            raise AgentctlError(
                f"tmux could not open a window: {opened.stderr.strip()}"
            )
        send_environment(fifo, environ, LAUNCH_TIMEOUT_S)
    finally:
        fifo.unlink(missing_ok=True)


def send_environment(fifo: Path, environ: Mapping[str, str], timeout_s: float) -> None:
    payload = json.dumps(dict(environ)).encode()
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
            break
        except OSError as exc:
            if exc.errno != errno.ENXIO:
                raise
            if time.monotonic() > deadline:
                raise AgentctlError(
                    f"the run window did not start within {timeout_s:.0f}s"
                ) from exc
            time.sleep(0.05)
    pending = memoryview(len(payload).to_bytes(8, "big") + payload)
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(fd, selectors.EVENT_WRITE)
            while pending:
                if not selector.select(timeout=max(0.0, deadline - time.monotonic())):
                    raise AgentctlError(
                        f"the run window did not take the environment within {timeout_s:.0f}s"
                    )
                pending = pending[os.write(fd, pending) :]
    finally:
        os.close(fd)


def receive_environment(fifo: Path, timeout_s: float) -> dict[str, str]:
    fd = os.open(
        fifo, os.O_RDWR | os.O_NONBLOCK
    )  # O_RDWR: never blocks, never sees EOF
    try:
        header = read_exact(fd, 8, time.monotonic() + timeout_s)
        payload = read_exact(
            fd, int.from_bytes(header, "big"), time.monotonic() + timeout_s
        )
    finally:
        os.close(fd)
    data: Json = json.loads(payload)
    if not isinstance(data, dict):
        raise AgentctlError("environment handoff was not a JSON object")
    return {k: v for k, v in data.items() if isinstance(v, str)}


def read_exact(fd: int, size: int, deadline: float) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        while remaining:
            if not selector.select(timeout=max(0.0, deadline - time.monotonic())):
                raise AgentctlError("timed out waiting for the environment handoff")
            chunk = os.read(fd, min(remaining, 65536))
            chunks.append(chunk)
            remaining -= len(chunk)
    return b"".join(chunks)


# How a failed tmux command says that what it asked about does not exist (tmux 3.8,
# checked against private servers): no server on the socket, or a stale socket nobody
# listens on ("no server running on PATH"); a socket folder that does not exist ("error
# connecting to PATH (No such file or directory)"); no session of that name ("can't find
# session: NAME"). Any other failure, such as "access not allowed" or "error connecting
# to PATH (Permission denied)", is not absence: the window list is then unavailable.
TMUX_ABSENT_RE = re.compile(
    r"no server running on .*"
    r"|error connecting to .* \(No such file or directory\)"
    r"|can't find session: .*"
)


@dataclass(frozen=True, slots=True)
class RunWindow:
    """A run's tmux window as listed: its id (unique within one server's lifetime; a new
    server starts again at @0, and the counter can wrap), the listing server's process
    id and start time, the session it was listed in, and the raw ``TMUX_RUN_OPTION``
    value it held."""

    window_id: str
    server_pid: str
    server_start: str
    session: str
    run_option: str

    @property
    def run_dir(self) -> Path:
        return Path(self.run_option)


# One `list-windows` line: window id, server pid, server start time, then the run dir
# (last, so that whatever the path holds stays in it). Spaces, not tabs: without a UTF-8
# locale tmux prints a tab in -F output as "_".
RUN_WINDOW_RE = re.compile(r"(@\d+) (\d+) (\d+) (.+)")


def windows(session: str) -> list[RunWindow]:
    """Each run window in ``session`` (a window whose ``TMUX_RUN_OPTION`` is set). Empty
    only when tmux says the session or its server does not exist, or tmux is not
    installed; any other failure, a refusal or no answer, is an AgentctlError: which
    windows exist is then unknown."""
    listed = tmux(
        "list-windows",
        "-t",
        f"={session}",
        "-F",
        f"#{{window_id}} #{{pid}} #{{start_time}} #{{{TMUX_RUN_OPTION}}}",
    )
    reason = listed.stderr.strip()
    if listed.returncode != 0 and (
        listed.returncode == TMUX_MISSING or TMUX_ABSENT_RE.fullmatch(reason)
    ):
        return []
    if listed.returncode != 0:
        raise AgentctlError(
            ("" if listed.returncode == TMUX_NO_ANSWER else "tmux refused the list: ")
            + f"{reason}; which windows exist is unknown "
            f"(`tmux list-windows -t ={session}` shows them)"
        )
    return [
        RunWindow(m[1], m[2], m[3], session, m[4])
        for m in map(RUN_WINDOW_RE.fullmatch, listed.stdout.splitlines())
        if m is not None
    ]


# How `format_literal` writes the characters that tmux 3.8 formats give meaning to. A
# `#` is written as `#{a:35}` (the character with code 35), not doubled: tmux keeps a
# doubled `##` before `[` as two hashes for its style syntax, so `#[x]` would compare
# wrongly. `,` and `}` take a `#` in front.
FORMAT_ESCAPES = {"#": "#{a:35}", ",": "#,", "}": "#}"}


def format_literal(text: str) -> str:
    """``text`` as a literal argument inside a tmux format such as ``#{==:A,B}``, in
    one character-by-character pass over ``FORMAT_ESCAPES``; every other character
    stands for itself. tmux itself is the judge of this: TmuxIntegrationTest's oracle
    test compares more than a thousand generated labels on a real tmux server."""
    return "".join(FORMAT_ESCAPES.get(character, character) for character in text)


# What `kill_window` prints instead of killing when the window is no longer the listed
# run's window.
WINDOW_CHANGED_MARKER = "agentctl-window-changed"


def still_listed(window: RunWindow) -> str:
    """The tmux format that is true while ``window`` is still the one listed: the same
    server (process id and start time), the same session, and its ``TMUX_RUN_OPTION``
    still the listed value. Session and run values enter it only through
    ``format_literal``."""
    checks = (
        f"#{{==:#{{pid}},{window.server_pid}}}",
        f"#{{==:#{{start_time}},{window.server_start}}}",
        f"#{{==:#{{session_name}},{format_literal(window.session)}}}",
        f"#{{==:#{{{TMUX_RUN_OPTION}}},{format_literal(window.run_option)}}}",
    )
    return functools.reduce(lambda a, b: f"#{{&&:{a},{b}}}", checks)


def kill_window(window: RunWindow) -> subprocess.CompletedProcess[str]:
    """Kill ``window`` only if, when tmux carries the command out, ``still_listed``
    holds: one tmux command whose condition the server evaluates itself (``if-shell
    -F``: a format, no shell), so nothing can change between the check and the kill;
    otherwise it prints ``WINDOW_CHANGED_MARKER``."""
    return tmux(
        "if-shell",
        "-F",
        "-t",
        window.window_id,
        still_listed(window),
        f"kill-window -t {window.window_id}",
        f"display-message -p {WINDOW_CHANGED_MARKER}",
    )


@dataclass(frozen=True, slots=True)
class ObservedIdentity:
    """Runtime-reported identity of this invocation; missing or conflicting values are
    null. Sources name a raw record and field, never a requested flag or catalog."""

    model: str | None = None
    effort: str | None = None
    model_source: str | None = None
    effort_source: str | None = None

    def as_json(self, spec: RunSpec) -> dict[str, Json]:
        return {
            "requested_model": spec.model,
            "requested_effort": spec.effort,
            "requested_model_source": "spec.json:model",
            "requested_effort_source": "spec.json:effort",
            "observed_model": self.model,
            "observed_effort": self.effort,
            "observed_model_source": self.model_source,
            "observed_effort_source": self.effort_source,
        }


def observed_identity(spec: RunSpec, lines: Iterable[str]) -> ObservedIdentity:
    """Read only adapter-defined current-invocation identity fields. Cumulative session
    model usage, replayed messages, nested workers and model-authored text are excluded.
    A single model/effort is reported only when every observation agrees."""
    if spec.harness not in ("claude", "grok", "agy"):
        return ObservedIdentity()
    models: dict[str, str] = {}
    efforts: dict[str, str] = {}
    expected_session = spec.resume or spec.run_uuid
    for line_number, line in enumerate(lines, 1):
        record = stdout_record(line)
        if not isinstance(record, dict):
            continue
        source = f"events.jsonl:{line_number}:"
        if spec.harness == "claude":
            if (
                record.get("session_id") != expected_session
                or record.get("parent_tool_use_id") is not None
                or record.get("isReplay") is True
                or record.get("is_replay") is True
            ):
                continue
            if record.get("type") == "assistant":
                model = jstr(jget(record, "message", "model"))
                if model and model != "<synthetic>":
                    models.setdefault(model, source + "assistant.message.model")
            elif record.get("type") == "result":
                usage = record.get("model_usage_since_last_result")
                if isinstance(usage, dict):
                    for model, counts in usage.items():
                        if (jnum(jget(counts, "outputTokens")) or 0) > 0:
                            models.setdefault(
                                model, source + f"result.model_usage_since_last_result.{model}"
                            )
        elif spec.harness == "grok":
            if record.get("type") != "end" or record.get("sessionId") != expected_session:
                continue
            # Grok's end.modelUsage is per invocation, including on --resume.
            usage = record.get("modelUsage")
            if isinstance(usage, dict):
                for model, counts in usage.items():
                    if (jnum(jget(counts, "modelCalls")) or 0) > 0:
                        models.setdefault(model, source + f"end.modelUsage.{model}")
        elif spec.harness == "agy" and record.get("event") == "init":
            if spec.resume is not None and record.get("conversation_id") != spec.resume:
                continue
            model = jstr(jget(record, "init", "model"))
            if model:
                base, separator, suffix = model.rpartition("-")
                if separator and suffix in AgyAdapter.efforts:
                    models.setdefault(base, source + "init.model (base)")
                    efforts.setdefault(suffix, source + "init.model (effort suffix)")
                else:
                    models.setdefault(model, source + "init.model")
        # Captured Codex/OpenCode streams do not report model or effective effort.
    model = next(iter(models)) if len(models) == 1 else None
    effort = next(iter(efforts)) if len(efforts) == 1 else None
    return ObservedIdentity(
        model, effort, models.get(model) if model else None,
        efforts.get(effort) if effort else None,
    )


def run_identity(spec: RunSpec) -> ObservedIdentity:
    """Stream current-run evidence at publication; adapters without identity skip I/O."""
    if spec.harness not in ("claude", "grok", "agy"):
        return ObservedIdentity()
    path = spec.run_dir / EVENTS_FILE
    if not path.exists():
        return ObservedIdentity()
    with path.open(errors="replace") as lines:
        return observed_identity(spec, lines)


def opencode_run_message_ids(lines: Iterable[str], expected_session: str | None) -> set[str]:
    """Assistant/user message IDs emitted during this invocation from ``events.jsonl``."""
    ids: set[str] = set()
    for line in lines:
        record = stdout_record(line)
        if not isinstance(record, dict):
            continue
        if expected_session is not None and jstr(record.get("sessionID")) != expected_session:
            continue
        msg_id = jstr(jget(record, "part", "messageID"))
        if msg_id:
            ids.add(msg_id)
    return ids


def opencode_export_identity(
    session_id: str, message_ids: set[str], export_payload: Json
) -> ObservedIdentity:
    """Extract current-invocation providerID/modelID and variant from ``opencode export``."""
    if not message_ids:
        return ObservedIdentity()
    models: dict[str, str] = {}
    efforts: dict[str, str] = {}
    for message in jlist(jget(export_payload, "messages")):
        info = jget(message, "info")
        if not isinstance(info, dict) or jstr(info.get("role")) != "assistant":
            continue
        msg_id = jstr(info.get("id"))
        if not msg_id or msg_id not in message_ids:
            continue
        provider_id = jstr(info.get("providerID"))
        model_id = jstr(info.get("modelID"))
        if provider_id and model_id:
            models.setdefault(
                f"{provider_id}/{model_id}",
                f"opencode-export:{session_id}:assistant[{msg_id}].providerID/modelID",
            )
        elif model_id:
            models.setdefault(
                model_id,
                f"opencode-export:{session_id}:assistant[{msg_id}].modelID",
            )
        variant = jstr(info.get("variant"))
        if variant:
            efforts.setdefault(
                variant,
                f"opencode-export:{session_id}:assistant[{msg_id}].variant",
            )
    model = next(iter(models)) if len(models) == 1 else None
    effort = next(iter(efforts)) if len(efforts) == 1 else None
    return ObservedIdentity(
        model,
        effort,
        models.get(model) if model else None,
        efforts.get(effort) if effort else None,
    )


def opencode_exported_identity(
    spec: RunSpec, env: Mapping[str, str], session_id: str
) -> ObservedIdentity:
    """Best-effort runtime identity lookup via ``opencode export <session_id>``."""
    events_path = spec.run_dir / EVENTS_FILE
    if not events_path.exists():
        return ObservedIdentity()
    with events_path.open(errors="replace") as lines:
        message_ids = opencode_run_message_ids(lines, session_id)
    if not message_ids:
        return ObservedIdentity()
    try:
        exported = subprocess.run(
            [spec.binary, "export", session_id],
            cwd=spec.cwd,
            env=dict(env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=CHECK_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ObservedIdentity()
    if exported.returncode != 0:
        return ObservedIdentity()
    brace = exported.stdout.find("{")
    if brace == -1:
        return ObservedIdentity()
    try:
        payload: Json = json.loads(exported.stdout[brace:])
    except json.JSONDecodeError:
        return ObservedIdentity()
    return opencode_export_identity(session_id, message_ids, payload)


# ------------------------------------------------------------------------ status


@dataclass(frozen=True, slots=True)
class RunView:
    run_dir: Path
    spec: RunSpec
    state: ViewState
    exit_code: int | None
    session_id: str | None
    usage: Usage
    elapsed_s: float
    idle_s: float
    event_count: int
    stalled: bool
    identity: ObservedIdentity = field(default_factory=ObservedIdentity)

    def as_json(self) -> dict[str, Json]:
        return {
            "run_dir": str(self.run_dir),
            "unit": self.spec.unit,
            "harness": self.spec.harness,
            "model": self.spec.model,
            "effort": self.spec.effort,
            "task": self.spec.task,
            **self.identity.as_json(self.spec),
            "mode": self.spec.mode,
            "state": self.state,
            "stalled": self.stalled,
            "exit_code": self.exit_code,
            "session_id": self.session_id,
            "resume_prior_input": self.spec.resume_prior_input,
            "usage": dataclasses.asdict(self.usage),
            "elapsed_s": round(self.elapsed_s, 1),
            "idle_s": round(self.idle_s, 1),
            "event_count": self.event_count,
            "final_path": str(self.run_dir / FINAL_FILE),
        }


def process_start_ticks(pid: int) -> int | None:
    """Kernel start time of a live, non-zombie process (None when gone)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return None
    fields = stat.rpartition(")")[2].split()
    return None if fields[0] in ("Z", "X") else int(fields[19])


def write_pid(path: Path, pid: int) -> None:
    """Record pid plus its start time so a reused pid is never mistaken for the run."""
    path.write_text(f"{pid} {process_start_ticks(pid)}\n")


def recorded_process_alive(path: Path) -> int | None:
    """The recorded pid when that same process is still alive, else None."""
    parts = path.read_text().split() if path.is_file() else []
    if len(parts) != 2 or not parts[0].isdigit():
        return None
    pid = int(parts[0])
    ticks = process_start_ticks(pid)
    return pid if ticks is not None and str(ticks) == parts[1] else None


def created_epoch(spec: RunSpec) -> float:
    return datetime.fromisoformat(spec.created_at).timestamp()


def run_state(run_dir: Path, spec: RunSpec, now: float) -> ViewState:
    """The run's state from its files. Supervisor liveness is observed before ``exit`` is
    checked: ``exit`` is published before the supervisor ends, so a supervisor seen gone
    with no ``exit`` afterwards really died (the reverse order misreads a run that
    finishes in between as ``died``)."""
    owned = (run_dir / EXEC_PID_FILE).exists()
    alive = recorded_process_alive(run_dir / EXEC_PID_FILE) is not None or (
        not owned and now - created_epoch(spec) <= LAUNCH_TIMEOUT_S + GRACE_S
    )  # still launching
    if (run_dir / EXIT_FILE).exists():
        return final_state(jstr(jget(read_result(run_dir), "state")) or "failed")
    return "running" if alive else "died"


def read_result(run_dir: Path) -> Json:
    result: Json = json.loads((run_dir / RESULT_FILE).read_text())
    return result


def view_run(run_dir: Path, now: float) -> RunView:
    spec, _ = load_spec(run_dir, inspect_only=True)
    events_path = run_dir / EVENTS_FILE
    idle = now - (
        events_path.stat().st_mtime if events_path.exists() else created_epoch(spec)
    )
    state = run_state(run_dir, spec, now)
    if state not in ("running", "died"):
        result = read_result(run_dir)
        usage = jget(result, "usage")
        identity = (
            ObservedIdentity(
                jstr(jget(result, "observed_model")),
                jstr(jget(result, "observed_effort")),
                jstr(jget(result, "observed_model_source")),
                jstr(jget(result, "observed_effort_source")),
            )
            if isinstance(result, dict) and "observed_model" in result
            else ObservedIdentity()
        )
        return RunView(
            run_dir,
            spec,
            state,
            jint(jget(result, "exit_code")),
            jstr(jget(result, "session_id")),
            Usage(
                jint(jget(usage, "input")) or 0,
                jint(jget(usage, "cached_input")) or 0,
                jint(jget(usage, "output")) or 0,
                jint(jget(usage, "reasoning")) or 0,
                jnum(jget(usage, "cost_usd")),
            ),
            jnum(jget(result, "duration_s")) or 0.0,
            idle,
            jint(jget(result, "event_count")) or 0,
            False,
            identity,
        )
    adapter = ADAPTERS.get(spec.harness)
    lines = (
        events_path.read_text(errors="replace").splitlines()
        if events_path.exists()
        else []
    )
    events = (
        [e for ln in lines for e in parse_stdout_line(adapter, ln)] if adapter else []
    )
    return RunView(
        run_dir,
        spec,
        state,
        None,
        session_of(events),
        total_usage(events),
        now - created_epoch(spec),
        idle,
        len(lines),
        state == "running" and idle > STALL_AFTER_S,
        observed_identity(spec, lines),
    )


def current_state(run_dir: Path) -> ViewState:
    return run_state(run_dir, load_spec(run_dir, inspect_only=True)[0], time.time())


def final_state(text: str) -> FinalState:
    match text:
        case "ok" | "failed" | "cancelled" | "incomplete" | "timeout" | "stopped":
            return text
        case _:
            return "failed"


def list_runs(runs: Path, include_all: bool) -> list[RunView]:
    if not runs.is_dir():
        return []
    now = time.time()
    views = [view_run(d, now) for d in runs.iterdir() if (d / SPEC_FILE).is_file()]
    kept = [
        v
        for v in views
        if include_all
        or v.state == "running"
        or now - created_epoch(v.spec) <= RECENT_WINDOW_S
    ]
    return sorted(kept, key=lambda v: v.spec.created_at, reverse=True)


def format_duration(seconds: float) -> str:
    seconds = int(max(0.0, seconds))
    return (
        f"{seconds // 3600}h{seconds % 3600 // 60:02d}m"
        if seconds >= 3600
        else (f"{seconds // 60}m{seconds % 60:02d}s")
    )


def status_table(views: Sequence[RunView]) -> str:
    header = (
        "RUN",
        "HARNESS:REQUESTED MODEL/EFFORT",
        "OBSERVED MODEL/EFFORT",
        "MODE",
        "STATE",
        "ELAPSED",
        "IDLE",
        "EVENTS",
        "TOKENS in/cached/out",
    )
    rows = [header] + [
        (
            v.run_dir.name,
            f"{v.spec.harness}:{v.spec.model}/{v.spec.effort}",
            f"{v.identity.model or '?'}/{v.identity.effort or '?'}",
            v.spec.mode,
            v.state + (" STALLED" if v.stalled else ""),
            format_duration(v.elapsed_s),
            format_duration(v.idle_s),
            str(v.event_count),
            f"{v.usage.input}/{v.usage.cached_input}/{v.usage.output}",
        )
        for v in views
    ]
    widths = [max(len(r[i]) for r in rows) for i in range(len(header))]
    return "\n".join(
        "  ".join(c.ljust(w) for c, w in zip(r, widths, strict=True)).rstrip()
        for r in rows
    )


# -------------------------------------------------------------------- commands


def resolve_run_dir(text: str) -> Path:
    path = Path(text)
    candidate = path if path.is_absolute() or path.exists() else runs_dir() / text
    if not (candidate / SPEC_FILE).is_file():
        raise AgentctlError(f"{text} is not an agentctl run directory")
    return candidate.resolve()


def cmd_start(args: argparse.Namespace) -> int:
    adapter = ADAPTERS[args.harness]
    routed = route_setting(args.harness, args.task, args.model, args.effort, args.step_up)
    prompt = Path(args.prompt_file).read_text() if args.prompt_file else args.prompt
    schema = Path(args.schema).read_text() if args.schema else None
    request = RunRequest(
        harness=args.harness,
        model=routed.setting.model,
        effort=routed.setting.effort,
        mode=args.mode,
        unit=args.unit,
        cwd=Path(args.cwd).resolve(),
        prompt=prompt,
        schema=schema,
        timeout_s=args.timeout,
        resume=args.resume,
        allow_unconfined_write=args.allow_unconfined_write,
        allow_training_data=args.allow_training_data,
        task=routed.task,
        task_step_up=routed.step_up,
        route_overrides=routed.overrides,
    )
    spec = create_run(
        request, adapter, adapter.resolve_binary(), runs_dir(), os.environ
    )
    for notice in (route_notice(args.harness, routed), large_resume_notice(spec)):
        if notice is not None:
            print(notice, file=sys.stderr, flush=True)
    if args.foreground:
        print(spec.run_dir, flush=True)
        result = execute(spec.run_dir, adapter, lambda: os.environ, sys.stdout)
        return 0 if result.state == "ok" else 1
    launch_window(spec, tmux_session(), os.environ)
    print(spec.run_dir)
    return 0


def cmd_exec(args: argparse.Namespace) -> int:
    run_dir = Path(args.run_dir).resolve()
    spec, _ = load_spec(run_dir)

    def environ() -> Mapping[str, str]:
        return (
            receive_environment(run_dir / ENV_FIFO, LAUNCH_TIMEOUT_S)
            if args.env_from_fifo
            else os.environ
        )

    result = execute(run_dir, ADAPTERS[spec.harness], environ, sys.stdout)
    return 0 if result.state == "ok" else 1


def route_rows(harness: str | None) -> list[dict[str, Json]]:
    """One row per routed task class, in TASK_CLASSES order, for ``harness`` or all."""
    effective = load_task_routes()
    active = {name: routes for name, routes in effective.items() if routes}
    if harness is not None and harness not in active:
        raise AgentctlError(
            f"{harness} has no task routes (they exist for: {', '.join(sorted(active))})"
        )
    return [
        {
            "harness": name,
            "task": task,
            "use": TASK_CLASSES[task],
            "model": route.first.model,
            "effort": route.first.effort,
            "step_up_model": route.step_up.model if route.step_up else None,
            "step_up_effort": route.step_up.effort if route.step_up else None,
        }
        for name, routes in sorted(active.items())
        if harness in (None, name)
        for task in TASK_CLASSES
        if (route := routes.get(task)) is not None
    ]


def cmd_routes(args: argparse.Namespace) -> int:
    rows = route_rows(args.harness)
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    for row in rows:
        first = f"{row['model']}/{row['effort']}"
        step = (
            f"{row['step_up_model']}/{row['step_up_effort']}"
            if row["step_up_model"] is not None
            else "none"
        )
        print(f"{row['harness']:8} {row['task']:10} {first:22} step-up {step:22} {row['use']}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    views = list_runs(runs_dir(), args.all)
    print(
        json.dumps([v.as_json() for v in views], indent=2)
        if args.json
        else status_table(views)
    )
    return 0


def cmd_wait(args: argparse.Namespace) -> int:
    run_dirs = [resolve_run_dir(t) for t in args.run_dirs]
    deadline = None if args.timeout is None else time.monotonic() + args.timeout
    while True:
        states = [current_state(d) for d in run_dirs]
        if all(state != "running" for state in states):
            break
        if deadline is not None and time.monotonic() > deadline:
            for run_dir, state in zip(run_dirs, states, strict=True):
                print(f"{run_dir}  state={state}")
            return 2
        time.sleep(POLL_S)
    views = [view_run(d, time.time()) for d in run_dirs]
    for v in views:
        print(
            f"{v.run_dir}  state={v.state}  exit={v.exit_code}  final={v.run_dir / FINAL_FILE}"
        )
    sys.stdout.flush()
    if not args.keep_window:
        close_after_wait(frozenset(run_dirs))
    return 0 if all(v.state == "ok" for v in views) else 1


def close_after_wait(run_dirs: frozenset[Path]) -> None:
    """Close the windows of the finished runs `wait` just reported, by the rules of
    ``close_run_windows``; report on stderr only, so stdout and the exit status stay
    what `wait` printed and decided. A window list tmux did not give is reported as
    unconfirmed, with the remedy, never raised."""
    session = tmux_session()
    try:
        listing = windows(session)
    except AgentctlError as exc:
        print(
            f"agentctl: {exc}; the windows of these runs are unconfirmed, "
            "`agentctl close RUN_DIR` closes them",
            file=sys.stderr,
        )
        return
    closed = close_run_windows(session, listing, run_dirs, False, sys.stderr)
    print(f"agentctl: closed {closed.closed} window(s); logs kept", file=sys.stderr)


def cmd_stop(args: argparse.Namespace) -> int:
    run_dir = resolve_run_dir(args.run_dir)
    spec, _ = load_spec(run_dir)
    state = run_state(run_dir, spec, time.time())
    if state != "running":
        harness = stranded_harness(run_dir, state)
        tmpdir = spec.short_tmpdir or run_dir / TMP_DIR
        if harness is None and not processes_of_run(tmpdir):
            print(f"{run_dir}: not running (state={state})")
            return 0
        if harness is not None:
            ended = terminate_group(harness, lambda: not group_alive(harness))
            print(f"{run_dir}: supervisor gone; harness group {harness}: {ended}")
        escaped = end_run_processes(tmpdir)
        if escaped is not None:
            print(f"{run_dir}: processes of the run outside its group: {escaped}")
        harness_alive = harness is not None and group_alive(harness)
        return 1 if harness_alive or processes_of_run(tmpdir) else 0
    (run_dir / STOP_FILE).touch()
    deadline = time.monotonic() + 2 * GRACE_S + 5.0
    while not (run_dir / EXIT_FILE).exists() and time.monotonic() < deadline:
        time.sleep(0.2)
    final = current_state(run_dir)
    print(f"{run_dir}  state={final}")
    return 0 if final == "stopped" else 1


def stranded_harness(run_dir: Path, state: ViewState) -> int | None:
    """The pid of a harness still running after its supervisor died, else None."""
    return recorded_process_alive(run_dir / PID_FILE) if state == "died" else None


def cmd_close(args: argparse.Namespace) -> int:
    """Exit 0 when every window it tried to close is closed or already gone, 1 when one
    was refused or unconfirmed, 2 (AgentctlError) when the window list is unavailable
    (tmux refused it or did not answer)."""
    targets = frozenset(resolve_run_dir(t) for t in args.run_dirs)
    if not args.finished and not targets:
        raise AgentctlError("close needs --finished or at least one run directory")
    session = tmux_session()
    closed = close_run_windows(
        session, windows(session), targets, args.finished, sys.stdout
    )
    print(f"closed {closed.closed} window(s); logs kept")
    return 1 if closed.unconfirmed else 0


@dataclass(frozen=True, slots=True)
class ClosedWindows:
    closed: int  # windows tmux confirmed killing
    unconfirmed: int  # windows tmux refused to kill or did not answer about


def close_run_windows(
    session: str,
    listing: Sequence[RunWindow],
    targets: frozenset[Path],
    every_finished: bool,
    out: TextIO,
) -> ClosedWindows:
    """Kill the windows in ``listing`` (``windows(session)``) of finished runs: those of
    the run dirs in ``targets``, or of every finished run with ``every_finished``. A run
    that is running, or whose harness outlived its supervisor, keeps its window; a run
    without a window is skipped silently. Each kill holds only on the server that
    listed the window (``kill_window``). One line per kept, refused, unconfirmed or
    already gone window goes to ``out``, with the remedy where one applies."""
    closed = unconfirmed = 0
    for window in listing:
        window_id, run_dir = window.window_id, window.run_dir
        if (every_finished or run_dir.resolve() in targets) and (
            run_dir / SPEC_FILE
        ).is_file():
            state = current_state(run_dir)
            if state == "running" or stranded_harness(run_dir, state) is not None:
                if run_dir.resolve() in targets or state == "died":
                    print(
                        f"{run_dir}: still running ({state}); `agentctl stop` it first",
                        file=out,
                    )
                continue
            killed = kill_window(window)
            changed = killed.stdout.strip() == WINDOW_CHANGED_MARKER
            if killed.returncode == 0 and changed:
                print(
                    f"{run_dir}: the window listed for it is no longer this run's (the "
                    "tmux server was restarted, or the window was re-labelled or moved)",
                    file=out,
                )
                continue
            if killed.returncode == 0:
                closed += 1
                continue
            unconfirmed += 1
            print(
                f"{run_dir}: "
                + (
                    f"{killed.stderr.strip()}; window {window_id} may or may not have "
                    f"been closed (`tmux list-windows -t ={session}` shows it)"
                    if killed.returncode == TMUX_NO_ANSWER
                    else f"tmux refused to close window {window_id}: "
                    f"{killed.stderr.strip()}"
                )
                + f"; `agentctl close {run_dir}` closes it",
                file=out,
            )
    return ClosedWindows(closed, unconfirmed)


CODEX_LEAF_TEMPLATE = """# Leaf-worker overlay for agentctl: `codex exec -p leaf ...`
# Layered by Codex on top of ~/.codex/config.toml (auth, model provider and
# execpolicy rules stay unchanged). Disables delegation, memory, plugins,
# apps, goals, skill instructions, live web search, MCP servers and non-safety hooks.

developer_instructions = \"\"\"
You are a leaf worker launched by an orchestrator. Use your shell tool normally to read files
and run commands for the task in the user message. Do not look up external memory stores or
skill files unless instructed, and do the task yourself without delegating to subagents or
other agent CLIs.
\"\"\"

notify = []
web_search = "disabled"

[agents]
enabled = false

[features]
memories = false
plugins = false
apps = false
goals = false

[features.multi_agent_v2]
enabled = false

[skills]
include_instructions = false
"""

SKILL_INSTALL_FILES: tuple[str, ...] = (
    "SKILL.md",
    "agents/openai.yaml",
    "references/adapters.md",
    "references/DESIGN.md",
    "examples/routes.json",
    "examples/config.json",
    "examples/codex-leaf.config.toml",
    "scripts/agentctl",
)
SKILL_ALL_HARNESSES: tuple[str, ...] = ("claude", "codex", "opencode", "grok", "agy")
SKILL_HARNESS_CHOICES: tuple[str, ...] = (*SKILL_ALL_HARNESSES, "agents", "all")


def skill_data_root() -> tuple[Traversable, Path | None]:
    """Locate bundled or checkout skill files as ``(traversable, on_disk_dir)``."""
    repo_root = Path(__file__).resolve().parents[2]
    if (repo_root / "SKILL.md").is_file() and (
        repo_root / "references" / "adapters.md"
    ).is_file():
        return repo_root, repo_root
    pkg_data = importlib.resources.files("agentctl").joinpath("_skill_data")
    if not pkg_data.joinpath("SKILL.md").is_file():
        raise AgentctlError(
            "skill files were not found in this checkout or installed package data"
        )
    real_dir = (
        pkg_data if isinstance(pkg_data, Path) and pkg_data.is_dir() else None
    )
    return pkg_data, real_dir


def skill_targets(names: Sequence[str]) -> list[tuple[str, Path]]:
    """Expand requested harness names into ordered, deduplicated skill destinations."""
    expanded: list[str] = []
    for name in names:
        targets = SKILL_ALL_HARNESSES if name == "all" else (name,)
        for item in targets:
            if item not in expanded:
                expanded.append(item)
    mapping: Mapping[str, Path] = {
        "claude": Path.home() / ".claude" / "skills" / "cross-harness-agents",
        "codex": CodexAdapter.codex_home() / "skills" / "cross-harness-agents",
        "opencode": xdg_config_home() / "opencode" / "skills" / "cross-harness-agents",
        "grok": Path.home() / ".grok" / "skills" / "cross-harness-agents",
        "agy": Path.home() / ".gemini" / "antigravity-cli" / "skills" / "cross-harness-agents",
        "agents": Path.home() / ".agents" / "skills" / "cross-harness-agents",
    }
    return [(name, mapping[name]) for name in expanded]


def generate_codex_leaf_profile(codex_home: Path) -> str:
    """Build a Codex ``leaf.config.toml`` disabling configured MCP servers and non-safety hooks."""
    blocks = [CODEX_LEAF_TEMPLATE.rstrip()]
    config_toml = codex_home / "config.toml"
    if config_toml.is_file():
        try:
            parsed = tomllib.loads(config_toml.read_text())
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise AgentctlError(f"cannot read {config_toml}: {exc}") from exc
        servers = parsed.get("mcp_servers")
        if isinstance(servers, dict) and servers:
            blocks.append("")
            blocks.append("# Disable user MCP servers for leaf runs.")
            for name in sorted(str(k) for k in servers):
                blocks.append(f"[mcp_servers.{toml_key(name)}]\nenabled = false")
    hook_entries = [
        key
        for key, event in codex_hook_keys(codex_home / "hooks.json").items()
        if event not in CODEX_SAFETY_HOOK_EVENTS
    ]
    if hook_entries:
        blocks.append("")
        blocks.append("# Disable non-safety hooks while keeping PreToolUse and UserPromptSubmit.")
        for key in hook_entries:
            blocks.append(f"[hooks.state.{json.dumps(key)}]\nenabled = false")
    rendered = "\n".join(blocks) + "\n"
    tomllib.loads(rendered)
    return rendered


def install_skill_target(
    root: Traversable,
    real_root: Path | None,
    dest: Path,
    *,
    symlink: bool,
    force: bool,
    dry_run: bool,
) -> str:
    """Install or symlink the cross-harness-agents skill files at ``dest``."""
    exists = dest.exists() or dest.is_symlink()
    if exists and not force:
        raise AgentctlError(f"{dest} already exists; re-run with --force to overwrite")
    if symlink and real_root is None:
        raise AgentctlError("--symlink requires an unpacked directory install")
    action = f"symlink -> {real_root}" if symlink and real_root is not None else "copy"
    if dry_run:
        return f"dry-run: would install skill at {dest} ({action})"
    if exists:
        if dest.is_symlink() or dest.is_file():
            dest.unlink()
        else:
            shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if symlink and real_root is not None:
        dest.symlink_to(real_root, target_is_directory=True)
        return f"linked skill at {dest} -> {real_root}"
    for rel in SKILL_INSTALL_FILES:
        src_file = root.joinpath(*Path(rel).parts)
        out_file = dest / rel
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_bytes(src_file.read_bytes())
        if rel == "scripts/agentctl":
            out_file.chmod(0o755)
    return f"installed skill at {dest}"


def cmd_init(args: argparse.Namespace) -> int:
    if not args.codex_profile and not args.install_skill:
        raise AgentctlError("specify --codex-profile and/or --install-skill HARNESS ...")
    messages: list[str] = []
    if args.codex_profile:
        codex_home = CodexAdapter.codex_home()
        profile_path = codex_home / "leaf.config.toml"
        if profile_path.exists() and not args.force:
            raise AgentctlError(
                f"{profile_path} already exists; re-run with --force to overwrite"
            )
        rendered = generate_codex_leaf_profile(codex_home)
        if args.dry_run:
            messages.append(f"dry-run: would write Codex leaf profile at {profile_path}")
        else:
            profile_path.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(profile_path, rendered)
            messages.append(f"wrote Codex leaf profile at {profile_path}")
    if args.install_skill:
        root, real_root = skill_data_root()
        for _, dest in skill_targets(args.install_skill):
            messages.append(
                install_skill_target(
                    root,
                    real_root,
                    dest,
                    symlink=args.symlink,
                    force=args.force,
                    dry_run=args.dry_run,
                )
            )
    for line in messages:
        print(line)
    return 0


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="agentctl", description=__doc__.splitlines()[0])
    root.add_argument("--version", action="version", version=VERSION)
    sub = root.add_subparsers(dest="command", required=True)

    start = sub.add_parser("start", help="launch one leaf run")
    start.add_argument("--harness", required=True, choices=sorted(ADAPTERS))
    start.add_argument(
        "--task",
        choices=list(TASK_CLASSES),
        help="task class: model and effort come from its route (`agentctl routes`)",
    )
    start.add_argument(
        "--step-up",
        action="store_true",
        help="the route's next setting up: after a failed check, or when a miss is costly",
    )
    start.add_argument("--model", help="without --task: required; with it: needs --effort")
    start.add_argument("--effort", help="without --task: required; with it: replaces the route's")
    start.add_argument("--mode", required=True, choices=MODES)
    start.add_argument("--unit", required=True)
    prompt = start.add_mutually_exclusive_group(required=True)
    prompt.add_argument("--prompt-file")
    prompt.add_argument("--prompt")
    start.add_argument("--cwd", default=".")
    # Version 1.0.0 accepted the abbreviations --s and --t; --step-up and --task would make
    # them ambiguous, so both stay as explicit aliases.
    start.add_argument("--schema", "--s", help="JSON Schema file for the final message")
    start.add_argument(
        "--timeout",
        "--t",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        help=f"wall-clock limit in seconds (default {DEFAULT_TIMEOUT_S:.0f})",
    )
    start.add_argument("--resume", metavar="SESSION_ID")
    start.add_argument(
        "--foreground", action="store_true", help="run here instead of tmux"
    )
    start.add_argument("--allow-unconfined-write", action="store_true")
    start.add_argument("--allow-training-data", action="store_true")
    start.set_defaults(func=cmd_start)

    routes = sub.add_parser("routes", help="list the task classes and their routes")
    routes.add_argument("--harness", choices=sorted(ADAPTERS))
    routes.add_argument("--json", action="store_true")
    routes.set_defaults(func=cmd_routes)

    init = sub.add_parser(
        "init", help="generate Codex leaf profile and/or install the agent skill"
    )
    init.add_argument(
        "--codex-profile",
        action="store_true",
        help="write $CODEX_HOME/leaf.config.toml disabling user MCPs and non-safety hooks",
    )
    init.add_argument(
        "--install-skill",
        nargs="+",
        choices=SKILL_HARNESS_CHOICES,
        metavar="HARNESS",
        help="install cross-harness-agents skill for claude, codex, opencode, grok, agy, agents, or all",
    )
    init.add_argument(
        "--symlink",
        action="store_true",
        help="symlink installed skill directories instead of copying files",
    )
    init.add_argument(
        "--force",
        action="store_true",
        help="overwrite an existing leaf profile or skill directory",
    )
    init.add_argument(
        "--dry-run",
        action="store_true",
        help="report planned file writes without modifying disk",
    )
    init.set_defaults(func=cmd_init)

    run = sub.add_parser("_exec", help=argparse.SUPPRESS)
    run.add_argument("run_dir")
    run.add_argument("--env-from-fifo", action="store_true")
    run.set_defaults(func=cmd_exec)

    status = sub.add_parser("status", help="list runs")
    status.add_argument("--all", action="store_true")
    status.add_argument("--json", action="store_true")
    status.set_defaults(func=cmd_status)

    wait = sub.add_parser("wait", help="block until runs finish")
    wait.add_argument("run_dirs", nargs="+")
    wait.add_argument("--timeout", type=float)
    wait.add_argument(
        "--keep-window",
        action="store_true",
        help="leave the finished runs' tmux windows open (by default wait closes them)",
    )
    wait.set_defaults(func=cmd_wait)

    stop = sub.add_parser("stop", help="stop a running run")
    stop.add_argument("run_dir")
    stop.set_defaults(func=cmd_stop)

    close = sub.add_parser("close", help="close tmux windows of finished runs")
    close.add_argument("run_dirs", nargs="*")
    close.add_argument("--finished", action="store_true")
    close.set_defaults(func=cmd_close)
    return root


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        code: int = args.func(args)
    except AgentctlError as exc:
        print(f"agentctl: {exc}", file=sys.stderr)
        return 2
    return code


if __name__ == "__main__":
    sys.exit(main())
