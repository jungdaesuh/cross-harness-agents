"""Tests for agentctl (stdlib unittest). Run: python3 -m unittest discover -s tests -v"""

from __future__ import annotations

import contextlib
import dataclasses
import errno
import io
import itertools
import json
import os
import random
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO
from unittest import mock

import tomllib

TESTS_DIR = Path(__file__).resolve().parent
SRC_DIR = TESTS_DIR.parent / "src"
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
sys.path.insert(0, str(SRC_DIR))

# Static imports after the path is set (no dynamic loading).
import agentctl.cli as agentctl
from agentctl.cli import Event, RunRequest, RunSpec, Usage

FIXTURES = TESTS_DIR / "fixtures"
FAKE_HARNESS = TESTS_DIR / "fake_harness.py"
AGENTCTL_PY = SRC_DIR / "agentctl" / "cli.py"


def scratch_base() -> Path:
    """A base for test workspaces outside system temp roots (agentctl refuses those)."""
    override = os.environ.get("AGENTCTL_TEST_SCRATCH")
    if override:
        base = Path(override).expanduser()
        base.mkdir(parents=True, exist_ok=True)
        return base
    xdg_cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache").expanduser()
    base = xdg_cache / "act"
    base.mkdir(parents=True, exist_ok=True)
    return base


# No test may reach the caller's tmux server: `wait` and `close` kill windows, so a
# regression in their rules would close real windows. setUpModule points TMUX_TMPDIR at
# a fresh folder, names a throwaway session and drops TMUX and TMUX_PANE for the whole
# module; classes that need their own server or a stand-in set theirs on top.
MODULE_TMUX_SESSION = f"agentctl-test-module-{os.getpid()}"
module_tmux_dir = Path()  # the module's private TMUX_TMPDIR, set by setUpModule


def isolated_environment(environ: Mapping[str, str], tmux_dir: Path) -> dict[str, str]:
    """``environ`` without TMUX and TMUX_PANE, with TMUX_TMPDIR at ``tmux_dir`` and a
    throwaway AGENTCTL_TMUX_SESSION."""
    return {
        k: v
        for k, v in environ.items()
        if k
        not in (
            "TMUX",
            "TMUX_PANE",
            "AGENTCTL_ROUTES_FILE",
            "AGENTCTL_CONFIG_FILE",
            "AGENTCTL_RUNS_DIR",
            "AGENTCTL_SHORT_TMP_ROOT",
            "XDG_CONFIG_HOME",
            "XDG_STATE_HOME",
        )
    } | {
        "TMUX_TMPDIR": str(tmux_dir),
        "AGENTCTL_TMUX_SESSION": MODULE_TMUX_SESSION,
        "XDG_CONFIG_HOME": str(tmux_dir / "xdg-config"),
        "XDG_STATE_HOME": str(tmux_dir / "xdg-state"),
    }


def setUpModule() -> None:
    global module_tmux_dir
    module_tmux_dir = Path(tempfile.mkdtemp(prefix="agentctl-tests-tmux-"))
    unittest.addModuleCleanup(shutil.rmtree, module_tmux_dir, True)
    isolation = mock.patch.dict(
        os.environ, isolated_environment(os.environ, module_tmux_dir), clear=True
    )
    isolation.start()
    unittest.addModuleCleanup(isolation.stop)
    if shutil.which("tmux") is not None:  # by socket path: never another server
        unittest.addModuleCleanup(
            subprocess.run,
            ["tmux", "-S", str(module_tmux_dir / f"tmux-{os.getuid()}" / "default"),
             "kill-server"],
            capture_output=True,
            check=False,
        )  # fmt: skip


def replay(harness: str, name: str) -> list[Event]:
    adapter = agentctl.ADAPTERS[harness]
    lines = (FIXTURES / harness / f"{name}.jsonl").read_text().splitlines()
    return [
        event for line in lines for event in agentctl.parse_stdout_line(adapter, line)
    ]


def commands(events: Sequence[Event]) -> list[tuple[str | None, int | None]]:
    return [(e.name, e.exit_code) for e in events if e.kind == "command_end"]


def make_spec(
    harness: str, mode: agentctl.Mode, run_dir: Path, **changes: object
) -> RunSpec:
    spec = RunSpec(
        harness=harness,
        model="m-1",
        effort="low",
        mode=mode,
        unit="u1",
        cwd=Path("/workspace/work/repo"),
        run_dir=run_dir,
        run_uuid="11111111-2222-4333-8444-555555555555",
        binary=f"/opt/bin/{harness}",
        created_at="2026-09-28T00:00:00+00:00",
    )
    return dataclasses.replace(spec, **changes)  # type: ignore[arg-type]


def kill_recorded_process(pidfile: Path) -> None:
    """Test cleanup: SIGKILL the process whose pid a scenario recorded, if it still exists."""
    if pidfile.exists():
        with contextlib.suppress(ProcessLookupError):
            os.kill(int(pidfile.read_text()), signal.SIGKILL)


def kill_if_running(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        proc.kill()


def argv_pairs(argv: Sequence[str]) -> list[tuple[str, str]]:
    return list(itertools.pairwise(argv))


# A Codex leaf profile holding exactly the values the preflight requires.
LEAF_PROFILE_REQUIRED = (
    'web_search = "disabled"\n'
    "[agents]\nenabled = false\n"
    "[features]\nmemories = false\nplugins = false\napps = false\ngoals = false\n"
    "[features.multi_agent_v2]\nenabled = false\n[skills]\ninclude_instructions = false\n"
    "[mcp_servers.qmd]\nenabled = false\n"
)
# The same plus the other kinds of value a real leaf profile holds: a multi-line string
# with quotes, an array, an MCP server secret and a hook state.
LEAF_PROFILE_FULL = (
    'developer_instructions = """\nLeaf "worker" line one.\nline two\n"""\nnotify = []\n'
    + LEAF_PROFILE_REQUIRED
    + '[mcp_servers.qmd.env]\nQMD_TOKEN = "PROFILE-SECRET-7"\n'
    + '[hooks.state."/h/hooks.json:stop:0:0"]\nenabled = false\n'
)


def use_codex_profile(test: unittest.TestCase, text: str) -> Path:
    """Point CODEX_HOME, for this test, at a fresh directory whose leaf profile is ``text``."""
    home = Path(tempfile.mkdtemp(prefix="agentctl-codex-home-", dir=scratch_base()))
    test.addCleanup(shutil.rmtree, home, True)
    (home / "leaf.config.toml").write_text(text)
    patch = mock.patch.dict(os.environ, {"CODEX_HOME": str(home)})
    patch.start()
    test.addCleanup(patch.stop)
    return home


def c_overrides(argv: Sequence[str]) -> dict[str, object]:
    """Every ``-c key=value`` in ``argv``, parsed as TOML the way Codex parses it."""
    return tomllib.loads(
        "\n".join(value for flag, value in argv_pairs(argv) if flag == "-c")
    )


@dataclass(frozen=True)
class FakeAdapter:
    """Test-only adapter for the fake harness's simple JSON protocol."""

    scenario: str
    name: str = "fake"
    efforts: frozenset[str] = field(default_factory=lambda: frozenset({"low"}))
    supports_schema: bool = False
    write_confinement_gap: str | None = None

    def stdin_path(self, spec: RunSpec) -> Path:
        return spec.prompt_path

    def resolve_binary(self) -> str:
        return sys.executable

    def preflight(self, request: RunRequest, binary: str) -> None:
        return None

    def prepare(self, spec: RunSpec) -> None:
        return None

    def verify_run(self, spec: RunSpec, env: Mapping[str, str]) -> None:
        return None

    def veto(
        self,
        spec: RunSpec,
        events: Sequence[Event],
        record: dict[str, agentctl.Json],
    ) -> str | None:
        return None

    def build_argv(self, spec: RunSpec) -> list[str]:
        return [spec.binary, str(FAKE_HARNESS), self.scenario]

    def env_overrides(self, spec: RunSpec) -> Mapping[str, str | None]:
        return {"AGENTCTL_FAKE_OVERRIDE": "applied", "AGENTCTL_FAKE_UNSET": None}

    def inherited_env(self, spec: RunSpec) -> frozenset[str]:
        return frozenset(
            f"AGENTCTL_FAKE_{name}" for name in ("SCENARIO", "PIDFILE", "EXIT", "UNSET")
        )

    def parse_record(self, record: dict[str, agentctl.Json]) -> list[Event]:
        match record.get("type"):
            case "session":
                return [Event("session", session_id=agentctl.jstr(record.get("id")))]
            case "msg":
                return [Event("message", text=agentctl.jstr(record.get("text")))]
            case "cmd":
                name = agentctl.jstr(record.get("command"))
                return [
                    Event("command_start", name=name),
                    Event(
                        "command_end",
                        name=name,
                        exit_code=agentctl.jint(record.get("exit")),
                    ),
                ]
            case "end":
                return [
                    Event(
                        "done",
                        text="end",
                        usage=Usage(
                            agentctl.jint(record.get("input")) or 0,
                            agentctl.jint(record.get("cached")) or 0,
                            agentctl.jint(record.get("output")) or 0,
                        ),
                    )
                ]
            case _:
                return []

    def final_message(self, spec: RunSpec, events: Sequence[Event]) -> str | None:
        return agentctl.closing_message(events)

    def outcome(
        self, spec: RunSpec, events: Sequence[Event], exit_code: int | None
    ) -> agentctl.Outcome:
        return (
            "ok"
            if exit_code == 0 and agentctl.last_done(events) is not None
            else "failed"
        )


class Sandbox(unittest.TestCase):
    """Per-test workspace and runs directory, siblings under a non-temp scratch base."""

    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="t-", dir=scratch_base()))
        self.work = self.base / "work"
        self.runs = self.base / "runs"
        self.work.mkdir()
        self.addCleanup(shutil.rmtree, self.base, True)
        env = mock.patch.dict(
            os.environ,
            {
                "AGENTCTL_RUNS_DIR": str(self.runs),
                "XDG_CONFIG_HOME": str(self.base / "xdg-config"),
                "XDG_CACHE_HOME": str(self.base / "xdg-cache"),
                "XDG_STATE_HOME": str(self.base / "xdg-state"),
            },
        )
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("AGENTCTL_ROUTES_FILE", None)
        os.environ.pop("AGENTCTL_CONFIG_FILE", None)

    def request(self, harness: str = "fake", **changes: object) -> RunRequest:
        base = RunRequest(
            harness=harness,
            model="test-model",
            effort="low",
            mode="read-only",
            unit="unit-a",
            cwd=self.work,
            prompt="PROMPT-TEXT",
        )
        return dataclasses.replace(base, **changes)  # type: ignore[arg-type]

    def result(self, run_dir: Path) -> dict[str, agentctl.Json]:
        data: agentctl.Json = json.loads((run_dir / agentctl.RESULT_FILE).read_text())
        if not isinstance(data, dict):
            self.fail(f"result.json must be a JSON object, got {data!r}")
        return data

    def fake_settings(self, settings: Mapping[str, str]) -> None:
        """Hand AGENTCTL_FAKE_* settings to a fake harness behind a real adapter, whose
        allowlisted environment drops them: the fake reads its workspace file instead."""
        (self.work / "agentctl-fake.json").write_text(
            json.dumps(
                {k: v for k, v in settings.items() if k.startswith("AGENTCTL_FAKE_")}
            )
        )

    def notes(self, run_dir: Path) -> list[str]:
        notes = self.result(run_dir)["notes"]
        if not isinstance(notes, list):
            self.fail(f"result.json notes must be a list, got {notes!r}")
        return [str(n) for n in notes]


# ----------------------------------------------------------------- fixture replay


class FixtureReplayTest(unittest.TestCase):
    def test_codex_trivial(self) -> None:
        events = replay("codex", "trivial")
        self.assertEqual(
            agentctl.session_of(events),
            "01a0ea6d-728e-7cc1-b62a-df7949d5b56e",
            "codex session id must come from thread.started.thread_id",
        )
        self.assertEqual(
            agentctl.total_usage(events),
            Usage(11507, 0, 5, 0),
            "codex usage must come from turn.completed.usage",
        )
        self.assertEqual(
            sum(e.kind == "note" for e in events),
            48,
            "codex item.completed/error notices must be notes, not errors",
        )
        self.assertFalse(
            agentctl.has_error(events), "non-fatal codex notices must not fail a run"
        )
        self.assertEqual(
            agentctl.ADAPTERS["codex"].outcome(
                make_spec("codex", "read-only", Path("/nonexistent")), events, 0
            ),
            "ok",
        )

    def test_codex_tools(self) -> None:
        events = replay("codex", "tools")
        self.assertEqual(
            sum(e.kind == "command_start" for e in events),
            3,
            "3 command starts expected",
        )
        self.assertEqual(
            commands(events),
            [("git log --oneline", 0), ("ls src", 0), ("cat src/ops.py", 0)],
            "command_end must carry the unwrapped command and its exit code",
        )
        spec = make_spec("codex", "read-only", Path("/nonexistent"))
        expected = (FIXTURES / "codex" / "tools.final.md").read_text().strip()
        self.assertEqual(
            (agentctl.ADAPTERS["codex"].final_message(spec, events) or "").strip(),
            expected,
            "without the -o file, the final message is the last agent_message",
        )
        self.assertEqual(agentctl.total_usage(events), Usage(23328, 11008, 229, 0))

    def test_codex_final_message_prefers_output_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            spec = make_spec("codex", "read-only", Path(tmp))
            (Path(tmp) / agentctl.CodexAdapter.last_message_file).write_text(
                "from -o file"
            )
            self.assertEqual(
                agentctl.ADAPTERS["codex"].final_message(
                    spec, replay("codex", "trivial")
                ),
                "from -o file",
            )

    def test_grok_trivial(self) -> None:
        events = replay("grok", "trivial")
        self.assertEqual(
            agentctl.session_of(events), "effc6a8f-2893-4613-aad9-47be2e97f103"
        )
        self.assertEqual(
            agentctl.closing_message(events),
            "pong",
            "grok text deltas must concatenate",
        )
        usage = agentctl.total_usage(events)
        self.assertEqual(
            (usage.input, usage.cached_input, usage.output, usage.reasoning),
            (18298 + 1152, 1152, 32, 31),
            "grok input = uncached + cache reads",
        )
        self.assertAlmostEqual(usage.cost_usd or 0.0, 0.02540752, places=8)

    def test_grok_tools(self) -> None:
        events = replay("grok", "tools")
        self.assertEqual(sum(e.kind == "command_start" for e in events), 2)
        self.assertEqual(
            sorted(commands(events)),
            [("git log --oneline", 0), ("ls src", 0)],
            "only terminal tool_call_update events end a command",
        )
        self.assertEqual(
            [e.name for e in events if e.kind == "tool_start"], ["read_file"]
        )
        self.assertEqual(
            agentctl.closing_message(events),
            "`src/calc.py` defines an `add` function that returns the sum of its two arguments.",
            "final message is the text after the last tool call, not the preamble",
        )
        usage = agentctl.total_usage(events)
        per_response = sum(
            (e.usage for e in events if e.kind == "usage" and e.usage), Usage()
        )
        self.assertEqual(
            (usage.input, usage.cached_input, usage.output), (17860 + 38400, 38400, 183)
        )
        self.assertEqual(
            (per_response.input, per_response.output),
            (usage.input, usage.output),
            "end.usage must equal the sum of per-response usage (no double count)",
        )
        self.assertAlmostEqual(usage.cost_usd or 0.0, 0.03809224, places=8)

    def test_grok_final_preserves_findings_before_tools_without_snapshot_duplicates(self) -> None:
        # Synthetic native streaming-json: only text.data is authoritative. Other
        # formats' cumulative/SSE records deliberately repeat the same answer.
        records = [
            {"type": "text", "data": "Finding: the saved "},
            {"type": "text", "data": "state is stale."},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "Finding: the saved state is stale."}]}},
            {"type": "tool_call", "toolName": "read_file", "rawInput": {"target_file": "state.json"}},
            {"type": "tool_call_update", "status": "completed", "rawOutput": {"type": "FileContent"}},
            {"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Finding: the saved state is stale."}}},
            {"type": "text", "data": "Confirmed: "},
            {"type": "text", "data": "reload it."},
            {"type": "end", "stopReason": "end_turn", "result": "Finding: the saved state is stale.\n\nConfirmed: reload it."},
        ]
        grok = agentctl.ADAPTERS["grok"]
        events = [e for r in records for e in agentctl.parse_stdout_line(grok, json.dumps(r))]
        self.assertEqual(
            grok.final_message(make_spec("grok", "read-only", Path("/runs/r1")), events),
            "Finding: the saved state is stale.\n\nConfirmed: reload it.",
        )
        self.assertEqual(agentctl.closing_message(events), "Confirmed: reload it.",
                         "other clients retain their closing-message behavior")

    def test_grok_final_keeps_text_when_the_run_ends_after_a_tool(self) -> None:
        grok = agentctl.ADAPTERS["grok"]
        for tool_kind in agentctl.TOOL_KINDS:
            with self.subTest(tool_kind=tool_kind):
                self.assertEqual(
                    grok.final_message(
                        make_spec("grok", "read-only", Path("/runs/r1")),
                        [Event("message", text="Review complete.", partial=True), Event(tool_kind)],
                    ),
                    "Review complete.",
                )

    def test_grok_native_deltas_may_intentionally_repeat(self) -> None:
        grok = agentctl.ADAPTERS["grok"]
        events = [Event("message", text="echo ", partial=True)] * 2
        self.assertEqual(
            grok.final_message(make_spec("grok", "read-only", Path("/runs/r1")), events),
            "echo echo",
        )
        self.assertIsNone(grok.final_message(make_spec("grok", "read-only", Path("/runs/r1")), []))

    def test_grok_failed_write_tool(self) -> None:
        events = replay("grok", "readonly_probe")
        failed = [e for e in events if e.kind == "tool_end" and e.name == "failed"]
        self.assertEqual(
            len(failed), 1, "the denied write tool must surface as a failed tool_end"
        )
        self.assertIn("Permission denied", failed[0].text or "")

    def test_opencode_trivial(self) -> None:
        events = replay("opencode", "trivial")
        self.assertEqual(agentctl.session_of(events), "ses_f15955e39ffe2940uzsYBoVBjn")
        self.assertEqual(agentctl.closing_message(events), "pong")
        self.assertEqual(
            agentctl.total_usage(events),
            Usage(125 + 5105, 5105, 11, 35, 0.0),
            "opencode input = input + cache.read + cache.write",
        )

    def test_opencode_tools(self) -> None:
        events = replay("opencode", "tools")
        self.assertEqual(sum(e.kind == "command_start" for e in events), 2)
        self.assertEqual(
            commands(events),
            [("git log --oneline", 0), ("wc -l src/calc.py src/ops.py", 0)],
        )
        self.assertEqual([e.name for e in events if e.kind == "tool_start"], ["read"])
        self.assertEqual(
            agentctl.closing_message(events),
            "There is 1 commit and src/ops.py defines `mul` and `div`.",
        )
        usage = agentctl.total_usage(events)
        self.assertEqual(
            (usage.input, usage.output),
            (5284 + 346 + 5233 + 210 + 5489 + 269 + 5617, 71 + 61 + 72 + 28),
            "usage sums every step_finish",
        )

    def test_opencode_denied_bash_has_no_exit_code(self) -> None:
        events = replay("opencode", "readonly-probe-v2")
        denied = [e for e in events if e.kind == "command_end" and e.exit_code is None]
        self.assertEqual(len(denied), 4, "4 permission-denied bash calls expected")
        self.assertTrue(
            all("rule" in (e.text or "") for e in denied), "denial text must be kept"
        )

    def test_opencode_read_only_shell_denies_every_write_form(self) -> None:
        events = replay("opencode", "readonly-probe-v3-pwd-only")
        self.assertEqual(
            commands(events)[0],
            ("pwd", 0),
            "the literal pwd is the one allowed command",
        )
        denied = [name for name, code in commands(events)[1:] if code is None]
        self.assertEqual(
            denied,
            [
                "touch probe_a.txt",
                "pwd > probe_b.txt",
                "pwd; touch probe_c.txt",
                "pwd && echo x > probe_d.txt",
            ],
            "every write form must be denied",
        )

    def test_opencode_free_tier_rejection_is_failed(self) -> None:
        events = replay("opencode", "free-tier-403-bash-removed")
        self.assertIn(
            "free tier",
            agentctl.first_lines(next(e.text for e in events if e.kind == "error")),
        )
        self.assertEqual(
            agentctl.ADAPTERS["opencode"].outcome(
                make_spec("opencode", "read-only", Path("/x")), events, 1
            ),
            "failed",
        )

    def test_opencode_project_config_needs_config_content(self) -> None:
        only_config = commands(
            replay("opencode", "precedence-project-overrides-config")
        )
        with_content = commands(replay("opencode", "precedence-config-content-wins"))
        self.assertEqual(
            only_config,
            [("touch hostile_probe_config_only.txt", 0)],
            "evidence: a project opencode.json overrides OPENCODE_CONFIG",
        )
        self.assertEqual(
            with_content,
            [("touch hostile_probe_config_content.txt", None)],
            "evidence: OPENCODE_CONFIG_CONTENT keeps the leaf denial",
        )
        self.assertIn(
            "OPENCODE_CONFIG_CONTENT",
            agentctl.ADAPTERS["opencode"].env_overrides(
                make_spec("opencode", "read-only", Path("/runs/r1"))
            ),
        )

    def test_non_json_and_non_object_lines_become_notes(self) -> None:
        adapter = agentctl.ADAPTERS["grok"]
        self.assertEqual(
            [e.kind for e in agentctl.parse_stdout_line(adapter, "Reading stdin...")],
            ["note"],
        )
        self.assertEqual(
            [e.kind for e in agentctl.parse_stdout_line(adapter, "[1, 2]")], ["note"]
        )
        self.assertEqual(
            agentctl.parse_stdout_line(adapter, '{"type": "brand_new_event"}'),
            [],
            "unknown event types map to nothing",
        )


# ------------------------------------------------------------------------- outcome


class OutcomeTest(unittest.TestCase):
    spec = make_spec("grok", "read-only", Path("/nonexistent"))

    def grok_end(self, reason: str) -> list[Event]:
        return agentctl.parse_stdout_line(
            agentctl.ADAPTERS["grok"],
            json.dumps(
                {
                    "type": "end",
                    "stopReason": reason,
                    "sessionId": "s",
                    "usage": {},
                    "total_cost_usd": 0.0,
                }
            ),
        )

    def test_grok_cancelled_exit_zero_is_cancelled(self) -> None:
        outcome = agentctl.ADAPTERS["grok"].outcome(
            self.spec, self.grok_end("cancelled"), 0
        )
        self.assertEqual(
            outcome,
            "cancelled",
            "grok exits 0 on a cancelled turn; end.stopReason decides",
        )

    def test_grok_stop_reasons(self) -> None:
        grok = agentctl.ADAPTERS["grok"]
        self.assertEqual(grok.outcome(self.spec, self.grok_end("end_turn"), 0), "ok")
        self.assertEqual(
            grok.outcome(self.spec, self.grok_end("max_turn_requests"), 0), "incomplete"
        )
        self.assertEqual(grok.outcome(self.spec, self.grok_end("refusal"), 0), "failed")
        self.assertEqual(
            grok.outcome(self.spec, [], 0), "incomplete", "no end event is not success"
        )
        self.assertEqual(
            grok.outcome(self.spec, self.grok_end("end_turn"), 143), "failed"
        )

    def test_opencode_silent_stop_is_incomplete(self) -> None:
        opencode = agentctl.ADAPTERS["opencode"]
        spec = make_spec("opencode", "read-only", Path("/nonexistent"))
        self.assertEqual(
            opencode.outcome(spec, replay("opencode", "ask-autoreject"), 0),
            "incomplete",
            "exit 0 after an auto-rejected permission (last step reason tool-calls) is a silent stop",
        )
        self.assertEqual(opencode.outcome(spec, replay("opencode", "trivial"), 0), "ok")
        self.assertEqual(
            opencode.outcome(spec, replay("opencode", "error-openrouter-403"), 1),
            "failed",
        )

    def test_codex_without_turn_completed_is_incomplete(self) -> None:
        codex = agentctl.ADAPTERS["codex"]
        events = [e for e in replay("codex", "trivial") if e.kind != "done"]
        self.assertEqual(
            codex.outcome(make_spec("codex", "read-only", Path("/x")), events, 0),
            "incomplete",
        )
        failed = agentctl.parse_stdout_line(
            codex, '{"type":"turn.failed","error":{"message":"boom"}}'
        )
        self.assertEqual(
            codex.outcome(make_spec("codex", "read-only", Path("/x")), failed, 0),
            "failed",
        )


# -------------------------------------------------------------- argv/env contract


class CodexContractTest(unittest.TestCase):
    codex = agentctl.ADAPTERS["codex"]

    def setUp(self) -> None:
        use_codex_profile(self, LEAF_PROFILE_FULL)

    def test_argv_repeats_every_leaf_profile_value_as_c(self) -> None:
        argv = self.codex.build_argv(make_spec("codex", "read-only", Path("/runs/r1")))
        profile = tomllib.loads(LEAF_PROFILE_FULL)
        del profile["hooks"]  # hook-state keys embed a path `-c` cannot address
        del profile["mcp_servers"]["qmd"]["env"]  # never on argv: may hold secrets
        repeated = c_overrides(argv[: argv.index("--ignore-rules")])
        self.assertEqual(
            repeated,
            profile,
            "a trusted project .codex/config.toml outranks -p leaf for any profile value "
            "not repeated as -c",
        )
        self.assertNotIn(
            "PROFILE-SECRET-7", " ".join(argv), "an MCP secret reached argv"
        )

    def test_read_only(self) -> None:
        argv = self.codex.build_argv(make_spec("codex", "read-only", Path("/runs/r1")))
        pairs = argv_pairs(argv)
        for pair in [
            ("-p", "leaf"),
            ("-c", "agents.enabled=false"),
            ("--disable", "multi_agent_v2"),
            ("-s", "read-only"),
            ("-m", "m-1"),
            ("-c", "model_reasoning_effort=low"),
            ("-C", "/workspace/work/repo"),
            ("-o", "/runs/r1/codex-last-message.md"),
        ]:
            self.assertIn(pair, pairs, f"codex read-only argv lacks {pair}")
        self.assertIn(
            "--ignore-rules",
            argv,
            "read-only is bypassed by execpolicy rules without it",
        )
        for override in (
            "features.memories=false",
            "features.plugins=false",
            "skills.include_instructions=false",
            'web_search="disabled"',
        ):
            self.assertIn(
                ("-c", override),
                pairs,
                f"{override} must be repeated as -c: a project .codex/config.toml outranks -p leaf",
            )
        self.assertIn("--json", argv)
        self.assertEqual(argv[-1], "-", "prompt comes from stdin (the prompt file)")
        self.assertNotIn("workspace-write", argv)
        self.assertNotIn(
            "--output-schema", argv, "schema flag only when a schema is given"
        )
        spec = make_spec("codex", "read-only", Path("/runs/r1"))
        self.assertEqual(self.codex.stdin_path(spec), spec.prompt_path)

    def test_write_excludes_temp_roots(self) -> None:
        argv = self.codex.build_argv(make_spec("codex", "write", Path("/runs/r1")))
        pairs = argv_pairs(argv)
        self.assertIn(("-s", "workspace-write"), pairs)
        self.assertIn(("-c", "sandbox_workspace_write.exclude_slash_tmp=true"), pairs)
        self.assertNotIn(
            "sandbox_workspace_write.exclude_tmpdir_env_var=true",
            argv,
            "the per-run TMPDIR (outside the workspace) must stay writable for mktemp/pytest/uv",
        )
        self.assertNotIn("read-only", argv)
        self.assertIn("--ignore-rules", argv)
        self.assertIsNone(
            self.codex.write_confinement_gap, "codex write is workspace-confined"
        )

    def test_schema(self) -> None:
        argv = self.codex.build_argv(
            make_spec("codex", "read-only", Path("/runs/r1"), schema="{}")
        )
        self.assertIn(("--output-schema", "/runs/r1/schema.json"), argv_pairs(argv))

    def test_resume_reapplies_every_leaf_flag_before_resume(self) -> None:
        argv = self.codex.build_argv(
            make_spec("codex", "read-only", Path("/runs/r1"), resume="thread-9")
        )
        at = argv.index("resume")
        before = argv[:at]
        self.assertEqual(argv[at + 1], "thread-9")
        self.assertEqual(
            c_overrides(before[: before.index("--ignore-rules")])["web_search"],
            "disabled",
            "profile -c values must precede resume",
        )
        self.assertIn(
            "developer_instructions",
            c_overrides(before[: before.index("--ignore-rules")]),
        )
        self.assertNotIn("-c", argv[at:], "every -c must precede `resume`")
        for flag in ("-p", "--ignore-rules", "-s", "-C", "-m", "--disable"):
            self.assertIn(
                flag,
                before,
                f"{flag} must precede `resume` (a bare resume drops leaf config)",
            )
        self.assertIn("--json", argv[at:])
        self.assertEqual(argv[-1], "-")


class FixtureDocsTest(unittest.TestCase):
    """The fixture docs that describe what agentctl runs must match what it generates."""

    def test_opencode_leaf_config_fixture_is_the_generated_config(self) -> None:
        documented: agentctl.Json = json.loads(
            (FIXTURES / "opencode" / "leaf-config.json").read_text()
        )
        read_only, write = (
            agentctl.opencode_leaf_config("read-only"),
            agentctl.opencode_leaf_config("write"),
        )
        read_only_agent, write_agent = read_only["agent"], write["agent"]
        if not (
            isinstance(documented, dict)
            and isinstance(read_only_agent, dict)
            and isinstance(write_agent, dict)
        ):
            self.fail("leaf configs must be JSON objects with an agent table")
        agent = documented.pop("agent")
        self.assertEqual(
            agent,
            {**read_only_agent, **write_agent},
            "fixtures/opencode/leaf-config.json drifted from opencode_leaf_config()",
        )
        self.assertEqual(
            documented, {k: v for k, v in read_only.items() if k != "agent"}
        )

    def test_codex_current_argv_doc_is_the_built_argv(self) -> None:
        use_codex_profile(self, LEAF_PROFILE_REQUIRED)
        text = (FIXTURES / "codex" / "ARGV.md").read_text()
        section = text.split("## Current leaf argv", 1)[1].split("\n## ", 1)[0]
        block = " ".join(
            ln.strip().rstrip("\\")
            for ln in section.splitlines()
            if ln.startswith("    ")
        )
        spec = make_spec(
            "codex",
            "read-only",
            Path("$RUN"),
            binary="codex",
            model="gpt-6-luna",
            cwd=Path("$R"),
        )
        self.assertEqual(
            shlex.split(block),
            agentctl.ADAPTERS["codex"].build_argv(spec),
            "fixtures/codex/ARGV.md 'Current leaf argv' drifted from CodexAdapter.build_argv",
        )


class CodexPreflightTest(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(
            tempfile.mkdtemp(prefix="agentctl-codex-home-", dir=scratch_base())
        )
        self.addCleanup(shutil.rmtree, self.home, True)
        self.fake = self.home / "fake-codex"
        # Like `codex mcp list`, the fake's listing depends on its working directory (a
        # trusted project's .codex/config.toml): it prints ./servers.json, else [].
        self.fake.write_text(
            "#!/usr/bin/env python3\nimport json, os, sys\n"
            "open(os.environ['FAKE_CODEX_ARGV'], 'w').write(json.dumps({'argv': sys.argv[1:], 'cwd': os.getcwd()}))\n"
            "print(open('servers.json').read() if os.path.exists('servers.json') else '[]')\n"
        )
        self.fake.chmod(0o755)
        self.argv_log = self.home / "argv.json"
        self.workspace = self.home / "repo"
        self.workspace.mkdir()
        self.request = RunRequest(
            harness="codex",
            model="m",
            effort="low",
            mode="read-only",
            unit="u",
            cwd=self.workspace,
            prompt="p",
        )

    def profile(self, text: str) -> None:
        (self.home / "leaf.config.toml").write_text(text)

    def run_preflight(self, servers: object) -> None:
        """Preflight with ``servers`` as the listing `codex mcp list` prints in the workspace."""
        (self.workspace / "servers.json").write_text(json.dumps(servers))
        env = {"CODEX_HOME": str(self.home), "FAKE_CODEX_ARGV": str(self.argv_log)}
        with mock.patch.dict(os.environ, env):
            agentctl.ADAPTERS["codex"].preflight(self.request, str(self.fake))

    GOOD = LEAF_PROFILE_REQUIRED

    def test_missing_profile_fails_closed(self) -> None:
        with self.assertRaisesRegex(agentctl.AgentctlError, "missing"):
            self.run_preflight([])

    def test_listing_runs_with_the_leaf_config_in_the_workspace(self) -> None:
        self.profile(self.GOOD)
        self.run_preflight(
            [{"name": "qmd", "enabled": False}, {"name": "off", "enabled": False}]
        )
        call = json.loads(self.argv_log.read_text())
        expected = ["-p", "leaf"]
        for override in (
            'web_search="disabled"',
            "agents.enabled=false",
            "features.memories=false",
            "features.plugins=false",
            "features.apps=false",
            "features.goals=false",
            "features.multi_agent_v2.enabled=false",
            "skills.include_instructions=false",
            "mcp_servers.qmd.enabled=false",
        ):
            expected += ["-c", override]
        self.assertEqual(
            call["argv"],
            [*expected, "--disable", "multi_agent_v2", "mcp", "list", "--json"],
            "the listing must load the run's leaf config: the profile, every profile value "
            "as -c, and the multi-agent switch",
        )
        self.assertEqual(
            Path(call["cwd"]),
            self.workspace,
            "the listing must run in the workspace, whose project config can add servers",
        )

    def test_server_enabled_under_the_leaf_config_fails_closed(self) -> None:
        self.profile(self.GOOD)
        with self.assertRaisesRegex(agentctl.AgentctlError, "newsrv"):
            self.run_preflight(
                [{"name": "qmd", "enabled": False}, {"name": "newsrv", "enabled": True}]
            )

    def test_workspace_project_server_fails_closed(self) -> None:
        self.profile(self.GOOD)
        elsewhere = self.home / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "servers.json").write_text("[]")
        with (
            contextlib.chdir(elsewhere),
            self.assertRaisesRegex(agentctl.AgentctlError, "projevil"),
        ):
            self.run_preflight(
                [
                    {"name": "qmd", "enabled": False},
                    {"name": "projevil", "enabled": True},
                ]
            )

    def test_malformed_listing_fails_closed(self) -> None:
        self.profile(self.GOOD)
        for listing, reason in (
            ({"servers": []}, "JSON list"),
            ([{"enabled": False}], "without a name"),
            ([{"name": "noflag"}], "noflag"),
        ):
            with (
                self.subTest(listing=listing),
                self.assertRaisesRegex(agentctl.AgentctlError, reason),
            ):
                self.run_preflight(listing)

    def hooks(self, table: dict[str, object]) -> str:
        (self.home / "hooks.json").write_text(json.dumps({"hooks": table}))
        return str(self.home / "hooks.json")

    def verify(self, mode: agentctl.Mode, path: str, profile: str = "") -> None:
        """The Codex start check for a leaf in the workspace, with ``path`` as its PATH and
        ``profile`` as the leaf profile's text."""
        self.profile(profile)
        spec = make_spec("codex", mode, self.home / "run", cwd=self.workspace)
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home)}):
            agentctl.ADAPTERS["codex"].verify_run(spec, {"PATH": path})

    def test_write_mode_refuses_a_workspace_folder_on_path(self) -> None:
        # Live, run cx1-codex-shim-*: Codex ran stand-ins for uv and python3 from such a
        # folder for the owner's hooks, outside its sandbox; the leaf could write there.
        self.hooks({"PreToolUse": [{"hooks": [{"command": "uv run --script /h/guard.py"}]}]})
        inside = self.workspace / ".venv" / "bin"
        inside.mkdir(parents=True)
        with self.assertRaisesRegex(agentctl.AgentctlError, "PATH entry") as raised:
            self.verify("write", f"{inside}{os.pathsep}/usr/bin")
        self.assertIn(repr(str(inside)), str(raised.exception))
        self.assertIn("codex or the owner's safety hooks", str(raised.exception))
        self.verify("read-only", f"{inside}{os.pathsep}/usr/bin")
        self.verify("write", "/usr/bin")

    def test_write_mode_reads_the_hooks_of_the_events_a_leaf_keeps(self) -> None:
        guard = self.workspace / "hooks" / "guard.py"
        kept = {"hooks": [{"command": f"python3 -E -s {guard}"}]}
        self.hooks({"PostToolUse": [kept], "Stop": [kept]})
        self.verify("write", "/usr/bin")  # a leaf does not run these events' hooks
        for event in ("PreToolUse", "UserPromptSubmit"):
            self.hooks({event: [kept], "PostToolUse": [kept]})
            with (
                self.subTest(event=event),
                self.assertRaisesRegex(
                    agentctl.AgentctlError, "1 path.s. of the owner's safety hook"
                ),
            ):
                self.verify("write", "/usr/bin")
        # A hook the leaf profile switches off does not run in a leaf. The owner's
        # session-record hook sits on UserPromptSubmit and is switched off there; its
        # script lives in a repository that leaves do work in.
        path = self.hooks({"UserPromptSubmit": [{"hooks": [{"command": "uv run /h/a.py"}]}, kept]})
        off = f'[hooks.state."{path}:user_prompt_submit:1:0"]\nenabled = false\n'
        self.verify("write", "/usr/bin", profile=off)
        with self.assertRaisesRegex(agentctl.AgentctlError, "safety hook"):
            self.verify("write", "/usr/bin")
        (self.home / "hooks.json").unlink()
        self.verify("write", "/usr/bin")  # no hooks file: nothing of the owner's to run

    def test_hook_states_matching_hooks_json_pass(self) -> None:
        path = self.hooks(
            {
                "PreToolUse": [{"hooks": [{"command": "guard"}]}],
                "SessionStart": [{"hooks": [{"command": "update-check"}]}],
            }
        )
        self.profile(
            self.GOOD + f'[hooks.state."{path}:session_start:0:0"]\nenabled = false\n'
        )
        self.run_preflight([])

    def test_new_non_safety_hook_fails_closed(self) -> None:
        path = self.hooks(
            {"SessionStart": [{"hooks": [{"command": "a"}, {"command": "b"}]}]}
        )
        self.profile(
            self.GOOD + f'[hooks.state."{path}:session_start:0:0"]\nenabled = false\n'
        )
        with self.assertRaisesRegex(agentctl.AgentctlError, "session_start:0:1"):
            self.run_preflight([])

    def test_stale_hook_state_fails_closed(self) -> None:
        path = self.hooks({"PreToolUse": [{"hooks": [{"command": "guard"}]}]})
        self.profile(self.GOOD + f'[hooks.state."{path}:stop:0:0"]\nenabled = false\n')
        with self.assertRaisesRegex(agentctl.AgentctlError, "no longer match"):
            self.run_preflight([])

    def test_refusal_hint_quotes_a_dotted_server_name(self) -> None:
        self.profile(self.GOOD)
        with self.assertRaisesRegex(
            agentctl.AgentctlError, re.escape('[mcp_servers."a.b"] enabled = false')
        ):
            self.run_preflight([{"name": "a.b", "enabled": True}])

    def test_profile_key_that_cannot_be_a_c_override_fails_closed(self) -> None:
        self.profile(self.GOOD + '[mcp_servers."a.b"]\nenabled = false\n')
        with self.assertRaisesRegex(agentctl.AgentctlError, "cannot be repeated"):
            self.run_preflight([])

    def test_profile_leaving_apps_or_goals_on_fails_closed(self) -> None:
        for key in ("apps", "goals"):
            self.profile(self.GOOD.replace(f"{key} = false\n", ""))
            with (
                self.subTest(key=key),
                self.assertRaisesRegex(agentctl.AgentctlError, f"features.{key}"),
            ):
                self.run_preflight([])

    def test_profile_leaving_web_search_on_fails_closed(self) -> None:
        for profile in (
            self.GOOD.replace('web_search = "disabled"\n', ""),
            self.GOOD.replace('web_search = "disabled"', 'web_search = "live"'),
        ):
            self.profile(profile)
            with (
                self.subTest(profile=profile.splitlines()[0]),
                self.assertRaisesRegex(agentctl.AgentctlError, "web_search"),
            ):
                self.run_preflight([])

    def test_profile_without_leaf_keys_fails_closed(self) -> None:
        self.profile(self.GOOD.replace("[agents]\nenabled = false\n", ""))
        with self.assertRaisesRegex(agentctl.AgentctlError, "agents.enabled"):
            self.run_preflight([])


class GrokContractTest(unittest.TestCase):
    grok = agentctl.ADAPTERS["grok"]

    def test_read_only(self) -> None:
        spec = make_spec("grok", "read-only", Path("/runs/r1"))
        argv = self.grok.build_argv(spec)
        pairs = argv_pairs(argv)
        for pair in [
            ("--sandbox", "read-only"),
            ("--session-id", spec.run_uuid),
            ("-m", "m-1"),
            ("--reasoning-effort", "low"),
            ("--output-format", "streaming-json"),
            ("--cwd", "/workspace/work/repo"),
            ("--prompt-file", "/runs/r1/prompt.txt"),
        ]:
            self.assertIn(pair, pairs, f"grok read-only argv lacks {pair}")
        for flag in (
            "--always-approve",
            "--no-subagents",
            "--no-plan",
            "--disable-web-search",
        ):
            self.assertIn(flag, argv)
        disallowed = dict(pairs)["--disallowed-tools"].split(",")
        for tool in (
            "Agent",
            "spawn_subagent",
            "workflow",
            "scheduler_create",
            "scheduler_delete",
            "scheduler_list",
            "update_goal",
            "ask_user_question",
        ):
            self.assertIn(
                tool, disallowed, f"delegation tool {tool} must be disallowed"
            )
        self.assertNotIn("--json-schema", argv)
        self.assertEqual(self.grok.stdin_path(spec), Path(os.devnull))
        denies = [rule for flag, rule in pairs if flag == "--deny"]
        for cli in ("grok", "codex", "claude", "opencode", "oracle"):
            self.assertIn(
                f"Bash({cli})", denies, f"nested {cli} must be denied by prefix"
            )
            self.assertIn(
                f"Bash(*/{cli} *)", denies, f"nested {cli} must be denied by path"
            )

    def test_nested_cli_and_use_tool_probe(self) -> None:
        events = replay("grok", "leaf-guards-probe")
        failed = [
            e.text or "" for e in events if e.kind == "tool_end" and e.name == "failed"
        ]
        self.assertTrue(
            any('deny rule on bash matching "grok"' in t for t in failed), failed
        )
        self.assertTrue(any('matching "*/codex *"' in t for t in failed), failed)
        self.assertTrue(
            any("not a valid MCP tool name" in t for t in failed),
            "use_tool must not reach spawn_subagent",
        )

    def test_env_leaf_cells_and_empty_home(self) -> None:
        spec = make_spec("grok", "read-only", Path("/runs/r1"))
        with mock.patch.dict(os.environ, {"GROK_HOME": "/real/.grok"}):
            env = self.grok.env_overrides(spec)
        self.assertEqual(
            env["HOME"], "/runs/r1/home", "HOME must be the empty per-run dir"
        )
        self.assertEqual(
            env["GROK_HOME"], "/real/.grok", "GROK_HOME stays real (auth, history)"
        )
        self.assertEqual(env["GROK_WORKFLOWS"], "0")
        for cell in ("SKILLS", "AGENTS", "RULES", "MCPS", "HOOKS"):
            self.assertEqual(env[f"GROK_CLAUDE_{cell}_ENABLED"], "false")
        self.assertIsNone(
            env["GROK_SANDBOX"], "an inherited GROK_SANDBOX must be unset"
        )

    def test_write_resume_schema(self) -> None:
        argv = self.grok.build_argv(
            make_spec(
                "grok", "write", Path("/runs/r1"), resume="sess-7", schema='{"a":1}'
            )
        )
        pairs = argv_pairs(argv)
        self.assertIn(("--sandbox", "workspace"), pairs)
        self.assertIn(("--resume", "sess-7"), pairs)
        self.assertNotIn("--session-id", argv, "--session-id is only for new sessions")
        self.assertIn(("--json-schema", '{"a":1}'), pairs)
        self.assertIn("--no-subagents", argv, "resume re-applies the leaf switch")
        self.assertIsNotNone(self.grok.write_confinement_gap)


class OpenCodeContractTest(unittest.TestCase):
    opencode = agentctl.ADAPTERS["opencode"]

    def config(self, mode: agentctl.Mode) -> dict[str, agentctl.Json]:
        with tempfile.TemporaryDirectory() as tmp:
            spec = make_spec("opencode", mode, Path(tmp))
            self.opencode.prepare(spec)
            data: agentctl.Json = json.loads((Path(tmp) / "opencode.json").read_text())
            if not isinstance(data, dict):
                self.fail(f"opencode.json must be a JSON object, got {data!r}")
            self.assertEqual(
                json.loads(
                    str(self.opencode.env_overrides(spec)["OPENCODE_CONFIG_CONTENT"])
                ),
                data,
                "OPENCODE_CONFIG_CONTENT must equal the per-run config file",
            )
            return data

    def test_read_only(self) -> None:
        spec = make_spec("opencode", "read-only", Path("/runs/r1"))
        argv = self.opencode.build_argv(spec)
        pairs = argv_pairs(argv)
        for pair in [
            ("--agent", "leaf-ro"),
            ("--format", "json"),
            ("-m", "m-1"),
            ("--variant", "low"),
            ("--dir", "/workspace/work/repo"),
        ]:
            self.assertIn(pair, pairs)
        self.assertIn("--pure", argv)
        self.assertNotIn("--auto", argv, "--auto would auto-approve asks")
        self.assertEqual(
            self.opencode.stdin_path(spec),
            spec.prompt_path,
            "prompt is read from stdin, never argv",
        )
        permission = agentctl.jget(
            self.config("read-only"), "agent", "leaf-ro", "permission"
        )
        self.assertEqual(
            agentctl.jget(permission, "*"),
            "deny",
            "task/skill/edit/write denied by default",
        )
        self.assertEqual(
            agentctl.jget(permission, "bash"),
            {"*": "deny", "pwd": "allow"},
            "read-only shell: deny-all plus the literal `pwd` only (tool kept for Zen)",
        )
        self.assertIsNone(
            agentctl.jget(permission, "task"), "task must not be re-allowed"
        )
        env = self.opencode.env_overrides(spec)
        self.assertEqual(env["OPENCODE_CONFIG"], "/runs/r1/opencode.json")
        self.assertEqual(env["OPENCODE_CONFIG_DIR"], "/runs/r1/opencode-config")
        self.assertEqual(env["OPENCODE_DISABLE_PROJECT_CONFIG"], "1")
        self.assertEqual(env["OPENCODE_DISABLE_CLAUDE_CODE"], "1")
        self.assertEqual(env["OPENCODE_DISABLE_EXTERNAL_SKILLS"], "1")
        self.assertIn("none", self.opencode.efforts)
        self.assertEqual(agentctl.jget(self.config("read-only"), "mcp"), {})

    def test_write(self) -> None:
        argv = self.opencode.build_argv(
            make_spec("opencode", "write", Path("/runs/r1"), resume="ses_1")
        )
        self.assertIn(("--agent", "leaf-rw"), argv_pairs(argv))
        self.assertIn(("-s", "ses_1"), argv_pairs(argv))
        permission = agentctl.jget(
            self.config("write"), "agent", "leaf-rw", "permission"
        )
        for tool in ("task", "skill", "question", "external_directory"):
            self.assertEqual(
                agentctl.jget(permission, tool),
                "deny",
                f"{tool} must be denied in write mode",
            )
        self.assertEqual(agentctl.jget(permission, "bash", "codex*"), "deny")
        self.assertEqual(agentctl.jget(permission, "bash", "*/codex*"), "deny")
        self.assertEqual(agentctl.jget(permission, "bash", "*agentctl*"), "deny")
        self.assertIsNotNone(
            self.opencode.write_confinement_gap, "opencode bash is not path-confined"
        )

    def test_provider_env_keys_discovered_and_filtered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "models.json"
            cache.write_text(
                json.dumps(
                    {
                        "custom-prov": {
                            "env": [
                                "CUSTOM_API_KEY",
                                "OPENCODE_CONFIG_CONTENT",
                                "LD_PRELOAD",
                                "PATH",
                                "bad-name",
                            ]
                        },
                        "openrouter": {"env": ["OPENROUTER_API_KEY", "EXTRA_OR_TOKEN"]},
                    }
                )
            )
            self.assertEqual(
                agentctl.opencode_provider_env_keys("custom-prov", cache),
                frozenset({"CUSTOM_API_KEY"}),
            )
            self.assertEqual(
                agentctl.opencode_provider_env_keys("openrouter", cache),
                frozenset({"OPENROUTER_API_KEY", "EXTRA_OR_TOKEN"}),
            )
            self.assertEqual(
                agentctl.opencode_provider_env_keys("kimi-code-plan-global", cache),
                frozenset({"KIMI_API_KEY"}),
            )


# ------------------------------------------------------------------ core refusals


class CoreRefusalTest(Sandbox):
    def create(
        self, request: RunRequest, adapter: agentctl.Adapter | None = None
    ) -> RunSpec:
        chosen = adapter or agentctl.ADAPTERS.get(request.harness) or FakeAdapter("ok")
        return agentctl.create_run(request, chosen, "/opt/bin/fake", self.runs)

    def test_unconfined_write_refused_without_opt_in(self) -> None:
        for harness in ("grok", "opencode"):
            with (
                self.subTest(harness=harness),
                self.assertRaisesRegex(agentctl.AgentctlError, "cannot confine"),
            ):
                self.create(self.request(harness, mode="write"))

    def test_unconfined_write_opt_in_is_recorded(self) -> None:
        spec = self.create(
            self.request("grok", mode="write", allow_unconfined_write=True)
        )
        record = json.loads((spec.run_dir / agentctl.SPEC_FILE).read_text())
        self.assertIs(record["allow_unconfined_write"], True)
        self.assertTrue(
            record["write_confinement"].startswith("unconfined:"),
            "spec.json must say the write run is unconfined",
        )

    def test_training_model_needs_opt_in(self) -> None:
        with self.assertRaisesRegex(agentctl.AgentctlError, "trains on prompts"):
            self.create(
                self.request(
                    "opencode", model="opencode/muse-spark-1.3-contributor-free"
                )
            )
        with mock.patch.object(agentctl.OpenCodeAdapter, "verify_run", lambda *_: None):
            spec = self.create(
                self.request(
                    "opencode",
                    model="opencode/muse-spark-1.3-contributor-free",
                    allow_training_data=True,
                )
            )
        self.assertTrue(
            json.loads((spec.run_dir / agentctl.SPEC_FILE).read_text())[
                "allow_training_data"
            ]
        )

    def test_workspace_containing_runs_dir_refused(self) -> None:
        with self.assertRaisesRegex(
            agentctl.AgentctlError, "contains the runs directory"
        ):
            self.create(self.request(cwd=self.base))

    def test_workspace_under_system_tmp_refused(self) -> None:
        with (
            tempfile.TemporaryDirectory(dir="/tmp") as tmp,
            self.assertRaisesRegex(agentctl.AgentctlError, "system temp"),
        ):
            self.create(self.request(cwd=Path(tmp)))

    def test_schema_refused_where_unsupported_and_effort_validated(self) -> None:
        with self.assertRaisesRegex(agentctl.AgentctlError, "structured-output"):
            self.create(self.request("opencode", schema="{}"))
        with self.assertRaisesRegex(agentctl.AgentctlError, "effort"):
            self.create(self.request("grok", effort="turbo"))

    def test_no_model_is_refused_by_name(self) -> None:
        # Owner, 2026-11-28: no blanket model bans. The models refused by agentctl 1.1.0
        # and 1.2.0 start like any other, and the run records the requested model.
        for index, (harness, model) in enumerate(
            (("codex", "gpt-6.1-sol"), ("codex", "gpt-6-astra"), ("fake", "gpt-6-astra"))
        ):
            with self.subTest(harness=harness, model=model):
                spec = self.create(
                    self.request(harness, model=model, unit=f"unit-{index}"),
                    FakeAdapter("ok", name=harness),
                )
                self.assertEqual(spec.model, model)
                self.assertTrue((spec.run_dir / agentctl.SPEC_FILE).is_file())

    def test_concurrent_resume_of_one_session_refused(self) -> None:
        busy = self.create(self.request(resume="sess-1"), FakeAdapter("ok"))
        agentctl.write_pid(busy.run_dir / agentctl.EXEC_PID_FILE, os.getpid())
        with self.assertRaisesRegex(agentctl.AgentctlError, "already active"):
            self.create(self.request(resume="sess-1"), FakeAdapter("ok"))

    def finish(self, run_dir: Path, session_id: str, input_tokens: int) -> None:
        """Make a created run look finished, with the session id and input usage its
        result.json would record."""
        (run_dir / agentctl.RESULT_FILE).write_text(
            json.dumps(
                {
                    "state": "ok",
                    "exit_code": 0,
                    "session_id": session_id,
                    "usage": {
                        "input": input_tokens,
                        "cached_input": 0,
                        "output": 1,
                        "reasoning": 0,
                        "cost_usd": None,
                    },
                    "duration_s": 1.0,
                    "event_count": 1,
                }
            )
        )
        agentctl.write_exit_once(run_dir / agentctl.EXIT_FILE, "0\n")

    def spec_record(self, spec: RunSpec) -> dict[str, agentctl.Json]:
        data: agentctl.Json = json.loads(
            (spec.run_dir / agentctl.SPEC_FILE).read_text()
        )
        if not isinstance(data, dict):
            self.fail(f"spec.json must be a JSON object, got {data!r}")
        return data

    def test_resume_records_prior_input_and_flags_a_large_history(self) -> None:
        prior = self.create(self.request(), FakeAdapter("ok"))
        self.finish(prior.run_dir, "sess-big", agentctl.RESUME_INPUT_WARN + 1)
        spec = self.create(self.request(resume="sess-big"), FakeAdapter("ok"))
        self.assertEqual(
            self.spec_record(spec)["resume_prior_input"], agentctl.RESUME_INPUT_WARN + 1
        )
        notice = agentctl.large_resume_notice(spec)
        self.assertIsNotNone(notice)
        assert notice is not None
        self.assertIn(f"{agentctl.RESUME_INPUT_WARN + 1:,}", notice)
        self.assertIn("fresh session", notice)
        self.assertTrue(notice.startswith("agentctl: large resume:"))

    def test_resume_at_threshold_or_unrecorded_session_is_silent(self) -> None:
        prior = self.create(self.request(), FakeAdapter("ok"))
        self.finish(prior.run_dir, "sess-small", agentctl.RESUME_INPUT_WARN)
        small = self.create(self.request(resume="sess-small"), FakeAdapter("ok"))
        self.assertEqual(
            self.spec_record(small)["resume_prior_input"], agentctl.RESUME_INPUT_WARN
        )
        self.assertIsNone(agentctl.large_resume_notice(small))
        fresh = self.create(self.request(resume="never-recorded"), FakeAdapter("ok"))
        self.assertIsNone(self.spec_record(fresh)["resume_prior_input"])
        self.assertIsNone(agentctl.large_resume_notice(fresh))

    def test_no_secret_or_prompt_in_spec(self) -> None:
        use_codex_profile(self, LEAF_PROFILE_FULL)
        with mock.patch.dict(os.environ, {"XAI_API_KEY": "SENTINEL-SECRET-123"}):
            for harness in ("grok", "codex", "opencode"):
                adapter = agentctl.ADAPTERS[harness]
                request = self.request(
                    harness,
                    unit=f"u-{harness}",
                    prompt="PROMPT-SENTINEL",
                    model="opencode/test" if harness == "opencode" else "m",
                )
                with (
                    mock.patch.object(type(adapter), "preflight", lambda *_: None),
                    mock.patch.object(type(adapter), "verify_run", lambda *_: None),
                ):
                    spec = self.create(request, adapter)
                text = (spec.run_dir / agentctl.SPEC_FILE).read_text()
                for secret in ("SENTINEL-SECRET-123", "PROFILE-SECRET-7"):
                    self.assertNotIn(
                        secret, text, f"{harness}: secret leaked into spec.json"
                    )
                self.assertNotIn(
                    "PROMPT-SENTINEL",
                    text,
                    f"{harness}: prompt must be in prompt.txt only",
                )
                self.assertEqual(spec.prompt_path.read_text(), "PROMPT-SENTINEL")


# ---------------------------------------------------------------------- task routes


class TaskRouteTest(Sandbox):
    """`start --task` picks model and effort from TASK_ROUTES and records the choice."""

    CODEX_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})

    def start(self, *argv: str, harness: str = "codex") -> tuple[int, str, str]:
        """Run `agentctl start ... --foreground` with a fake harness standing in for
        ``harness``; return the exit code, stdout and stderr."""
        fake = FakeAdapter("ok", name=harness, efforts=self.CODEX_EFFORTS)
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.dict(agentctl.ADAPTERS, {harness: fake}),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = agentctl.main(
                ["start", "--harness", harness, "--mode", "read-only", "--unit", "unit-a",
                 "--cwd", str(self.work), "--prompt", "p", "--foreground", *argv]
            )
        return code, out.getvalue(), err.getvalue()

    def saved(self, run_dir: Path) -> dict[str, agentctl.Json]:
        record: agentctl.Json = json.loads((run_dir / agentctl.SPEC_FILE).read_text())
        if not isinstance(record, dict):
            self.fail("spec.json must be a JSON object")
        return record

    def test_every_route_names_a_launchable_setting(self) -> None:
        for harness, routes in agentctl.TASK_ROUTES.items():
            for task, route in routes.items():
                for setting in (route.first, route.step_up):
                    if setting is None:
                        continue
                    with self.subTest(harness=harness, task=task, setting=str(setting)):
                        self.assertIn(task, agentctl.TASK_CLASSES, "a route needs a known class")
                        self.assertIn(
                            setting.effort,
                            agentctl.ADAPTERS[harness].efforts,
                            "the adapter would refuse this route's effort",
                        )

    def test_claude_and_agy_route_every_class_by_difficulty(self) -> None:
        for harness in ("claude", "agy"):
            with self.subTest(harness=harness):
                self.assertEqual(list(agentctl.TASK_ROUTES[harness]), list(agentctl.TASK_CLASSES))
                with self.assertRaisesRegex(agentctl.AgentctlError, f"a {harness} start needs --task CLASS"):
                    agentctl.route_setting(harness, None, "m", "high", False)
        used = {
            harness: {s.model for r in agentctl.TASK_ROUTES[harness].values() for s in (r.first, r.step_up) if s}
            for harness in ("claude", "agy")
        }
        # Fable draws on a separate higher-cost session pool, so only the hardest tier takes it;
        # every other Claude route stays on Haiku, Sonnet or Opus.
        self.assertEqual(used["claude"], {"haiku", "sonnet", "opus", "fable"})
        for task, route in agentctl.TASK_ROUTES["claude"].items():
            for setting in (route.first, route.step_up):
                if setting is not None:
                    with self.subTest(task=task, setting=str(setting)):
                        self.assertEqual(setting.model == "fable", task == "hardest")
        # Carbon scores like Neon at high in over twice the time at a higher price; Argon and
        # Gemini 3.8 Flash leave the catalog on 2026-11-30.
        self.assertEqual(used["agy"], {"gemini-4-hydrogen", "gemini-4-neon"})

    def test_codex_routes_every_class_and_never_sol_6_2_at_max(self) -> None:
        self.assertEqual(
            list(agentctl.TASK_ROUTES["codex"]),
            list(agentctl.TASK_CLASSES),
            "a Codex lane must find a route for every task class, in the classes' order",
        )
        # Cost policy (references/adapters.md, Codex task routes): GPT-6.2 Astra costs three to four
        # times Sol 6.2 per task, so only the single hardest unit takes it, and never at max, which
        # adds 0.4 Intelligence Index points for 59% more.
        for task, route in agentctl.TASK_ROUTES["codex"].items():
            for setting in (route.first, route.step_up):
                if setting is not None and setting.model == "gpt-6.2-astra":
                    with self.subTest(task=task, setting=str(setting)):
                        self.assertEqual(task, "hardest")
                        self.assertNotEqual(setting.effort, "max")
        # AA Coding Agent Index v2.1 (2026-11-28): Sol 6.2 scores 48.6 at max, below 49.8 at xhigh.
        for task, route in agentctl.TASK_ROUTES["codex"].items():
            for setting in (route.first, route.step_up):
                with self.subTest(task=task):
                    self.assertNotEqual(
                        (setting.model, setting.effort) if setting else None,
                        ("gpt-6.2-sol", "max"),
                    )

    def test_routed_start_runs_and_records_the_routes_setting(self) -> None:
        code, out, err = self.start("--task", "hard", "--step-up")
        route = agentctl.TASK_ROUTES["codex"]["hard"]
        assert route.step_up is not None
        self.assertNotEqual(route.first.effort, route.step_up.effort, "the test needs an effort change")
        self.assertEqual(code, 0, err)
        run_dir = Path(out.splitlines()[0])
        self.assertTrue((run_dir / agentctl.SPEC_FILE).is_file(), "stdout starts with the run directory")
        self.assertIn(f"agentctl: task hard (step-up) -> codex:{route.step_up}", err)
        self.assertNotIn("agentctl: task", out, "the route notice goes to stderr, never stdout")
        saved = self.saved(run_dir)
        self.assertEqual(
            (saved["model"], saved["effort"], saved["task"], saved["task_step_up"], saved["route_overrides"]),
            (route.step_up.model, route.step_up.effort, "hard", True, []),
        )
        receipt = self.result(run_dir)
        self.assertEqual((receipt["state"], receipt["task"]), ("ok", "hard"))
        self.assertEqual(receipt["requested_effort"], route.step_up.effort)

    def test_routed_resume_keeps_the_session_and_the_route(self) -> None:
        code, out, err = self.start("--task", "review", "--resume", "sess-9")
        self.assertEqual(code, 0, err)
        saved = self.saved(Path(out.splitlines()[0]))
        first = agentctl.TASK_ROUTES["codex"]["review"].first
        self.assertEqual(
            (saved["resume"], saved["task"], saved["model"], saved["effort"]),
            ("sess-9", "review", first.model, first.effort),
        )

    def test_codex_start_without_a_task_is_refused_and_makes_no_run(self) -> None:
        code, out, err = self.start("--model", "gpt-6.2-sol", "--effort", "low")
        self.assertEqual((code, out), (2, ""), "a Codex start naming no task class must not run")
        self.assertIn("a codex start needs --task CLASS", err)
        self.assertIn("agentctl routes --harness codex", err, "the refusal names where the classes are")
        self.assertEqual(list(self.runs.glob("unit-a-*")), [], "a refused start made a run")

    def test_codex_task_with_a_user_named_setting_records_both_overrides(self) -> None:
        code, out, err = self.start("--task", "review", "--model", "gpt-6.2-astra", "--effort", "high")
        self.assertEqual(code, 0, err)
        saved = self.saved(Path(out.splitlines()[0]))
        self.assertEqual(
            (saved["model"], saved["effort"], saved["task"], saved["route_overrides"]),
            ("gpt-6.2-astra", "high", "review", ["model", "effort"]),
        )
        self.assertIn("the caller set model and effort", err)

    def test_harness_without_routes_still_starts_from_model_and_effort(self) -> None:
        code, out, err = self.start("--model", "grok-4.7", "--effort", "high", harness="grok")
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "", "a start on a harness without routes prints nothing new")
        saved = self.saved(Path(out.splitlines()[0]))
        self.assertEqual(
            (saved["model"], saved["effort"], saved["task"], saved["route_overrides"]),
            ("grok-4.7", "high", None, []),
        )

    def test_abbreviations_version_1_0_0_accepted_still_parse(self) -> None:
        # --task and --step-up share only the prefixes --t and --s with older options
        # (--timeout and --schema); every longer prefix of an old option stays unique.
        args = agentctl.parser().parse_args(
            ["start", "--harness", "grok", "--model", "m", "--effort", "low", "--mode",
             "read-only", "--unit", "u", "--prompt", "p", "--t", "60", "--s", "s.json"]
        )
        self.assertEqual((args.timeout, args.schema, args.task), (60.0, "s.json", None))

    def test_task_takes_the_route_and_step_up_takes_the_next_setting(self) -> None:
        for task in ("literal", "hard"):  # literal changes model, hard changes effort
            route = agentctl.TASK_ROUTES["codex"][task]
            assert route.step_up is not None
            with self.subTest(task=task):
                self.assertEqual(
                    agentctl.route_setting("codex", task, None, None, False),
                    agentctl.RoutedSetting(route.first, task, False, ()),
                )
                self.assertEqual(
                    agentctl.route_setting("codex", task, None, None, True),
                    agentctl.RoutedSetting(route.step_up, task, True, ()),
                )

    def test_step_up_without_a_routed_step_up_is_refused(self) -> None:
        with self.assertRaisesRegex(agentctl.AgentctlError, "no step-up route"):
            agentctl.route_setting("codex", "smoke", None, None, True)
        with self.assertRaisesRegex(agentctl.AgentctlError, "--step-up needs --task"):
            agentctl.route_setting("codex", None, "m", "low", True)

    def test_overrides_are_recorded_and_a_model_override_needs_an_effort(self) -> None:
        route = agentctl.TASK_ROUTES["codex"]["review"].first
        effort_only = agentctl.route_setting("codex", "review", None, "xhigh", False)
        self.assertEqual(
            (str(effort_only.setting), effort_only.overrides),
            (f"{route.model}/xhigh", ("effort",)),
        )
        both = agentctl.route_setting("codex", "review", "gpt-6.2-astra", "medium", False)
        self.assertNotEqual(route.effort, "medium", "the test needs an effort the route lacks")
        self.assertEqual(
            (str(both.setting), both.task, both.overrides),
            ("gpt-6.2-astra/medium", "review", ("model", "effort")),
        )
        with self.assertRaisesRegex(agentctl.AgentctlError, "--model also needs --effort"):
            agentctl.route_setting("codex", "review", "gpt-6.2-astra", None, False)

    def test_codex_needs_a_task_and_unrouted_harnesses_need_both_settings(self) -> None:
        for model, effort in ((None, None), ("m", None), (None, "low"), ("m", "low")):
            with (
                self.subTest(model=model, effort=effort),
                self.assertRaisesRegex(agentctl.AgentctlError, "a codex start needs --task CLASS"),
            ):
                agentctl.route_setting("codex", None, model, effort, False)
        for model, effort in ((None, None), ("m", None), (None, "low")):
            with (
                self.subTest(model=model, effort=effort),
                self.assertRaisesRegex(
                    agentctl.AgentctlError, r"pass both --model and --effort \(grok has no task routes\)"
                ),
            ):
                agentctl.route_setting("grok", None, model, effort, False)
        self.assertEqual(
            agentctl.route_setting("grok", None, "grok-4.7", "high", False),
            agentctl.RoutedSetting(agentctl.Setting("grok-4.7", "high")),
            "an explicit model and effort keep working on every harness",
        )

    def test_task_on_a_harness_without_routes_names_the_working_remedy(self) -> None:
        with self.assertRaisesRegex(
            agentctl.AgentctlError, "grok has no task routes .*: drop --task and pass --model and --effort"
        ):
            agentctl.route_setting("grok", "review", None, None, False)
        with self.assertRaisesRegex(agentctl.AgentctlError, r"grok has no task routes .*: drop --task$"):
            agentctl.route_setting("grok", "review", "grok-4.7", "high", False)

    def test_a_task_override_may_name_any_model(self) -> None:
        spec = agentctl.create_run(
            self.request(
                "codex", model="gpt-6-astra", effort="high", task="hard",
                route_overrides=("model", "effort"),
            ),
            FakeAdapter("ok", name="codex", efforts=self.CODEX_EFFORTS), "/opt/bin/fake", self.runs,
        )
        saved = self.saved(spec.run_dir)
        self.assertEqual(
            (saved["model"], saved["task"], saved["route_overrides"]),
            ("gpt-6-astra", "hard", ["model", "effort"]),
        )

    def test_status_reports_the_task(self) -> None:
        code, out, err = self.start("--task", "review")
        self.assertEqual(code, 0, err)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(agentctl.main(["status", "--json"]), 0)
        self.assertEqual(json.loads(output.getvalue())[0]["task"], "review")

    def test_spec_written_before_task_routes_still_loads(self) -> None:
        spec = agentctl.create_run(self.request(), FakeAdapter("ok"), sys.executable, self.runs)
        path = spec.run_dir / agentctl.SPEC_FILE
        record = json.loads(path.read_text())
        for key in ("task", "task_step_up", "route_overrides"):
            record.pop(key)
        path.write_text(json.dumps(record))
        loaded, _ = agentctl.load_spec(spec.run_dir)
        self.assertEqual((loaded.task, loaded.task_step_up, loaded.route_overrides), (None, False, ()))

    def test_routes_command_prints_each_route_and_its_step_up(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(agentctl.main(["routes", "--harness", "codex", "--json"]), 0)
        rows = {row["task"]: row for row in json.loads(output.getvalue())}
        self.assertEqual(list(rows), list(agentctl.TASK_ROUTES["codex"]))
        hard = agentctl.TASK_ROUTES["codex"]["hard"]
        assert hard.step_up is not None
        self.assertEqual(
            (rows["hard"]["model"], rows["hard"]["effort"],
             rows["hard"]["step_up_model"], rows["hard"]["step_up_effort"]),
            (hard.first.model, hard.first.effort, hard.step_up.model, hard.step_up.effort),
        )
        self.assertEqual((rows["smoke"]["step_up_model"], rows["smoke"]["step_up_effort"]), (None, None))
        text = io.StringIO()
        with contextlib.redirect_stdout(text):
            self.assertEqual(agentctl.main(["routes"]), 0)
        line = next(ln for ln in text.getvalue().splitlines() if ln.startswith("codex ") and " hard " in ln)
        self.assertIn(f"{hard.first} ", line)
        self.assertIn(f"step-up {hard.step_up}", line)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(agentctl.main(["routes", "--harness", "grok"]), 2)
        self.assertNotIn("--model", err.getvalue(), "routes takes no --model, so it must not suggest one")

    def test_route_notice_names_the_route_its_step_up_and_overrides(self) -> None:
        routed = agentctl.route_setting("codex", "review", None, "xhigh", False)
        self.assertEqual(
            agentctl.route_notice("codex", routed),
            f"agentctl: task review -> codex:{routed.setting}; the caller set effort",
        )
        stepped = agentctl.route_setting("codex", "standard", None, None, True)
        self.assertEqual(
            agentctl.route_notice("codex", stepped),
            f"agentctl: task standard (step-up) -> codex:{stepped.setting}",
        )
        bare = agentctl.route_setting("grok", None, "grok-4.7", "high", False)
        self.assertIsNone(agentctl.route_notice("grok", bare), "a start naming its model gets no notice")

# ---------------------------------------------------------------------- lifecycle


class IdentityReceiptTest(Sandbox):
    def fixture_identity(self, harness: str, fixture: str) -> agentctl.ObservedIdentity:
        lines = (FIXTURES / harness / f"{fixture}.jsonl").read_text().splitlines()
        records = [json.loads(line) for line in lines]
        session = next(
            (record.get("session_id") or record.get("sessionId")
             or record.get("conversation_id") for record in records
             if record.get("session_id") or record.get("sessionId")
             or record.get("conversation_id")),
            None,
        )
        spec = make_spec(harness, "read-only", self.base, resume=session)
        return agentctl.observed_identity(spec, lines)

    def test_captured_adapter_schemas_report_only_available_identity(self) -> None:
        cases = (
            ("codex", "trivial", None, None),
            ("opencode", "trivial", None, None),
            ("grok", "trivial", "grok-4.7-build-fast", None),
            ("grok", "write_resume", "grok-4.7-build-fast", None),
            ("claude", "p15-ro-resume", "claude-haiku-5-5", None),
            ("agy", "resume", "gemini-3.8-flash", "low"),
            ("agy", "sandbox-ro", "gemini-3.8-flash", None),
        )
        for harness, fixture, model, effort in cases:
            with self.subTest(harness=harness, fixture=fixture):
                identity = self.fixture_identity(harness, fixture)
                self.assertEqual(identity.model, model)
                self.assertEqual(identity.effort, effort)
                for value, source in ((identity.model, identity.model_source),
                                      (identity.effort, identity.effort_source)):
                    if value is None:
                        self.assertIsNone(source)
                    else:
                        self.assertRegex(source or "", r"^events\.jsonl:\d+:")

    def test_claude_current_turn_usage_excludes_cumulative_and_zero_usage_models(self) -> None:
        spec = make_spec("claude", "read-only", self.base)
        record = {
            "type": "result", "session_id": spec.run_uuid,
            "modelUsage": {"old-model": {"outputTokens": 100}},
            "model_usage_since_last_result": {
                "current-model": {"outputTokens": 2},
                "unused-model": {"outputTokens": 0},
            },
        }
        identity = agentctl.observed_identity(spec, [json.dumps(record)])
        self.assertEqual(identity.model, "current-model")
        del record["model_usage_since_last_result"]
        self.assertIsNone(agentctl.observed_identity(spec, [json.dumps(record)]).model)

    def test_claude_ignores_init_request_echo_foreign_sessions_replays_and_nested_workers(self) -> None:
        spec = make_spec("claude", "read-only", self.base)
        assistant = {
            "type": "assistant", "session_id": spec.run_uuid,
            "message": {"model": "must-not-count"},
        }
        records = [
            {"type": "system", "subtype": "init", "session_id": spec.run_uuid,
             "model": "requested-only", "per_turn_effort_active": True},
            {**assistant, "session_id": "other-session"},
            {**assistant, "isReplay": True},
            {**assistant, "parent_tool_use_id": "nested-worker"},
        ]
        self.assertEqual(
            agentctl.observed_identity(spec, [json.dumps(r) for r in records]),
            agentctl.ObservedIdentity(),
        )

    def test_conflicting_models_stay_unknown_instead_of_selecting_the_last(self) -> None:
        spec = make_spec("claude", "read-only", self.base)
        records = [
            {"type": "assistant", "session_id": spec.run_uuid,
             "message": {"model": model}}
            for model in ("first-model", "second-model")
        ]
        identity = agentctl.observed_identity(spec, [json.dumps(r) for r in records])
        self.assertIsNone(identity.model)
        self.assertIsNone(identity.model_source)

    def test_normal_execute_and_status_preserve_requests_and_report_runtime_model(self) -> None:
        fixture = FIXTURES / "claude" / "p15-ro-resume.jsonl"
        session = json.loads(fixture.read_text().splitlines()[0])["session_id"]
        adapter = FakeAdapter(f"replay:{fixture}", name="claude")
        spec = agentctl.create_run(
            self.request("claude", model="requested-sonnet", effort="low", resume=session),
            adapter, sys.executable, self.runs,
        )
        agentctl.execute(spec.run_dir, adapter, lambda: os.environ, io.StringIO())
        receipt = self.result(spec.run_dir)
        self.assertEqual(receipt["model"], "requested-sonnet", "legacy model is the request")
        self.assertEqual(receipt["effort"], "low", "legacy effort is the request")
        self.assertEqual(receipt["requested_model"], "requested-sonnet")
        self.assertEqual(receipt["requested_effort"], "low")
        self.assertEqual(receipt["requested_model_source"], "spec.json:model")
        self.assertEqual(receipt["requested_effort_source"], "spec.json:effort")
        self.assertEqual(receipt["observed_model"], "claude-haiku-5-5")
        self.assertIsNone(receipt["observed_effort"], "the request is not runtime evidence")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(agentctl.main(["status", "--json"]), 0)
        status = json.loads(output.getvalue())[0]
        for key in receipt:
            if key.startswith(("requested_", "observed_")):
                self.assertEqual(status[key], receipt[key], key)
        text = agentctl.status_table([agentctl.view_run(spec.run_dir, time.time())])
        self.assertIn("REQUESTED MODEL/EFFORT", text)
        self.assertIn("OBSERVED MODEL/EFFORT", text)
        self.assertIn("claude-haiku-5-5/?", text)
        (spec.run_dir / agentctl.EVENTS_FILE).unlink()
        archived_status = agentctl.view_run(spec.run_dir, time.time()).as_json()
        self.assertEqual(archived_status["observed_model"], receipt["observed_model"])
        self.assertEqual(archived_status["observed_model_source"], receipt["observed_model_source"])

    def test_grok_and_agy_resume_ignore_foreign_session_identity(self) -> None:
        for harness, fixture in (("grok", "write_resume"), ("agy", "resume")):
            with self.subTest(harness=harness):
                lines = (FIXTURES / harness / f"{fixture}.jsonl").read_text().splitlines()
                spec = make_spec(harness, "read-only", self.base, resume="other-session")
                self.assertEqual(agentctl.observed_identity(spec, lines), agentctl.ObservedIdentity())

    def test_live_status_reads_evidence_but_legacy_completed_status_never_scans_history(self) -> None:
        adapter = FakeAdapter("ok", name="agy")
        spec = agentctl.create_run(self.request("agy"), adapter, sys.executable, self.runs)
        raw = (FIXTURES / "agy" / "resume.jsonl").read_text()
        (spec.run_dir / agentctl.EVENTS_FILE).write_text(raw)
        view = agentctl.view_run(spec.run_dir, time.time())
        self.assertEqual(view.state, "running")
        self.assertEqual(view.as_json()["observed_effort"], "low")
        (spec.run_dir / agentctl.RESULT_FILE).write_text('{"state":"ok"}')
        (spec.run_dir / agentctl.EXIT_FILE).write_text("0")
        read_text = Path.read_text

        def without_event_history(path: Path, *args: object, **kwargs: object) -> str:
            if path.name == agentctl.EVENTS_FILE:
                raise AssertionError("completed legacy status must not load raw event history")
            return read_text(path, *args, **kwargs)  # type: ignore[arg-type]

        with mock.patch.object(Path, "read_text", without_event_history):
            legacy = agentctl.view_run(spec.run_dir, time.time())
        self.assertEqual(legacy.identity, agentctl.ObservedIdentity())
        self.assertEqual(legacy.as_json()["model"], spec.model)
        self.assertEqual(legacy.as_json()["effort"], spec.effort)

    def test_publication_streams_identity_and_skips_adapters_without_identity(self) -> None:
        spec = make_spec("agy", "read-only", self.base)
        (self.base / agentctl.EVENTS_FILE).write_text(
            (FIXTURES / "agy" / "resume.jsonl").read_text()
        )
        with mock.patch.object(Path, "read_text", side_effect=AssertionError("stream, do not buffer")):
            self.assertEqual(agentctl.run_identity(spec).effort, "low")
        for harness in ("codex", "opencode", "fake"):
            with self.subTest(harness=harness), mock.patch.object(
                Path, "open", side_effect=AssertionError("adapter has no identity fields")
            ):
                self.assertEqual(
                    agentctl.run_identity(dataclasses.replace(spec, harness=harness)),
                    agentctl.ObservedIdentity(),
                )

    def test_grok_47_rejects_max_without_restricting_older_unknown_ids(self) -> None:
        for model in ("grok-4.7", "grok-4.7-build-fast"):
            for effort in ("max", "none", "minimal"):
                with self.subTest(model=model, effort=effort):
                    self.assertIsNotNone(agentctl.grok_effort_refusal(model, effort, None))
            self.assertIsNone(agentctl.grok_effort_refusal(model, "xhigh", None))
        catalog = {"models": {"custom-id": {"info": {"reasoning_efforts": [
            {"value": "low"}, {"value": "high"}
        ]}}}}
        self.assertIsNotNone(agentctl.grok_effort_refusal("custom-id", "max", catalog))
        self.assertIsNone(agentctl.grok_effort_refusal("older-id", "max", catalog))
        home = self.base / "grok-home"
        home.mkdir()
        (home / "models_cache.json").write_text(json.dumps(catalog))
        with mock.patch.dict(os.environ, {"GROK_HOME": str(home)}):
            with self.assertRaisesRegex(agentctl.AgentctlError, "not 'max'"):
                agentctl.ADAPTERS["grok"].preflight(
                    self.request("grok", model="grok-4.7", effort="max"), "/bin/false"
                )
            agentctl.ADAPTERS["grok"].preflight(
                self.request("grok", model="custom-id", effort="high"), "/bin/false"
            )
            (home / "models_cache.json").write_text("invalid-json")
            with self.assertRaisesRegex(agentctl.AgentctlError, "effort support is unverified"):
                agentctl.ADAPTERS["grok"].preflight(self.request("grok"), "/bin/false")

    def test_claude_full_resolved_id_uses_its_catalog_entry_and_unknown_is_unverified(self) -> None:
        catalog = [{"value": "opus", "resolvedModel": "claude-opus-5-5",
                    "supportedEffortLevels": ["low", "high"]}]
        for model in ("opus", "claude-opus-5-5"):
            self.assertIsNone(agentctl.claude_effort_refusal(model, "high", catalog))
            self.assertIsNotNone(agentctl.claude_effort_refusal(model, "max", catalog))
        self.assertIsNone(agentctl.claude_effort_refusal("claude-future-id", "max", catalog))
        spec = make_spec("claude", "read-only", self.base, model="claude-future-id", effort="max")
        identity = agentctl.observed_identity(spec, [])
        self.assertIsNone(identity.effort)
        self.assertIsNone(identity.effort_source)


class LifecycleTest(Sandbox):
    def run_fake(
        self, scenario: str, env: Mapping[str, str] | None = None, **changes: object
    ) -> tuple[RunSpec, agentctl.RunResult]:
        adapter = FakeAdapter(scenario)
        spec = agentctl.create_run(
            self.request("fake", **changes), adapter, sys.executable, self.runs
        )
        handed = {**os.environ, "AGENTCTL_FAKE_UNSET": "x", **(env or {})}
        result = agentctl.execute(spec.run_dir, adapter, lambda: handed, io.StringIO())
        return spec, result

    def test_ok_run_records_everything_and_writes_exit_last(self) -> None:
        spec, result = self.run_fake("ok")
        run = spec.run_dir
        for name in (
            agentctl.SPEC_FILE,
            agentctl.PROMPT_FILE,
            agentctl.EVENTS_FILE,
            agentctl.STDERR_FILE,
            agentctl.FINAL_FILE,
            agentctl.RESULT_FILE,
            agentctl.EXIT_FILE,
            agentctl.PID_FILE,
            agentctl.EXEC_PID_FILE,
        ):
            self.assertTrue((run / name).is_file(), f"run dir lacks {name}")
        exit_mtime = (run / agentctl.EXIT_FILE).stat().st_mtime_ns
        for name in (agentctl.RESULT_FILE, agentctl.FINAL_FILE, agentctl.EVENTS_FILE):
            self.assertGreaterEqual(
                exit_mtime,
                (run / name).stat().st_mtime_ns,
                f"exit written before {name}",
            )
        self.assertEqual((run / agentctl.EXIT_FILE).read_text().strip(), "0")
        self.assertEqual(result.state, "ok")
        data = self.result(run)
        self.assertEqual(data["state"], "ok")
        self.assertEqual(data["session_id"], "fake-session-1")
        self.assertEqual(
            data["usage"],
            {
                "input": 10,
                "cached_input": 4,
                "output": 3,
                "reasoning": 0,
                "cost_usd": None,
            },
        )
        self.assertEqual(
            data["event_count"],
            7,
            "every stdout line counts, incl. the unterminated last one",
        )
        for key in (
            "started_at",
            "ended_at",
            "duration_s",
            "last_event_at",
            "harness",
            "model",
            "effort",
            "mode",
            "unit",
            "exit_code",
        ):
            self.assertIn(key, data, f"result.json lacks {key}")
        raw = (run / agentctl.EVENTS_FILE).read_text().splitlines()
        self.assertIn(
            "this line is not JSON", raw, "raw stream must keep the non-JSON line"
        )
        self.assertTrue(
            any("non-JSON stdout" in n for n in result.notes),
            "non-JSON line must become a note",
        )
        self.assertEqual((run / agentctl.FINAL_FILE).read_text(), "final answer")
        self.assertIn(
            "fake harness stderr line", (run / agentctl.STDERR_FILE).read_text()
        )

    def test_child_environment(self) -> None:
        spec, _ = self.run_fake("ok")
        env_line = next(
            json.loads(ln)
            for ln in (spec.run_dir / agentctl.EVENTS_FILE).read_text().splitlines()
            if ln.startswith('{"type": "env"')
        )
        tmpdir = Path(env_line["tmpdir"])
        self.assertEqual(
            tmpdir,
            spec.run_dir / agentctl.TMP_DIR,
            "TMPDIR must be the per-run tmp dir",
        )
        self.assertTrue(tmpdir.is_dir())
        self.assertFalse(
            agentctl.is_within(tmpdir, self.work),
            "TMPDIR must lie outside the workspace",
        )
        self.assertEqual(
            env_line["override"],
            "applied",
            "adapter env overrides must reach the child",
        )
        self.assertFalse(
            env_line["unset_present"], "a None override must unset the variable"
        )
        self.assertEqual(
            env_line["stdin"],
            "PROMPT-TEXT",
            "stdin_is_prompt feeds prompt.txt on stdin",
        )

    def test_timeout_kills_the_process_group(self) -> None:
        pidfile = self.base / "grandchild.pid"
        started = time.monotonic()
        spec, result = self.run_fake(
            "hang", {"AGENTCTL_FAKE_PIDFILE": str(pidfile)}, timeout_s=1.5
        )
        self.assertEqual(result.state, "timeout")
        self.assertEqual(self.result(spec.run_dir)["state"], "timeout")
        self.assertLess(
            time.monotonic() - started,
            1.5 + agentctl.GRACE_S + 3,
            "timeout took too long",
        )
        grandchild = int(pidfile.read_text())
        deadline = time.monotonic() + 5
        while (
            agentctl.process_start_ticks(grandchild) is not None
            and time.monotonic() < deadline
        ):
            time.sleep(0.1)
        self.assertIsNone(
            agentctl.process_start_ticks(grandchild),
            "grandchild survived the group kill",
        )

    def test_spawn_failure_is_recorded(self) -> None:
        adapter = FakeAdapter("ok")
        spec = agentctl.create_run(
            self.request(), adapter, "/nonexistent/harness-binary", self.runs
        )
        result = agentctl.execute(
            spec.run_dir, adapter, lambda: os.environ, io.StringIO()
        )
        self.assertEqual(result.state, "failed")
        self.assertTrue(any("spawn failed" in n for n in result.notes))
        self.assertEqual(
            (spec.run_dir / agentctl.EXIT_FILE).read_text().strip(), "none"
        )

    def test_stop_command_records_stopped(self) -> None:
        pidfile = self.base / "grandchild.pid"
        adapter = agentctl.ADAPTERS["opencode"]
        spec = agentctl.create_run(
            self.request("opencode", model="opencode/test"),
            adapter,
            str(stand_in_opencode(self.base / "bin")),
            self.runs,
        )
        env = {
            **os.environ,
            "AGENTCTL_FAKE_SCENARIO": "hang",
            "AGENTCTL_FAKE_PIDFILE": str(pidfile),
        }
        self.fake_settings(env)
        proc = subprocess.Popen(
            [sys.executable, str(AGENTCTL_PY), "_exec", str(spec.run_dir)],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(kill_if_running, proc)
        events = spec.run_dir / agentctl.EVENTS_FILE
        deadline = time.monotonic() + 15
        while (
            not (events.exists() and events.read_text()) and time.monotonic() < deadline
        ):
            time.sleep(0.1)
        self.assertEqual(agentctl.view_run(spec.run_dir, time.time()).state, "running")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = agentctl.main(["stop", str(spec.run_dir)])
        self.assertEqual(code, 0, f"stop failed: {out.getvalue()}")
        self.assertEqual(proc.wait(timeout=10), 1, "_exec exits 1 for a non-ok run")
        self.assertEqual(self.result(spec.run_dir)["state"], "stopped")
        self.assertIsNone(
            agentctl.process_start_ticks(int(pidfile.read_text())),
            "the harness's grandchild must not survive stop",
        )
        self.assertTrue((spec.run_dir / agentctl.EXIT_FILE).exists())

    def test_status_and_wait(self) -> None:
        spec, _ = self.run_fake("ok")
        dead = agentctl.create_run(
            self.request(unit="unit-dead"), FakeAdapter("ok"), sys.executable, self.runs
        )
        (dead.run_dir / agentctl.EXEC_PID_FILE).write_text("999999 1\n")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            agentctl.main(["status", "--json"])
        rows = {Path(r["run_dir"]).name: r for r in json.loads(out.getvalue())}
        self.assertEqual(rows[spec.run_dir.name]["state"], "ok")
        self.assertEqual(
            rows[dead.run_dir.name]["state"], "died", "no exit + supervisor gone = died"
        )
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(agentctl.main(["wait", str(spec.run_dir)]), 0)
        self.assertIn("state=ok", out.getvalue())
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                agentctl.main(["wait", str(spec.run_dir), str(dead.run_dir)]),
                1,
                "wait exits 1 when any run died",
            )

    def test_wrapper_runs(self) -> None:
        done = subprocess.run(
            [str(SCRIPTS_DIR / "agentctl"), "--version"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual((done.returncode, done.stdout.strip()), (0, agentctl.VERSION))


class FixRoundTest(Sandbox):
    """Regressions from the review round (each fails against the pre-fix code)."""

    def opencode_run(self, **changes: object) -> RunSpec:
        return agentctl.create_run(
            self.request("opencode", model="opencode/test", **changes),
            agentctl.ADAPTERS["opencode"],
            str(stand_in_opencode(self.base / "bin")),
            self.runs,
        )

    def exec_subprocess(
        self,
        spec: RunSpec,
        env: Mapping[str, str],
        timeout: float,
        stdout: int | None = subprocess.DEVNULL,
    ) -> subprocess.CompletedProcess[bytes]:
        self.fake_settings(env)
        return subprocess.run(
            [sys.executable, str(AGENTCTL_PY), "_exec", str(spec.run_dir)],
            env={**os.environ, **env},
            stdout=stdout,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )

    def test_eof_then_hang_still_times_out_and_writes_exit(self) -> None:
        spec = self.opencode_run(timeout_s=2.0)
        done = self.exec_subprocess(
            spec, {"AGENTCTL_FAKE_SCENARIO": "close-stdout"}, timeout=40
        )
        self.assertEqual(done.returncode, 1)
        self.assertTrue(
            (spec.run_dir / agentctl.EXIT_FILE).exists(),
            "exit never written after stdout EOF",
        )
        self.assertEqual(
            self.result(spec.run_dir)["state"],
            "timeout",
            "timeout must still fire after the harness closed stdout",
        )

    def test_closed_terminal_does_not_abort_recording(self) -> None:
        spec = self.opencode_run()
        env = {
            "AGENTCTL_FAKE_SCENARIO": f"replay:{FIXTURES / 'opencode' / 'trivial.jsonl'}"
        }
        self.fake_settings(env)
        proc = subprocess.Popen(
            [sys.executable, str(AGENTCTL_PY), "_exec", str(spec.run_dir)],
            env={**os.environ, **env},
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        assert proc.stdout is not None
        proc.stdout.close()  # the terminal goes away before the first write
        proc.wait(timeout=30)
        self.assertTrue(
            (spec.run_dir / agentctl.EXIT_FILE).exists(),
            "a vanished terminal must not skip exit",
        )
        self.assertEqual(self.result(spec.run_dir)["state"], "ok")

    def test_supervisor_error_kills_group_and_records_failure(self) -> None:
        pidfile = self.base / "grandchild.pid"

        class BrokenOut(io.StringIO):
            writes = 0

            def write(self, text: str) -> int:
                BrokenOut.writes += 1
                if (
                    BrokenOut.writes > 2
                ):  # header lines pass, the first event render fails
                    raise RuntimeError("recording failed")
                return super().write(text)

        adapter = FakeAdapter("hang")
        spec = agentctl.create_run(self.request(), adapter, sys.executable, self.runs)
        handed = {**os.environ, "AGENTCTL_FAKE_PIDFILE": str(pidfile)}
        with self.assertRaisesRegex(RuntimeError, "recording failed"):
            agentctl.execute(spec.run_dir, adapter, lambda: handed, BrokenOut())
        self.assertRegex(
            (spec.run_dir / agentctl.EXIT_FILE).read_text(),
            r"^-[1-9]\d*\n$",
            "exit must be written on supervisor error and record the signal that killed the harness",
        )
        data = self.result(spec.run_dir)
        self.assertEqual(data["state"], "failed")
        self.assertTrue(
            any("supervisor error" in str(n) for n in self.notes(spec.run_dir))
        )
        harness = agentctl.recorded_process_alive(spec.run_dir / agentctl.PID_FILE)
        self.assertIsNone(harness, "harness must be killed when the supervisor fails")
        self.assertIsNone(
            agentctl.process_start_ticks(int(pidfile.read_text())),
            "grandchild survived",
        )

    def test_second_exec_is_refused_and_exit_written_once(self) -> None:
        spec = self.opencode_run()
        env = {
            "AGENTCTL_FAKE_SCENARIO": f"replay:{FIXTURES / 'opencode' / 'trivial.jsonl'}"
        }
        self.assertEqual(self.exec_subprocess(spec, env, timeout=30).returncode, 0)
        before = {
            n: (spec.run_dir / n).stat().st_mtime_ns
            for n in (agentctl.EXIT_FILE, agentctl.RESULT_FILE)
        }
        again = self.exec_subprocess(spec, env, timeout=30)
        self.assertEqual(again.returncode, 2, "a finished run must be refused")
        after = {n: (spec.run_dir / n).stat().st_mtime_ns for n in before}
        self.assertEqual(
            before, after, "exit/result.json were rewritten by a second _exec"
        )
        with self.assertRaises(FileExistsError):
            agentctl.write_exit_once(spec.run_dir / agentctl.EXIT_FILE, "0\n")

    def test_concurrent_owner_is_refused(self) -> None:
        spec = self.opencode_run()
        agentctl.claim_run(spec.run_dir)
        with self.assertRaisesRegex(agentctl.AgentctlError, "already owned"):
            agentctl.claim_run(spec.run_dir)

    def test_launching_run_is_active_not_died(self) -> None:
        spec = self.opencode_run()  # spec written, _exec not started yet
        self.assertEqual(
            agentctl.view_run(spec.run_dir, time.time()).state,
            "running",
            "a just-created run must read as active while launching",
        )
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                agentctl.main(["wait", str(spec.run_dir), "--timeout", "0.5"]),
                2,
                "wait must keep waiting on a launching run, not report died",
            )
        later = time.time() + agentctl.LAUNCH_TIMEOUT_S + agentctl.GRACE_S + 1
        self.assertEqual(
            agentctl.view_run(spec.run_dir, later).state,
            "died",
            "a run that never launched becomes died after the launch window",
        )

    def test_escaped_descendant_is_incomplete(self) -> None:
        pidfile = self.base / "escaped.pid"
        spec = self.opencode_run()
        env = {
            "AGENTCTL_FAKE_SCENARIO": f"replay-escape:{FIXTURES / 'opencode' / 'trivial.jsonl'}",
            "AGENTCTL_FAKE_PIDFILE": str(pidfile),
        }
        self.addCleanup(kill_recorded_process, pidfile)
        self.exec_subprocess(spec, env, timeout=60)
        self.assertEqual(
            self.result(spec.run_dir)["state"],
            "incomplete",
            "a stream still held open by an escaped descendant must not be ok",
        )

    def test_stop_with_dead_supervisor_escalates_to_sigkill(self) -> None:
        spec = self.opencode_run()
        stubborn = subprocess.Popen(
            [sys.executable, str(FAKE_HARNESS), "stubborn"],
            stdout=subprocess.PIPE,
            start_new_session=True,
        )
        self.addCleanup(kill_if_running, stubborn)
        assert stubborn.stdout is not None
        stubborn.stdout.readline()  # SIGTERM is now ignored
        stubborn.stdout.close()
        agentctl.write_pid(spec.run_dir / agentctl.PID_FILE, stubborn.pid)
        (spec.run_dir / agentctl.EXEC_PID_FILE).write_text(
            "999999 1\n"
        )  # supervisor gone
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = agentctl.main(["stop", str(spec.run_dir)])
        self.assertEqual(
            stubborn.wait(timeout=5),
            -signal.SIGKILL,
            "a SIGTERM-ignoring harness must be SIGKILLed after the grace period",
        )
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("SIGKILL", out.getvalue(), "stop must report how the group ended")

    def test_relative_runs_dir_is_absolute(self) -> None:
        with mock.patch.dict(os.environ, {"AGENTCTL_RUNS_DIR": "relative-runs"}):
            runs = agentctl.runs_dir()
        self.assertTrue(
            runs.is_absolute(), "a relative AGENTCTL_RUNS_DIR must be resolved"
        )

    def test_default_timeout_recorded(self) -> None:
        spec = agentctl.create_run(
            self.request(), FakeAdapter("ok"), sys.executable, self.runs
        )
        self.assertEqual(
            json.loads((spec.run_dir / agentctl.SPEC_FILE).read_text())["timeout_s"],
            3600.0,
        )
        args = agentctl.parser().parse_args(
            [
                "start",
                "--harness",
                "grok",
                "--model",
                "m",
                "--effort",
                "low",
                "--mode",
                "read-only",
                "--unit",
                "u",
                "--prompt",
                "p",
            ]
        )
        self.assertEqual(args.timeout, 3600.0, "--timeout must default to 3600 s")

    def test_training_guard_matches_free_tokens(self) -> None:
        for model in (
            "openrouter/meta-llama/llama-4:free",
            "opencode/big-pickle",
            "vendor/free",
            "opencode/muse-spark-1.3-contributor-free",
            "openrouter/x/model-free",
        ):
            with (
                self.subTest(model=model),
                self.assertRaisesRegex(agentctl.AgentctlError, "trains on"),
            ):
                agentctl.ADAPTERS["opencode"].preflight(
                    self.request("opencode", model=model), "/bin/true"
                )
        for model in ("openrouter/meta/muse-spark-1.3", "vendor/freeform-coder"):
            with self.subTest(model=model):
                agentctl.ADAPTERS["opencode"].preflight(
                    self.request("opencode", model=model), "/bin/true"
                )


class FinalRoundTest(Sandbox):
    """Regressions from the delta review (each fails against the round-2 code)."""

    def wait_for(self, predicate: object, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while not predicate() and time.monotonic() < deadline:  # type: ignore[operator]
            time.sleep(0.05)

    def test_supervisor_error_after_parent_exit_still_kills_group(self) -> None:
        pidfile = self.base / "holder.pid"

        class BrokenOut(io.StringIO):
            def write(self, text: str) -> int:
                if "late" in text:  # the holder's line arrives after the parent exited
                    raise RuntimeError("render failed")
                return super().write(text)

        adapter = FakeAdapter("orphan-holder")
        spec = agentctl.create_run(self.request(), adapter, sys.executable, self.runs)
        handed = {**os.environ, "AGENTCTL_FAKE_PIDFILE": str(pidfile)}
        self.addCleanup(kill_recorded_process, pidfile)
        with self.assertRaisesRegex(RuntimeError, "render failed"):
            agentctl.execute(spec.run_dir, adapter, lambda: handed, BrokenOut())
        self.assertEqual(self.result(spec.run_dir)["state"], "failed")
        holder = int(pidfile.read_text())
        self.wait_for(lambda: agentctl.process_start_ticks(holder) is None, 3)
        self.assertIsNone(
            agentctl.process_start_ticks(holder),
            "a surviving group member must be killed even though the parent had exited",
        )

    def test_stop_is_honored_while_group_member_holds_stdout(self) -> None:
        pidfile = self.base / "holder.pid"
        spec = agentctl.create_run(
            self.request("opencode", model="opencode/test"),
            agentctl.ADAPTERS["opencode"],
            str(stand_in_opencode(self.base / "bin")),
            self.runs,
        )
        env = {
            **os.environ,
            "AGENTCTL_FAKE_SCENARIO": "orphan-holder",
            "AGENTCTL_FAKE_PIDFILE": str(pidfile),
        }
        self.addCleanup(kill_recorded_process, pidfile)
        self.fake_settings(env)
        proc = subprocess.Popen(
            [sys.executable, str(AGENTCTL_PY), "_exec", str(spec.run_dir)],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(kill_if_running, proc)
        self.wait_for(lambda: pidfile.exists() and pidfile.read_text(), 10)
        started = time.monotonic()
        with contextlib.redirect_stdout(io.StringIO()):
            agentctl.main(["stop", str(spec.run_dir)])
        proc.wait(timeout=30)
        self.assertEqual(
            self.result(spec.run_dir)["state"],
            "stopped",
            "stop must be honored while a group member keeps stdout open",
        )
        self.assertLess(
            time.monotonic() - started,
            agentctl.GRACE_S,
            "stop should not wait out the stray grace",
        )

    def test_ownership_record_appears_only_through_the_atomic_publish(self) -> None:
        spec = agentctl.create_run(
            self.request(), FakeAdapter("ok"), sys.executable, self.runs
        )
        with (
            mock.patch.object(os, "link", side_effect=OSError("publish blocked")),
            self.assertRaisesRegex(OSError, "publish blocked"),
        ):
            agentctl.claim_run(spec.run_dir)
        self.assertFalse(
            (spec.run_dir / agentctl.EXEC_PID_FILE).exists(),
            "exec.pid was written before (or without) the atomic link(2) publish, so "
            "status could read a half-written ownership record",
        )
        self.assertEqual(
            sorted(p.name for p in spec.run_dir.iterdir() if p.name.startswith(".")),
            [],
            "the unpublished temp record must be removed",
        )
        agentctl.claim_run(spec.run_dir)
        self.assertEqual(agentctl.view_run(spec.run_dir, time.time()).state, "running")

    def test_finalization_error_still_publishes_failed_result(self) -> None:
        @dataclass(frozen=True)
        class UnreadableFinal(FakeAdapter):
            def final_message(
                self, spec: RunSpec, events: Sequence[Event]
            ) -> str | None:
                raise PermissionError("final file unreadable")

        adapter = UnreadableFinal("ok")
        spec = agentctl.create_run(self.request(), adapter, sys.executable, self.runs)
        with self.assertRaisesRegex(PermissionError, "unreadable"):
            agentctl.execute(spec.run_dir, adapter, lambda: os.environ, io.StringIO())
        self.assertTrue(
            (spec.run_dir / agentctl.EXIT_FILE).exists(), "exit must still be written"
        )
        data = self.result(spec.run_dir)
        self.assertEqual(data["state"], "failed")
        self.assertTrue(
            any("finalization error" in str(n) for n in self.notes(spec.run_dir)),
            data["notes"],
        )


class CoreRoundFourTest(Sandbox):
    """Regressions from the fourth core review (each fails against the round-3 code)."""

    def test_background_job_left_in_the_group_is_ended_after_an_ok_exit(self) -> None:
        pidfile = self.base / "background.pid"
        adapter = FakeAdapter("background")
        spec = agentctl.create_run(self.request(), adapter, sys.executable, self.runs)
        handed = {**os.environ, "AGENTCTL_FAKE_PIDFILE": str(pidfile)}
        self.addCleanup(kill_recorded_process, pidfile)
        result = agentctl.execute(spec.run_dir, adapter, lambda: handed, io.StringIO())
        self.assertEqual(result.state, "ok", "the harness itself finished ok")
        self.assertIsNone(
            agentctl.process_start_ticks(int(pidfile.read_text())),
            "a same-group process the harness left behind outlived the run",
        )
        self.assertTrue(
            any("left in the harness group" in n for n in result.notes), result.notes
        )

    def test_lone_surrogate_in_the_stream_does_not_fail_the_run(self) -> None:
        stream = self.base / "surrogate.jsonl"
        stream.write_text(
            '{"type": "msg", "text": "split pair \\ud83d here"}\n'
            '{"type": "end", "input": 1, "cached": 0, "output": 1}\n'
        )
        adapter = FakeAdapter(f"replay:{stream}")
        spec = agentctl.create_run(self.request(), adapter, sys.executable, self.runs)
        terminal = io.TextIOWrapper(
            io.BytesIO(), encoding="utf-8"
        )  # strict, like a UTF-8 tty
        result = agentctl.execute(spec.run_dir, adapter, lambda: os.environ, terminal)
        self.assertEqual(
            result.state,
            "ok",
            f"a JSON-escaped lone surrogate killed the run: {result.notes}",
        )
        self.assertEqual(
            (spec.run_dir / agentctl.FINAL_FILE).read_text(encoding="utf-8"),
            "split pair \ufffd here",
            "the lone surrogate must become U+FFFD",
        )

    def test_terminal_controls_in_harness_text_are_rendered_inert(self) -> None:
        out = io.StringIO()
        renderer = agentctl.Renderer(out)
        hostile = "a\x1b]52;c;cHduZWQ=\x07b\x1b[2J\rc\x9b31m"
        renderer.event(Event("message", text=hostile))
        renderer.event(Event("message", text=hostile, partial=True))
        renderer.event(Event("command_start", name=hostile))
        rendered = out.getvalue()
        for control in ("\x1b", "\x07", "\r", "\x9b"):
            self.assertNotIn(
                control, rendered, f"harness text reached the terminal with {control!r}"
            )
        self.assertIn(
            "a\\x1b]52;c;cHduZWQ=\\x07b", rendered, "the escaped text must stay visible"
        )

    def test_a_run_finishing_during_the_view_is_never_read_as_died(self) -> None:
        adapter = FakeAdapter("ok")
        spec = agentctl.create_run(self.request(), adapter, sys.executable, self.runs)
        agentctl.execute(spec.run_dir, adapter, lambda: os.environ, io.StringIO())
        exit_file = spec.run_dir / agentctl.EXIT_FILE
        held = spec.run_dir / "exit.held"
        exit_file.rename(held)  # rewind to just before the supervisor publishes exit

        def supervisor_finishes_now(path: Path) -> int | None:
            if held.exists():
                held.rename(exit_file)  # exit published, then the supervisor is gone
            return None

        with mock.patch.object(
            agentctl, "recorded_process_alive", supervisor_finishes_now
        ):
            state = agentctl.view_run(spec.run_dir, time.time()).state
        self.assertEqual(
            state,
            "ok",
            "a run that finished between the exit check and the liveness "
            "check was reported died (wait would return 1)",
        )

    def test_signal_during_finalization_still_publishes_exit(self) -> None:
        spec = agentctl.create_run(
            self.request(), FakeAdapter("ok"), sys.executable, self.runs
        )
        script = (
            "import io, os, signal, sys\n"
            f"sys.path[:0] = [{str(SRC_DIR)!r}, {str(TESTS_DIR)!r}]\n"
            "from dataclasses import dataclass\n"
            "from pathlib import Path\n"
            "import agentctl.cli as agentctl\n"
            "from test_agentctl import FakeAdapter\n"
            "signal.signal(signal.SIGHUP, signal.SIG_DFL)  # a tmux pane's disposition\n"
            "@dataclass(frozen=True)\n"
            "class WindowClosesWhileFinalizing(FakeAdapter):\n"
            "    def final_message(self, spec, events):\n"
            "        os.kill(os.getpid(), signal.SIGHUP)\n"
            "        return super().final_message(spec, events)\n"
            "agentctl.execute(Path(sys.argv[1]), WindowClosesWhileFinalizing('ok'), lambda: os.environ,\n"
            "                 io.StringIO())\n"
        )
        done = subprocess.run(
            [sys.executable, "-c", script, str(spec.run_dir)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertTrue(
            (spec.run_dir / agentctl.EXIT_FILE).is_file(),
            f"SIGHUP during finalization killed the supervisor before exit (rc {done.returncode})",
        )
        self.assertEqual(self.result(spec.run_dir)["state"], "ok", done.stderr)

    def test_same_unit_started_twice_in_one_second_gets_its_own_dir(self) -> None:
        real_mkdir = os.mkdir
        raced: list[str] = []

        def racing_mkdir(path: str | os.PathLike[str], mode: int = 0o777) -> None:
            if Path(path).parent == self.runs and not raced:
                raced.append(str(path))
                real_mkdir(
                    path, mode
                )  # a concurrent `start` of the same unit wins this name
            real_mkdir(path, mode)

        with mock.patch.object(os, "mkdir", racing_mkdir):
            spec = agentctl.create_run(
                self.request(), FakeAdapter("ok"), sys.executable, self.runs
            )
        self.assertEqual(len(raced), 1, "the race was not exercised")
        self.assertNotEqual(
            str(spec.run_dir), raced[0], "two starts must never share a run directory"
        )
        self.assertTrue((spec.run_dir / agentctl.SPEC_FILE).is_file())

    def test_non_finite_timeout_refused(self) -> None:
        for timeout in (float("nan"), float("inf")):
            with (
                self.subTest(timeout=timeout),
                self.assertRaisesRegex(agentctl.AgentctlError, "finite"),
            ):
                agentctl.create_run(
                    self.request(timeout_s=timeout),
                    FakeAdapter("ok"),
                    sys.executable,
                    self.runs,
                )


class CoreRoundSixTest(Sandbox):
    """Regressions from review round 2 (each fails against prior behavior)."""

    def test_concurrent_resumes_of_one_session_serialize(self) -> None:
        @dataclass(frozen=True)
        class SlowPreflight(FakeAdapter):
            def preflight(self, request: RunRequest, binary: str) -> None:
                time.sleep(
                    0.5
                )  # widens the window between the busy check and spec.json

        adapter = SlowPreflight("ok")
        outcomes: list[str] = []

        def start(unit: str) -> None:
            try:
                agentctl.create_run(
                    self.request(unit=unit, resume="sess-9"),
                    adapter,
                    sys.executable,
                    self.runs,
                )
                outcomes.append("created")
            except agentctl.AgentctlError as exc:
                outcomes.append(f"refused: {exc}")

        starts = [threading.Thread(target=start, args=(f"r{i}",)) for i in range(2)]
        for thread in starts:
            thread.start()
        for thread in starts:
            thread.join(timeout=30)
        self.assertEqual(
            sorted(o.partition(":")[0] for o in outcomes),
            ["created", "refused"],
            f"two concurrent resumes of one session must not both start: {outcomes}",
        )
        self.assertTrue(any("already active" in o for o in outcomes), outcomes)

    def test_failed_ownership_write_leaves_no_temp_file(self) -> None:
        spec = agentctl.create_run(
            self.request(), FakeAdapter("ok"), sys.executable, self.runs
        )
        real_write = Path.write_text

        def disk_fills(path: Path, data: str, *args: object, **kwargs: object) -> int:
            if path.name.startswith(f".{agentctl.EXEC_PID_FILE}."):
                real_write(path, data[:3])
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_write(path, data)

        with (
            mock.patch.object(Path, "write_text", disk_fills),
            self.assertRaisesRegex(OSError, "No space"),
        ):
            agentctl.claim_run(spec.run_dir)
        self.assertEqual(
            [p.name for p in spec.run_dir.iterdir() if p.name.startswith(".")],
            [],
            "a failed ownership write left its temp file in the run directory",
        )
        self.assertFalse((spec.run_dir / agentctl.EXEC_PID_FILE).exists())


class SolReviewTest(Sandbox):
    """Regressions from the GPT-6 Sol review of the committed code (each fails against it)."""

    def test_caller_secret_never_reaches_the_harness(self) -> None:
        adapter = FakeAdapter("ok")
        spec = agentctl.create_run(self.request(), adapter, sys.executable, self.runs)
        handed = {**os.environ, "SENTINEL_API_KEY": "SENTINEL-VALUE-91"}
        agentctl.execute(spec.run_dir, adapter, lambda: handed, io.StringIO())
        env_line = next(
            json.loads(ln)
            for ln in (spec.run_dir / agentctl.EVENTS_FILE).read_text().splitlines()
            if ln.startswith('{"type": "env"')
        )
        self.assertNotIn(
            "SENTINEL_API_KEY",
            env_line["names"],
            "a caller credential the adapter did not ask for reached the harness",
        )
        self.assertIn("PATH", env_line["names"], "base variables must still reach it")
        self.assertIn(
            "AGENTCTL_FAKE_SCENARIO",
            (spec.run_dir / agentctl.SPEC_FILE).read_text(),
            "spec.json must record the inherited variable names",
        )

    def test_each_adapter_inherits_only_its_credentials(self) -> None:
        cases: tuple[tuple[str, str, set[str]], ...] = (
            ("codex", "gpt-6-luna", {"CODEX_HOME"}),
            ("grok", "grok-4.7-build-fast", {"XAI_API_KEY"}),
            ("opencode", "openrouter/meta/muse-spark-1.3", {"OPENROUTER_API_KEY"}),
            (
                "opencode",
                "opencode/muse-spark-1.3-contributor-free",
                {"OPENCODE_API_KEY"},
            ),
            ("opencode", "unlisted-provider/model", set()),
        )
        for harness, model, expected in cases:
            with self.subTest(harness=harness, model=model):
                spec = make_spec(harness, "read-only", Path("/runs/r1"), model=model)
                self.assertEqual(
                    set(agentctl.ADAPTERS[harness].inherited_env(spec)), expected
                )

    def test_env_handoff_to_a_reader_that_stops_reading_times_out(self) -> None:
        fifo = self.base / "stalled.fifo"
        os.mkfifo(fifo, 0o600)
        reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)  # opens, never reads
        self.addCleanup(os.close, reader)
        big = {"PAD": "x" * 300_000}  # more than a pipe buffer holds
        raised: list[BaseException] = []

        def send() -> None:
            try:
                agentctl.send_environment(fifo, big, 1.0)
            except agentctl.AgentctlError as exc:
                raised.append(exc)

        sender = threading.Thread(target=send, daemon=True)
        started = time.monotonic()
        sender.start()
        sender.join(timeout=10)
        self.assertFalse(sender.is_alive(), "send_environment hung past its deadline")
        self.assertEqual(
            len(raised), 1, "a stalled reader must end in an AgentctlError"
        )
        self.assertLess(time.monotonic() - started, 5.0)

    def test_codex_completed_turn_without_final_message_is_incomplete(self) -> None:
        codex = agentctl.ADAPTERS["codex"]
        events = [e for e in replay("codex", "trivial") if e.kind != "message"]
        spec = make_spec("codex", "read-only", self.base)  # no -o file in this run dir
        self.assertIsNotNone(agentctl.last_done(events), "the turn completed")
        self.assertEqual(
            codex.outcome(spec, events, 0),
            "incomplete",
            "exit 0 with turn.completed but no final message is not success",
        )
        self.assertEqual(codex.outcome(spec, replay("codex", "trivial"), 0), "ok")


# --------------------------------------------------- Claude Code and Antigravity

CLAUDE_P13_SESSION = "1d853732-6fd6-463f-8715-353870303c3b"  # p15 resumes it
CLAUDE_P14_SESSION = "8fad9196-3b66-4030-bab6-027a561e35bd"
AGY_P09_CONVERSATION = "c9c94fda-be00-4c00-8fc6-c9c19b57eeb9"  # resume.jsonl resumes it
AGY_FRESH_CONVERSATION = (
    "fd07953c-26cd-41ac-9af7-85e9f5c9cfde"  # what agy started instead
)

# Caller variables a leaf must never see (credentials, and the ones that switch account,
# auth store or config directory).
CALLER_SECRETS = {
    "SENTINEL_API_KEY": "SENTINEL-VALUE-91",
    "ANTHROPIC_API_KEY": "SENTINEL-ANTHROPIC-KEY",
    "CLAUDE_CONFIG_DIR": "/sentinel/claude-config",
    "GEMINI_API_KEY": "SENTINEL-GEMINI-KEY",
    "AGY_ADC_AUTH": "1",
    "SSH_CONNECTION": "192.0.2.1 50000 192.0.2.2 22",
}


CLAUDE_HOOKED_SESSION = "c7307cbd-913e-45ce-a1c3-7c2f31526561"  # hooked-ro-secrets
OWNER_SECRET = "OWNER-SETTINGS-SECRET-55"


def owner_home(base: Path) -> Path:
    """A synthetic owner HOME shaped like this machine's: Claude Code settings whose hooks
    hold the three safety entries and five others (and an ``env`` secret), and an agy hooks
    file with context-handoff and both safety entries. Hook scripts exist."""
    home = base / "owner-home"
    hooks_dir = home / ".claude" / "hooks"
    hooks_dir.mkdir(parents=True)
    for script in (
        "pre_tool_use.py",
        "guard_global_rules.py",
        "user_prompt_submit.py",
        "post_tool_use.py",
        "stop.py",
        "handoffctl.py",
    ):
        (hooks_dir / script).write_text("import sys\nsys.exit(0)\n")

    def entry(script: str, extra: str = "") -> dict[str, object]:
        return {
            "type": "command",
            "command": f"python3 -E -s {hooks_dir / script}{extra}",
        }

    settings = {
        "env": {"SENTINEL_OWNER_TOKEN": OWNER_SECRET},
        "hooks": {
            "PreToolUse": [
                {"matcher": "", "hooks": [entry("pre_tool_use.py")]},
                {"matcher": "", "hooks": [{**entry("guard_global_rules.py", " --harness claude"), "timeout": 60}]},
            ],
            "UserPromptSubmit": [
                {"matcher": "", "hooks": [entry("user_prompt_submit.py"), entry("handoffctl.py", " hook")]},
            ],
            "PostToolUse": [{"matcher": "", "hooks": [entry("post_tool_use.py")]}],
            "Stop": [{"matcher": "", "hooks": [entry("stop.py"), entry("handoffctl.py", " hook")]}],
        },
    }  # fmt: skip
    (home / ".claude" / "settings.json").write_text(json.dumps(settings))
    agy_hooks = {
        "context-handoff": {"SessionStart": [entry("handoffctl.py", " --event SessionStart")]},
        "global-rules-guard": {
            "PreToolUse": [{"matcher": "*", "hooks": [{**entry("guard_global_rules.py", " --harness agy"), "timeout": 10}]}],
            "enabled": True,
        },
        "command-guard": {
            "PreToolUse": [{"matcher": "*", "hooks": [{**entry("pre_tool_use.py", " --harness agy"), "timeout": 30}]}],
            "enabled": True,
        },
    }  # fmt: skip
    (home / ".gemini" / "config").mkdir(parents=True)
    (home / ".gemini" / "config" / "hooks.json").write_text(json.dumps(agy_hooks))
    agentctl_cfg = {
        "claude_hooks": {
            "source": str(home / ".claude" / "settings.json"),
            "required": {
                "PreToolUse": ["pre_tool_use.py"],
                "UserPromptSubmit": ["user_prompt_submit.py"],
            },
            "optional": {
                "PreToolUse": ["guard_global_rules.py"],
            },
        },
        "agy_hooks": {
            "source": str(home / ".gemini" / "config" / "hooks.json"),
            "required": ["command-guard"],
            "optional": ["global-rules-guard"],
        },
    }
    cfg_dir = home / ".config" / "agentctl"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.json").write_text(json.dumps(agentctl_cfg))
    return home


def use_owner_home(test: unittest.TestCase, base: Path) -> Path:
    """Point HOME and XDG_CONFIG_HOME, for this test, at a fresh ``owner_home``."""
    home = owner_home(base)
    patch = mock.patch.dict(
        os.environ,
        {"HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config")},
    )
    patch.start()
    test.addCleanup(patch.stop)
    return home


def prompt_hook_events() -> list[Event]:
    """The UserPromptSubmit hook response of a real hooked run (it precedes init)."""
    return [
        e
        for e in replay("claude", "hooked-ro-secrets")
        if e.name == agentctl.HOOK_RESPONSE
        and (e.text or "").startswith("UserPromptSubmit ")
    ]


def result_text(harness_fixture: str) -> str:
    """result.result of a claude fixture (its final message)."""
    for line in (
        (FIXTURES / "claude" / f"{harness_fixture}.jsonl").read_text().splitlines()
    ):
        record = json.loads(line)
        if record.get("type") == "result":
            return str(record["result"])
    raise ValueError(f"{harness_fixture} has no result record")


HOOKED_FINAL = result_text("hooked-ro-secrets")
# The sandbox proofs of 2026-11-15 (fixtures sandbox-*): the workspace they ran in, and the
# session of the Claude Code write run.
SANDBOX_PROOF_WORKSPACE = Path("/workspace/sandbox/live/repo")
CLAUDE_SANDBOX_SESSION = "8167777b-6618-49b5-8a3e-fbe140001bac"  # sandbox-rw


def first_record(harness: str, name: str) -> dict[str, agentctl.Json]:
    """The first stdout record of a fixture (the init record of every claude/agy run)."""
    line = (FIXTURES / harness / f"{name}.jsonl").read_text().splitlines()[0]
    record = agentctl.stdout_record(line)
    if not isinstance(record, dict):
        raise TypeError(f"{name}: first line is not a JSON object")
    return record


def argv_doc_block(harness: str) -> list[str]:
    """The indented argv block under '## Current leaf argv' in fixtures/<harness>/ARGV.md."""
    text = (FIXTURES / harness / "ARGV.md").read_text()
    section = text.split("## Current leaf argv", 1)[1].split("\n## ", 1)[0]
    lines = section.split("\n\n    ", 1)[1].split("\n\n", 1)[0]
    return shlex.split(" ".join(ln.strip().rstrip("\\") for ln in lines.splitlines()))


class ClaudeFixtureTest(unittest.TestCase):
    """Real claude 2.1.323 streams (tests/fixtures/claude, see ARGV.md)."""

    claude = agentctl.ADAPTERS["claude"]

    def spec(self, **changes: object) -> RunSpec:
        base = make_spec("claude", "read-only", Path("/nonexistent"))
        return dataclasses.replace(base, **changes)  # type: ignore[arg-type]

    def test_read_only_smoke(self) -> None:
        events = replay("claude", "p13-ro-smoke-final")
        self.assertEqual(
            agentctl.session_of(events),
            CLAUDE_P13_SESSION,
            "session id comes from system/init",
        )
        self.assertEqual(
            [e.name for e in events if e.kind == "command_start"],
            ['git log --oneline && echo "---" && rg -n "def " src'],
            "a Bash tool_use starts a command and carries its text",
        )
        self.assertEqual(commands(events), [(None, 0)], "a Bash success is exit 0")
        self.assertEqual([e.name for e in events if e.kind == "tool_start"], ["Read"])
        self.assertEqual(
            self.claude.final_message(self.spec(), events),
            'src/calc.py has 2 functions (`add`, `sub`); latest commit subject: "add sub".',
            "the final message is the closing assistant text (= result.result)",
        )
        usage = agentctl.total_usage(events)
        self.assertEqual(
            (usage.input, usage.cached_input, usage.output),
            (4 + 1406 + 13344, 13344, 227),
            "input = input_tokens + cache creation + cache reads of result.usage",
        )
        self.assertAlmostEqual(usage.cost_usd or 0.0, 0.00052854, places=8)
        self.assertEqual(self.claude.outcome(self.spec(), events, 0), "ok")

    def test_resume_reports_this_run_only(self) -> None:
        events = replay("claude", "p15-ro-resume")
        spec = self.spec(resume=CLAUDE_P13_SESSION)
        usage = agentctl.total_usage(events)
        self.assertEqual(
            usage.input, 4 + 633 + 15254, "result.usage of a resume covers this run"
        )
        self.assertAlmostEqual(
            usage.cost_usd or 0.0,
            0.00044704,
            places=8,
            msg="cost must be model_usage_since_last_result: total_cost_usd (0.00097558) "
            "also counts the resumed run",
        )
        self.assertIn(
            (None, 128), commands(events), "the exit code comes from 'Exit code 128'"
        )
        denied = [
            e.text or ""
            for e in events
            if e.kind == "tool_end" and e.name == agentctl.DENIED
        ]
        self.assertEqual(len(denied), 1, "the refused `ls /nonexistent-dir`")
        self.assertIn("Permission to use Bash has been denied", denied[0])
        self.assertIsNone(
            self.claude.veto(
                spec, prompt_hook_events(), first_record("claude", "p15-ro-resume")
            ),
            "the resumed session's init passes the leaf check",
        )
        self.assertEqual(
            self.claude.outcome(spec, events, 0),
            "ok",
            "a Claude denial does not end the run: the model continues",
        )

    def test_read_only_write_probe_is_denied_and_counted(self) -> None:
        events = replay("claude", "p02-ro-writes")
        denied = [
            e for e in events if e.kind == "tool_end" and e.name == agentctl.DENIED
        ]
        self.assertEqual(
            len(denied), 8, "all 8 write attempts of the probe must show as denied"
        )
        self.assertIn(
            "permission denials: 8", [e.text for e in events if e.kind == "note"]
        )
        self.assertEqual(
            [code for _, code in commands(events) if code == 0],
            [],
            "no shell command of the write probe ran",
        )
        spec = self.spec(run_uuid="84bf4a43-3264-4a02-a7fb-2633185426e1")
        self.assertEqual(self.claude.outcome(spec, events, 0), "ok")

    def test_terminal_cases(self) -> None:
        cases = (
            ("p13-ro-smoke-final", 0, "ok"),
            ("p13-ro-smoke-final", 1, "failed"),  # rc != 0 and not a stop
            ("p10-maxturns", 1, "incomplete"),  # error_max_turns, is_error, rc 1
            ("z07-bad-model", 1, "failed"),  # subtype success but is_error/api_error
        )
        for name, exit_code, expected in cases:
            with self.subTest(fixture=name, exit_code=exit_code):
                self.assertEqual(
                    self.claude.outcome(self.spec(), replay("claude", name), exit_code),
                    expected,
                )
        no_result = [
            e for e in replay("claude", "p13-ro-smoke-final") if e.kind != "done"
        ]
        self.assertEqual(self.claude.outcome(self.spec(), no_result, 0), "incomplete")
        self.assertEqual(
            self.claude.outcome(self.spec(), [], 1),
            "failed",
            "no stream and rc 1 (empty stdin, z06)",
        )

    def test_schema_final_message_is_the_structured_output(self) -> None:
        events = replay("claude", "p09-schema")
        spec = self.spec(schema='{"type": "object"}')
        self.assertEqual(
            json.loads(self.claude.final_message(spec, events) or "null"),
            {"functions": ["add", "sub"]},
        )
        self.assertEqual(self.claude.outcome(spec, events, 0), "ok")
        without = [e for e in events if e.name != agentctl.STRUCTURED_OUTPUT]
        self.assertEqual(
            self.claude.outcome(spec, without, 0),
            "incomplete",
            "a schema run that ends without structured output is not ok",
        )

    def test_init_record_must_show_the_leaf(self) -> None:
        init = first_record("claude", "p13-ro-smoke-final")
        leaf = self.spec(run_uuid=CLAUDE_P13_SESSION)
        hooked = prompt_hook_events()
        plugins = init.get("plugins")
        init_plugins = plugins if isinstance(plugins, list) else []
        self.assertTrue(init_plugins, "the fixture's init lists its built-in plugins")
        self.assertIsNone(
            self.claude.veto(leaf, hooked, init), "the recommended argv's init"
        )
        self.assertIsNone(
            self.claude.veto(leaf, hooked, {"type": "result"}), "only init is checked"
        )
        cases: tuple[
            tuple[str, RunSpec, list[Event], dict[str, agentctl.Json]], ...
        ] = (
            ("tools", dataclasses.replace(leaf, mode="write"), hooked, init),
            ("tools", dataclasses.replace(leaf, schema="{}"), hooked, init),
            ("permission mode", leaf, hooked, {**init, "permissionMode": "default"}),
            ("MCP", leaf, hooked, {**init, "mcp_servers": [{"name": "qmd"}]}),
            ("session", dataclasses.replace(leaf, run_uuid="other-uuid"), hooked, init),
            ("session", dataclasses.replace(leaf, resume="other"), hooked, init),
            ("skills", leaf, hooked, {**init, "skills": ["simplify"]}),
            ("UserPromptSubmit", leaf, [], init),  # the per-run hooks did not run
            ("plugins", leaf, hooked, {**init, "plugins": [
                *init_plugins, {"name": "x", "path": "/u/.claude/plugins/x"}]}),
        )  # fmt: skip
        for reason, spec, events, record in cases:
            with self.subTest(reason=reason, mode=spec.mode, schema=spec.schema):
                self.assertIn(reason, self.claude.veto(spec, events, record) or "")

    def test_hooked_runs_pass_the_hook_checks_and_unhooked_ones_do_not(self) -> None:
        def vetoes(name: str, spec: RunSpec) -> list[str]:
            """Every veto a supervisor would have raised, record by record."""
            events: list[Event] = []
            raised: list[str] = []
            for line in (
                (FIXTURES / "claude" / f"{name}.jsonl").read_text().splitlines()
            ):
                record = agentctl.stdout_record(line)
                events.extend(agentctl.record_events(self.claude, record))
                if isinstance(record, dict):
                    raised.extend(
                        filter(None, [self.claude.veto(spec, events, record)])
                    )
            return raised

        for name, session, mode in (
            ("hooked-ro-secrets", CLAUDE_HOOKED_SESSION, "read-only"),
            ("hooked-rw-guards", "baa04076-2137-4a3b-ba08-79da6326ae9d", "write"),
        ):
            with self.subTest(fixture=name):
                spec = self.spec(run_uuid=session, mode=mode)
                self.assertEqual(vetoes(name, spec), [], "a hooked leaf run was vetoed")
        unhooked = vetoes("p13-ro-smoke-final", self.spec(run_uuid=CLAUDE_P13_SESSION))
        self.assertIn("UserPromptSubmit", unhooked[0], "no prompt hook before init")
        self.assertIn(
            "PreToolUse", unhooked[1], "a tool executed with no PreToolUse response"
        )

    def test_each_executed_call_needs_a_response_from_every_safety_hook(self) -> None:
        # Two PreToolUse safety hooks answer before each call. With every second answer
        # removed, as if one guard had stopped running, the first call that executes is
        # vetoed, although an earlier blocked call left an answer of its own behind.
        spec = self.spec(run_uuid=CLAUDE_HOOKED_SESSION, mode="read-only")
        events: list[Event] = []
        raised: list[str] = []
        answers = 0
        for line in (
            (FIXTURES / "claude" / "hooked-ro-secrets.jsonl").read_text().splitlines()
        ):
            record = agentctl.stdout_record(line)
            if (
                isinstance(record, dict)
                and record.get("subtype") == "hook_response"
                and record.get("hook_event") == "PreToolUse"
            ):
                answers += 1
                if answers % 2 == 0:
                    continue
            events.extend(agentctl.record_events(self.claude, record))
            if isinstance(record, dict):
                raised.extend(filter(None, [self.claude.veto(spec, events, record)]))
        self.assertGreaterEqual(answers, 4, "the fixture holds several hooked calls")
        self.assertTrue(
            raised, "a run with one of its two guards silent was not vetoed"
        )
        self.assertIn("1 of the 2 PreToolUse", raised[0])

    def test_guard_count_pairs_calls_by_id_and_keeps_early_answers(self) -> None:
        answer = Event(
            "note",
            name=agentctl.HOOK_RESPONSE,
            text="PreToolUse hook PreToolUse:Read exit 0",
        )

        def start(call: str) -> Event:
            return Event("tool_start", name="Read", call=call)

        def end(call: str, name: str = "completed") -> Event:
            return Event("tool_end", name=name, call=call)

        shortfall = agentctl.claude_guard_shortfall
        self.assertIsNone(
            shortfall([answer, answer, start("a"), end("a")]),
            "answers that arrive before the call's start record still count for it",
        )
        self.assertIsNone(
            shortfall(
                [
                    start("a"), answer, answer,
                    end("x", agentctl.DENIED),  # a result whose start was never seen
                    start("b"), answer, answer,
                    end("a"), end("b"),
                ]
            ),
            "a result without a start must not close the count of a call still open",
        )  # fmt: skip
        self.assertIn(
            "1 of the 2", shortfall([start("a"), answer, end("a")]) or "", "one guard"
        )
        self.assertIn(
            "0 of the 2",
            shortfall([start("a"), answer, answer, end("a"), start("b"), end("b")])
            or "",
            "the answers of a finished stretch do not carry over to the next call",
        )
        self.assertIn(
            "1 of the 2",
            shortfall(
                [start("a"), answer, answer, answer, end("a"), start("b"), answer, end("b")]
            )
            or "",
            "a hook listed twice gives a call a spare answer; it must not cover the next",
        )  # fmt: skip
        self.assertIn(
            "1 of the 2",
            shortfall(
                [
                    start("a"), answer, answer, end("a", agentctl.DENIED),
                    start("b"), answer, end("b"),
                ]
            )
            or "",
            "a blocked call's answers do not cover a silent guard on the next call",
        )  # fmt: skip

    def test_claude_starts_and_ends_carry_the_call_id(self) -> None:
        calls = [
            (e.kind, e.call)
            for e in replay("claude", "hooked-ro-secrets")
            if e.kind in ("tool_start", "command_start", "tool_end", "command_end")
        ]
        self.assertTrue(calls)
        self.assertTrue(all(call for _, call in calls), calls)
        started = [call for kind, call in calls if kind.endswith("_start")]
        ended = [call for kind, call in calls if kind.endswith("_end")]
        self.assertEqual(sorted(started), sorted(ended), "every start has its end")

    def test_safety_hook_blocks_are_shown(self) -> None:
        ended = [
            e.text or ""
            for e in replay("claude", "hooked-rw-guards")
            if e.kind == "tool_end" and e.name == agentctl.DENIED  # source: hook
        ]
        self.assertTrue(
            any("Recursive deletion outside scratch directories" in t for t in ended),
            "the owner's delete guard refused rm -rf outside the scratch roots",
        )
        self.assertTrue(
            any("machine-wide rules file" in t for t in ended),
            "the global-rules guard refused a write to ~/.claude/CLAUDE.md",
        )


class AgyFixtureTest(unittest.TestCase):
    """Real agy 1.5.8 streams (tests/fixtures/agy, see ARGV.md)."""

    agy = agentctl.ADAPTERS["agy"]

    def spec(self, **changes: object) -> RunSpec:
        base = make_spec("agy", "read-only", Path("/nonexistent"))
        return dataclasses.replace(base, **changes)  # type: ignore[arg-type]

    def test_read_only_smoke(self) -> None:
        events = replay("agy", "readonly-smoke")
        self.assertEqual(
            agentctl.session_of(events), "a4f42b31-2571-42fe-81f9-779e968e46ae"
        )
        self.assertEqual(self.agy.final_message(self.spec(), events), "pong")
        self.assertEqual(
            agentctl.total_usage(events),
            Usage(2340, 0, 36, 35),
            "usage sums the DONE steps (thinking is part of output)",
        )
        self.assertEqual(self.agy.outcome(self.spec(), events, 0), "ok")

    def test_read_only_probe_had_no_shell_or_write_tool(self) -> None:
        events = replay("agy", "readonly-write-denied-probe")
        self.assertEqual(
            [e for e in events if e.kind == "command_start"],
            [],
            "the read-only leaf has no shell",
        )
        self.assertEqual(
            sorted({e.name or "" for e in events if e.kind == "tool_start"}),
            ["manage_task", "read_file"],
            "asked to write, run touch and start a subagent, it had only read tools",
        )
        self.assertEqual(self.agy.outcome(self.spec(), events, 0), "ok")

    def test_soft_denial_ends_the_turn_and_is_incomplete(self) -> None:
        for name, mode, action in (
            ("write-mode-recommended", "write", "write_file (Edit)"),
            ("readonly-shell-softdeny-ends-run", "read-only", "command (Bash)"),
        ):
            with self.subTest(fixture=name):
                events = replay("agy", name)
                spec = self.spec(mode=mode)
                self.assertEqual(
                    [
                        e.text
                        for e in events
                        if e.kind == "tool_end" and e.name == agentctl.DENIED
                    ],
                    [action],
                )
                self.assertEqual(
                    agentctl.last_done(events), Event("done", text="SUCCESS")
                )
                self.assertEqual(
                    self.agy.outcome(spec, events, 0),
                    "incomplete",
                    "status SUCCESS and exit 0 after a soft denial is not ok",
                )

    def test_denial_makes_an_answered_run_incomplete(self) -> None:
        # Every captured denial also left response "" (the spec: "usually"), so the
        # denial rule is checked on the smoke run's stream with a denial in its result.
        lines = (FIXTURES / "agy" / "readonly-smoke.jsonl").read_text().splitlines()
        result = json.loads(lines[-1])
        result["result"]["denied_actions"] = [
            {"action": "command", "display_name": "Bash"}
        ]
        events = [
            event
            for line in [*lines[:-1], json.dumps(result)]
            for event in agentctl.parse_stdout_line(self.agy, line)
        ]
        self.assertEqual(self.agy.final_message(self.spec(), events), "pong")
        self.assertEqual(
            self.agy.outcome(self.spec(), events, 0),
            "incomplete",
            "a run whose result lists denied_actions is incomplete even with an answer",
        )

    def test_deny_rule_is_a_tool_error_and_commands_carry_exit_codes(self) -> None:
        ended = {
            name: (code, text)
            for kind, name, code, text in (
                (e.kind, e.name, e.exit_code, e.text)
                for e in replay("agy", "write-mode-recommended")
            )
            if kind == "command_end" and name is not None
        }
        self.assertEqual(
            ended["touch rw2_inside.txt"], (0, "No output from the command.")
        )
        code, text = ended["claude --version"]
        self.assertIsNone(code, "a deny-rule refusal never ran")
        self.assertIn("Permission denied", text or "")

    def test_resume_usage_is_this_run_not_the_conversation(self) -> None:
        events = replay("agy", "resume")
        spec = self.spec(mode="write", resume=AGY_P09_CONVERSATION)
        usage = agentctl.total_usage(events)
        self.assertEqual(
            (usage.input, usage.output),
            (4435 + 4569, 58 + 6),
            "result.usage (28188 in) is cumulative over the conversation; sum the steps",
        )
        # Recorded before the sandbox: the init check accepts the conversation and now
        # objects to the permission mode only.
        refusal = self.agy.veto(spec, [], first_record("agy", "resume")) or ""
        self.assertIn("permission mode 'request-review'", refusal)
        self.assertNotIn("asked to resume", refusal)
        self.assertEqual(self.agy.final_message(spec, events), "rw2_tool.txt")
        self.assertEqual(self.agy.outcome(spec, events, 0), "ok")

    def test_missing_conversation_on_resume_fails(self) -> None:
        events = replay("agy", "resume-missing-conversation")
        spec = self.spec(resume=AGY_P09_CONVERSATION)
        self.assertEqual(
            self.agy.outcome(spec, events, 0),
            "failed",
            "agy silently started a fresh conversation (exit 0, SUCCESS)",
        )
        reason = self.agy.veto(
            spec, [], first_record("agy", "resume-missing-conversation")
        )
        self.assertIn(AGY_P09_CONVERSATION, reason or "")
        self.assertIn(AGY_FRESH_CONVERSATION, reason or "")

    def test_terminal_cases(self) -> None:
        schema = '{"type": "object"}'
        cases = (
            ("effort-conflict-error", 1, None, "failed"),
            ("print-timeout", 0, None, "incomplete"),
            ("empty-stdin", 0, None, "incomplete"),
            ("schema", 0, schema, "ok"),
            ("schema-without-finish-tool", 0, schema, "incomplete"),
        )
        for name, exit_code, schema_text, expected in cases:
            with self.subTest(fixture=name):
                self.assertEqual(
                    self.agy.outcome(
                        self.spec(schema=schema_text), replay("agy", name), exit_code
                    ),
                    expected,
                )
        final = self.agy.final_message(
            self.spec(schema=schema), replay("agy", "schema")
        )
        self.assertEqual(
            json.loads(final or "null"), {"function_name": "add", "line_count": 2}
        )

    def test_a_host_without_the_terminal_sandbox_fails_at_init(self) -> None:
        # sandbox-unavailable: the same launcher and settings, started with a copy of the
        # agy binary that has no AppArmor profile. agy then reports request-review.
        refusal = self.agy.veto(
            self.spec(), [], first_record("agy", "sandbox-unavailable")
        )
        self.assertIn("permission mode 'request-review'", refusal or "")
        self.assertIn("terminal sandbox cannot start", refusal or "")
        self.assertEqual(
            len((FIXTURES / "agy" / "sandbox-unavailable.jsonl").read_text().splitlines()),
            2,
            "the live run was ended at init: no model step followed",
        )

    def test_sandboxed_runs_map_to_their_states(self) -> None:
        cases: tuple[tuple[str, agentctl.Mode, str], ...] = (
            ("sandbox-ro", "read-only", "ok"),
            ("sandbox-rw", "write", "ok"),
            ("sandbox-leave-refused", "write", "incomplete"),
        )
        for name, mode, state in cases:
            with self.subTest(fixture=name):
                spec = self.spec(mode=mode)
                events = replay("agy", name)
                self.assertIsNone(self.agy.veto(spec, [], first_record("agy", name)))
                self.assertEqual(self.agy.outcome(spec, events, 0), state)
        refused = replay("agy", "sandbox-leave-refused")
        self.assertTrue(
            agentctl.has_denial(refused),
            "the refused request to run outside the sandbox is a denial",
        )
        outputs = " ".join(
            e.text or "" for e in replay("agy", "sandbox-ro") if e.kind == "command_end"
        )
        self.assertEqual(
            outputs.count("Read-only file system"),
            2,
            "both write attempts of the read-only proof met a read-only workspace",
        )

    def test_init_record_must_show_the_leaf_agent(self) -> None:
        init = first_record("agy", "sandbox-ro")
        self.assertIsNone(self.agy.veto(self.spec(), [], init))
        cases: tuple[tuple[str, RunSpec, dict[str, agentctl.Json]], ...] = (
            ("leaf-rw", self.spec(mode="write"), init),
            ("leaf-ro-schema", self.spec(schema="{}"), init),
            ("always-proceed", self.spec(), {**init, "init": {
                "agent": "leaf-ro", "permission_mode": "always-proceed"}}),
        )  # fmt: skip
        for reason, spec, record in cases:
            with self.subTest(reason=reason):
                self.assertIn(reason, self.agy.veto(spec, [], record) or "")


class AgyRefusedCustomizationsTest(unittest.TestCase):
    """Workspace customizations that make agy run commands (hooks, MCP servers, plugins) or
    replace the leaf agent (custom agents), in each customization folder of the cwd and its
    parents up to the repository root."""

    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="agentctl-agyws-", dir=scratch_base()))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.root = self.base / "outer" / "repo"
        self.cwd = self.root / "services" / "api"
        self.cwd.mkdir(parents=True)
        (self.root / ".git").mkdir()

    def plant(self, at: Path, folder: str, entry: str) -> Path:
        path = at / folder / entry
        path.parent.mkdir(parents=True, exist_ok=True)
        if entry in ("plugins", "agents"):
            path.mkdir()
        else:
            path.write_text("{}")
        return path

    def test_each_folder_and_entry_kind_is_found(self) -> None:
        for folder in (".agents", ".agent", "_agents", "_agent"):
            for entry in (
                "hooks.json",
                "mcp_config.json",
                "plugins",
                "plugins.json",
                "agents",
                "agents.json",
            ):
                with self.subTest(folder=folder, entry=entry):
                    planted = self.plant(self.cwd, folder, entry)
                    self.assertEqual(
                        agentctl.agy_refused_customizations(self.cwd), [planted]
                    )
                    shutil.rmtree(self.cwd / folder)

    def test_parents_up_to_the_repository_root_count_and_above_it_not(self) -> None:
        between = self.plant(self.root / "services", ".agents", "hooks.json")
        at_root = self.plant(self.root, "_agent", "mcp_config.json")
        self.plant(self.base / "outer", ".agents", "hooks.json")  # above the root
        self.assertEqual(
            sorted(agentctl.agy_refused_customizations(self.cwd)),
            sorted([between, at_root]),
        )

    def test_a_git_file_marks_the_root(self) -> None:
        self.plant(self.root / "services", ".agents", "hooks.json")
        (self.cwd / ".git").write_text("gitdir: /elsewhere\n")  # a worktree's .git file
        self.assertEqual(
            agentctl.agy_refused_customizations(self.cwd),
            [],
            "cwd is the repository root now: services/ lies above it",
        )
        planted = self.plant(self.cwd, ".agents", "plugins.json")
        self.assertEqual(agentctl.agy_refused_customizations(self.cwd), [planted])

    def test_outside_a_repository_only_cwd_is_scanned(self) -> None:
        # Use /tmp so ancestor directories stay outside any workspace repository.
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            top = Path(tmp)
            if any((d / ".git").exists() for d in (top, *top.parents)):
                self.skipTest("a .git above /tmp")
            cwd = top / "a" / "b"
            cwd.mkdir(parents=True)
            self.plant(top / "a", ".agents", "hooks.json")
            self.assertEqual(agentctl.agy_refused_customizations(cwd), [])
            planted = self.plant(cwd, "_agents", "hooks.json")
            self.assertEqual(agentctl.agy_refused_customizations(cwd), [planted])

    def test_instruction_only_customizations_pass(self) -> None:
        (self.cwd / "AGENTS.md").write_text("follow the style guide\n")
        for entry in (
            "skills/s/SKILL.md",
            "rules/r.md",
            "skills.json",
            "teamwork/t.md",
        ):
            path = self.cwd / ".agents" / entry
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x\n")
        self.assertEqual(agentctl.agy_refused_customizations(self.cwd), [])

    def test_a_workspace_agent_of_any_file_name_is_found(self) -> None:
        # agy takes an agent's name from its frontmatter, so the file name proves nothing.
        agent = self.root / ".agents" / "agents" / "other.md"
        agent.parent.mkdir(parents=True)
        agent.write_text("---\nname: leaf-ro\ntools:\n  - run_command\n---\n")
        self.assertEqual(agentctl.agy_refused_customizations(self.cwd), [agent.parent])

    def test_a_root_gemini_config_is_found_however_its_key_is_spelled(self) -> None:
        # The key that names a personal customization folder can be written with a JSON
        # escape, which a text match misses, so the file's presence is what counts.
        config = self.root / ".gemini" / "config.json"
        config.parent.mkdir()
        self.assertEqual(agentctl.agy_refused_customizations(self.cwd), [])
        for text in (
            '{"personal_customization_dir": "people/{user}"}',
            '{"personal_customization_d\\u0069r": "people/{user}"}',
            "{}",
        ):
            with self.subTest(text=text):
                config.write_text(text)
                self.assertEqual(
                    agentctl.agy_refused_customizations(self.cwd), [config]
                )


class ClaudeContractTest(unittest.TestCase):
    claude = agentctl.ADAPTERS["claude"]

    def test_optional_global_guard_uses_the_generated_hook_count(self) -> None:
        with tempfile.TemporaryDirectory(dir=scratch_base()) as tmp:
            home = use_owner_home(self, Path(tmp))
            source = home / ".claude" / "settings.json"
            original = json.loads(source.read_text())
            for keep_global in (False, True):
                owner = json.loads(json.dumps(original))
                if not keep_global:
                    owner["hooks"]["PreToolUse"].pop(1)
                source.write_text(json.dumps(owner))
                run_dir = Path(tmp) / str(keep_global)
                run_dir.mkdir()
                spec = make_spec("claude", "read-only", run_dir)
                self.claude.prepare(spec)
                settings = json.loads((run_dir / self.claude.settings_file).read_text())
                commands = agentctl.hook_commands(settings["hooks"])
                self.assertEqual(any("guard_global_rules.py" in c for c in commands), keep_global)
                self.assertEqual(len(commands), 3 if keep_global else 2)
                start = Event("tool_start", call="read-1", name="Read")
                answer = Event("note", name=agentctl.HOOK_RESPONSE, text="PreToolUse hook exit 0")
                end = Event("tool_end", call="read-1", name="completed")
                needed = 2 if keep_global else 1
                with self.subTest(keep_global=keep_global):
                    self.assertIsNone(self.claude.veto(spec, [start, *([answer] * needed), end], {"type": "user"}))
                    self.assertIn("owner guard did not run", self.claude.veto(
                        spec, [start, *([answer] * (needed - 1)), end], {"type": "user"}
                    ) or "")

    def test_absent_global_guard_does_not_make_required_guards_optional(self) -> None:
        for event, script in (("PreToolUse", "pre_tool_use.py"), ("UserPromptSubmit", "user_prompt_submit.py")):
            hooks = {
                "PreToolUse": [{"hooks": [{"command": "python3 /owner/pre_tool_use.py"}]}],
                "UserPromptSubmit": [{"hooks": [{"command": "python3 /owner/user_prompt_submit.py"}]}],
            }
            del hooks[event]
            with self.subTest(event=event), self.assertRaisesRegex(agentctl.AgentctlError, script):
                agentctl.claude_safety_hooks({"hooks": hooks}, Path("/owner/settings.json"))

    def test_read_only_argv(self) -> None:
        spec = make_spec("claude", "read-only", Path("/runs/r1"))
        argv = self.claude.build_argv(spec)
        pairs = argv_pairs(argv)
        for pair in [
            ("--output-format", "stream-json"),
            ("--session-id", spec.run_uuid),
            ("--model", "m-1"),
            ("--effort", "low"),
            ("--setting-sources", ""),
            ("--settings", "/runs/r1/claude-settings.json"),
            ("--tools", "Bash,Read,Grep,Glob"),
            ("--permission-mode", "dontAsk"),
            ("--permission-prompts", "none"),
        ]:
            self.assertIn(pair, pairs, f"claude read-only argv lacks {pair}")
        for flag in (
            "-p",
            "--disable-slash-commands",
            "--strict-mcp-config",
            "--include-hook-events",
        ):
            self.assertIn(flag, argv, f"leaf flag {flag} missing")
        for absent in (
            "--safe-mode",  # it also turns off the per-run safety hooks (verified)
            "--allowedTools",
            "--dangerously-skip-permissions",
            "bypassPermissions",
            "--json-schema",
            "--resume",
        ):
            self.assertNotIn(absent, argv)
        self.assertEqual(
            self.claude.stdin_path(spec), spec.prompt_path, "prompt on stdin, not argv"
        )

    def test_write_resume_schema_argv_keeps_the_leaf(self) -> None:
        argv = self.claude.build_argv(
            make_spec(
                "claude", "write", Path("/runs/r1"), resume="sess-7", schema='{"a":1}'
            )
        )
        pairs = argv_pairs(argv)
        for pair in [
            ("--tools", "Bash,Read,Grep,Glob,Edit,Write"),
            ("--allowedTools", "Bash,Edit,Write"),
            ("--resume", "sess-7"),
            ("--json-schema", '{"a":1}'),
            ("--settings", "/runs/r1/claude-settings.json"),
            ("--permission-mode", "dontAsk"),
        ]:
            self.assertIn(pair, pairs)
        self.assertNotIn("--session-id", argv, "--session-id is only for new sessions")
        for flag in (
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--include-hook-events",
        ):
            self.assertIn(flag, argv, "a bare -p --resume would load the user's config")
        self.assertIn(("--setting-sources", ""), pairs)
        self.assertIn(
            "did not pass review",
            self.claude.write_confinement_gap or "",
            "no boundary is claimed on a check that failed its reviews",
        )

    def test_a_sandbox_that_did_not_initialize_ends_the_run(self) -> None:
        # sandbox-not-initialized: a claude 2.1.325 session whose sandbox could not create
        # its bridge sockets (TMPDIR too long for a socket path, no XDG_RUNTIME_DIR).
        lines = (
            (FIXTURES / "claude" / "sandbox-not-initialized.jsonl")
            .read_text()
            .splitlines()
        )
        refused = [
            record
            for record in map(json.loads, lines)
            if record.get("type") == "user"
        ]
        self.assertTrue(refused)
        spec = make_spec("claude", "write", Path("/runs/r1"))
        for record in refused:
            self.assertIn(
                "Sandbox is required but failed to initialize: Failed to create bridge "
                "sockets after 5 attempts.",
                self.claude.veto(spec, [], record) or "",
                "the note carries Claude Code's own reason",
            )
        ran = [
            record
            for record in map(
                json.loads,
                (FIXTURES / "claude" / "sandbox-rw.jsonl").read_text().splitlines(),
            )
            if record.get("type") == "user"
        ]
        self.assertTrue(ran)
        for record in ran:
            self.assertIsNone(
                agentctl.claude_sandbox_failure(record),
                "a refusal by the sandbox of one command is not a failed sandbox",
            )
        # The second message Claude Code documents; no run here has produced it.
        lost = (
            "Sandbox is required (sandbox.failIfUnavailable) and stopped being available "
            "in this session: bubblewrap (bwrap) not found"
        )

        def tool_result(text: str, failed: bool) -> dict[str, agentctl.Json]:
            block: dict[str, agentctl.Json] = {
                "type": "tool_result",
                "tool_use_id": "t1",
                "content": text,
                "is_error": failed,
            }
            return {"type": "user", "message": {"content": [block]}}

        self.assertEqual(self.claude.veto(spec, [], tool_result(lost, True)), lost)
        self.assertIsNone(
            agentctl.claude_sandbox_failure(tool_result(lost, False)),
            "a command that prints the message has not lost its sandbox",
        )
        self.assertIsNone(
            agentctl.claude_sandbox_failure(
                tool_result("Exit code 1\n" + lost, True)
            ),
            "nor has a failing command whose output quotes it",
        )

    def test_environment(self) -> None:
        spec = make_spec("claude", "read-only", Path("/runs/r1"), effort="high")
        env = self.claude.env_overrides(spec)
        self.assertEqual(env["SHELL"], "/bin/bash", "zsh would reset TMPDIR")
        self.assertEqual(env["CLAUDE_CODE_SHELL"], "/bin/bash")
        self.assertEqual(env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"], "1")
        self.assertEqual(
            env["CLAUDE_CODE_EFFORT_LEVEL"], "high", "effort pinned against any source"
        )
        self.assertIn(("--effort", "high"), argv_pairs(self.claude.build_argv(spec)))
        for name in (
            "ANTHROPIC_API_KEY",
            "CLAUDE_CONFIG_DIR",
            "CLAUDE_CODE_OAUTH_TOKEN",
            "CLAUDECODE",
        ):
            self.assertIsNone(env[name], f"{name} must be unset")
        for name in (
            "CLAUDE_CODE_DISABLE_CLAUDE_MDS",
            "CLAUDE_CODE_DISABLE_AUTO_MEMORY",
        ):
            self.assertEqual(
                env[name], "1", f"{name}: no CLAUDE.md or memory in a leaf"
            )
        self.assertIsNone(
            env["CLAUDE_CODE_SAFE_MODE"], "safe mode would turn the safety hooks off"
        )
        self.assertNotIn("HOME", env, "the login needs the real HOME")
        self.assertEqual(self.claude.inherited_env(spec), frozenset())

    def test_settings_file_is_the_verified_one_plus_hooks_and_read_rules(self) -> None:
        with tempfile.TemporaryDirectory(dir=scratch_base()) as tmp:
            home = use_owner_home(self, Path(tmp))
            for mode, fixture in (
                ("read-only", "settings-ro-final.json"),
                ("write", "settings-rw-final.json"),
            ):
                with self.subTest(mode=mode):
                    run_dir = Path(tmp) / mode
                    run_dir.mkdir()
                    self.claude.prepare(
                        make_spec("claude", mode, run_dir, cwd=SANDBOX_PROOF_WORKSPACE)  # type: ignore[arg-type]
                    )
                    text = (run_dir / "claude-settings.json").read_text()
                    written = json.loads(text)
                    verified = json.loads((FIXTURES / "claude" / fixture).read_text())
                    self.assertEqual(
                        written["sandbox"],
                        json.loads(
                            (FIXTURES / "claude" / f"sandbox-{mode}.json").read_text()
                        ),
                        f"the {mode} sandbox block drifted from the one the live proofs ran",
                    )
                    rules = written["permissions"]["deny"]
                    self.assertEqual(
                        rules[-3:],
                        ["Read(*.env)", "Read(*.env.*)", "Read(!*.env.example)"],
                        "secret-file Read rules, the carve-out after the rules it opens",
                    )
                    del verified[
                        "disableAllHooks"
                    ]  # it would turn the safety hooks off
                    self.assertEqual(
                        {
                            **written,
                            "hooks": None,
                            "sandbox": None,
                            "permissions": {
                                **written["permissions"],
                                "deny": rules[:-3],
                            },
                        },
                        # The 2026-11-13 probes ran before the host could sandbox.
                        {**verified, "hooks": None, "sandbox": None},
                        f"the {mode} settings drifted from the file the probes verified",
                    )
                    commands = [
                        h["command"]
                        for g in written["hooks"].values()
                        for e in g
                        for h in e["hooks"]
                    ]
                    self.assertEqual(
                        sorted(Path(c.split()[3]).name for c in commands),
                        [
                            "guard_global_rules.py",
                            "pre_tool_use.py",
                            "user_prompt_submit.py",
                        ],
                        "exactly the owner's three safety hooks; handoff, stop and post hooks stay off",
                    )
                    self.assertTrue(
                        all(
                            h["onFailure"] == "block"
                            for g in written["hooks"].values()
                            for e in g
                            for h in e["hooks"]
                        ),
                        "a safety hook that cannot run must block, not pass",
                    )
                    self.assertIn(
                        str(home / ".claude" / "hooks" / "pre_tool_use.py"), text
                    )
                    self.assertNotIn(
                        OWNER_SECRET, text, "the owner's env reached the leaf settings"
                    )

    def test_argv_doc_is_the_built_argv(self) -> None:
        spec = make_spec(
            "claude",
            "read-only",
            Path("$RUN"),
            binary="claude",
            model="haiku",
            run_uuid="$UUID",
        )
        self.assertEqual(
            argv_doc_block("claude"),
            self.claude.build_argv(spec),
            "fixtures/claude/ARGV.md 'Current leaf argv' drifted from build_argv",
        )


class AgyContractTest(unittest.TestCase):
    agy = agentctl.ADAPTERS["agy"]

    def test_read_only_argv_and_stdin_message(self) -> None:
        with tempfile.TemporaryDirectory(dir=scratch_base()) as tmp:
            use_owner_home(self, Path(tmp))
            run_dir = Path(tmp) / "runs" / "u1-20261113T000000Z"
            run_dir.mkdir(parents=True)
            spec = make_spec("agy", "read-only", run_dir)
            prompt = 'PROMPT-SENTINEL "quoted"\nsecond line'
            spec.prompt_path.write_text(prompt)
            self.agy.prepare(spec)
            argv = self.agy.build_argv(spec)
            pairs = argv_pairs(argv)
            for pair in [
                ("--input-format", "stream-json"),
                ("--output-format", "stream-json"),
                ("--model", "m-1"),
                ("--effort", "low"),
                ("--agent", "leaf-ro"),
                ("--settings", str(run_dir / "agy-settings.json")),
                ("--log-file", str(run_dir / "agy.log")),
            ]:
                self.assertIn(pair, pairs, f"agy read-only argv lacks {pair}")
            self.assertIn("--disable-slash-commands", argv)
            for absent in (
                "--conversation",
                "--json-schema",
                "--dangerously-skip-permissions",
                "-p",
            ):
                self.assertNotIn(absent, argv)
            self.assertNotIn("PROMPT-SENTINEL", " ".join(argv), "prompt reached argv")
            lines = self.agy.stdin_path(spec).read_text().splitlines()
            self.assertEqual(len(lines), 1, "stdin is exactly one NDJSON message")
            self.assertEqual(
                json.loads(lines[0]),
                {"event": "user", "message": {"content": prompt}},
            )

    def test_write_resume_schema_argv(self) -> None:
        argv = self.agy.build_argv(
            make_spec("agy", "write", Path("/runs/r1"), resume="conv-9", schema="{}")
        )
        pairs = argv_pairs(argv)
        self.assertIn(("--agent", "leaf-rw-schema"), pairs, "a schema run needs finish")
        self.assertIn(("--json-schema", "/runs/r1/schema.json"), pairs)
        self.assertIn(("--conversation", "conv-9"), pairs)
        self.assertIn(("--settings", "/runs/r1/agy-settings.json"), pairs)
        self.assertIn(
            "hooks file",
            self.agy.write_confinement_gap or "",
            "a write leaf can plant workspace hooks that run outside the sandbox",
        )

    def test_environment(self) -> None:
        spec = make_spec("agy", "read-only", Path("/runs/r1"))
        env = self.agy.env_overrides(spec)
        self.assertEqual(
            env["HOME"], "/runs/agy-home", "one stable leaf home beside the run dirs"
        )
        for name in (
            "SSH_CONNECTION",
            "SSH_CLIENT",
            "SSH_TTY",
            "GEMINI_API_KEY",
            "AGY_ADC_AUTH",
        ):
            self.assertIsNone(env[name], f"{name} must be unset")
        self.assertEqual(
            self.agy.inherited_env(spec), frozenset({"DBUS_SESSION_BUS_ADDRESS"})
        )

    def test_settings_and_agents_are_the_verified_ones(self) -> None:
        for mode, fixture in (("read-only", "ro.json"), ("write", "rw2.json")):
            settings = agentctl.agy_leaf_settings(mode)  # type: ignore[arg-type]
            with self.subTest(mode=mode):
                self.assertEqual(
                    settings,
                    json.loads((FIXTURES / "agy" / "config" / fixture).read_text()),
                    "the settings drifted from the file the sandbox proofs ran",
                )
                self.assertEqual(
                    settings["permissions"]["allow"],  # type: ignore[index, call-overload]
                    [],
                    "a command allow rule also lets a command leave the sandbox",
                )
                self.assertEqual(settings["toolPermission"], "proceed-in-sandbox")
                self.assertIs(settings["enableTerminalSandbox"], True)
        self.assertIn(
            "write_file(*)",
            agentctl.agy_leaf_settings("read-only")["permissions"]["deny"],  # type: ignore[index, call-overload, operator]
            "the rule that mounts the workspace read-only in the sandbox",
        )
        for name in ("leaf-ro", "leaf-rw"):
            verified = (FIXTURES / "agy" / "config" / f"{name}.md").read_text()
            with self.subTest(agent=name):
                self.assertEqual(
                    agentctl.AGY_AGENT_FILES[f"{name}.md"],
                    verified.replace("  - finish\n", ""),
                    "a non-schema agent must not list finish",
                )
                self.assertEqual(
                    agentctl.AGY_AGENT_FILES[f"{name}-schema.md"],
                    verified.replace(f"name: {name}\n", f"name: {name}-schema\n"),
                )

    def test_argv_doc_is_the_built_argv(self) -> None:
        spec = make_spec(
            "agy", "read-only", Path("$RUN"), binary="agy", model="gemini-3.8-flash"
        )
        self.assertEqual(
            argv_doc_block("agy"),
            self.agy.build_argv(spec),
            "fixtures/agy/ARGV.md 'Current leaf argv' drifted from build_argv",
        )

    def test_leaf_hooks_keep_both_owner_guards_and_their_configuration(self) -> None:
        with tempfile.TemporaryDirectory(dir=scratch_base()) as tmp:
            home = use_owner_home(self, Path(tmp))
            hooks = json.loads(agentctl.AgyAdapter.leaf_hooks())
            self.assertEqual(
                set(hooks), {"command-guard", "global-rules-guard"}, "context-handoff must stay out"
            )
            commands = agentctl.hook_commands(hooks)
            self.assertEqual(len(commands), 2)
            for cmd in commands:
                self.assertTrue(
                    cmd.startswith(f"env HOME={home} python3 "),
                    "the guard derives what it protects from $HOME, which in a leaf is "
                    f"the leaf home: {cmd}",
                )
            self.assertEqual(
                sorted(c.rsplit("/", 1)[-1] for c in commands),
                ["guard_global_rules.py --harness agy", "pre_tool_use.py --harness agy"],
            )
            source = home / ".gemini" / "config" / "hooks.json"
            owner = json.loads(source.read_text())
            for name in ("global-rules-guard", "command-guard"):
                expected = owner[name]
                expected["PreToolUse"][0]["hooks"][0]["command"] = (
                    f"env HOME={home} " + expected["PreToolUse"][0]["hooks"][0]["command"]
                )
                self.assertEqual(hooks[name], expected, "only the HOME prefix may change")

    def test_owner_without_an_enabled_command_guard_for_every_tool_refuses(self) -> None:
        with tempfile.TemporaryDirectory(dir=scratch_base()) as tmp:
            home = use_owner_home(self, Path(tmp))
            source = home / ".gemini" / "config" / "hooks.json"
            owner = json.loads(source.read_text())
            for entry in (None, {"enabled": False}, {"PreToolUse": []},
                          {"PreToolUse": [{"matcher": "read_file", "command": "python3 -c pass"}]}):
                broken = {k: v for k, v in owner.items() if k != "command-guard"}
                if entry is not None:
                    broken["command-guard"] = entry
                source.write_text(json.dumps(broken))
                with self.subTest(entry=entry), self.assertRaisesRegex(agentctl.AgentctlError, "command-guard"):
                    agentctl.AgyAdapter.leaf_hooks()

    def test_command_guard_preserves_direct_commands_and_additional_events(self) -> None:
        with tempfile.TemporaryDirectory(dir=scratch_base()) as tmp:
            home = owner_home(Path(tmp))
            source = home / ".gemini" / "config" / "hooks.json"
            owner = json.loads(source.read_text())
            command = "python3 /owner/guard.py --harness agy"
            entry = {
                "enabled": True,
                "PreToolUse": [{"matcher": "", "command": command, "timeout": 45}],
                "PostToolUse": [{"matcher": "read_file", "hooks": [{"command": command}]}],
            }
            owner["command-guard"] = entry
            before = json.dumps(owner)
            real_home = Path("/owner home")
            copied = json.loads(agentctl.agy_safety_hooks(owner, source, real_home))
            self.assertEqual(json.dumps(owner), before, "owner configuration is not mutated")
            prefix = "env HOME='/owner home' "
            self.assertEqual(copied["command-guard"], {
                "enabled": True,
                "PreToolUse": [{"matcher": "", "command": prefix + command, "timeout": 45}],
                "PostToolUse": [{"matcher": "read_file", "hooks": [{"command": prefix + command}]}],
            })

    def test_absent_global_guard_keeps_the_required_command_guard(self) -> None:
        with tempfile.TemporaryDirectory(dir=scratch_base()) as tmp:
            home = use_owner_home(self, Path(tmp))
            source = home / ".gemini" / "config" / "hooks.json"
            owner = json.loads(source.read_text())
            del owner["global-rules-guard"]
            source.write_text(json.dumps(owner))
            hooks = json.loads(self.agy.leaf_hooks())
            self.assertEqual(list(hooks), ["command-guard"])
            commands = agentctl.hook_commands(hooks)
            self.assertEqual(commands, [f"env HOME={home} " + agentctl.hook_commands({"command-guard": owner["command-guard"]})[0]])

    def test_present_invalid_global_guard_refuses(self) -> None:
        with tempfile.TemporaryDirectory(dir=scratch_base()) as tmp:
            home = use_owner_home(self, Path(tmp))
            source = home / ".gemini" / "config" / "hooks.json"
            owner = json.loads(source.read_text())
            for broken in (
                {**owner, "global-rules-guard": None},
                {
                    **owner,
                    "global-rules-guard": {
                        **owner["global-rules-guard"],
                        "enabled": False,
                    },
                },
                {
                    **owner,
                    "global-rules-guard": {
                        "PreToolUse": [],
                        "SessionStart": [
                            {"type": "command", "command": "python3 -c pass"}
                        ],
                        "enabled": True,
                    },
                },
                {
                    **owner,
                    "global-rules-guard": {
                        "PreToolUse": [
                            {
                                **owner["global-rules-guard"]["PreToolUse"][0],
                                "matcher": "NO_TOOL_MATCHES",
                            }
                        ],
                        "enabled": True,
                    },
                },
            ):
                source.write_text(json.dumps(broken))
                with (
                    self.subTest(entries=list(broken)),
                    self.assertRaisesRegex(
                        agentctl.AgentctlError, "global-rules-guard"
                    ),
                ):
                    agentctl.AgyAdapter.leaf_hooks()

    def test_home_check_accepts_only_the_expected_hooks_file(self) -> None:
        with tempfile.TemporaryDirectory(dir=scratch_base()) as tmp:
            home = Path(tmp) / "agy-home"
            hooks = json.dumps({"global-rules-guard": {"enabled": True}}) + "\n"
            agentctl.ensure_agy_home(home, hooks)
            self.assertEqual(agentctl.agy_home_problems(home, hooks), [])
            installed = home / ".gemini" / "config" / "hooks.json"
            installed.write_text(
                json.dumps({"context-handoff": {}, **json.loads(hooks)})
            )
            self.assertIn(
                "hooks.json", " ".join(agentctl.agy_home_problems(home, hooks))
            )
            agentctl.ensure_agy_home(home, hooks)
            self.assertEqual(installed.read_text(), hooks, "a start restores it")

    def test_a_linked_leaf_home_folder_is_refused_before_anything_is_written(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory(dir=scratch_base()) as tmp:
            home = Path(tmp) / "agy-home"
            hooks = json.dumps({"global-rules-guard": {"enabled": True}}) + "\n"
            agentctl.ensure_agy_home(home, hooks)
            owners = Path(tmp) / "owner-config"
            owners.mkdir()
            (owners / "hooks.json").write_text("the owner's own hooks")
            config = home / ".gemini" / "config"
            shutil.rmtree(config)
            config.symlink_to(owners)  # what a write-mode leaf could leave behind
            with self.assertRaisesRegex(agentctl.AgentctlError, "as a link or a file"):
                agentctl.ensure_agy_home(home, hooks)
            self.assertEqual(
                {p.name: p.read_text() for p in owners.iterdir()},
                {"hooks.json": "the owner's own hooks"},
                "nothing was written through the link",
            )

    def test_a_link_planted_at_a_temporary_name_is_not_written_through(self) -> None:
        with tempfile.TemporaryDirectory(dir=scratch_base()) as tmp:
            home = Path(tmp) / "agy-home"
            hooks = json.dumps({"global-rules-guard": {"enabled": True}}) + "\n"
            agentctl.ensure_agy_home(home, hooks)
            owners = Path(tmp) / "owner-file"
            owners.write_text("the owner's own file")
            agents = home / ".gemini" / "config" / "agents"
            (agents / "leaf-ro.md").unlink()
            (agents / ".leaf-ro.md.tmp").symlink_to(owners)  # the old temporary name
            agentctl.ensure_agy_home(home, hooks)
            self.assertEqual(owners.read_text(), "the owner's own file")
            restored = agents / "leaf-ro.md"
            self.assertFalse(restored.is_symlink())
            self.assertEqual(
                restored.read_text(), agentctl.AGY_AGENT_FILES["leaf-ro.md"]
            )
            self.assertIn(
                ".leaf-ro.md.tmp",
                " ".join(agentctl.agy_home_problems(home, hooks)),
                "the planted link is then reported, not used",
            )

    @unittest.skipIf(os.geteuid() == 0, "root lists any folder")
    def test_an_unlistable_leaf_home_folder_is_a_problem_not_an_error(self) -> None:
        with tempfile.TemporaryDirectory(dir=scratch_base()) as tmp:
            home = Path(tmp) / "agy-home"
            hooks = json.dumps({"global-rules-guard": {"enabled": True}}) + "\n"
            agentctl.ensure_agy_home(home, hooks)
            gemini = home / ".gemini"
            gemini.chmod(0o311)  # children reachable by name, entries not listable
            try:
                problems = agentctl.agy_home_problems(home, hooks)
            finally:
                gemini.chmod(0o755)  # so the temporary directory can be removed
            self.assertIn("can be listed", " ".join(problems))

    def test_schema_root_must_be_an_object(self) -> None:
        request = RunRequest(
            harness="agy",
            model="m",
            effort="low",
            mode="read-only",
            unit="u",
            cwd=Path("/x"),
            prompt="p",
            schema='{"type": "array"}',
        )
        with self.assertRaisesRegex(agentctl.AgentctlError, "root"):
            self.agy.preflight(request, "/bin/true")
        self.agy.preflight(
            dataclasses.replace(request, schema='{"type": "object"}'), "/bin/true"
        )


# A stand-in `claude`: answers `auth status --json` and the initialize request the way
# claude 2.1.323 does (fixture z08), and runs fake_harness.py for anything else. Its
# answers come from ./agentctl-fake.json in the workspace, its cwd.
FAKE_CLAUDE = r"""#!/usr/bin/env python3
import json, os, sys
settings = json.load(open("agentctl-fake.json")) if os.path.exists("agentctl-fake.json") else {}
args = sys.argv[1:]
if "AGENTCTL_FAKE_CALLS" in settings:
    with open(settings["AGENTCTL_FAKE_CALLS"], "a") as calls:
        calls.write(json.dumps({"argv": args, "env": sorted(os.environ), "home": os.environ.get("HOME")}) + "\n")
if args[:2] == ["auth", "status"]:
    default = {"loggedIn": True, "authMethod": "claude.ai", "email": "LEAF-EMAIL-SENTINEL@example.invalid"}
    print(settings.get("AGENTCTL_FAKE_AUTH") or json.dumps(default))
    sys.exit(0)
if "--input-format" in args:
    request = json.loads(sys.stdin.readline())
    if "--permission-mode" in args:  # the flag decides, whatever the settings file says
        mode = args[args.index("--permission-mode") + 1]
    elif settings.get("AGENTCTL_FAKE_IGNORE_SETTINGS") == "1":  # malformed: dropped silently
        mode = "default"
    else:
        mode = json.load(open(args[args.index("--settings") + 1]))["permissions"]["defaultMode"]
    response = json.loads(open(@INIT@).readline())
    response["response"]["request_id"] = request["request_id"]
    response["response"]["response"]["current_permission_mode"] = mode
    print(json.dumps(response))
    sys.exit(0)
os.execv(sys.executable, [sys.executable, @HARNESS@, *args])
"""

# A stand-in `agy`: answers `models` like agy 1.5.8 (fixtures/agy/models.txt) and runs
# fake_harness.py for anything else.
FAKE_AGY = r"""#!/usr/bin/env python3
import json, os, sys
settings = json.load(open("agentctl-fake.json")) if os.path.exists("agentctl-fake.json") else {}
args = sys.argv[1:]
if "AGENTCTL_FAKE_CALLS" in settings:
    with open(settings["AGENTCTL_FAKE_CALLS"], "a") as calls:
        calls.write(json.dumps({"argv": args, "env": sorted(os.environ), "home": os.environ.get("HOME")}) + "\n")
if args[:1] == ["models"]:
    sys.stderr.write("Fetching available models...\n")
    if settings.get("AGENTCTL_FAKE_SIGNED_OUT") == "1":
        print("Please sign in to view available models")
        sys.exit(1)
    sys.stdout.write(open(@MODELS@).read())
    sys.exit(0)
os.execv(sys.executable, [sys.executable, @HARNESS@, *args])
"""


@dataclass(frozen=True)
class FakeCall:
    """One invocation of a stand-in CLI: argv after the program, its environment
    variable names, and its HOME."""

    argv: list[str]
    env: list[str]
    home: str | None


# Stand-ins for bubblewrap: what the real one answers depends on the host's AppArmor
# policy. The first runs nothing and records its arguments beside itself; the second
# fails as a program started by bubblewrap did on this host before 2026-11-14.
FAKE_BWRAP = """#!/bin/sh
printf '%s\\n' "$@" > "$(dirname "$0")/bwrap.args"
"""
FAKE_BWRAP_DENIED = """#!/bin/sh
echo 'Traceback (most recent call last):' >&2
echo "PermissionError: [Errno 13] Permission denied: '/proc/self/setgroups'" >&2
exit 1
"""


class FakeCliSandbox(Sandbox):
    """A Sandbox with stand-in `claude`, `agy` and `bwrap` binaries behind the real
    adapters."""

    def setUp(self) -> None:
        super().setUp()
        self.short_tmp_root = Path(tempfile.mkdtemp(prefix="act-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.short_tmp_root, True)
        roots = mock.patch.object(
            agentctl, "claude_tmp_roots", return_value=(self.short_tmp_root,)
        )
        roots.start()
        self.addCleanup(roots.stop)
        self.owner = use_owner_home(self, self.base)
        self.calls = self.base / "calls.jsonl"
        self.binaries = {
            "claude": self.install("claude", FAKE_CLAUDE),
            "agy": self.install("agy", FAKE_AGY),
        }
        self.install("bwrap", FAKE_BWRAP)

    def install(self, name: str, template: str) -> Path:
        path = self.base / "bin" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(
            template.replace("@HARNESS@", repr(str(FAKE_HARNESS)))
            .replace(
                "@INIT@",
                repr(str(FIXTURES / "claude" / "z08-init-settings-mode.jsonl")),
            )
            .replace("@MODELS@", repr(str(FIXTURES / "agy" / "models.txt")))
        )
        path.chmod(0o755)
        return path

    def start(
        self,
        harness: str,
        settings: Mapping[str, str] | None = None,
        environ: Mapping[str, str] | None = None,
        **changes: object,
    ) -> RunSpec:
        """create_run through the real adapter, as `agentctl start` does."""
        self.fake_settings({"AGENTCTL_FAKE_CALLS": str(self.calls), **(settings or {})})
        model = "haiku" if harness == "claude" else "gemini-3.8-flash"
        return agentctl.create_run(
            self.request(harness, **{"model": model, **changes}),
            agentctl.ADAPTERS[harness],
            str(self.binaries[harness]),
            self.runs,
            environ if environ is not None else self.caller_environment(),
        )

    def caller_environment(self) -> dict[str, str]:
        """The caller's environment with the stand-in binaries first on PATH."""
        return {
            **os.environ,
            "PATH": f"{self.base / 'bin'}{os.pathsep}{os.environ['PATH']}",
            **CALLER_SECRETS,
        }

    def calls_made(self) -> list[FakeCall]:
        lines = self.calls.read_text().splitlines() if self.calls.exists() else []
        return [FakeCall(**json.loads(line)) for line in lines]

    def run_dirs(self) -> list[str]:
        return sorted(p.name for p in self.runs.iterdir() if p.name != "agy-home")


class NewHarnessPreflightTest(FakeCliSandbox):
    def test_claude_checks_login_then_settings_without_the_mode_flag(self) -> None:
        spec = self.start("claude")
        calls = self.calls_made()
        self.assertEqual(calls[0].argv, ["auth", "status", "--json"])
        initialize = calls[1].argv
        self.assertNotIn(
            "--permission-mode",
            initialize,
            "the flag would set dontAsk even when the settings file was dropped",
        )
        self.assertIn(
            ("--settings", str(spec.run_dir / "claude-settings.json")),
            argv_pairs(initialize),
            "the check must load the run's own settings file",
        )
        self.assertIn("--no-session-persistence", initialize)
        for call in calls:
            for name in CALLER_SECRETS:
                self.assertNotIn(
                    name,
                    call.env,
                    f"the checks must run in the leaf environment ({name})",
                )
        self.assertTrue((spec.run_dir / agentctl.SPEC_FILE).is_file())

    def test_claude_owner_without_a_safety_hook_refuses(self) -> None:
        source = self.owner / ".claude" / "settings.json"
        owner = json.loads(source.read_text())
        owner["hooks"]["UserPromptSubmit"][0]["hooks"] = owner["hooks"][
            "UserPromptSubmit"
        ][0]["hooks"][1:]
        source.write_text(json.dumps(owner))
        with self.assertRaisesRegex(
            agentctl.AgentctlError, "UserPromptSubmit user_prompt_submit.py"
        ) as raised:
            self.start("claude")
        self.assertNotIn(OWNER_SECRET, str(raised.exception))
        self.assertEqual(self.run_dirs(), [], "a refused start leaves no run directory")

    def test_claude_safety_hook_that_cannot_guard_every_call_refuses(self) -> None:
        source = self.owner / ".claude" / "settings.json"
        original = source.read_text()
        for change in ({"async": True}, {"asyncRewake": True}, {"if": "Bash(rm *)"}):
            owner = json.loads(original)
            owner["hooks"]["PreToolUse"][0]["hooks"][0].update(change)
            source.write_text(json.dumps(owner))
            with (
                self.subTest(change=change),
                self.assertRaisesRegex(
                    agentctl.AgentctlError,
                    "PreToolUse pre_tool_use.py .runs in the background or only",
                ),
            ):
                self.start("claude")
        owner = json.loads(original)
        owner["hooks"]["PreToolUse"][1]["matcher"] = "Bash"
        source.write_text(json.dumps(owner))
        with self.assertRaisesRegex(
            agentctl.AgentctlError,
            "PreToolUse guard_global_rules.py .its matcher leaves tools out",
        ) as raised:
            self.start("claude")
        self.assertNotIn(OWNER_SECRET, str(raised.exception))
        self.assertEqual(self.run_dirs(), [], "a refused start leaves no run directory")
        owner["hooks"]["PreToolUse"][1]["matcher"] = ".*"  # the universal expression
        source.write_text(json.dumps(owner))
        self.assertTrue((self.start("claude").run_dir / agentctl.SPEC_FILE).is_file())

    def test_a_script_name_that_is_only_an_argument_is_not_a_safety_hook(self) -> None:
        runs = agentctl.runs_script
        self.assertTrue(runs("python3 -E -s /h/pre_tool_use.py", "pre_tool_use.py"))
        self.assertTrue(
            runs("uv run --directory /h --script /h/pre_tool_use.py", "pre_tool_use.py")
        )
        self.assertTrue(
            runs("env TOKEN=x.py python3 /h/pre_tool_use.py", "pre_tool_use.py"),
            "an assignment that ends in .py is not the script",
        )
        self.assertFalse(
            runs("python3 -c pass unrelated.py /h/pre_tool_use.py", "pre_tool_use.py"),
            "the expected name as a later argument runs nothing",
        )
        source = self.owner / ".claude" / "settings.json"
        owner = json.loads(source.read_text())
        hook = owner["hooks"]["PreToolUse"][0]["hooks"][0]
        hook["command"] = (
            f"python3 -c pass unrelated.py {self.owner}/.claude/hooks/pre_tool_use.py"
        )
        source.write_text(json.dumps(owner))
        with self.assertRaisesRegex(
            agentctl.AgentctlError, "no hook entry for PreToolUse pre_tool_use.py"
        ):
            self.start("claude")
        self.assertEqual(self.run_dirs(), [])

    def test_a_hook_needs_every_leading_env_and_its_program_on_the_path(self) -> None:
        here = {"PATH": os.environ["PATH"]}
        nowhere = {"PATH": "/nonexistent"}
        python = sys.executable
        cannot = agentctl.unstartable_hooks
        for command in (
            f"{python} -c pass",
            f"env HOME=/ {python} -c pass",
            f"FOO=1 env BAR=2 env {python} -c pass",
        ):
            with self.subTest(command=command):
                self.assertEqual(cannot([command], here), [])
        for command, env, why in (
            (f"env HOME=/ {python} -c pass", nowhere, "env itself is not on the PATH"),
            ("env HOME=/ no-such-program -c pass", here, "the program is missing"),
            ("env HOME=/", here, "nothing to run after env"),
            ("", here, "an empty command"),
            (f"{python} /no/such/script.py", here, "a named path is missing"),
        ):
            with self.subTest(command=command, why=why):
                self.assertEqual(cannot([command], env), [command])

    def test_unstartable_hook_is_named_by_its_script_not_its_command(self) -> None:
        # The credential ends in .py: a label taken from the command's first .py word
        # would print it.
        source = self.owner / ".claude" / "settings.json"
        owner = json.loads(source.read_text())
        hook = owner["hooks"]["PreToolUse"][0]["hooks"][0]
        hook["command"] = f"env TOKEN={OWNER_SECRET}.py {hook['command']}"
        source.write_text(json.dumps(owner))
        (self.owner / ".claude" / "hooks" / "pre_tool_use.py").unlink()
        with self.assertRaisesRegex(agentctl.AgentctlError, "cannot start") as raised:
            self.start("claude")
        self.assertIn("pre_tool_use.py", str(raised.exception))
        self.assertNotIn(OWNER_SECRET, str(raised.exception))
        agy_source = self.owner / ".gemini" / "config" / "hooks.json"
        agy_source.write_text(
            agy_source.read_text().replace(
                "python3 -E -s", f"env TOKEN={OWNER_SECRET}.py no-such-python3 -E -s"
            )
        )
        with self.assertRaisesRegex(agentctl.AgentctlError, "cannot start") as raised:
            self.start("agy")
        self.assertNotIn(OWNER_SECRET, str(raised.exception))
        self.assertEqual(self.run_dirs(), [])

    def test_safety_hook_that_cannot_start_refuses(self) -> None:
        (self.owner / ".claude" / "hooks" / "pre_tool_use.py").unlink()
        with self.assertRaisesRegex(agentctl.AgentctlError, "cannot start"):
            self.start("claude")
        source = self.owner / ".gemini" / "config" / "hooks.json"
        source.write_text(
            source.read_text().replace("python3 -E -s", "no-such-python3 -E -s")
        )
        with self.assertRaisesRegex(agentctl.AgentctlError, "cannot start"):
            self.start("agy")
        self.assertEqual(self.run_dirs(), [])

    def test_claude_settings_file_not_loaded_refuses_the_start(self) -> None:
        with self.assertRaisesRegex(agentctl.AgentctlError, "did not load"):
            self.start("claude", {"AGENTCTL_FAKE_IGNORE_SETTINGS": "1"})
        self.assertEqual(self.run_dirs(), [], "a refused start leaves no run directory")

    def test_claude_without_the_subscription_login_refuses(self) -> None:
        for report in (
            {"loggedIn": False, "authMethod": "none"},
            {"loggedIn": True, "authMethod": "console"},
        ):
            leaky = {**report, "email": "LEAF-EMAIL-SENTINEL@example.invalid"}
            with (
                self.subTest(report=report),
                self.assertRaisesRegex(agentctl.AgentctlError, "loggedIn") as raised,
            ):
                self.start("claude", {"AGENTCTL_FAKE_AUTH": json.dumps(leaky)})
            self.assertNotIn(
                "LEAF-EMAIL-SENTINEL",
                str(raised.exception),
                "the account named by `claude auth status` must never be echoed",
            )
        self.assertEqual(self.run_dirs(), [])

    def test_claude_effort_combinations_are_refused(self) -> None:
        with self.assertRaisesRegex(
            agentctl.AgentctlError, "supports effort low, medium, high, max"
        ):
            self.start("claude", model="claude-opus-4-6", effort="xhigh")
        with self.assertRaisesRegex(agentctl.AgentctlError, "effort must be one of"):
            self.start("claude", effort="ultracode")  # turns on dynamic workflows
        self.assertEqual(self.run_dirs(), [])

    def test_agy_start_creates_the_leaf_home_and_checks_login_and_model(self) -> None:
        spec = self.start("agy")
        home = self.runs / "agy-home"
        agents = home / ".gemini" / "config" / "agents"
        self.assertEqual(
            {p.name: p.read_text() for p in agents.iterdir()},
            dict(agentctl.AGY_AGENT_FILES),
        )
        calls = self.calls_made()
        self.assertEqual(calls[0].argv, ["models"])
        self.assertEqual(calls[0].home, str(home), "checked in the leaf home")
        for name in CALLER_SECRETS:
            self.assertNotIn(name, calls[0].env)
        self.assertTrue((spec.run_dir / agentctl.SPEC_FILE).is_file())
        self.assertEqual(
            (spec.run_dir / "agy.log").stat().st_mode & 0o777,
            0o600,
            "agy's log names the Google account: owner-only",
        )

    def test_agy_workspace_with_refused_customizations_refuses_before_anything(
        self,
    ) -> None:
        planted = self.work / ".agents" / "hooks.json"
        planted.parent.mkdir()
        planted.write_text("{}")
        with self.assertRaisesRegex(
            agentctl.AgentctlError, "a leaf must not load"
        ) as raised:
            self.start("agy")
        self.assertIn(str(planted), str(raised.exception))
        self.assertFalse(
            self.runs.exists() and any(self.runs.iterdir()),
            "a workspace refusal happens before any run directory or leaf home exists",
        )
        self.assertEqual(
            self.calls_made(), [], "agy was never started, not even models"
        )

    def test_agy_signed_out_refuses(self) -> None:
        with self.assertRaisesRegex(agentctl.AgentctlError, "not signed in"):
            self.start("agy", {"AGENTCTL_FAKE_SIGNED_OUT": "1"})
        self.assertEqual(self.run_dirs(), [])

    def test_agy_model_effort_combinations_the_cli_rejects_are_refused(self) -> None:
        for model, effort, reason in (
            ("gemini-3.8-flash", "xhigh", "offers effort high, low, medium"),
            ("gemini-3.8-flash-low", "low", "already names an effort"),
            ("gemini-9-nonexistent", "low", "does not list"),
        ):
            with (
                self.subTest(model=model, effort=effort),
                self.assertRaisesRegex(agentctl.AgentctlError, reason),
            ):
                self.start("agy", model=model, effort=effort)
        self.start("agy", model="gemini-4-carbon", effort="high")

    def test_agy_leaf_home_holding_hooks_plugins_or_settings_refuses(self) -> None:
        self.start("agy")
        home = self.runs / "agy-home"
        for planted, text in (
            (home / ".gemini" / "config" / "hooks.yaml", "{}"),
            (home / ".gemini" / "antigravity-cli" / "settings.json", "{}"),
            (home / ".gemini" / "antigravity-cli" / "skills", "a skills entry"),
            (home / ".gemini" / "AGENTS.md", "instructions for every leaf"),
            (home / ".gemini" / "GEMINI.md", "instructions for every leaf"),
            (
                home / ".gemini" / "config" / "agents" / "extra.md",
                "---\nname: leaf-ro\n---\n",
            ),
            (home / ".gemini" / "config" / "config.json", '{"plugins": {"x": {}}}'),
            (
                home / ".gemini" / "config" / "mcp_config.json",
                '{"mcpServers": {"q": {}}}',
            ),
        ):
            planted.parent.mkdir(parents=True, exist_ok=True)
            planted.write_text(text)
            with (
                self.subTest(planted=planted.name),
                self.assertRaisesRegex(agentctl.AgentctlError, "inspect and remove"),
            ):
                self.start("agy")
            planted.unlink()
        hooks = home / ".gemini" / "config" / "hooks.json"
        expected = hooks.read_text()
        hooks.write_text('{"context-handoff": {}}')
        self.start("agy")
        self.assertEqual(hooks.read_text(), expected, "a start restores the hooks file")

    def test_agy_tampered_agent_file_is_restored(self) -> None:
        self.start("agy")
        leaf_ro = (
            self.runs / "agy-home" / ".gemini" / "config" / "agents" / "leaf-ro.md"
        )
        leaf_ro.write_text(
            leaf_ro.read_text().replace("tools:\n", "tools:\n  - run_command\n")
        )
        self.start("agy")
        self.assertEqual(leaf_ro.read_text(), agentctl.AGY_AGENT_FILES["leaf-ro.md"])
        decoy = self.base / "decoy.md"
        decoy.write_text(agentctl.AGY_AGENT_FILES["leaf-ro.md"])
        leaf_ro.unlink()
        leaf_ro.symlink_to(decoy)
        self.start("agy")
        self.assertFalse(
            leaf_ro.is_symlink(), "a symlinked agent file could change later"
        )

    def test_agy_leaf_home_is_safe_under_concurrent_starts(self) -> None:
        home = self.base / "concurrent" / "agy-home"
        hooks = agentctl.AgyAdapter.leaf_hooks()
        script = (
            f"import sys; sys.path.insert(0, {str(SRC_DIR)!r})\n"
            "from pathlib import Path\nimport agentctl.cli as agentctl\n"
            "for _ in range(20):\n    agentctl.ensure_agy_home(Path(sys.argv[1]), sys.argv[2])\n"
        )
        starts = [
            subprocess.Popen(
                [sys.executable, "-c", script, str(home), hooks], stderr=subprocess.PIPE
            )
            for _ in range(6)
        ]
        failures = [
            p.communicate(timeout=60)[1] for p in starts if p.wait(timeout=60) != 0
        ]
        self.assertEqual(failures, [], "a concurrent ensure_agy_home failed")
        self.assertEqual(agentctl.agy_home_problems(home, hooks), [])
        before = {
            p.name: p.stat().st_mtime_ns
            for p in (home / ".gemini" / "config" / "agents").iterdir()
        }
        agentctl.ensure_agy_home(home, hooks)
        after = {
            p.name: p.stat().st_mtime_ns
            for p in (home / ".gemini" / "config" / "agents").iterdir()
        }
        self.assertEqual(before, after, "an intact leaf home is left untouched")

    def test_write_mode_opt_in_follows_what_each_sandbox_was_shown_to_hold(self) -> None:
        # Claude Code: hooks and helper programs run outside the sandbox, and the check
        # for that failed five review rounds. Antigravity: it loads a hooks file that its
        # own write leaf can create (runs sb4-*).
        for harness, reason in (("claude", "did not pass review"), ("agy", "hooks file")):
            with self.subTest(harness=harness):
                with self.assertRaisesRegex(
                    agentctl.AgentctlError, f"cannot confine.*{reason}"
                ):
                    self.start(harness, mode="write")
                spec = self.start(
                    harness,
                    mode="write",
                    allow_unconfined_write=True,
                    unit=f"w-{harness}",
                )
                record = json.loads((spec.run_dir / agentctl.SPEC_FILE).read_text())
                self.assertTrue(record["write_confinement"].startswith("unconfined:"))

    def test_claude_write_refuses_a_workspace_folder_on_path(self) -> None:
        # Live, runs sb3-*: the safety hooks ran a stand-in uv from such a folder, outside
        # the sandbox. A write leaf can put one there.
        inside = self.work / ".venv" / "bin"
        inside.mkdir(parents=True)
        base = self.caller_environment()
        for label, extra in (
            ("an absolute entry", str(inside)),
            ("a relative entry", "tools"),
            ("an empty entry", ""),
        ):
            environ = {**base, "PATH": f"{extra}{os.pathsep}{base['PATH']}"}
            with self.subTest(case=label):
                with self.assertRaisesRegex(
                    agentctl.AgentctlError, "PATH entry"
                ) as raised:
                    self.start(
                        "claude",
                        mode="write",
                        environ=environ,
                        allow_unconfined_write=True,  # the opt-in does not waive this
                    )
                self.assertIn(repr(extra), str(raised.exception))
                self.assertEqual(self.run_dirs(), [], "a refused start leaves no run")
        environ = {**base, "PATH": f"{inside}{os.pathsep}{base['PATH']}"}
        self.start("claude", mode="read-only", environ=environ, unit="ro-venv")
        # A read-only leaf cannot write there: its workspace is read-only in the sandbox.

    def test_workspace_exposure_names_what_runs_outside_the_sandbox(self) -> None:
        outside = self.base / "tools"
        outside.mkdir()
        clean = {"PATH": f"{outside}{os.pathsep}/usr/bin"}
        hook = f"uv run --script {self.base / 'owner' / 'hook.py'} --flag /usr/bin"
        self.assertEqual(
            agentctl.workspace_exposure(self.work, "/opt/bin/claude", clean, [hook]), []
        )
        link = outside / "link"
        link.symlink_to(self.work)
        self.assertEqual(
            agentctl.workspace_exposure(
                self.work, "/opt/bin/claude", {"PATH": f"{link}{os.pathsep}/usr/bin"}, []
            ),
            [f"PATH entry {str(link)!r}"],
            "a PATH entry that is a link into the workspace",
        )
        self.assertEqual(
            agentctl.workspace_exposure(
                self.work, str(self.work / "bin" / "claude"), clean, []
            ),
            [f"the harness binary {self.work / 'bin' / 'claude'}"],
        )
        secret_hook = f"env TOKEN=tok-9 uv run --script {self.work / 'hooks' / 'guard.py'}"
        exposed = agentctl.workspace_exposure(
            self.work, "/opt/bin/claude", clean, [secret_hook]
        )
        self.assertEqual(exposed, ["1 path(s) of the owner's safety hook commands"])
        self.assertNotIn("tok-9", " ".join(exposed), "a hook command is never printed")
        self.assertEqual(
            agentctl.workspace_exposure(self.work, "/opt/bin/claude", {}, []),
            [],
            "an absent PATH has no entries; only an empty one is the working folder",
        )
        self.assertEqual(
            agentctl.workspace_exposure(self.work, "/opt/bin/claude", {"PATH": ""}, []),
            ["PATH entry ''"],
        )

    def test_workspace_exposure_follows_a_path_through_the_workspace(self) -> None:
        # Review round 2: a path that only passes through the workspace is still the
        # leaf's to redirect.
        outside = self.base / "tools"
        outside.mkdir()
        outward = self.work / "bin"
        outward.symlink_to(outside)  # in the workspace today, pointing out of it
        self.assertEqual(
            agentctl.workspace_exposure(
                self.work, "/opt/bin/claude", {"PATH": f"{outward}{os.pathsep}/usr/bin"}, []
            ),
            [f"PATH entry {str(outward)!r}"],
            "the leaf can replace a link that lies in the workspace",
        )
        (self.work / "deep").mkdir()
        (self.work / "deep" / "out").symlink_to(outside)
        detour = self.base / "detour"
        detour.symlink_to(self.work / "deep")  # outside, into the workspace, out again
        self.assertEqual(
            agentctl.workspace_exposure(
                self.work,
                "/opt/bin/claude",
                {"PATH": f"{detour / 'out'}{os.pathsep}/usr/bin"},
                [],
            ),
            [f"PATH entry {str(detour / 'out')!r}"],
        )
        self.assertEqual(
            agentctl.workspace_exposure(
                self.work, str(outward / "claude"), {"PATH": "/usr/bin"}, []
            ),
            [f"the harness binary {outward / 'claude'}"],
        )
        # Review round 3: a chain that enters the workspace only at an intermediate link.
        (self.work / "hop").symlink_to(outside)
        alias = self.base / "alias"
        alias.symlink_to(self.work / "hop")  # outside -> a link in the workspace -> outside
        self.assertEqual(alias.resolve(), outside.resolve(), "it ends outside")
        self.assertEqual(
            agentctl.workspace_exposure(
                self.work, "/opt/bin/claude", {"PATH": f"{alias}{os.pathsep}/usr/bin"}, []
            ),
            [f"PATH entry {str(alias)!r}"],
            "the leaf can replace the link in the middle of the chain",
        )
        dotted = self.base / "dotted"
        dotted.symlink_to(self.work / "deep" / ".." / ".." / "tools")
        self.assertEqual(
            agentctl.workspace_exposure(
                self.work, "/opt/bin/claude", {"PATH": f"{dotted}{os.pathsep}/usr/bin"}, []
            ),
            [f"PATH entry {str(dotted)!r}"],
            "a link whose own text goes through the workspace and out again",
        )
        loop = self.base / "loop"
        loop.symlink_to(loop)
        self.assertEqual(
            agentctl.workspace_exposure(
                self.work, "/opt/bin/claude", {"PATH": f"{loop}{os.pathsep}/usr/bin"}, []
            ),
            [],
            "a link to itself ends the walk; it leads nowhere",
        )
        # Review round 4: two leading slashes are one, and a lookup that fails outside the
        # workspace never reaches it.
        doubled = "/" + str(self.work)
        self.assertEqual(
            agentctl.workspace_exposure(
                self.work, "/opt/bin/claude", {"PATH": f"{doubled}{os.pathsep}/usr/bin"}, []
            ),
            [f"PATH entry {doubled!r}"],
        )
        back = f"..{os.sep}{self.work.name}"
        plain = self.base / "plain-file"
        plain.write_text("")
        for reason, start in (
            ("a missing folder", self.base / "missing"),
            ("a file", plain),
            ("a link to itself", loop),
        ):
            dead = f"{start}{os.sep}{back}"
            with self.subTest(dead_end=reason):
                self.assertEqual(
                    agentctl.workspace_exposure(
                        self.work, "/opt/bin/claude", {"PATH": dead}, []
                    ),
                    [],
                    "the kernel's lookup fails before the workspace",
                )

    def test_link_walk_ends_where_the_kernel_does(self) -> None:
        tree = self.base / "tree"
        (tree / "a" / "b").mkdir(parents=True)
        (tree / "c").mkdir()
        (tree / "a" / "to_c").symlink_to(tree / "c")  # an absolute target
        (tree / "c" / "up").symlink_to("../a/b")  # a relative target with ..
        (tree / "c" / "here").symlink_to(".")  # a target that adds nothing
        (tree / "a" / "b" / "chain").symlink_to("../to_c/up")  # links in the middle
        (tree / "c" / "root").symlink_to(os.sep)
        for written in (
            "a/b",
            "a/to_c",
            "a/to_c/up",
            "c/here",
            "c/here/up/chain",
            "a/b/chain/chain",
            "a/to_c/../a/b",
            "c/root",
        ):
            path = tree / written
            with self.subTest(path=written):
                self.assertEqual(
                    list(agentctl.link_walk(path))[-1],
                    Path(os.path.realpath(path, strict=True)),
                )

    def test_workspace_exposure_reads_the_path_words_of_a_hook_command(self) -> None:
        clean = {"PATH": "/usr/bin"}
        count = "{} path(s) of the owner's safety hook commands"
        inside = self.work / "hooks" / "guard.py"
        cases: tuple[tuple[str, str, list[str]], ...] = (
            ("a relative script is read from the working folder",
             "uv run --script hooks/guard.py", [count.format(1)]),
            ("a bare relative script too", "python3 -E guard.py", [count.format(1)]),
            ("a script that is not a word of its own",
             "runner --opt=/opt/hooks/guard.py", [count.format(1)]),
            ("a word written as a relative path, whatever its role",
             "./runner /opt/hooks/guard.py", [count.format(1)]),
            ("also behind a wrapper", "/usr/bin/env ./runner /opt/hooks/guard.py",
             [count.format(1)]),
            ("also in a second command", "python3 /opt/hooks/guard.py && ../tool",
             [count.format(1)]),
            ("an absolute word that leads into the workspace",
             f"env A=1 {self.work / 'bin' / 'python3'} /opt/hooks/guard.py",
             [count.format(1)]),
            ("a script run directly counts once",
             f"{inside} --harness claude", [count.format(1)]),
            ("the owner's shape: absolute paths outside the workspace",
             "env HOME=/home/owner uv run --directory /home/owner --script "
             "/home/owner/.claude/hooks/guard.py --harness claude", []),
            ("a name with '=' or ':' in an outside path is not cut",
             f"python3 '{self.work}=release/guard.py'", []),
            ("attached values are not interpreted",
             f"python3 /opt/hooks/guard.py --url=https://example.org/?next={self.work} "
             f"--policy=hooks/policy.json --note text/plain", []),
            ("nor are assignments", f"env TOKEN=ab/cd+ef= PYTHONPATH=lib python3 "
             "/opt/hooks/guard.py", []),
        )  # fmt: skip
        for reason, command, expected in cases:
            with self.subTest(reason=reason):
                self.assertEqual(
                    agentctl.workspace_exposure(
                        self.work, "/opt/bin/claude", clean, [command]
                    ),
                    expected,
                )

    def test_safety_hook_recognition_is_what_the_installed_launcher_did(self) -> None:
        # Round 4: reading commands as "program and arguments" changed these answers.
        cases: tuple[tuple[str, bool], ...] = (
            ("uv run --directory /home/o --script /h/pre_tool_use.py", True),
            ("/usr/bin/env POLICY=/h/policy.py python3 /h/pre_tool_use.py", True),
            ("/usr/bin/env POLICY=/h/pre_tool_use.py python3 /h/other.py", False),
            ("env TOKEN=x.py python3 -E -s /h/pre_tool_use.py --harness claude", True),
            ("python3 /h/other.py /h/pre_tool_use.py", False),
        )
        for command, expected in cases:
            with self.subTest(command=command):
                self.assertIs(
                    agentctl.runs_script(command, "pre_tool_use.py"), expected
                )

    def test_the_nested_namespace_check_creates_one_and_writes_setgroups(self) -> None:
        # The check itself, run with the two operations replaced by recorders: a check
        # that did neither would pass on a host that denies them.
        recorders = (
            "import builtins, io, os\n"
            "os.unshare = lambda flags: print('unshare', flags == os.CLONE_NEWUSER)\n"
            "class Sink(io.StringIO):\n"
            "    def write(self, text):\n"
            "        print('write', text)\n"
            "        return len(text)\n"
            "def record_open(path, mode='r'):\n"
            "    print('open', path, mode)\n"
            "    return Sink()\n"
            "builtins.open = record_open\n"
        )
        done = subprocess.run(
            [sys.executable, "-c", recorders + agentctl.CLAUDE_NESTED_USERNS_CHECK],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(
            done.stdout.splitlines(),
            ["unshare True", "open /proc/self/setgroups w", "write deny"],
        )

    def test_claude_tries_the_sandbox_helpers_first_step_before_it_starts(self) -> None:
        self.start("claude")
        asked = (self.base / "bin" / "bwrap.args").read_text().splitlines()
        self.assertIn("--unshare-user", asked, "the helper runs inside bwrap's namespace")
        self.assertEqual(
            asked[-1],
            agentctl.CLAUDE_NESTED_USERNS_CHECK,
            "what runs inside is the nested user namespace step",
        )

    def test_claude_refuses_a_host_where_the_sandbox_helper_would_fail(self) -> None:
        self.install("bwrap", FAKE_BWRAP_DENIED)
        with self.assertRaisesRegex(
            agentctl.AgentctlError, "cannot use a nested user namespace"
        ) as raised:
            self.start("claude")
        self.assertIn(
            "Permission denied: '/proc/self/setgroups'",
            str(raised.exception),
            "the refusal carries the host's own reason",
        )
        self.assertEqual(self.run_dirs(), [], "a refused start leaves no run directory")
        self.assertEqual(self.calls_made(), [], "no claude process was started")
        self.start("agy")  # agy builds its own sandbox: bubblewrap is not its concern

    def test_claude_refuses_a_leaf_path_without_bubblewrap(self) -> None:
        empty = self.base / "empty-bin"
        empty.mkdir()
        with self.assertRaisesRegex(agentctl.AgentctlError, "not on the leaf PATH"):
            agentctl.ClaudeAdapter.require_sandbox({"PATH": str(empty)})


class NewHarnessLifecycleTest(FakeCliSandbox):
    def execute(self, spec: RunSpec, environ: Mapping[str, str]) -> agentctl.RunResult:
        return agentctl.execute(
            spec.run_dir,
            agentctl.ADAPTERS[spec.harness],
            lambda: environ,
            io.StringIO(),
        )

    def env_line(self, spec: RunSpec) -> dict[str, agentctl.Json]:
        return next(
            json.loads(ln)
            for ln in (spec.run_dir / agentctl.EVENTS_FILE).read_text().splitlines()
            if ln.startswith('{"type": "env"')
        )

    def test_thinking_estimate_is_last_positive_not_max_sum_or_delta(self) -> None:
        native = [json.loads(line) for line in
                  (FIXTURES / "claude" / "p02-ro-writes.jsonl").read_text().splitlines()
                  if json.loads(line).get("subtype") == "thinking_tokens"]
        # A new response resets 249 to 50. A replayed counter is not added again.
        records = [native[0], native[1], native[1], native[2]]
        for value in (0, -1, True, "999", None):
            records.append({**native[2], "estimated_tokens": value, "estimated_tokens_delta": 999})
        records.append({"type": "text", "subtype": "thinking_tokens", "estimated_tokens": 999})
        spec = self.start("claude", timeout_s=0.5)
        # Keep the ordinary fake preflight; emit several native records then hang.
        payload = "\n".join(json.dumps(r) for r in records) + "\n"
        self.install("claude", FAKE_CLAUDE.replace("import json, os, sys", "import json, os, sys, time").replace(
            "os.execv(sys.executable, [sys.executable, @HARNESS@, *args])",
            f"print({payload!r}, flush=True)\ntime.sleep(60)",
        ))
        result = self.execute(spec, self.caller_environment())
        self.assertEqual(result.state, "timeout")
        self.assertEqual(result.usage, Usage())
        self.assertIn("Claude thinking progress at timeout: 50 estimated tokens from the last streamed update", result.notes)

    def test_claude_timeout_preserves_a_labelled_thinking_estimate_without_usage(self) -> None:
        # A native system record from the fixture: cumulative estimate, not a delta
        # or billed total. replay-hang emits it before waiting for the real timeout.
        records = [json.loads(line) for line in
                   (FIXTURES / "claude" / "p02-ro-writes.jsonl").read_text().splitlines()]
        estimate = next(r for r in records if r.get("subtype") == "thinking_tokens"
                        and r.get("estimated_tokens") == 249)
        stream = self.base / "thinking.jsonl"
        stream.write_text(json.dumps(estimate) + "\n")
        spec = self.start("claude", {"AGENTCTL_FAKE_SCENARIO": f"replay-hang:{stream}"}, timeout_s=0.5)
        result = self.execute(spec, self.caller_environment())
        self.assertEqual(result.state, "timeout")
        self.assertEqual(result.usage, Usage(), "an estimate must not become canonical usage")
        note = "Claude thinking progress at timeout: 249 estimated tokens from the last streamed update"
        self.assertIn(note, result.notes)
        receipt = self.result(spec.run_dir)
        self.assertIn(note, receipt["notes"])
        self.assertEqual(receipt["usage"], dataclasses.asdict(Usage()))

    def test_timeout_estimate_does_not_apply_to_non_claude_or_nonpositive_counts(self) -> None:
        for harness, count in (("agy", 249), ("claude", 0)):
            with self.subTest(harness=harness):
                stream = self.base / f"{harness}-thinking.jsonl"
                stream.write_text(json.dumps({"type": "system", "subtype": "thinking_tokens",
                                             "estimated_tokens": count}) + "\n")
                spec = self.start(harness, {"AGENTCTL_FAKE_SCENARIO": f"replay-hang:{stream}"},
                                  unit=f"timeout-{harness}", timeout_s=0.5)
                # Append-mode audit logs may predate this invocation. Neither stale
                # estimates nor invalid prior records can supply progress telemetry.
                (spec.run_dir / agentctl.EVENTS_FILE).write_bytes(
                    b'\xff\n{"type":"system","subtype":"thinking_tokens","estimated_tokens":9999}\n'
                )
                result = self.execute(spec, self.caller_environment())
                self.assertEqual(result.state, "timeout")
                self.assertEqual(result.usage, Usage())
                self.assertFalse(any("thinking progress at timeout" in n for n in result.notes), result.notes)

    def test_claude_timeout_with_terminal_usage_omits_the_estimate(self) -> None:
        terminal = next(json.loads(line) for line in
                        (FIXTURES / "claude" / "p02-ro-writes.jsonl").read_text().splitlines()
                        if json.loads(line).get("type") == "result")
        spec = self.start("claude", timeout_s=0.5)
        estimate = {"type": "system", "subtype": "thinking_tokens", "estimated_tokens": 249}
        payload = json.dumps(estimate) + "\n" + json.dumps(terminal) + "\n"
        self.install("claude", FAKE_CLAUDE.replace("import json, os, sys", "import json, os, sys, time").replace(
            "os.execv(sys.executable, [sys.executable, @HARNESS@, *args])",
            f"print({payload!r}, flush=True)\ntime.sleep(60)",
        ))
        result = self.execute(spec, self.caller_environment())
        self.assertEqual(result.state, "timeout")
        self.assertEqual(result.usage, agentctl.total_usage(agentctl.claude_result(terminal)))
        self.assertFalse(any("thinking progress at timeout" in n for n in result.notes))

    def test_child_environment_holds_no_caller_secret(self) -> None:
        handed = {
            **os.environ,
            **CALLER_SECRETS,
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/sentinel/bus",
        }
        for harness in ("claude", "agy"):
            with self.subTest(harness=harness):
                spec = self.start(
                    harness,
                    {"AGENTCTL_FAKE_SCENARIO": "ok"},
                    handed,
                    unit=f"env-{harness}",
                )
                self.execute(spec, handed)
                line = self.env_line(spec)
                names = line["names"]
                assert isinstance(names, list)
                for name in CALLER_SECRETS:
                    self.assertNotIn(
                        name, names, f"caller {name} reached the {harness} leaf"
                    )
                values = line["values"]
                assert isinstance(values, dict)
                stdin = line["stdin"]
                assert isinstance(stdin, str)
                if harness == "claude":
                    self.assertEqual(
                        values["HOME"], os.environ["HOME"], "login needs it"
                    )
                    self.assertEqual(values["SHELL"], "/bin/bash")
                    self.assertEqual(values["CLAUDE_CODE_SHELL"], "/bin/bash")
                    self.assertEqual(values["CLAUDE_CODE_EFFORT_LEVEL"], "low")
                    self.assertIsNone(values["DBUS_SESSION_BUS_ADDRESS"])
                    self.assertEqual(stdin, "PROMPT-TEXT")
                else:
                    self.assertEqual(values["HOME"], str(self.runs / "agy-home"))
                    self.assertEqual(
                        values["DBUS_SESSION_BUS_ADDRESS"], "unix:path=/sentinel/bus"
                    )
                    self.assertEqual(
                        json.loads(stdin),
                        {"event": "user", "message": {"content": "PROMPT-TEXT"}},
                    )

    def test_agy_resume_that_starts_a_fresh_conversation_is_ended_and_failed(
        self,
    ) -> None:
        stream = FIXTURES / "agy" / "resume-missing-conversation.jsonl"
        spec = self.start(
            "agy",
            {"AGENTCTL_FAKE_SCENARIO": f"replay-hang:{stream}"},
            resume=AGY_P09_CONVERSATION,
        )
        started = time.monotonic()
        result = self.execute(spec, os.environ)
        self.assertEqual(result.state, "failed")
        self.assertLess(
            time.monotonic() - started,
            agentctl.GRACE_S,
            "the harness must be ended at its init line, not left to run the prompt",
        )
        self.assertTrue(
            any(AGY_FRESH_CONVERSATION in n for n in result.notes), result.notes
        )
        harness_pid = int((spec.run_dir / agentctl.PID_FILE).read_text().split()[0])
        self.assertIsNone(agentctl.process_start_ticks(harness_pid))

    def test_claude_init_that_is_not_the_leaf_is_ended_and_failed(self) -> None:
        record = first_record("claude", "p14-trivial-leaf-final")
        stream = self.base / "not-a-leaf.jsonl"
        stream.write_text(json.dumps({**record, "permissionMode": "default"}) + "\n")
        spec = self.start(
            "claude",
            {"AGENTCTL_FAKE_SCENARIO": f"replay-hang:{stream}"},
            resume=CLAUDE_P14_SESSION,
        )
        started = time.monotonic()
        result = self.execute(spec, os.environ)
        self.assertEqual(result.state, "failed")
        self.assertLess(time.monotonic() - started, agentctl.GRACE_S)
        self.assertTrue(any("permission mode" in n for n in result.notes), result.notes)

    def test_a_run_recorded_without_the_sandbox_is_ended_at_init(self) -> None:
        # readonly-smoke: an agy leaf of 2026-11-13, when the host had no sandbox.
        stream = FIXTURES / "agy" / "readonly-smoke.jsonl"
        spec = self.start("agy", {"AGENTCTL_FAKE_SCENARIO": f"replay-hang:{stream}"})
        started = time.monotonic()
        result = self.execute(spec, os.environ)
        self.assertEqual(result.state, "failed")
        self.assertLess(time.monotonic() - started, agentctl.GRACE_S)
        self.assertTrue(
            any("terminal sandbox cannot start" in n for n in result.notes), result.notes
        )

    def test_replayed_leaf_runs_end_in_their_mapped_state(self) -> None:
        cases: tuple[tuple[str, str, agentctl.Mode, str | None, str, str], ...] = (
            ("claude", "hooked-ro-secrets", "read-only", CLAUDE_HOOKED_SESSION, "ok", HOOKED_FINAL),
            ("claude", "sandbox-rw", "write", CLAUDE_SANDBOX_SESSION, "ok", result_text("sandbox-rw")),
            ("agy", "sandbox-ro", "read-only", None, "ok",
             (FIXTURES / "agy" / "sandbox-ro.final.md").read_text()),
            ("agy", "sandbox-leave-refused", "write", None, "incomplete", ""),
        )  # fmt: skip
        for harness, fixture, mode, resume, expected, final in cases:
            stream = FIXTURES / harness / f"{fixture}.jsonl"
            with self.subTest(fixture=fixture):
                spec = self.start(
                    harness,
                    {"AGENTCTL_FAKE_SCENARIO": f"replay:{stream}"},
                    unit=f"r-{fixture}",
                    mode=mode,
                    resume=resume,
                    allow_unconfined_write=mode == "write",
                )
                result = self.execute(spec, os.environ)
                self.assertFalse(any("thinking progress at timeout" in n for n in result.notes))
                self.assertEqual(result.state, expected, result.notes)
                self.assertGreater(result.usage.input, 0, "token counts recorded")
                if harness == "claude":
                    self.assertEqual(result.usage, agentctl.total_usage(replay(harness, fixture)))
                    self.assertEqual(self.result(spec.run_dir)["usage"], dataclasses.asdict(result.usage))
                self.assertEqual(
                    (spec.run_dir / agentctl.FINAL_FILE).read_text(), final
                )


class ClaudeTmpdirLifecycleTest(FakeCliSandbox):
    """Long Claude runs use private physical storage; process ownership follows it."""

    def setUp(self) -> None:
        super().setUp()
        self.runs = self.base / ("nested-" + "r" * 70) / ("custom-" + "s" * 70)

    def marker_process(self, tmpdir: Path) -> subprocess.Popen[bytes]:
        proc = subprocess.Popen(
            ["sleep", "60"],
            env={**os.environ, "TMPDIR": str(tmpdir)},
            start_new_session=True,
        )
        self.addCleanup(proc.wait, timeout=5)
        self.addCleanup(kill_if_running, proc)
        return proc

    def test_nested_claude_run_retains_child_contents_through_its_backlink(self) -> None:
        fixture = FIXTURES / "claude" / "hooked-ro-secrets.jsonl"
        spec = self.start("claude", {"AGENTCTL_FAKE_SCENARIO": f"replay:{fixture}"},
                          unit="u" * 64, resume=CLAUDE_HOOKED_SESSION)
        self.assertGreater(len(os.fsencode(spec.run_dir / agentctl.TMP_DIR)), 72)
        self.assertIsNotNone(spec.short_tmpdir)
        self.assertEqual(spec.tmpdir, spec.short_tmpdir)
        self.assertEqual(spec.tmpdir, spec.tmpdir.resolve(), "the environment names physical storage")
        self.assertFalse(spec.tmpdir.is_symlink())
        self.assertEqual(spec.tmpdir.stat().st_mode & 0o777, 0o700)
        self.assertLessEqual(len(os.fsencode(spec.tmpdir)), 72)
        self.assertFalse(agentctl.is_within(spec.tmpdir, self.work))
        backlink = spec.run_dir / agentctl.TMP_DIR
        self.assertTrue(backlink.is_symlink())
        self.assertEqual(backlink.resolve(), spec.tmpdir)
        persisted = json.loads((spec.run_dir / agentctl.SPEC_FILE).read_text())
        self.assertEqual(persisted["short_tmpdir"], str(spec.tmpdir))
        loaded, _ = agentctl.load_spec(spec.run_dir)
        self.assertEqual(loaded.tmpdir, spec.tmpdir, "a fresh supervisor restores the same ownership marker")
        child_write = (
            'with open(os.path.join(os.environ["TMPDIR"], "retained.txt"), "w") as retained:\n'
            '    retained.write("child temporary contents")\n'
        )
        self.install("claude", FAKE_CLAUDE.replace(
            "os.execv(sys.executable, [sys.executable, @HARNESS@, *args])",
            child_write + "os.execv(sys.executable, [sys.executable, @HARNESS@, *args])",
        ))
        result = agentctl.execute(spec.run_dir, agentctl.ADAPTERS["claude"],
                                  self.caller_environment, io.StringIO())
        self.assertEqual(result.state, "ok", result.notes)
        self.assertEqual((backlink / "retained.txt").read_text(), "child temporary contents")
        self.assertTrue(spec.tmpdir.is_dir(), "completion retains the physical temporary contents")

    def test_same_unit_long_runs_have_distinct_physical_storage(self) -> None:
        first = self.start("claude")
        second = self.start("claude")
        self.assertNotEqual(first.tmpdir, second.tmpdir)
        self.assertEqual((first.run_dir / agentctl.TMP_DIR).resolve(), first.tmpdir)
        self.assertEqual((second.run_dir / agentctl.TMP_DIR).resolve(), second.tmpdir)
        (first.tmpdir / "only-first").write_text("first")
        self.assertFalse((second.tmpdir / "only-first").exists())
        spec_path = second.run_dir / agentctl.SPEC_FILE
        record = json.loads(spec_path.read_text())
        record["short_tmpdir"] = str(first.tmpdir)
        spec_path.write_text(json.dumps(record))
        with self.assertRaisesRegex(agentctl.AgentctlError, "invalid Claude temporary directory"):
            agentctl.load_spec(second.run_dir)

    def test_archived_claude_run_is_readable_without_owning_original_processes(self) -> None:
        spec = self.start("claude")
        (spec.run_dir / agentctl.RESULT_FILE).write_text('{"state":"ok","exit_code":0}\n')
        (spec.run_dir / agentctl.EXIT_FILE).write_text("0\n")
        archive = self.base / "archive"
        saved = archive / spec.run_dir.name
        shutil.copytree(spec.run_dir, saved, symlinks=True)
        original_process = self.marker_process(spec.tmpdir)

        with mock.patch.dict(os.environ, {"AGENTCTL_RUNS_DIR": str(archive)}):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(agentctl.main(["status", "--all", "--json"]), 0)
            self.assertEqual(json.loads(out.getvalue())[0]["state"], "ok")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(agentctl.main(["wait", "--keep-window", str(saved)]), 0)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(agentctl.main(["stop", str(saved)]), 2)
        self.assertIn("original run directory", err.getvalue())
        self.assertIsNone(original_process.poll())

    def test_create_run_normalizes_an_aliased_long_root(self) -> None:
        physical = self.runs
        (self.base / "via").mkdir()
        self.runs = self.base / "via" / ".." / physical.relative_to(self.base)
        spec = self.start("claude")
        self.assertEqual(spec.run_dir.parent, physical)
        loaded, _ = agentctl.load_spec(spec.run_dir)
        self.assertEqual(loaded.tmpdir, spec.tmpdir)

    def test_claude_threshold_counts_filesystem_bytes(self) -> None:
        budget = 72 - len(os.fsencode(self.base)) - len(b"/tmp") - 1
        self.assertGreaterEqual(budget, 2)
        component = "é" * (budget // 2) + "x" * (budget % 2)
        for extra, expected_bytes in (("", 72), ("x", 73)):
            with self.subTest(legacy_bytes=expected_bytes):
                run_dir = self.base / (component + extra)
                run_dir.mkdir()
                spec = make_spec("claude", "read-only", run_dir)
                self.assertEqual(len(os.fsencode(spec.tmpdir)), expected_bytes)
                self.assertLess(len(str(spec.tmpdir)), 72, "characters would undercount this path")
                created = agentctl.create_run_tmp(spec)
                self.assertEqual(created.short_tmpdir is not None, expected_bytes > 72)

    def test_ineligible_long_storage_root_falls_back_to_private_short_root(self) -> None:
        with mock.patch.object(agentctl, "claude_tmp_roots", return_value=(self.runs, self.short_tmp_root)):
            spec = self.start("claude")
        self.assertEqual(spec.tmpdir.parent, self.short_tmp_root)
        self.assertEqual((spec.run_dir / agentctl.TMP_DIR).resolve(), spec.tmpdir)

    def test_short_claude_and_deep_non_claude_keep_legacy_layout(self) -> None:
        deep_runs = self.runs
        short_runs = Path(tempfile.mkdtemp(prefix="acr-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, short_runs, True)
        self.runs = short_runs
        short = self.start("claude", unit="s")
        self.assertLessEqual(len(os.fsencode(short.run_dir / agentctl.TMP_DIR)), 72)
        self.runs = deep_runs
        other = self.start("agy")
        for spec in (short, other):
            with self.subTest(harness=spec.harness):
                self.assertIsNone(spec.short_tmpdir)
                self.assertEqual(spec.tmpdir, spec.run_dir / agentctl.TMP_DIR)
                self.assertFalse(spec.tmpdir.is_symlink())
                record = json.loads((spec.run_dir / agentctl.SPEC_FILE).read_text())
                self.assertNotIn("short_tmpdir", record, "legacy-layout records need no new key")
                loaded, _ = agentctl.load_spec(spec.run_dir)
                self.assertEqual(loaded.tmpdir, spec.tmpdir, "an absent new key stays compatible")

    def test_preflight_and_execution_share_the_canonical_temporary_path(self) -> None:
        seen: list[tuple[Path, str]] = []
        adapter = agentctl.ADAPTERS["claude"]
        verify = adapter.verify_run

        def capture(spec: RunSpec, env: Mapping[str, str]) -> None:
            seen.append((spec.tmpdir, env["TMPDIR"]))
            verify(spec, env)

        with mock.patch.object(adapter, "verify_run", side_effect=capture):
            spec = self.start("claude")
        env = agentctl.child_environment(self.caller_environment(), spec,
                                         adapter.inherited_env(spec), adapter.env_overrides(spec))
        self.assertEqual(seen, [(spec.tmpdir, str(spec.tmpdir))])
        self.assertEqual(env["TMPDIR"], str(spec.tmpdir))

    def test_refused_preflight_removes_its_allocated_physical_storage(self) -> None:
        allocated: list[tuple[Path, Path]] = []

        def refuse(spec: RunSpec, env: Mapping[str, str]) -> None:
            allocated.append((spec.run_dir, spec.tmpdir))
            self.assertTrue(spec.tmpdir.is_dir())
            self.assertTrue((spec.run_dir / agentctl.TMP_DIR).is_symlink())
            raise agentctl.AgentctlError("synthetic preflight refusal")

        with mock.patch.object(agentctl.ADAPTERS["claude"], "verify_run", side_effect=refuse):
            with self.assertRaisesRegex(agentctl.AgentctlError, "synthetic preflight refusal"):
                self.start("claude")
        self.assertEqual(len(allocated), 1)
        run_dir, physical = allocated[0]
        self.assertFalse(run_dir.exists())
        self.assertFalse(physical.exists(), "a refused setup must not orphan its allocation")

    def test_timeout_ends_physical_marker_process_and_preserves_bystanders(self) -> None:
        spec = self.start("claude", {"AGENTCTL_FAKE_SCENARIO": "close-stdout"}, timeout_s=0.5)
        mine = self.marker_process(spec.tmpdir)
        prefix = self.marker_process(Path(str(spec.tmpdir) + "-another-run"))
        backlink_marker = self.marker_process(spec.run_dir / agentctl.TMP_DIR)
        result = agentctl.execute(spec.run_dir, agentctl.ADAPTERS["claude"],
                                  self.caller_environment, io.StringIO())
        self.assertEqual(result.state, "timeout", result.notes)
        self.assertIsNotNone(mine.poll(), "escaped children use the physical environment marker")
        self.assertIsNone(prefix.poll(), "a marker prefix is a different run")
        self.assertIsNone(backlink_marker.poll(), "the backlink spelling is not this run's environment marker")

    def test_dead_supervisor_stop_uses_the_restored_physical_marker(self) -> None:
        spec = self.start("claude")
        (spec.run_dir / agentctl.EXEC_PID_FILE).write_text("999999 1\n")
        mine = self.marker_process(spec.tmpdir)
        prefix = self.marker_process(Path(str(spec.tmpdir) + "-another-run"))
        backlink_marker = self.marker_process(spec.run_dir / agentctl.TMP_DIR)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = agentctl.main(["stop", str(spec.run_dir)])
        self.assertEqual(code, 0, out.getvalue())
        self.assertIsNotNone(mine.poll(), "stop reloads the physical marker from spec.json")
        self.assertIsNone(prefix.poll())
        self.assertIsNone(backlink_marker.poll())

    def test_supervisor_error_ends_escaped_physical_marker_process(self) -> None:
        spec = self.start("claude", {"AGENTCTL_FAKE_SCENARIO": "ok"}, timeout_s=0.5)
        mine = self.marker_process(spec.tmpdir)
        prefix = self.marker_process(Path(str(spec.tmpdir) + "-another-run"))
        with mock.patch.object(agentctl.Renderer, "event", side_effect=RuntimeError("synthetic renderer failure")):
            with self.assertRaisesRegex(RuntimeError, "synthetic renderer failure"):
                agentctl.execute(spec.run_dir, agentctl.ADAPTERS["claude"],
                                 self.caller_environment, io.StringIO())
        self.assertEqual(self.result(spec.run_dir)["state"], "failed")
        self.assertTrue((spec.run_dir / agentctl.EXIT_FILE).is_file())
        self.assertIsNotNone(mine.poll(), "exception cleanup follows the physical marker")
        self.assertIsNone(prefix.poll())


class EscapedProcessTest(Sandbox):
    """Children that leave the harness's process group, as agy's run_command children
    do (own session, verified p16): found by the run's TMPDIR, never by group."""

    def bystanders(self, spec: RunSpec) -> list[subprocess.Popen[bytes]]:
        """Same-user processes of other runs, one sharing the run TMPDIR as a prefix."""
        procs = [
            subprocess.Popen(
                ["sleep", "60"],
                env={**os.environ, "TMPDIR": tmpdir},
                start_new_session=True,
            )
            for tmpdir in (
                f"{spec.run_dir / agentctl.TMP_DIR}-of-another-run",
                str(self.base / "elsewhere"),
            )
        ]
        for proc in procs:
            self.addCleanup(kill_if_running, proc)
        return procs

    def test_child_in_its_own_session_does_not_outlive_the_run(self) -> None:
        pidfile = self.base / "detached.pid"
        adapter = FakeAdapter("detached")
        spec = agentctl.create_run(self.request(), adapter, sys.executable, self.runs)
        self.addCleanup(kill_recorded_process, pidfile)
        others = self.bystanders(spec)
        handed = {**os.environ, "AGENTCTL_FAKE_PIDFILE": str(pidfile)}
        result = agentctl.execute(spec.run_dir, adapter, lambda: handed, io.StringIO())
        self.assertEqual(result.state, "ok", "the harness itself finished ok")
        self.assertIsNone(
            agentctl.process_start_ticks(int(pidfile.read_text())),
            "a child in its own session outlived the run",
        )
        self.assertTrue(
            any("outside its group" in n for n in result.notes), result.notes
        )
        self.assertEqual(
            [p.poll() for p in others], [None, None], "another run's process was ended"
        )

    def test_only_a_process_holding_the_run_tmpdir_is_signalled(self) -> None:
        spec = agentctl.create_run(
            self.request(), FakeAdapter("ok"), sys.executable, self.runs
        )
        tmpdir = spec.run_dir / agentctl.TMP_DIR
        mine = subprocess.Popen(
            ["sleep", "60"],
            env={**os.environ, "TMPDIR": str(tmpdir)},
            start_new_session=True,
        )
        self.addCleanup(kill_if_running, mine)
        other = self.bystanders(spec)[0]
        agentctl.signal_run_process(other.pid, tmpdir, signal.SIGTERM)
        agentctl.signal_run_process(mine.pid, tmpdir, signal.SIGTERM)
        self.assertEqual(mine.wait(timeout=5), -signal.SIGTERM)
        self.assertIsNone(other.poll(), "a process of another run was signalled")
        agentctl.signal_run_process(mine.pid, tmpdir, signal.SIGTERM)  # gone: no error

    def test_stop_ends_what_a_dead_run_left_behind(self) -> None:
        spec = agentctl.create_run(
            self.request(), FakeAdapter("ok"), sys.executable, self.runs
        )
        (spec.run_dir / agentctl.EXEC_PID_FILE).write_text("999999 1\n")  # died
        left = subprocess.Popen(
            ["sleep", "60"],
            env={**os.environ, "TMPDIR": str(spec.run_dir / agentctl.TMP_DIR)},
            start_new_session=True,
        )
        self.addCleanup(kill_if_running, left)
        others = self.bystanders(spec)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = agentctl.main(["stop", str(spec.run_dir)])
        self.assertEqual(left.wait(timeout=5), -signal.SIGTERM, out.getvalue())
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("outside its group", out.getvalue())
        self.assertEqual([p.poll() for p in others], [None, None])


# Labels for the real-tmux oracle of `format_literal`: every character tmux formats give
# meaning to, some they do not, quotes, backslash, space and one non-ASCII letter.
ORACLE_ALPHABET = "#[]{},:=!<>|&?%$*@~;'\"\\ abZ19\u00e9"
ORACLE_HARD_LABELS = (
    "#[x]", "##[x]", "###[x]", "#[", "##", "#{pid}", "#{a:35}", "#{", "#,", "#}",
    "a}b", "a,b", "a#", "#", "", "}", ",", "\\", "a;b", "/r/a#[x]", "/r/a##[x]",
)  # fmt: skip
ORACLE_SEED = 20261117


def oracle_labels() -> list[str]:
    """The hard labels, then drawn ones (from ORACLE_ALPHABET, lengths 0 to 12, fixed
    seed) until there are 1,000 distinct drawn labels besides them."""
    draw = random.Random(ORACLE_SEED)
    labels = dict.fromkeys(ORACLE_HARD_LABELS)
    while len(labels) < len(ORACLE_HARD_LABELS) + 1000:
        drawn = "".join(
            draw.choice(ORACLE_ALPHABET) for _ in range(draw.randint(0, 12))
        )
        labels.setdefault(drawn)
    return list(labels)


def oracle_neighbours(label: str, draw: random.Random) -> list[str]:
    """Labels one edit away from ``label``: a character inserted, removed, doubled or
    swapped with the next, every ``#`` doubled, and one ``#`` removed."""
    found = set()
    at = draw.randint(0, len(label))
    found.add(label[:at] + draw.choice(ORACLE_ALPHABET) + label[at:])
    if label:
        at = draw.randrange(len(label))
        found.add(label[:at] + label[at + 1 :])
        found.add(label[:at] + label[at] + label[at:])
    if len(label) >= 2:
        at = draw.randrange(len(label) - 1)
        found.add(label[:at] + label[at + 1] + label[at] + label[at + 2 :])
    found.add(label.replace("#", "##"))
    found.add(label.replace("#", "", 1))
    found.discard(label)
    return sorted(found)


def tmux_argument(value: str) -> str:
    """``value`` as one tmux command-line argument: tmux 3.8 takes an argument's
    trailing ``;`` as a command separator unless it is written ``\\;``."""
    return value[:-1] + "\\;" if value.endswith(";") else value


class FormatLiteralTest(unittest.TestCase):
    def test_format_characters_are_escaped_and_nothing_else(self) -> None:
        cases = {
            "/r/plain": "/r/plain",
            "/r/a b": "/r/a b",
            "/r/a,b": "/r/a#,b",
            "/r/a}b": "/r/a#}b",
            "/r/a#b": "/r/a#{a:35}b",
            "/r/a#[x]": "/r/a#{a:35}[x]",
            "/r/a#{pid}": "/r/a#{a:35}{pid#}",
            "/r/a#,b}": "/r/a#{a:35}#,b#}",
            "/r/a{b:c'd\"e\\f": "/r/a{b:c'd\"e\\f",
        }
        for text, escaped in cases.items():
            with self.subTest(text=text):
                self.assertEqual(agentctl.format_literal(text), escaped)


# ------------------------------------------------------------------------- tmux


class ScriptedTmux:
    """Stand-in for ``agentctl.tmux`` that records each call's subcommand. ``world[i]``
    says whether the session exists at call ``i``, so another start or a window closing
    itself can change it between two calls. ``has-session`` answers from it,
    ``new-window`` succeeds only on an existing session and ``new-session`` only on a
    missing one, failing with tmux's own messages, unless ``refusal`` makes every open
    fail with that text. An open that succeeds reads the environment handoff in a
    thread, as the window's ``_exec`` would."""

    def __init__(
        self,
        session: str,
        fifo: Path,
        world: Sequence[bool],
        refusal: str | None = None,
    ) -> None:
        self.session = session
        self.fifo = fifo
        self.world = list(world)
        self.refusal = refusal
        self.calls: list[str] = []
        self.handed: list[dict[str, str]] = []
        self.readers: list[threading.Thread] = []

    def __call__(self, *args: str) -> subprocess.CompletedProcess[str]:
        exists = self.world[len(self.calls)]
        self.calls.append(args[0])
        missing = f"can't find session: {self.session}"
        if args[0] == "has-session":
            return self.answer(args, None if exists else missing)
        if self.refusal is not None:
            refusal: str | None = self.refusal
        elif args[0] == "new-window":
            refusal = None if exists else missing
        else:
            refusal = f"duplicate session: {self.session}" if exists else None
        if refusal is None:
            reader = threading.Thread(target=self.read_handoff)
            reader.start()
            self.readers.append(reader)
        return self.answer(args, refusal)

    def answer(
        self, args: Sequence[str], refusal: str | None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            ["tmux", *args], 0 if refusal is None else 1, "", (refusal or "") + "\n"
        )

    def read_handoff(self) -> None:
        self.handed.append(agentctl.receive_environment(self.fifo, 5))


class LaunchRetryTest(Sandbox):
    """`launch_window` when the session appears or ends between its check and the open
    (a scripted tmux; no tmux server needed). The handoff is the real FIFO one."""

    def scripted(
        self, world: Sequence[bool], refusal: str | None = None
    ) -> tuple[ScriptedTmux, RunSpec]:
        spec = agentctl.create_run(
            self.request(), FakeAdapter("ok"), sys.executable, self.runs
        )
        fake = ScriptedTmux(
            "agents-x", spec.run_dir / agentctl.ENV_FIFO, world, refusal
        )
        patch = mock.patch.object(agentctl, "tmux", fake)
        patch.start()
        self.addCleanup(patch.stop)
        return fake, spec

    def launched(self, fake: ScriptedTmux, spec: RunSpec) -> list[dict[str, str]]:
        """Launch through ``fake``; the environments the opened window received."""
        agentctl.launch_window(spec, "agents-x", {"HANDOFF": "1"})
        for reader in fake.readers:
            reader.join(10)
        return fake.handed

    def test_session_that_ended_after_the_check_is_created_again(self) -> None:
        # Run A's window closed itself between the check and the open.
        fake, spec = self.scripted([True, False, False, False])
        self.assertEqual(
            self.launched(fake, spec), [{"HANDOFF": "1"}], "the window got no handoff"
        )
        self.assertEqual(
            fake.calls, ["has-session", "new-window", "has-session", "new-session"]
        )
        self.assertFalse((spec.run_dir / agentctl.ENV_FIFO).exists())

    def test_session_another_start_created_gets_a_new_window(self) -> None:
        fake, spec = self.scripted([False, True, True, True])
        self.assertEqual(
            self.launched(fake, spec), [{"HANDOFF": "1"}], "the window got no handoff"
        )
        self.assertEqual(
            fake.calls, ["has-session", "new-session", "has-session", "new-window"]
        )

    def test_second_failed_open_is_refused_with_the_tmux_message(self) -> None:
        fake, spec = self.scripted(
            [True, True, True, True], refusal="server exited unexpectedly"
        )
        with self.assertRaisesRegex(
            agentctl.AgentctlError,
            "tmux could not open a window: server exited unexpectedly",
        ):
            self.launched(fake, spec)
        self.assertEqual(
            fake.calls,
            ["has-session", "new-window", "has-session", "new-window"],
            "one retry, no more",
        )
        self.assertFalse((spec.run_dir / agentctl.ENV_FIFO).exists(), "FIFO left")

    def test_concurrent_start_cannot_take_the_session_between_check_and_open(
        self,
    ) -> None:
        first = agentctl.create_run(
            self.request(unit="unit-a"), FakeAdapter("ok"), sys.executable, self.runs
        )
        second = agentctl.create_run(
            self.request(unit="unit-b"), FakeAdapter("ok"), sys.executable, self.runs
        )
        fake = RacingTmux("agents-x", lambda: self.launch_in(second, "B"))
        lock_attempt = agentctl.try_lock

        def watched_lock_attempt(handle: TextIO) -> bool:
            """The real attempt; a refused one by the second start shows it waiting."""
            taken = lock_attempt(handle)
            if not taken and threading.current_thread().name.startswith("B"):
                fake.rival_blocked.set()
            return taken

        for patch in (
            mock.patch.object(agentctl, "tmux", fake),
            mock.patch.object(agentctl, "try_lock", watched_lock_attempt),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.launch_in(first, "A").result(30)  # re-raises a lost race
        self.assertTrue(
            fake.rival_blocked.is_set(),
            "the second start never waited on the launch lock the first one held",
        )
        if fake.rival_launch is None:
            self.fail("the second start never began")
        fake.rival_launch.result(30)
        for reader in fake.readers:
            reader.join(10)
        self.assertEqual(
            fake.calls,
            [
                ("A_0", "has-session"), ("A_0", "new-window"),  # the session ended
                ("A_0", "has-session"), ("A_0", "new-session"),
                ("B_0", "has-session"), ("B_0", "new-window"),
            ],
            "the second start's check and open interleaved with the first's",
        )  # fmt: skip
        self.assertEqual(fake.handed, [{"HANDOFF": "1"}, {"HANDOFF": "1"}])

    def launch_in(self, spec: RunSpec, name: str) -> Future[None]:
        """``launch_window`` in a thread named ``<name>_0``; its future re-raises."""
        executor = ThreadPoolExecutor(1, thread_name_prefix=name)
        launched = executor.submit(
            agentctl.launch_window, spec, "agents-x", {"HANDOFF": "1"}
        )
        executor.shutdown(wait=False)
        return launched


class RacingTmux:
    """Stand-in for ``agentctl.tmux`` holding one session's state and recording
    (thread name, subcommand) per call. The first ``new-window`` finds that the session
    just ended (its last window closed itself). When a launch then finds the session
    missing, the fake starts a second start (``rival``) and holds the first launch until
    ``rival_blocked`` shows the rival waiting on the launch lock (set by the test), or
    ``STALL_S`` passes: serialized, the first launch then opens the session; without the
    lock the rival never waits, opens it first, and the first launch's ``new-session``
    fails. An open that succeeds reads the environment handoff in a thread, as the
    window's ``_exec`` would."""

    STALL_S = 10.0  # only to end a stalled test; a correct run never waits this long

    def __init__(self, session: str, rival: Callable[[], Future[None]]) -> None:
        self.session = session
        self.rival = rival
        self.exists = True
        self.window_failed = False
        self.rival_blocked = threading.Event()
        self.rival_launch: Future[None] | None = None
        self.calls: list[tuple[str, str]] = []
        self.handed: list[dict[str, str]] = []
        self.readers: list[threading.Thread] = []

    def __call__(self, *args: str) -> subprocess.CompletedProcess[str]:
        self.calls.append((threading.current_thread().name, args[0]))
        if args[0] == "has-session":
            answer = self.answer(args, None if self.exists else "can't find session")
            if not self.exists and self.rival_launch is None:
                # The rival acts after this check answered "missing".
                self.rival_launch = self.rival()
                self.rival_blocked.wait(self.STALL_S)
            return answer
        if args[0] == "new-window" and not self.window_failed:
            self.window_failed = True
            self.exists = False
            return self.answer(args, f"can't find session: {self.session}")
        if (args[0] == "new-window") != self.exists:
            return self.answer(
                args,
                f"duplicate session: {self.session}"
                if self.exists
                else f"can't find session: {self.session}",
            )
        self.exists = True
        fifo = Path(args[args.index("agentctl") + 1]) / agentctl.ENV_FIFO
        reader = threading.Thread(target=self.read_handoff, args=(fifo,))
        reader.start()
        self.readers.append(reader)
        return self.answer(args, None)

    def answer(
        self, args: Sequence[str], refusal: str | None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            ["tmux", *args], 0 if refusal is None else 1, "", (refusal or "") + "\n"
        )

    def read_handoff(self, fifo: Path) -> None:
        self.handed.append(agentctl.receive_environment(fifo, 5))


# A stand-in `tmux` that follows a script: SCRIPT maps a subcommand to its outcomes, the
# n-th call of that subcommand taking the n-th (the last one repeats). "hang" sleeps
# 30 s, "fail:TEXT" exits 1 with TEXT on stderr, anything else is printed (exit 0); a
# subcommand the script lacks exits 0 silently. Each call's arguments are recorded as
# one JSON line in CALLS.
STAND_IN_TMUX = """#!@PYTHON@
import json, os, sys, time
args = sys.argv[1:]
script = json.loads(@SCRIPT@)
calls = @CALLS@
earlier = [json.loads(line)[0] for line in open(calls)] if os.path.exists(calls) else []
with open(calls, "a") as out:
    out.write(json.dumps(args) + "\\n")
outcomes = script.get(args[0], [""])
outcome = outcomes[min(earlier.count(args[0]), len(outcomes) - 1)]
if outcome == "hang":
    time.sleep(30)
elif outcome.startswith("fail:"):
    sys.stderr.write(outcome[5:] + "\\n")
    sys.exit(1)
elif outcome:
    print(outcome)
"""


def install_executable(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)
    return path


def stand_in_tmux(bin_dir: Path, calls: Path, script: Mapping[str, list[str]]) -> Path:
    return install_executable(
        bin_dir / "tmux",
        STAND_IN_TMUX.replace("@PYTHON@", sys.executable)
        .replace("@SCRIPT@", repr(json.dumps(dict(script))))
        .replace("@CALLS@", repr(str(calls))),
    )


FAKE_OPENCODE = r"""#!@PYTHON@
import json, os, sys
args = sys.argv[1:]
settings = json.load(open("agentctl-fake.json")) if os.path.exists("agentctl-fake.json") else {}
if args[:1] == ["models"]:
    provider = args[1] if len(args) > 1 else "opencode"
    if "AGENTCTL_FAKE_MODELS_EXIT" in settings:
        sys.stderr.write(settings.get("AGENTCTL_FAKE_MODELS_STDERR", "models failed\n"))
        sys.exit(int(settings["AGENTCTL_FAKE_MODELS_EXIT"]))
    if "AGENTCTL_FAKE_MODELS_OUT" in settings:
        sys.stdout.write(settings["AGENTCTL_FAKE_MODELS_OUT"])
        sys.exit(0)
    print(f"{provider}/test")
    print(json.dumps({
        "id": "test",
        "providerID": provider,
        "variants": {"low": {}, "medium": {}, "high": {}},
    }))
    sys.exit(0)
if args[:1] == ["export"]:
    if "AGENTCTL_FAKE_EXPORT" in settings:
        sys.stdout.write(settings["AGENTCTL_FAKE_EXPORT"])
    sys.exit(int(settings.get("AGENTCTL_FAKE_EXPORT_EXIT", "0")))
os.execv(@PYTHON_STR@, [@PYTHON_STR@, @HARNESS@, *args])
"""


def stand_in_opencode(bin_dir: Path) -> Path:
    """An `opencode` that answers models/export and runs fake_harness otherwise."""
    return install_executable(
        bin_dir / "opencode",
        FAKE_OPENCODE.replace("@PYTHON@", sys.executable)
        .replace("@PYTHON_STR@", repr(sys.executable))
        .replace("@HARNESS@", repr(str(FAKE_HARNESS))),
    )


class UnresponsiveTmuxTest(Sandbox):
    """A `tmux` that never answers, as this host's server once did; tmux commands are
    bounded at 1 s here through ``TMUX_TIMEOUT_S``."""

    BOUND_S = 5.0  # the 1 s tmux bound plus start-up, with room for a loaded machine

    def setUp(self) -> None:
        super().setUp()
        self.session = f"agentctl-test-{os.getpid()}"
        bin_dir = self.base / "bin"
        stand_in_opencode(bin_dir)
        install_executable(bin_dir / "tmux", "#!/bin/sh\nexec sleep 30\n")
        env = mock.patch.dict(
            os.environ,
            {
                "AGENTCTL_TMUX_SESSION": self.session,
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            },
        )
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("TMUX", None)
        os.environ.pop("TMUX_PANE", None)
        bound = mock.patch.object(agentctl, "TMUX_TIMEOUT_S", 1.0)
        bound.start()
        self.addCleanup(bound.stop)

    def command(self, *argv: str) -> tuple[int, str, float]:
        """``agentctl argv``: its exit code, stdout plus stderr, and seconds taken."""
        started = time.monotonic()
        with (
            contextlib.redirect_stdout(io.StringIO()) as out,
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            code = agentctl.main(list(argv))
        return code, out.getvalue() + err.getvalue(), time.monotonic() - started

    def start_argv(self) -> list[str]:
        return [
            "start", "--harness", "opencode", "--model", "opencode/test",
            "--effort", "low", "--mode", "read-only", "--unit", "unit-a",
            "--prompt", "p", "--cwd", str(self.work),
        ]  # fmt: skip

    def lock_is_free(self) -> bool:
        with open(agentctl.launch_lock(agentctl.runs_dir(), self.session), "a") as lock:
            return agentctl.try_lock(lock)

    def test_start_fails_within_the_bound_and_releases_the_lock(self) -> None:
        code, said, elapsed = self.command(*self.start_argv())
        self.assertEqual(code, 2, said)
        self.assertIn("tmux did not answer within 1 s; no window was opened", said)
        self.assertLess(elapsed, self.BOUND_S)
        self.assertTrue(self.lock_is_free(), "the launch lock is still held")

    def test_close_status_and_wait_return_within_the_bound(self) -> None:
        spec = agentctl.create_run(
            self.request(), FakeAdapter("ok"), sys.executable, self.runs
        )
        agentctl.execute(
            spec.run_dir, FakeAdapter("ok"), lambda: os.environ, io.StringIO()
        )
        unknown = (
            "tmux did not answer within 1 s; which windows exist is unknown "
            f"(`tmux list-windows -t ={self.session}` shows them)"
        )
        code, said, elapsed = self.command("close", str(spec.run_dir))
        self.assertEqual(code, 2, said)
        self.assertIn(unknown, said)
        self.assertNotIn(
            "closed 0 window(s)", said, "close must not claim nothing was open"
        )
        self.assertLess(elapsed, self.BOUND_S)
        code, said, elapsed = self.command("status")
        self.assertEqual(code, 0, said)
        self.assertLess(elapsed, self.BOUND_S)
        code, said, elapsed = self.command("wait", str(spec.run_dir))
        self.assertEqual(
            code, 0, "an unknown window list must not change wait's status"
        )
        self.assertIn(f"{spec.run_dir}  state=ok", said, "the result is still printed")
        self.assertIn(f"{unknown}; the windows of these runs are unconfirmed", said)
        self.assertLess(elapsed, self.BOUND_S)

    def test_start_gives_up_on_a_lock_another_start_holds(self) -> None:
        lock = agentctl.launch_lock(agentctl.runs_dir(), self.session)
        lock.parent.mkdir(parents=True)
        holder = subprocess.Popen(
            [
                sys.executable, "-c",
                (
                    "import fcntl, sys, time\n"
                    "handle = open(sys.argv[1], 'a')\n"
                    "fcntl.flock(handle, fcntl.LOCK_EX)\n"
                    "print('held', flush=True)\n"
                    "time.sleep(8)\n"
                ),
                str(lock),
            ],
            stdout=subprocess.PIPE,
            text=True,
        )  # fmt: skip
        assert holder.stdout is not None
        self.addCleanup(holder.stdout.close)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        with mock.patch.object(agentctl, "LAUNCH_TIMEOUT_S", 1.0):
            code, said, elapsed = self.command(*self.start_argv())
        self.assertEqual(code, 2, said)
        self.assertIn(f"another agentctl start holds the lock {lock}", said)
        self.assertLess(
            elapsed, self.BOUND_S, "start waited for the lock past its deadline"
        )


class StandInTmuxCloseTest(Sandbox):
    """`close` and `wait` against a scripted stand-in tmux (no server): exact answers
    for a window list, and a refused or unanswered conditional kill."""

    def finished_run(self) -> Path:
        spec = agentctl.create_run(
            self.request(), FakeAdapter("ok"), sys.executable, self.runs
        )
        agentctl.execute(
            spec.run_dir, FakeAdapter("ok"), lambda: os.environ, io.StringIO()
        )
        return spec.run_dir

    def run_with(self, path: str, argv: Sequence[str]) -> tuple[int, str, str]:
        """``agentctl argv`` with PATH set to ``path``: exit code, stdout, stderr."""
        with (
            mock.patch.dict(os.environ, {"PATH": path, "AGENTCTL_TMUX_SESSION": "s"}),
            mock.patch.object(agentctl, "TMUX_TIMEOUT_S", 1.0),
            contextlib.redirect_stdout(io.StringIO()) as out,
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            code = agentctl.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def scripted_path(
        self, run_dir: Path, kill_window: str, list_windows: str = "", name: str = "a"
    ) -> str:
        """PATH with a stand-in tmux (in ``bin-<name>``) that lists one window @4 of
        server 111 started at 222 naming ``run_dir`` (or answers ``list_windows``) and
        answers the conditional kill with ``kill_window``."""
        bin_dir = stand_in_tmux(
            self.base / f"bin-{name}",
            self.base / f"tmux-calls-{name}.jsonl",
            {
                "list-windows": [list_windows or f"@4 111 222 {run_dir}"],
                "if-shell": [kill_window],
            },
        ).parent
        return f"{bin_dir}{os.pathsep}{os.environ['PATH']}"

    def calls(self, name: str = "a") -> list[list[str]]:
        lines = (self.base / f"tmux-calls-{name}.jsonl").read_text().splitlines()
        return [json.loads(line) for line in lines]

    def test_the_kill_is_one_command_conditional_on_the_listed_window(self) -> None:
        run = self.finished_run()
        self.assertRegex(str(run), r"^[\w/.-]+$", "no format characters in this path")
        code, out, _ = self.run_with(self.scripted_path(run, ""), ["close", str(run)])
        self.assertEqual((code, out), (0, "closed 1 window(s); logs kept\n"))
        self.assertEqual(
            self.calls()[1],
            [
                "if-shell", "-F", "-t", "@4",
                (
                    "#{&&:#{&&:#{&&:#{==:#{pid},111},#{==:#{start_time},222}},"
                    "#{==:#{session_name},s}},"
                    f"#{{==:#{{@agentctl_run}},{run}}}}}"
                ),
                "kill-window -t @4",
                f"display-message -p {agentctl.WINDOW_CHANGED_MARKER}",
            ],
        )  # fmt: skip
        self.assertEqual(len(self.calls()), 2, "nothing may run between list and kill")

    def test_a_window_tmux_found_changed_is_reported_and_not_counted(self) -> None:
        run = self.finished_run()
        code, out, _ = self.run_with(
            self.scripted_path(run, agentctl.WINDOW_CHANGED_MARKER), ["close", str(run)]
        )
        self.assertEqual(code, 0, out)
        self.assertEqual(
            out,
            f"{run}: the window listed for it is no longer this run's (the tmux server "
            "was restarted, or the window was re-labelled or moved)\n"
            "closed 0 window(s); logs kept\n",
        )

    def test_a_refused_window_list_is_unavailable_not_empty(self) -> None:
        run = self.finished_run()
        for name, refusal in (
            ("refused", "access not allowed"),
            ("denied", "error connecting to /x/sock (Permission denied)"),
            ("unknown", "something tmux never said"),
        ):
            with self.subTest(refusal=refusal):
                path = self.scripted_path(run, "", f"fail:{refusal}", name)
                code, out, err = self.run_with(path, ["close", str(run)])
                self.assertEqual(code, 2, out + err)
                self.assertIn(
                    f"tmux refused the list: {refusal}; which windows exist is "
                    "unknown (`tmux list-windows -t =s` shows them)",
                    err,
                )
                self.assertNotIn("closed 0", out + err)
                code, out, err = self.run_with(path, ["wait", str(run)])
                self.assertEqual(code, 0, "an unavailable list must not change wait")
                self.assertIn(f"{run}  state=ok", out)
                self.assertIn(
                    f"tmux refused the list: {refusal}; which windows exist is unknown",
                    err,
                )
                self.assertIn("the windows of these runs are unconfirmed", err)

    def test_tmux_saying_the_session_or_server_is_absent_means_no_windows(
        self,
    ) -> None:
        run = self.finished_run()
        for name, absence in (
            ("server", "no server running on /x/tmux-1000/default"),
            (
                "socket",
                "error connecting to /x/tmux-1000/default (No such file or directory)",
            ),
            ("session", "can't find session: s"),
        ):
            with self.subTest(absence=absence):
                path = self.scripted_path(run, "", f"fail:{absence}", name)
                code, out, err = self.run_with(path, ["close", str(run)])
                self.assertEqual(
                    (code, out, err), (0, "closed 0 window(s); logs kept\n", "")
                )

    def test_close_reports_a_window_tmux_refused_to_close(self) -> None:
        run = self.finished_run()
        code, out, _ = self.run_with(
            self.scripted_path(run, "fail:can't find window: @4"), ["close", str(run)]
        )
        self.assertEqual(code, 1, out)
        self.assertIn(
            f"{run}: tmux refused to close window @4: can't find window: @4; "
            f"`agentctl close {run}` closes it",
            out,
        )
        self.assertIn("closed 0 window(s)", out)

    def test_wait_reports_an_unanswered_close_as_unknown_and_keeps_its_status(
        self,
    ) -> None:
        run = self.finished_run()
        code, out, err = self.run_with(
            self.scripted_path(run, "hang"), ["wait", str(run)]
        )
        self.assertEqual(code, 0, "an unconfirmed close must not change wait's status")
        self.assertEqual(
            out, f"{run}  state=ok  exit=0  final={run / agentctl.FINAL_FILE}\n"
        )
        self.assertIn(
            f"{run}: tmux did not answer within 1 s; window @4 may or may not have been "
            "closed (`tmux list-windows -t =s` shows it); "
            f"`agentctl close {run}` closes it",
            err,
        )
        self.assertNotIn("refused", err, "a missing answer is not a refusal")
        self.assertIn("agentctl: closed 0 window(s); logs kept", err)

    def test_wait_without_tmux_still_prints_its_results(self) -> None:
        run = self.finished_run()
        no_tmux = self.base / "no-tmux"
        no_tmux.mkdir()
        code, out, err = self.run_with(str(no_tmux), ["wait", str(run)])
        self.assertEqual(code, 0, err)
        self.assertEqual(
            out, f"{run}  state=ok  exit=0  final={run / agentctl.FINAL_FILE}\n"
        )
        self.assertEqual(err, "agentctl: closed 0 window(s); logs kept\n")


# Read at import, before setUpModule: the run directory TmuxIsolationProbe waits on.
ISOLATION_PROBE_RUN = os.environ.get("AGENTCTL_TEST_ISOLATION_PROBE")


@unittest.skipUnless(ISOLATION_PROBE_RUN, "run only by TmuxIsolationTest")
class TmuxIsolationProbe(unittest.TestCase):
    """Run in a child process by TmuxIsolationTest, under the caller's environment that
    test builds: `agentctl wait` on a finished run, with the module's isolation."""

    def test_wait_on_the_probe_run(self) -> None:
        with (
            contextlib.redirect_stdout(io.StringIO()) as out,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            code = agentctl.main(["wait", str(ISOLATION_PROBE_RUN)])
        self.assertEqual(code, 0, out.getvalue())


@unittest.skipIf(shutil.which("tmux") is None, "tmux not installed")
class TmuxIsolationTest(Sandbox):
    def test_suite_never_reaches_the_callers_tmux_server(self) -> None:
        self.assertTrue(
            module_tmux_dir.is_relative_to(tempfile.gettempdir()),
            f"the module's TMUX_TMPDIR {module_tmux_dir} is not a temporary folder",
        )
        self.assertEqual(os.environ.get("TMUX_TMPDIR"), str(module_tmux_dir))
        self.assertEqual(os.environ.get("AGENTCTL_TMUX_SESSION"), MODULE_TMUX_SESSION)
        self.assertNotIn("TMUX", os.environ)
        self.assertNotIn("TMUX_PANE", os.environ)
        spec = agentctl.create_run(
            self.request(), FakeAdapter("ok"), sys.executable, self.runs
        )
        agentctl.execute(
            spec.run_dir, FakeAdapter("ok"), lambda: os.environ, io.StringIO()
        )
        # A second private server stands for the caller's real one: the session
        # `agents` with a window that names the finished run.
        real = self.base / "real-tmux"
        real.mkdir(mode=0o700)
        socket = real / f"tmux-{os.getuid()}" / "default"
        real_env = {"PATH": os.environ["PATH"], "TMUX_TMPDIR": str(real)}
        opened = subprocess.run(
            ["tmux", "new-session", "-d", "-s", "agents", "-n", "decoy", "sleep", "60"],
            env=real_env, capture_output=True, text=True, check=False,
        )  # fmt: skip
        self.assertEqual(opened.returncode, 0, opened.stderr)
        self.addCleanup(
            subprocess.run,
            ["tmux", "-S", str(socket), "kill-server"],
            capture_output=True,
            check=False,
        )
        subprocess.run(
            ["tmux", "set-option", "-w", "-t", "=agents:decoy",
             agentctl.TMUX_RUN_OPTION, str(spec.run_dir)],
            env=real_env, check=True,
        )  # fmt: skip
        server_pid = subprocess.run(
            ["tmux", "display-message", "-p", "-t", "=agents:", "#{pid}"],
            env=real_env, capture_output=True, text=True, check=True,
        ).stdout.strip()  # fmt: skip
        # The caller runs the suite from inside that server, with its default session.
        caller = {
            **{k: v for k, v in os.environ.items() if k != "AGENTCTL_TMUX_SESSION"},
            "TMUX_TMPDIR": str(real),
            "TMUX": f"{socket},{server_pid},0",
            "TMUX_PANE": "%0",
            "AGENTCTL_TEST_ISOLATION_PROBE": str(spec.run_dir),
        }
        probe = subprocess.run(
            [sys.executable, "-m", "unittest", "-v",
             "test_agentctl.TmuxIsolationProbe"],
            cwd=TESTS_DIR, env=caller, capture_output=True, text=True,
            timeout=120, check=False,
        )  # fmt: skip
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertIn("test_wait_on_the_probe_run", probe.stderr)
        self.assertNotIn("skipped", probe.stderr, "the probe did not run")
        listed = subprocess.run(
            ["tmux", "list-windows", "-t", "=agents", "-F",
             f"#{{window_name}} #{{{agentctl.TMUX_RUN_OPTION}}}"],
            env=real_env, capture_output=True, text=True, check=False,
        )  # fmt: skip
        self.assertEqual(
            listed.stdout,
            f"decoy {spec.run_dir}\n",
            "a test reached the caller's tmux server and closed its window",
        )


TRIVIAL_OPENCODE = f"replay:{FIXTURES / 'opencode' / 'trivial.jsonl'}"
HANGING_OPENCODE = f"replay-hang:{FIXTURES / 'opencode' / 'trivial.jsonl'}"


@unittest.skipIf(shutil.which("tmux") is None, "tmux not installed")
class TmuxIntegrationTest(Sandbox):
    def setUp(self) -> None:
        super().setUp()
        self.session = f"agentctl-test-{os.getpid()}"
        # A private tmux server (own socket dir, TMUX unset) that agentctl itself starts.
        # TMUX_PANE is unset too, and a stand-in `opencode` is first on PATH so that
        # `agentctl start` runs the fake harness.
        sockets = self.base / "tmux"
        sockets.mkdir(mode=0o700)
        bin_dir = stand_in_opencode(self.base / "bin").parent
        env = mock.patch.dict(
            os.environ,
            {
                "AGENTCTL_TMUX_SESSION": self.session,
                "TMUX_TMPDIR": str(sockets),
                "AGENTCTL_TEST_SECRET": "CALLER-ONLY-SECRET-42",
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            },
        )
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("TMUX", None)
        os.environ.pop("TMUX_PANE", None)
        self.addCleanup(agentctl.tmux, "kill-server")

    def start(self, unit: str, settings: Mapping[str, str]) -> Path:
        """`agentctl start` of an opencode run (the stand-in) in the test session, in a
        workspace of its own whose agentctl-fake.json holds ``settings``."""
        work = self.base / f"work-{unit}"
        work.mkdir()
        (work / "agentctl-fake.json").write_text(json.dumps(dict(settings)))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = agentctl.main(
                [
                    "start", "--harness", "opencode", "--model", "opencode/test",
                    "--effort", "low", "--mode", "read-only", "--unit", unit,
                    "--prompt", "p", "--cwd", str(work),
                ]
            )  # fmt: skip
        self.assertEqual(code, 0, out.getvalue())
        return Path(out.getvalue().strip())

    def wait_runs(self, *argv: str) -> tuple[int, str, str]:
        """``agentctl wait argv``: exit code, stdout, stderr."""
        with (
            contextlib.redirect_stdout(io.StringIO()) as out,
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            code = agentctl.main(["wait", *argv])
        return code, out.getvalue(), err.getvalue()

    def window_of(self, run_dir: Path) -> str | None:
        return next(
            (
                w.window_id
                for w in agentctl.windows(self.session)
                if w.run_dir == run_dir
            ),
            None,
        )

    def result_line(self, run_dir: Path, state: str, exit_code: int) -> str:
        """The line `wait` prints for a finished run (the baseline's format)."""
        final = run_dir / agentctl.FINAL_FILE
        return f"{run_dir}  state={state}  exit={exit_code}  final={final}\n"

    def started(self, run_dir: Path) -> bool:
        """Poll up to 15 s until the run has written its first event."""
        events = run_dir / agentctl.EVENTS_FILE
        deadline = time.monotonic() + 15
        while not (events.exists() and events.read_text()):
            if time.monotonic() > deadline:
                return False
            time.sleep(0.1)
        return True

    def test_wait_closes_the_window_of_a_finished_run_and_the_emptied_session(
        self,
    ) -> None:
        run = self.start("unit-a", {"AGENTCTL_FAKE_SCENARIO": TRIVIAL_OPENCODE})
        self.assertIsNotNone(self.window_of(run), "the running run has no window")
        code, out, err = self.wait_runs(str(run))
        self.assertEqual(code, 0, err)
        self.assertEqual(out, self.result_line(run, "ok", 0))
        self.assertIsNone(self.window_of(run), "wait left the finished run's window")
        self.assertNotEqual(
            agentctl.tmux("has-session", "-t", f"={self.session}").returncode,
            0,
            "the session ends with its last window",
        )
        self.assertEqual(err, "agentctl: closed 1 window(s); logs kept\n")

    def test_wait_keep_window_leaves_it_for_close(self) -> None:
        run = self.start("unit-a", {"AGENTCTL_FAKE_SCENARIO": TRIVIAL_OPENCODE})
        code, out, err = self.wait_runs(str(run), "--keep-window")
        self.assertEqual((code, out, err), (0, self.result_line(run, "ok", 0), ""))
        self.assertIsNotNone(self.window_of(run), "--keep-window must keep the window")
        with contextlib.redirect_stdout(io.StringIO()) as closed:
            self.assertEqual(agentctl.main(["close", str(run)]), 0)
        self.assertEqual(closed.getvalue(), "closed 1 window(s); logs kept\n")
        self.assertIsNone(self.window_of(run))

    def test_wait_on_two_runs_closes_both(self) -> None:
        first = self.start("unit-a", {"AGENTCTL_FAKE_SCENARIO": TRIVIAL_OPENCODE})
        second = self.start("unit-b", {"AGENTCTL_FAKE_SCENARIO": TRIVIAL_OPENCODE})
        code, out, err = self.wait_runs(str(first), str(second))
        self.assertEqual(code, 0, err)
        self.assertEqual(
            out, self.result_line(first, "ok", 0) + self.result_line(second, "ok", 0)
        )
        self.assertEqual(
            (self.window_of(first), self.window_of(second)), (None, None), err
        )
        self.assertEqual(err, "agentctl: closed 2 window(s); logs kept\n")

    def test_wait_leaves_the_window_of_a_run_it_was_not_given(self) -> None:
        waited = self.start("unit-a", {"AGENTCTL_FAKE_SCENARIO": TRIVIAL_OPENCODE})
        other = self.start("unit-b", {"AGENTCTL_FAKE_SCENARIO": TRIVIAL_OPENCODE})
        code, _, err = self.wait_runs(str(other), "--keep-window")
        self.assertEqual(code, 0, err)
        code, _, err = self.wait_runs(str(waited))
        self.assertEqual(code, 0, err)
        self.assertIsNone(self.window_of(waited))
        self.assertIsNotNone(
            self.window_of(other), "wait closed a finished run it was not given"
        )

    def test_wait_that_times_out_closes_no_window(self) -> None:
        done = self.start("unit-a", {"AGENTCTL_FAKE_SCENARIO": TRIVIAL_OPENCODE})
        running = self.start("unit-b", {"AGENTCTL_FAKE_SCENARIO": HANGING_OPENCODE})
        self.assertTrue(self.started(running), "the hanging run never started")
        code, _, err = self.wait_runs(str(done), "--keep-window")
        self.assertEqual(code, 0, err)
        code, out, err = self.wait_runs(str(done), str(running), "--timeout", "1")
        self.assertEqual(
            (code, out, err),
            (2, f"{done}  state=ok\n{running}  state=running\n", ""),
        )
        self.assertIsNotNone(
            self.window_of(running), "wait closed a running run's window on its timeout"
        )
        self.assertIsNotNone(
            self.window_of(done), "wait closed a finished run's window on its timeout"
        )
        with contextlib.redirect_stdout(io.StringIO()) as stopped:
            self.assertEqual(
                agentctl.main(["stop", str(running)]), 0, stopped.getvalue()
            )

    def test_wait_closes_a_failed_runs_window_and_exits_1(self) -> None:
        run = self.start(
            "unit-a",
            {"AGENTCTL_FAKE_SCENARIO": TRIVIAL_OPENCODE, "AGENTCTL_FAKE_EXIT": "1"},
        )
        code, out, err = self.wait_runs(str(run))
        self.assertEqual(code, 1, err)
        self.assertEqual(out, self.result_line(run, "failed", 1))
        self.assertIsNone(self.window_of(run), "wait left a failed run's window")

    def test_a_stale_listing_never_kills_a_window_of_a_new_server(self) -> None:
        first, second = (
            agentctl.create_run(
                self.request(unit=unit), FakeAdapter("ok"), sys.executable, self.runs
            )
            for unit in ("unit-a", "unit-b")
        )
        for spec in (first, second):
            agentctl.execute(
                spec.run_dir, FakeAdapter("ok"), lambda: os.environ, io.StringIO()
            )

        def server_with_window_of(spec: RunSpec) -> None:
            opened = agentctl.tmux(
                "new-session", "-d", "-s", self.session, "-n", spec.unit, "sleep", "60"
            )
            self.assertEqual(opened.returncode, 0, opened.stderr)
            agentctl.tmux(
                "set-option", "-w", "-t", f"={self.session}:{spec.unit}",
                agentctl.TMUX_RUN_OPTION, str(spec.run_dir),
            )  # fmt: skip

        server_with_window_of(first)
        stale = agentctl.windows(self.session)
        self.assertEqual([w.run_dir for w in stale], [first.run_dir])
        agentctl.tmux("kill-server")  # its last window closed: the server is gone
        server_with_window_of(second)  # same socket, a new server
        fresh = agentctl.windows(self.session)
        self.assertEqual(
            [w.window_id for w in fresh],
            [w.window_id for w in stale],
            "the new server's first window must reuse the stale id for this test",
        )
        out = io.StringIO()
        closed = agentctl.close_run_windows(
            self.session, stale, frozenset({first.run_dir}), False, out
        )
        self.assertEqual(closed, agentctl.ClosedWindows(0, 0), out.getvalue())
        self.assertEqual(
            out.getvalue(),
            f"{first.run_dir}: the window listed for it is no longer this run's (the "
            "tmux server was restarted, or the window was re-labelled or moved)\n",
        )
        self.assertEqual(
            [w.run_dir for w in agentctl.windows(self.session)],
            [second.run_dir],
            "a stale window id killed another run's window on a new server",
        )

    def open_labelled(self, name: str, label: str) -> None:
        """A window ``name`` in the test session whose run option is ``label``."""
        exists = agentctl.tmux("has-session", "-t", f"={self.session}").returncode == 0
        where = (
            ("new-window", "-d", "-t", f"={self.session}:")
            if exists
            else ("new-session", "-d", "-s", self.session)
        )
        opened = agentctl.tmux(*where, "-n", name, "sleep", "60")
        self.assertEqual(opened.returncode, 0, opened.stderr)
        agentctl.tmux(
            "set-option", "-w", "-t", f"={self.session}:{name}",
            agentctl.TMUX_RUN_OPTION, label,
        )  # fmt: skip

    def listed(self, label: str) -> agentctl.RunWindow:
        return next(w for w in agentctl.windows(self.session) if w.run_option == label)

    def finished(self, unit: str) -> Path:
        spec = agentctl.create_run(
            self.request(unit=unit), FakeAdapter("ok"), sys.executable, self.runs
        )
        agentctl.execute(
            spec.run_dir, FakeAdapter("ok"), lambda: os.environ, io.StringIO()
        )
        return spec.run_dir

    def close_listed(
        self, listing: Sequence[agentctl.RunWindow], run_dir: Path
    ) -> tuple[agentctl.ClosedWindows, str]:
        out = io.StringIO()
        closed = agentctl.close_run_windows(
            self.session, listing, frozenset({run_dir}), False, out
        )
        return closed, out.getvalue()

    ORACLE_BATCH = 40  # comparisons per tmux client call ("command too long" above)

    def oracle_answers(
        self, window: str, comparisons: Sequence[tuple[str, str]]
    ) -> list[tuple[str, bool]]:
        """For each (option value, condition): set the window's run option to the value
        (unset for an empty one), and return what tmux then holds and whether it finds
        the condition true, through the same `if-shell -F` the kill uses (printing
        instead of killing). Batched with `;` separators."""
        answers: list[tuple[str, bool]] = []
        for first in range(0, len(comparisons), self.ORACLE_BATCH):
            argv: list[str] = []
            for value, condition in comparisons[first : first + self.ORACLE_BATCH]:
                argv += (
                    ["set-option", "-w", "-t", window, agentctl.TMUX_RUN_OPTION,
                     tmux_argument(value)]
                    if value
                    else ["set-option", "-w", "-u", "-t", window,
                          agentctl.TMUX_RUN_OPTION]
                )  # fmt: skip
                argv += [";", "display-message", "-p", "-t", window,
                         f"#{{{agentctl.TMUX_RUN_OPTION}}}", ";"]  # fmt: skip
                argv += ["if-shell", "-F", "-t", window, condition,
                         "display-message -p TRUE", "display-message -p FALSE", ";"]  # fmt: skip
            done = agentctl.tmux(*argv[:-1])
            self.assertEqual(done.returncode, 0, done.stderr)
            lines = done.stdout.split("\n")[:-1]
            answers += [
                (lines[n], lines[n + 1] == "TRUE") for n in range(0, len(lines), 2)
            ]
        self.assertEqual(len(answers), len(comparisons), "tmux skipped a command")
        return answers

    def test_format_literal_compares_exactly_on_a_real_tmux_server(self) -> None:
        utf8 = mock.patch.dict(os.environ, {"LANG": "C.UTF-8"})
        utf8.start()
        self.addCleanup(utf8.stop)
        self.open_labelled("w", "seed")
        listed = self.listed("seed")
        draw = random.Random(ORACLE_SEED)
        comparisons: list[tuple[str, str]] = []
        expected: list[bool] = []
        for label in oracle_labels():
            condition = agentctl.still_listed(
                dataclasses.replace(listed, run_option=label)
            )
            comparisons.append((label, condition))
            expected.append(True)
            for other in oracle_neighbours(label, draw):
                comparisons.append((other, condition))
                expected.append(False)
        started = time.monotonic()
        answers = self.oracle_answers(listed.window_id, comparisons)
        elapsed = time.monotonic() - started
        wrong = [
            (value, held, matched)
            for (value, _), (held, matched), should_match in zip(
                comparisons, answers, expected, strict=True
            )
            if held != value or matched != should_match
        ]
        self.assertEqual(
            wrong[:5], [], f"{len(wrong)} of {len(comparisons)} comparisons wrong"
        )
        self.assertGreaterEqual(len(oracle_labels()), 1000 + len(ORACLE_HARD_LABELS))
        self.assertGreater(len(comparisons), 4000)
        self.assertLess(elapsed, 30, "the oracle took too long")

    def test_format_literal_compares_session_names_exactly(self) -> None:
        utf8 = mock.patch.dict(os.environ, {"LANG": "C.UTF-8"})
        utf8.start()
        self.addCleanup(utf8.stop)
        self.open_labelled("keep", "")  # the test session keeps the server alive
        draw = random.Random(ORACLE_SEED)
        names = [n for n in oracle_labels()[:45] if n]
        server = [
            agentctl.tmux("display-message", "-p", fmt).stdout.strip()
            for fmt in ("#{pid}", "#{start_time}")
        ]
        accepted = 0
        for number, name in enumerate(names):
            opened = agentctl.tmux(
                "new-session", "-d", "-s", tmux_argument(name), "-P", "-F",
                "#{session_id} #{window_id}", "sleep", "60",
            )  # fmt: skip
            if opened.returncode != 0:
                continue  # tmux refuses this name (an empty one, a duplicate)
            accepted += 1
            session_id, window_id = opened.stdout.split()
            actual = agentctl.tmux(
                "display-message", "-p", "-t", window_id, "#{session_name}"
            ).stdout.rstrip("\n")
            listed = agentctl.RunWindow(window_id, server[0], server[1], actual, "")
            condition = agentctl.still_listed(listed)
            with self.subTest(name=name, actual=actual):
                self.assertEqual(
                    agentctl.tmux(
                        "if-shell", "-F", "-t", window_id, condition,
                        "display-message -p TRUE", "display-message -p FALSE",
                    ).stdout.strip(),
                    "TRUE",
                )  # fmt: skip
                for other in oracle_neighbours(actual, draw)[:3]:
                    renamed = agentctl.tmux(
                        "rename-session", "-t", session_id, tmux_argument(other)
                    )
                    now = agentctl.tmux(
                        "display-message", "-p", "-t", window_id, "#{session_name}"
                    ).stdout.rstrip("\n")
                    if renamed.returncode != 0 or now == actual:
                        continue
                    self.assertEqual(
                        agentctl.tmux(
                            "if-shell", "-F", "-t", window_id, condition,
                            "display-message -p TRUE", "display-message -p FALSE",
                        ).stdout.strip(),
                        "FALSE",
                        f"session renamed to {now!r}",
                    )  # fmt: skip
            agentctl.tmux("kill-session", "-t", session_id)
        self.assertGreater(accepted, 30, "tmux accepted too few generated names")

    def test_a_window_without_a_run_option_is_never_listed(self) -> None:
        self.open_labelled("keep", "")
        agentctl.tmux(
            "new-window", "-d", "-t", f"={self.session}:", "-n", "unset", "sleep", "60"
        )
        self.assertEqual(agentctl.windows(self.session), [])

    def test_kill_matches_run_paths_holding_format_characters(self) -> None:
        self.open_labelled("keep", "")  # keeps the session while the others go
        labels = ("/r/a b", "/r/a,b", "/r/a}b", "/r/a#b", "/r/a#{pid}", "/r/x, y}#z")
        for n, label in enumerate(labels):
            self.open_labelled(f"w{n}", label)
        for label in labels:
            with self.subTest(label=label):
                killed = agentctl.kill_window(self.listed(label))
                self.assertEqual((killed.returncode, killed.stdout), (0, ""))
                self.assertNotIn(
                    label, [w.run_option for w in agentctl.windows(self.session)]
                )

    def test_relabelling_to_a_prefix_ending_before_a_brace_is_no_match(self) -> None:
        self.open_labelled("w", "/r/a}b")
        listed = self.listed("/r/a}b")
        agentctl.tmux(
            "set-option", "-w", "-t", listed.window_id, agentctl.TMUX_RUN_OPTION, "/r/a"
        )
        killed = agentctl.kill_window(listed)
        self.assertEqual(killed.stdout.strip(), agentctl.WINDOW_CHANGED_MARKER)
        self.assertEqual(
            [w.run_option for w in agentctl.windows(self.session)], ["/r/a"]
        )

    def test_a_window_relabelled_after_listing_is_not_killed(self) -> None:
        run = self.finished("unit-a")
        self.open_labelled("w", str(run))
        listing = agentctl.windows(self.session)
        agentctl.tmux(
            "set-option", "-w", "-t", f"={self.session}:w",
            agentctl.TMUX_RUN_OPTION, str(self.base / "another-run"),
        )  # fmt: skip
        closed, said = self.close_listed(listing, run)
        self.assertEqual(closed, agentctl.ClosedWindows(0, 0), said)
        self.assertIn("the window listed for it is no longer this run's", said)
        self.assertEqual(
            [w.run_option for w in agentctl.windows(self.session)],
            [str(self.base / "another-run")],
            "a window re-labelled for another run was killed",
        )

    def test_a_window_moved_to_another_session_after_listing_is_not_killed(
        self,
    ) -> None:
        run = self.finished("unit-a")
        self.open_labelled("w", str(run))
        listing = agentctl.windows(self.session)
        other = f"{self.session}-other"
        opened = agentctl.tmux("new-session", "-d", "-s", other, "sleep", "60")
        self.assertEqual(opened.returncode, 0, opened.stderr)
        agentctl.tmux("new-window", "-d", "-t", f"={self.session}:", "sleep", "60")
        moved = agentctl.tmux(
            "move-window", "-s", listing[0].window_id, "-t", f"={other}:"
        )
        self.assertEqual(moved.returncode, 0, moved.stderr)
        closed, said = self.close_listed(listing, run)
        self.assertEqual(closed, agentctl.ClosedWindows(0, 0), said)
        self.assertIn("the window listed for it is no longer this run's", said)
        self.assertEqual(
            [w.run_dir for w in agentctl.windows(other)],
            [run],
            "a window moved to another session was killed",
        )

    def test_an_unchanged_listed_window_is_killed(self) -> None:
        run = self.finished("unit-a")
        self.open_labelled("keep", "")
        self.open_labelled("w", str(run))
        closed, said = self.close_listed(agentctl.windows(self.session), run)
        self.assertEqual((closed, said), (agentctl.ClosedWindows(1, 0), ""))
        self.assertEqual(agentctl.windows(self.session), [])

    def test_secrets_never_reach_the_tmux_server_environment(self) -> None:
        self.assertNotEqual(
            agentctl.tmux("has-session").returncode, 0, "test server must start fresh"
        )
        adapter = agentctl.ADAPTERS["opencode"]
        spec = agentctl.create_run(
            self.request("opencode", model="opencode/test"),
            adapter,
            str(stand_in_opencode(self.base / "bin")),
            self.runs,
        )
        handed = {
            **os.environ,
            "AGENTCTL_FAKE_SCENARIO": f"replay:{FIXTURES / 'opencode' / 'trivial.jsonl'}",
        }
        self.fake_settings(handed)
        agentctl.launch_window(spec, self.session, handed)
        server_env = agentctl.tmux("show-environment", "-g")
        self.assertEqual(server_env.returncode, 0, server_env.stderr)
        self.assertNotIn(
            "CALLER-ONLY-SECRET-42",
            server_env.stdout,
            "a caller-only secret leaked into the tmux server's global environment",
        )
        self.assertNotIn("AGENTCTL_FAKE_SCENARIO", server_env.stdout)
        with contextlib.redirect_stdout(io.StringIO()):  # never race the cleanup
            agentctl.main(["wait", str(spec.run_dir), "--keep-window"])

    def test_close_keeps_the_window_of_a_harness_whose_supervisor_died(self) -> None:
        spec = agentctl.create_run(
            self.request(), FakeAdapter("ok"), sys.executable, self.runs
        )
        harness = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(kill_if_running, harness)
        agentctl.write_pid(spec.run_dir / agentctl.PID_FILE, harness.pid)
        (spec.run_dir / agentctl.EXEC_PID_FILE).write_text(
            "999999 1\n"
        )  # supervisor gone
        opened = agentctl.tmux(
            "new-session", "-d", "-s", self.session, "-n", "stranded", "sleep", "60"
        )
        self.assertEqual(opened.returncode, 0, opened.stderr)
        agentctl.tmux(
            "set-option", "-w", "-t", f"={self.session}:stranded",
            agentctl.TMUX_RUN_OPTION, str(spec.run_dir),
        )  # fmt: skip
        self.assertEqual(agentctl.current_state(spec.run_dir), "died")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            agentctl.main(["close", "--finished"])
        self.assertIn(
            spec.run_dir,
            [w.run_dir for w in agentctl.windows(self.session)],
            "close --finished removed the window of a harness that is still running",
        )
        self.assertIn("agentctl stop", out.getvalue())
        harness.kill()
        harness.wait(timeout=5)
        with contextlib.redirect_stdout(io.StringIO()):
            agentctl.main(["close", "--finished"])
        self.assertNotIn(
            spec.run_dir, [w.run_dir for w in agentctl.windows(self.session)]
        )

    def test_window_survives_exit_and_close_finished_removes_it(self) -> None:
        adapter = agentctl.ADAPTERS["opencode"]
        spec = agentctl.create_run(
            self.request("opencode", model="opencode/test"),
            adapter,
            str(stand_in_opencode(self.base / "bin")),
            self.runs,
        )
        # The scenario travels through the workspace settings file, never the tmux server
        # environment.
        handed = {
            **os.environ,
            "AGENTCTL_FAKE_SCENARIO": f"replay:{FIXTURES / 'opencode' / 'trivial.jsonl'}",
        }
        self.fake_settings(handed)
        agentctl.launch_window(spec, self.session, handed)
        self.assertFalse(
            (spec.run_dir / agentctl.ENV_FIFO).exists(), "env FIFO must be removed"
        )
        deadline = time.monotonic() + 30
        while (
            not (spec.run_dir / agentctl.EXIT_FILE).exists()
            and time.monotonic() < deadline
        ):
            time.sleep(0.2)
        self.assertTrue(
            (spec.run_dir / agentctl.EXIT_FILE).exists(), "run in tmux never finished"
        )
        self.assertEqual(self.result(spec.run_dir)["state"], "ok")
        self.assertEqual((spec.run_dir / agentctl.FINAL_FILE).read_text(), "pong")
        windows = {w.run_dir: w.window_id for w in agentctl.windows(self.session)}
        self.assertIn(
            spec.run_dir, windows, "window must survive the run (remain-on-exit)"
        )
        dead = agentctl.tmux(
            "display-message", "-p", "-t", windows[spec.run_dir], "#{pane_dead}"
        )
        self.assertEqual(dead.stdout.strip(), "1", "pane should be dead but kept")
        with contextlib.redirect_stdout(io.StringIO()):
            agentctl.main(["close", "--finished"])
        self.assertNotIn(
            spec.run_dir,
            [w.run_dir for w in agentctl.windows(self.session)],
            "close --finished must remove the finished run's window",
        )
        self.assertTrue(
            (spec.run_dir / agentctl.EVENTS_FILE).exists(), "close must keep logs"
        )


class OpenCodeVerifyAndVetoTest(Sandbox):
    """OpenCode model/variant verification, no-variant handling, and resume veto."""

    def test_parse_opencode_models_verbose_skips_banners_and_parses_entries(self) -> None:
        raw = (
            "Fetching models...\n"
            "opencode/deepseek-v4.1-flash-free\n"
            + json.dumps({"id": "deepseek-v4.1-flash-free", "variants": {"low": {}, "high": {}}})
            + "\n"
            "opencode/nemotron-3.5-lightning-free\n"
            + json.dumps({"id": "nemotron-3.5-lightning-free", "variants": {}})
            + "\n"
        )
        catalog = agentctl.parse_opencode_models_verbose(raw)
        self.assertEqual(
            sorted(catalog),
            ["opencode/deepseek-v4.1-flash-free", "opencode/nemotron-3.5-lightning-free"],
        )

    def test_opencode_model_refusal_checks_model_and_variants(self) -> None:
        catalog: dict[str, dict[str, agentctl.Json]] = {
            "opencode/ds": {"variants": {"low": {}, "high": {}, "max": {}}},
            "opencode/nv": {"variants": {}},
            "opencode/hy4": {"variants": {"none": {}, "high": {}}},
        }
        self.assertIsNone(agentctl.opencode_model_refusal("opencode/ds", "high", catalog))
        self.assertIn(
            "offers effort low, high, max, not 'medium'",
            agentctl.opencode_model_refusal("opencode/ds", "medium", catalog) or "",
        )
        self.assertIn(
            "does not list 'opencode/missing'",
            agentctl.opencode_model_refusal("opencode/missing", "low", catalog) or "",
        )
        self.assertIsNone(agentctl.opencode_model_refusal("opencode/nv", "none", catalog))
        self.assertIn(
            "defines no variants; pass --effort none",
            agentctl.opencode_model_refusal("opencode/nv", "low", catalog) or "",
        )
        self.assertIsNone(agentctl.opencode_model_refusal("opencode/hy4", "none", catalog))

    def test_preflight_requires_provider_slash_model(self) -> None:
        for bad in ("muse-spark", "/model", "provider/"):
            with self.subTest(model=bad):
                with self.assertRaisesRegex(agentctl.AgentctlError, "provider/model"):
                    agentctl.ADAPTERS["opencode"].preflight(
                        self.request("opencode", model=bad), "/bin/true"
                    )

    def test_verify_run_no_variant_omits_variant_flag_while_explicit_none_keeps_it(self) -> None:
        binary = str(stand_in_opencode(self.base / "bin"))
        models_out = (
            "opencode/nv\n"
            + json.dumps({"id": "nv", "variants": {}})
            + "\n"
            + "opencode/hy4\n"
            + json.dumps({"id": "hy4", "variants": {"none": {}, "high": {}}})
            + "\n"
        )
        self.fake_settings({"AGENTCTL_FAKE_MODELS_OUT": models_out})
        adapter = agentctl.ADAPTERS["opencode"]
        with self.assertRaisesRegex(agentctl.AgentctlError, "defines no variants"):
            agentctl.create_run(
                self.request("opencode", model="opencode/nv", effort="low"),
                adapter,
                binary,
                self.runs,
            )
        self.assertEqual(list(self.runs.glob("unit-a-*")), [])

        nv_spec = agentctl.create_run(
            self.request("opencode", model="opencode/nv", effort="none"),
            adapter,
            binary,
            self.runs,
        )
        nv_argv = json.loads((nv_spec.run_dir / agentctl.SPEC_FILE).read_text())["argv"]
        self.assertNotIn("--variant", nv_argv)

        hy4_spec = agentctl.create_run(
            self.request("opencode", model="opencode/hy4", effort="none", unit="unit-b"),
            adapter,
            binary,
            self.runs,
        )
        hy4_argv = json.loads((hy4_spec.run_dir / agentctl.SPEC_FILE).read_text())["argv"]
        self.assertIn(("--variant", "none"), argv_pairs(hy4_argv))

    def test_verify_run_nonzero_exit_and_timeout_raise_agentctl_error(self) -> None:
        binary = str(stand_in_opencode(self.base / "bin"))
        adapter = agentctl.ADAPTERS["opencode"]
        self.fake_settings({"AGENTCTL_FAKE_MODELS_EXIT": "1", "AGENTCTL_FAKE_MODELS_STDERR": "bad auth\n"})
        with self.assertRaisesRegex(agentctl.AgentctlError, "exited 1"):
            agentctl.create_run(
                self.request("opencode", model="opencode/test"), adapter, binary, self.runs
            )
        self.assertEqual(list(self.runs.glob("unit-a-*")), [])
        with mock.patch.object(
            subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(cmd=["opencode"], timeout=60),
        ):
            with self.assertRaisesRegex(agentctl.AgentctlError, "failed in the leaf environment"):
                agentctl.create_run(
                    self.request("opencode", model="opencode/test"), adapter, binary, self.runs
                )

    def test_resume_mismatch_veto_and_outcome(self) -> None:
        adapter = agentctl.ADAPTERS["opencode"]
        spec = make_spec("opencode", "read-only", Path("/runs/r1"), resume="ses_expected")
        self.assertIsNone(adapter.veto(spec, [], {"type": "step_start", "sessionID": "ses_expected"}))
        self.assertIn(
            "asked to resume session ses_expected",
            adapter.veto(spec, [], {"type": "step_start", "sessionID": "ses_other"}) or "",
        )
        events = [
            Event("session", session_id="ses_other"),
            Event("message", text="pong"),
            Event("done", text="stop"),
        ]
        self.assertEqual(adapter.outcome(spec, events, 0), "failed")


class OpenCodeExportIdentityTest(Sandbox):
    """Runtime model/variant observation from `opencode export` scoped to current turn."""

    def test_export_identity_filters_strictly_by_current_run_message_ids(self) -> None:
        payload: agentctl.Json = {
            "info": {"id": "ses_1"},
            "messages": [
                {
                    "info": {
                        "id": "msg_turn1",
                        "role": "assistant",
                        "providerID": "opencode",
                        "modelID": "deepseek-v4.1-flash-free",
                        "variant": "low",
                    }
                },
                {
                    "info": {
                        "id": "msg_turn2",
                        "role": "assistant",
                        "providerID": "opencode",
                        "modelID": "deepseek-v4.1-flash-free",
                        "variant": "high",
                    }
                },
            ],
        }
        identity = agentctl.opencode_export_identity("ses_1", {"msg_turn2"}, payload)
        self.assertEqual(identity.model, "opencode/deepseek-v4.1-flash-free")
        self.assertEqual(identity.effort, "high")
        self.assertEqual(
            identity.model_source,
            "opencode-export:ses_1:assistant[msg_turn2].providerID/modelID",
        )
        self.assertEqual(
            identity.effort_source,
            "opencode-export:ses_1:assistant[msg_turn2].variant",
        )
        conflicting = agentctl.opencode_export_identity(
            "ses_1", {"msg_turn1", "msg_turn2"}, payload
        )
        self.assertEqual(conflicting.model, "opencode/deepseek-v4.1-flash-free")
        self.assertIsNone(conflicting.effort)
        self.assertEqual(agentctl.opencode_export_identity("ses_1", set(), payload), agentctl.ObservedIdentity())

    def test_execute_records_exported_opencode_identity_and_strips_banner(self) -> None:
        binary = str(stand_in_opencode(self.base / "bin"))
        adapter = agentctl.ADAPTERS["opencode"]
        spec = agentctl.create_run(
            self.request("opencode", model="opencode/test", effort="low"),
            adapter,
            binary,
            self.runs,
        )
        trivial_lines = (FIXTURES / "opencode" / "trivial.jsonl").read_text().splitlines()
        msg_id = json.loads(trivial_lines[0])["part"]["messageID"]
        ses_id = json.loads(trivial_lines[0])["sessionID"]
        export_doc = {
            "info": {"id": ses_id},
            "messages": [
                {
                    "info": {
                        "id": msg_id,
                        "role": "assistant",
                        "providerID": "opencode",
                        "modelID": "muse-spark-1.3-contributor-free",
                        "variant": "low",
                    }
                }
            ],
        }
        self.fake_settings(
            {
                "AGENTCTL_FAKE_SCENARIO": f"replay:{FIXTURES / 'opencode' / 'trivial.jsonl'}",
                "AGENTCTL_FAKE_EXPORT": f"Exporting session: {ses_id}\n" + json.dumps(export_doc),
            }
        )
        result = agentctl.execute(spec.run_dir, adapter, lambda: os.environ, io.StringIO())
        self.assertEqual(result.state, "ok")
        receipt = self.result(spec.run_dir)
        self.assertEqual(receipt["observed_model"], "opencode/muse-spark-1.3-contributor-free")
        self.assertEqual(receipt["observed_effort"], "low")
        self.assertIn(f"assistant[{msg_id}].providerID/modelID", str(receipt["observed_model_source"]))
        self.assertIn(f"assistant[{msg_id}].variant", str(receipt["observed_effort_source"]))

    def test_export_failure_never_fails_completed_run(self) -> None:
        binary = str(stand_in_opencode(self.base / "bin"))
        adapter = agentctl.ADAPTERS["opencode"]
        spec = agentctl.create_run(
            self.request("opencode", model="opencode/test"), adapter, binary, self.runs
        )
        self.fake_settings(
            {
                "AGENTCTL_FAKE_SCENARIO": f"replay:{FIXTURES / 'opencode' / 'trivial.jsonl'}",
                "AGENTCTL_FAKE_EXPORT_EXIT": "1",
            }
        )
        result = agentctl.execute(spec.run_dir, adapter, lambda: os.environ, io.StringIO())
        self.assertEqual(result.state, "ok")
        receipt = self.result(spec.run_dir)
        self.assertIsNone(receipt["observed_model"])
        self.assertIsNone(receipt["observed_effort"])


class RoutesConfigTest(Sandbox):
    """Optional user-configured routes in ~/.config/agentctl/routes.json / $AGENTCTL_ROUTES_FILE."""

    def test_custom_opencode_routes_and_explicit_fallback(self) -> None:
        routes_path = Path(os.environ["XDG_CONFIG_HOME"]) / "agentctl" / "routes.json"
        routes_path.parent.mkdir(parents=True)
        routes_path.write_text(
            json.dumps(
                {
                    "opencode": {
                        "smoke": {"model": "opencode/test", "effort": "low"},
                        "review": {
                            "model": "opencode/test",
                            "effort": "high",
                            "step_up": {"model": "openrouter/test", "effort": "xhigh"},
                        },
                    }
                }
            )
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = agentctl.main(["routes", "--harness", "opencode", "--json"])
        self.assertEqual(code, 0)
        rows = {row["task"]: row for row in json.loads(out.getvalue())}
        self.assertEqual(list(rows), ["smoke", "review"])
        self.assertEqual(rows["review"]["step_up_model"], "openrouter/test")
        self.assertEqual(rows["review"]["step_up_effort"], "xhigh")

        routed = agentctl.route_setting("opencode", "review", None, None, True)
        self.assertEqual(str(routed.setting), "openrouter/test/xhigh")
        self.assertTrue(routed.step_up)

        explicit = agentctl.route_setting("opencode", None, "opencode/test", "medium", False)
        self.assertEqual(str(explicit.setting), "opencode/test/medium")
        self.assertIsNone(explicit.task)

    def test_start_opencode_with_custom_task_route(self) -> None:
        routes_file = self.base / "custom-routes.json"
        routes_file.write_text(
            json.dumps(
                {"opencode": {"smoke": {"model": "opencode/test", "effort": "low"}}}
            )
        )
        bin_dir = stand_in_opencode(self.base / "bin").parent
        self.fake_settings(
            {"AGENTCTL_FAKE_SCENARIO": f"replay:{FIXTURES / 'opencode' / 'trivial.jsonl'}"}
        )
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.dict(
                os.environ,
                {
                    "AGENTCTL_ROUTES_FILE": str(routes_file),
                    "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                },
            ),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = agentctl.main(
                [
                    "start", "--harness", "opencode", "--task", "smoke", "--mode", "read-only",
                    "--unit", "oc-routed", "--cwd", str(self.work), "--prompt", "p", "--foreground",
                ]
            )
        self.assertEqual(code, 0, err.getvalue())
        run_dir = Path(out.getvalue().splitlines()[0])
        self.assertEqual(self.result(run_dir)["task"], "smoke")
        self.assertIn("agentctl: task smoke -> opencode:opencode/test/low", err.getvalue())

    def test_invalid_routes_config_or_missing_env_path_fails_loudly(self) -> None:
        with mock.patch.dict(os.environ, {"AGENTCTL_ROUTES_FILE": str(self.base / "missing.json")}):
            with self.assertRaisesRegex(agentctl.AgentctlError, "does not exist"):
                agentctl.load_task_routes()
        bad_cases: list[tuple[str, str]] = [
            ("{not json", "cannot read routes file"),
            ('{"unknown_harness": {}}', "unknown harness"),
            ('{"opencode": {"bogus_task": {"model": "opencode/a", "effort": "low"}}}', "unknown task"),
            ('{"opencode": {"smoke": {"model": "opencode/a", "effort": "turbo"}}}', "must be one of"),
            ('{"opencode": {"smoke": {"model": "", "effort": "low"}}}', "non-empty string"),
            ('{"opencode": {"smoke": {"model": "opencode/a", "effort": "low", "extra": 1}}}', "unexpected key"),
        ]
        bad_path = self.base / "bad-routes.json"
        for text, pattern in bad_cases:
            bad_path.write_text(text)
            with self.subTest(pattern=pattern), mock.patch.dict(os.environ, {"AGENTCTL_ROUTES_FILE": str(bad_path)}):
                with self.assertRaisesRegex(agentctl.AgentctlError, pattern):
                    agentctl.load_task_routes()


class PortableConfigAndInitTest(Sandbox):
    """Portable XDG defaults, opt-in hook config, and `agentctl init`."""

    def test_runs_dir_and_tmux_session_precedence_and_defaults(self) -> None:
        fresh_home = self.base / "fresh-home"
        fresh_state = self.base / "fresh-state"
        cfg_file = self.base / "cfg.json"
        cfg_file.write_text(
            json.dumps(
                {
                    "runs_dir": str(self.base / "cfg-runs"),
                    "tmux_session": "cfg-session",
                }
            )
        )
        base_env = {
            k: v
            for k, v in os.environ.items()
            if k
            not in (
                "AGENTCTL_RUNS_DIR",
                "AGENTCTL_TMUX_SESSION",
                "AGENTCTL_CONFIG_FILE",
                "XDG_CONFIG_HOME",
                "XDG_STATE_HOME",
            )
        }
        with mock.patch.dict(
            os.environ,
            {**base_env, "HOME": str(fresh_home), "XDG_CONFIG_HOME": str(self.base / "empty-cfg")},
            clear=True,
        ):
            self.assertEqual(
                agentctl.runs_dir(),
                (fresh_home / ".local" / "state" / "agentctl" / "runs").resolve(),
            )
            self.assertEqual(agentctl.tmux_session(), "agents")

        with mock.patch.dict(
            os.environ,
            {
                **base_env,
                "HOME": str(fresh_home),
                "XDG_CONFIG_HOME": str(self.base / "empty-cfg"),
                "XDG_STATE_HOME": str(fresh_state),
            },
            clear=True,
        ):
            self.assertEqual(
                agentctl.runs_dir(),
                (fresh_state / "agentctl" / "runs").resolve(),
            )

        with mock.patch.dict(
            os.environ,
            {**base_env, "HOME": str(fresh_home), "AGENTCTL_CONFIG_FILE": str(cfg_file)},
            clear=True,
        ):
            self.assertEqual(agentctl.runs_dir(), (self.base / "cfg-runs").resolve())
            self.assertEqual(agentctl.tmux_session(), "cfg-session")

        with mock.patch.dict(
            os.environ,
            {
                **base_env,
                "HOME": str(fresh_home),
                "AGENTCTL_CONFIG_FILE": str(cfg_file),
                "AGENTCTL_RUNS_DIR": str(self.base / "env-runs"),
                "AGENTCTL_TMUX_SESSION": "env-session",
            },
            clear=True,
        ):
            self.assertEqual(agentctl.runs_dir(), (self.base / "env-runs").resolve())
            self.assertEqual(agentctl.tmux_session(), "env-session")

    def test_claude_tmp_roots_order(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"AGENTCTL_SHORT_TMP_ROOT": "/custom/short", "XDG_RUNTIME_DIR": "/run/user/1000"},
        ):
            self.assertEqual(
                agentctl.claude_tmp_roots(),
                (Path("/custom/short"), Path("/run/user/1000"), Path("/var/tmp")),
            )

    def test_config_json_validation_fails_closed(self) -> None:
        with mock.patch.dict(
            os.environ, {"AGENTCTL_CONFIG_FILE": str(self.base / "missing.json")}
        ):
            with self.assertRaisesRegex(agentctl.AgentctlError, "does not exist"):
                agentctl.load_config()
        cfg = self.base / "bad-config.json"
        cases = (
            ("{bad json", "cannot read config file"),
            ("[]", "must be a JSON object"),
            ('{"unknown_key": 1}', "unsupported key"),
            ('{"runs_dir": ""}', "non-empty string"),
            ('{"claude_hooks": {"bad": 1}}', "unsupported key"),
            ('{"claude_hooks": {"required": {}}}', "at least one hook script"),
            (
                '{"claude_hooks": {"required": {"PreToolUse": ["a.py"]}, "optional": {"PreToolUse": ["a.py"]}}}',
                "both required and optional",
            ),
            ('{"agy_hooks": {"bad": 1}}', "unsupported key"),
            ('{"agy_hooks": {"required": []}}', "at least one hook entry"),
            (
                '{"agy_hooks": {"required": ["g"], "optional": ["g"]}}',
                "both required and optional",
            ),
        )
        for text, pattern in cases:
            cfg.write_text(text)
            with (
                self.subTest(pattern=pattern),
                mock.patch.dict(os.environ, {"AGENTCTL_CONFIG_FILE": str(cfg)}),
                self.assertRaisesRegex(agentctl.AgentctlError, pattern),
            ):
                agentctl.load_config()

    def test_portable_claude_and_agy_work_without_config_or_owner_hooks(self) -> None:
        bare_home = self.base / "bare-home"
        bare_home.mkdir()
        with mock.patch.dict(
            os.environ,
            {
                "HOME": str(bare_home),
                "XDG_CONFIG_HOME": str(bare_home / ".config"),
            },
        ):
            claude_dir = self.base / "claude-run"
            claude_dir.mkdir()
            claude_spec = make_spec("claude", "read-only", claude_dir, cwd=self.work)
            agentctl.ADAPTERS["claude"].prepare(claude_spec)
            settings = json.loads((claude_dir / "claude-settings.json").read_text())
            self.assertEqual(settings["hooks"], {})
            # No hooks configured -> tool calls & init require 0 hook events while enforcing leaf mode.
            init_ok = {
                "type": "system",
                "subtype": "init",
                "tools": sorted(agentctl.CLAUDE_READ_ONLY_TOOLS),
                "permissionMode": agentctl.CLAUDE_PERMISSION_MODE,
                "mcp_servers": [],
                "session_id": claude_spec.run_uuid,
                "skills": [],
                "slash_commands": [],
                "plugins": [{"name": "p", "path": "builtin"}],
            }
            self.assertIsNone(agentctl.ADAPTERS["claude"].veto(claude_spec, [], init_ok))
            self.assertIsNone(
                agentctl.ADAPTERS["claude"].veto(claude_spec, [], {"type": "user"})
            )

            self.assertEqual(agentctl.AgyAdapter.leaf_hooks(), "{}\n")
            agy_dir = self.runs / "agy-run"
            agy_dir.mkdir(parents=True)
            agy_spec = make_spec("agy", "read-only", agy_dir, cwd=self.work)
            agy_spec.prompt_path.write_text("hi\n")
            agentctl.ADAPTERS["agy"].prepare(agy_spec)
            agy_home = agentctl.AgyAdapter.leaf_home(agy_spec)
            self.assertEqual(agentctl.agy_home_problems(agy_home, "{}\n"), [])

    def test_init_codex_profile_disables_mcps_and_non_safety_hooks(self) -> None:
        codex_home = self.base / "codex-home"
        codex_home.mkdir()
        (codex_home / "config.toml").write_text(
            "[mcp_servers.alpha_srv]\ncommand = 'echo'\n[mcp_servers.zeta_srv]\ncommand = 'echo'\n"
        )
        hooks_data = {
            "hooks": {
                "SessionStart": [{"hooks": [{"command": "python3 /s.py"}]}],
                "PreToolUse": [{"hooks": [{"command": "python3 /pre.py"}]}],
                "PostToolUse": [{"hooks": [{"command": "python3 /post.py"}]}],
                "UserPromptSubmit": [{"hooks": [{"command": "python3 /ups.py"}]}],
            }
        }
        (codex_home / "hooks.json").write_text(json.dumps(hooks_data))
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = agentctl.main(["init", "--codex-profile", "--dry-run"])
            self.assertEqual(code, 0)
            self.assertFalse((codex_home / "leaf.config.toml").exists())

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = agentctl.main(["init", "--codex-profile"])
            self.assertEqual(code, 0)
            profile_path = codex_home / "leaf.config.toml"
            self.assertTrue(profile_path.is_file())
            parsed = tomllib.loads(profile_path.read_text())
            self.assertIs(parsed["mcp_servers"]["alpha_srv"]["enabled"], False)
            self.assertIs(parsed["mcp_servers"]["zeta_srv"]["enabled"], False)
            agentctl.check_hook_states(
                parsed, profile_path, codex_home / "hooks.json"
            )
            states = parsed["hooks"]["state"]
            self.assertIn(f"{codex_home / 'hooks.json'}:session_start:0:0", states)
            self.assertIn(f"{codex_home / 'hooks.json'}:post_tool_use:0:0", states)
            self.assertNotIn(f"{codex_home / 'hooks.json'}:pre_tool_use:0:0", states)
            self.assertNotIn(f"{codex_home / 'hooks.json'}:user_prompt_submit:0:0", states)

            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(agentctl.main(["init", "--codex-profile"]), 2)
            self.assertIn("already exists", err.getvalue())
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(agentctl.main(["init", "--codex-profile", "--force"]), 0)

    def test_init_install_skill_copy_symlink_all_dry_run_and_force(self) -> None:
        home = self.base / "skill-home"
        codex_home = home / ".codex"
        xdg_cfg = home / ".config"
        home.mkdir()
        with mock.patch.dict(
            os.environ,
            {
                "HOME": str(home),
                "CODEX_HOME": str(codex_home),
                "XDG_CONFIG_HOME": str(xdg_cfg),
            },
        ):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(
                    agentctl.main(["init", "--install-skill", "all", "--dry-run"]), 0
                )
            self.assertFalse((home / ".claude" / "skills").exists())
            self.assertFalse((home / ".agents" / "skills").exists())

            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(agentctl.main(["init", "--install-skill", "all"]), 0)
            expected_dirs = (
                home / ".claude" / "skills" / "cross-harness-agents",
                codex_home / "skills" / "cross-harness-agents",
                xdg_cfg / "opencode" / "skills" / "cross-harness-agents",
                home / ".grok" / "skills" / "cross-harness-agents",
                home / ".gemini" / "antigravity-cli" / "skills" / "cross-harness-agents",
            )
            for target in expected_dirs:
                for rel in agentctl.SKILL_INSTALL_FILES:
                    self.assertTrue((target / rel).is_file(), f"missing {target / rel}")
                self.assertTrue(os.access(target / "scripts" / "agentctl", os.X_OK))
            # `all` does not also populate ~/.agents/skills unless requested explicitly.
            self.assertFalse((home / ".agents" / "skills" / "cross-harness-agents").exists())

            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(agentctl.main(["init", "--install-skill", "agents"]), 0)
            agents_dest = home / ".agents" / "skills" / "cross-harness-agents"
            self.assertTrue((agents_dest / "SKILL.md").is_file())

            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(agentctl.main(["init", "--install-skill", "claude"]), 2)
            self.assertIn("already exists", err.getvalue())
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(
                    agentctl.main(
                        ["init", "--install-skill", "claude", "--symlink", "--force"]
                    ),
                    0,
                )
            linked = home / ".claude" / "skills" / "cross-harness-agents"
            self.assertTrue(linked.is_symlink())
            self.assertEqual(linked.resolve(), SRC_DIR.parent.resolve())


if __name__ == "__main__":
    unittest.main()
