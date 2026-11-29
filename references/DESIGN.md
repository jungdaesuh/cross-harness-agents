# agentctl — design (Tier 2: new module)

## Interface comment (the contract)
`agentctl` runs one headless coding-agent CLI (Codex, Grok, OpenCode) as a leaf
worker in a detached window of tmux session `agents`, shows its live event
stream there for a human, and records the raw stream, final message, usage and
exit state in one run directory. Callers choose harness, model, effort, mode
and prompt; the harness adapter owns every CLI-specific flag and format.

## Design it twice
- A. One bash+jq script per harness (the demo). Rejected: tmux, run-directory,
  lifecycle and rendering logic copied per harness (change amplification); jq
  renderers untestable; no shared status/wait/stop.
- B. One Python module, stdlib only: a core that owns the run lifecycle, tmux,
  rendering and status, plus one adapter per harness that owns only that CLI's
  knowledge (argv, event format, final-message extraction). Chosen.
- Information-hiding test: a new Grok flag or event field changes only the Grok
  adapter; a new tmux behavior changes only the core.

## Files (repository and installed skill layout)
- `src/agentctl/cli.py` — the core module (core + adapters + CLI, stdlib only).
- `scripts/agentctl` — executable wrapper running `src/agentctl/cli.py` in checkout or installed `agentctl` binary / `python3 -m agentctl.cli`.
- `tests/test_agentctl.py` — unittest suite, stdlib only, importing `agentctl.cli` cleanly via `PYTHONPATH=src`.
- `tests/fixtures/<harness>/` — captured and scrubbed stream fixtures for parser and veto replay.
- `references/adapters.md` — per-harness verified facts, confinement behavior, and routing notes.
- `SKILL.md` — when to use, commands, brief contract, reporting.

## Configuration (infrastructure and optional opt-in safety hooks)
- `AGENTCTL_RUNS_DIR` default `$XDG_STATE_HOME/agentctl/runs` (fallback `~/.local/state/agentctl/runs`, or `runs_dir` in `~/.config/agentctl/config.json`).
- `AGENTCTL_TMUX_SESSION` default `agents` (or `tmux_session` in `config.json`).
- `AGENTCTL_ROUTES_FILE` optional JSON route overrides (default `~/.config/agentctl/routes.json`) for adding user-configured `--task` routes on OpenCode or Grok or overriding built-in defaults.
- `AGENTCTL_CONFIG_FILE` optional JSON config (default `~/.config/agentctl/config.json`) for `runs_dir`, `tmux_session`, and optional opt-in host safety hooks (`claude_hooks`, `agy_hooks`). When configured, hooks are copied and checked fail-closed; when unset, Claude and Antigravity leaves run with their native sandboxes and deny rules without requiring personal host hook scripts.
Core timing/lifecycle behavior knobs (stall threshold, poll interval, grace period) remain fixed constants in the core.

## Commands
- `start --harness H --model M --effort E --mode {read-only,write} --unit NAME
  (--prompt-file F | --prompt TEXT) [--cwd DIR] [--schema FILE] [--timeout S]
  [--foreground]` → validates, creates `<runs>/<unit>-<UTCstamp>/`, writes
  `spec.json` (inputs, adapter-built argv, agentctl version) and `prompt.txt`,
  ensures the tmux session exists, opens window `<unit>` running `_exec <run dir>`
  with `remain-on-exit on` (scrollback survives), prints the run dir, exits 0.
  `--foreground` runs `_exec` in the current terminal instead (tests, no tmux).
  The session `agents` ends with its last window, which detaches a person attached
  to it (tmux's default `detach-on-destroy`), and the next `start` creates it again.
  Starts sharing a runs directory take a lock (`<runs>/.locks/tmux-*.lock`) around
  the session check and the open, released before the environment handoff, so no
  other start creates the session in between; a start that cannot get it within the
  launch timeout (20 s) fails, naming the lock file. An open tmux refuses because
  the session ended meanwhile (or a person created it) is retried once, under the
  lock, with the command that then fits; both at once still fail the start.
- tmux commands: every tmux command the launcher itself runs (its `tmux()` helper)
  is bounded by 10 s. A command that did not answer has an unknown outcome, since
  the server may have carried it out before it stopped answering: messages say so
  ("may or may not have been opened/closed") and name `tmux list-windows -t
  =<session>` to see the truth. It is not retried. The shell lines that start a pane
  (`tmux set-option` before `exec _exec`) call tmux directly and are not bounded; if
  they hang, `start` fails when the environment handoff times out (20 s), after the
  lock was released.
- Window lists and kills: a window list is empty only when tmux says the session or
  its server does not exist ("no server running on PATH", "error connecting to PATH
  (No such file or directory)", "can't find session: NAME", checked on tmux 3.8) or
  tmux is not installed; any other failure (a refusal such as "access not allowed",
  "Permission denied", or no answer) makes the list unavailable, never empty. The
  list carries, per window, its id, the server's `#{pid}` and `#{start_time}`, and
  the raw `@agentctl_run` value; the session is the one listed. The kill is one tmux
  command, `if-shell -F -t @N COND 'kill-window -t @N' 'display-message -p
  agentctl-window-changed'`, whose condition COND the server evaluates itself when
  it carries the command out: the same server (`#{pid}` and `#{start_time}` equal the
  listed values), the same session (`#{session_name}`), and the window still naming
  the run (`#{@agentctl_run}` equal to the listed value). Session and run values
  enter COND only through `format_literal`, one pass: each `#` written as
  `#{a:35}` (the character with code 35; doubling it is not a literal on tmux 3.8,
  which keeps `##[` as two hashes for its style syntax), `,` and `}` preceded by
  `#`. A test lets a real tmux server judge this: over a thousand generated labels
  (and session names) must compare equal to themselves and unequal to their
  one-edit neighbours. These checks are what is
  guaranteed: a window that fails any of them (a restarted server, a re-labelled or
  moved window) is not killed and is reported as "the window listed for it is no
  longer this run's", neither closed nor unconfirmed. A server that matched all
  three by coincidence (same pid and start second, same session, the same option
  value on a recurring window id) is not told apart.
- `_exec RUN_DIR` (internal) → spawns the harness (stdin /dev/null, own process
  group, stderr → `stderr.log`, pid → `pid`); per stdout line: append raw to
  `events.jsonl` and flush, parse with the adapter into normalized events,
  render each to the terminal, accumulate session id / usage / final text. Then
  writes `final.md`, `result.json`, and last of all `exit` (the completion
  signal; nothing may treat a run as finished before `exit` exists), prints that
  the window stays open and how to close it, and exits; the dead pane stays until
  `wait` or `close` removes the window.
- `status [--all] [--json]` → one row per run, newest first (default: running +
  last 24 h): unit, harness:model/effort, mode, state (running | ok | failed |
  timeout | stopped | died), elapsed, idle since last event, event count,
  tokens in/cached/out. `STALLED` when running and idle > 10 min. `died` = no
  `exit` file and the pid is gone.
- `wait RUN_DIR... [--timeout S] [--keep-window]` → blocks until every run has
  `exit`; prints state, exit code and final.md path per run; process exit 0 all ok,
  1 any failed/stopped/died, 2 wait timed out. Only once ALL the runs it was given
  have finished does it close their windows, exactly those, by the same rules as
  `close RUN_DIR` (one shared function); it prints on stderr one line per window it
  kept, could not confirm closed (with `agentctl close RUN_DIR` as the remedy) or
  found no longer the run's, and one line with how many it closed; stdout and the exit status are
  what they were without this step. A `wait` that ends on its own `--timeout`
  closes none, not even those of runs that did finish. A window stays when the run
  was waited on with `--keep-window`, when its harness outlived its supervisor, or
  when nobody waited on the run; `agentctl close RUN_DIR` closes it then. If tmux did
  not confirm the kill or the list (reported on stderr as unconfirmed), the window
  may or may not remain: `tmux list-windows -t =agents` shows it, and `agentctl
  close RUN_DIR` closes it if it does. To
  read a window after its run: `wait --keep-window RUN_DIR`, then `close RUN_DIR`.
  A run without a window is skipped silently, so a second `wait` on the same run
  prints `closed 0 window(s)`.
- `stop RUN_DIR` → SIGTERM the process group, SIGKILL after a grace period;
  `_exec` records state `stopped`. Never deletes files.
- `close [--finished] [RUN_DIR ...]` → kills tmux windows whose run has finished;
  a running run, or a died run whose harness lives, keeps its window with a message
  to `stop` it first. Logs stay. Prints `closed N window(s); logs kept`. Exit 0 when
  every window it tried to kill is confirmed closed or found no longer the run's;
  1 when tmux refused one or did not answer about it (each named, the latter as "may
  or may not have been closed"); 2 when the window list is unavailable (tmux refused
  it or did not answer), which windows exist being unknown (no "closed 0" line
  then).

## Normalized events (frozen dataclasses)
`Event(kind, text=None, name=None, exit_code=None, session_id=None, usage=None)`
with kind ∈ session | message | thinking | command_start | command_end |
tool_start | tool_end | note | error | usage | done; `Usage(input, cached_input,
output, reasoning, cost_usd=None)`. Unknown event types map to nothing; a
non-JSON stdout line becomes a `note` (raw line still recorded).

## Adapter contract (one per harness, no shared mutable state)
- `prepare(spec) -> None` — writes any per-run files into the run directory
  (OpenCode's leaf config, Grok's empty HOME directory). Never global config.
- `build_argv(spec) -> list[str]` — must always include the harness's verified
  leaf switch; `read-only` mode must map to the harness's enforced read-only
  mechanism where one exists; argv never contains secrets.
- `env_overrides(spec) -> Mapping[str, str]` — per-run environment changes the
  spec requires (e.g. Grok `HOME`/`GROK_HOME`/`GROK_CLAUDE_*`/`GROK_WORKFLOWS`,
  OpenCode `OPENCODE_CONFIG`/`OPENCODE_DISABLE_*`). Values only, never secrets;
  the rest of the environment is inherited unchanged.
- `parse_line(line) -> list[Event]`.
- `final_message(spec, events) -> str | None` (e.g. Codex reads its `-o` file).
- `outcome(spec, events, exit_code) -> State` — decides ok / failed / cancelled
  / incomplete from the stream, not only the exit code: Grok exits 0 on a
  cancelled run (`end.stopReason`), OpenCode exits 0 with no final text after an
  auto-rejected permission.

Core rules added from discovery:
- The child's `TMPDIR` must lie outside the workspace (`--cwd`); Grok's
  read-only sandbox and Codex's workspace-write both treat `$TMPDIR` as
  writable. The core sets `TMPDIR` to a per-run directory outside the workspace
  and refuses to start when the workspace contains the runs directory.
- Resume (optional `start --resume <session id>`) re-applies the full adapter
  argv every time; Codex drops leaf flags on a bare resume.
- Codex sandbox denials do not appear in `--json`; after exit the Codex adapter
  may read the session rollout (by session id) to count denied commands into
  `result.json` notes. Nice-to-have, not required for v1.

## result.json
`{state, exit_code, session_id, usage, started_at, ended_at, duration_s,
event_count, last_event_at, harness, model, effort, mode, unit}`.

## Tests (state assertions at the public surface)
- Fixture replay per harness: parse every fixture line; assert session id,
  command start/end pairs with exit codes, final message text, usage totals.
- Argv contract per harness: leaf switch present; read-only mapping present in
  read-only mode and absent in write mode; schema flag only when given.
- Lifecycle with a fake harness (a stdlib python script emitting JSON lines,
  wired through a test-only adapter passed to the core function directly):
  run-dir contents, `exit` written last, timeout kills the group and records
  `timeout`, stop records `stopped`, non-JSON line becomes a note.
- The suite never talks to the caller's tmux server: the test module's
  `setUpModule` gives every test a private `TMUX_TMPDIR` in a temporary folder and
  a throwaway `AGENTCTL_TMUX_SESSION`, with `TMUX` and `TMUX_PANE` removed (classes
  that need their own server or a stand-in set theirs on top). A test pins it: run
  from inside a second private server standing for the caller's, a `wait` whose run
  that server's window names leaves the window alone.
- tmux integration (skipped when tmux is absent): start opens a window in a
  throwaway session name, window survives exit, `close --finished` removes it.
  `wait` on a finished run removes its window, and the session when it was the
  last; `wait --keep-window` leaves it and `close` removes it; `wait` on two runs
  closes both; it leaves the window of a run it was not given, and on its own
  timeout the running run's window; a failed run's window is closed and the exit
  status is 1; stdout holds exactly the result lines; a listing taken from a
  server that has since ended, replayed against a new server whose first window
  reuses the id and names another run, kills nothing; on one server, a window
  re-labelled for another run or moved to another session after the listing is not
  killed and an unchanged one is; run paths holding `,`, `}`, `#`, `#{` and spaces
  are matched exactly by the kill condition (and a re-labelling to a prefix that
  ends before a `}` is not taken for a match); the oracle test above; a window
  without a run option is never listed.
  A scripted stand-in tmux (no server) covers the launch retry in both directions,
  two concurrent starts under the lock (the second observed waiting on it), a tmux
  that never answers (`start`, `close`, `status` and `wait` return within the bound;
  the lock is released), a lock another process holds, the exact conditional kill
  command, a kill answered "window changed", a refused and an unanswered kill, a
  refused or unrecognised list failure (unavailable: `close` exits 2, `wait` warns),
  each absence message (empty list), and `wait` with no tmux installed.

## Where the shipped code (agentctl 1.0.0) deviates from this v1 design
This file records the v1 intent. `scripts/agentctl.py` and `references/adapters.md`
are authoritative where they differ:
- `start` also takes `--resume SESSION_ID`, `--allow-unconfined-write` (required for
  write runs on Grok and OpenCode) and `--allow-training-data` (required for OpenCode
  model ids matching contributor, big-pickle or a separate `free` token). `--timeout`
  defaults to 3600 s. The CLI reads `--schema FILE` and stores the schema text.
- The workspace is also refused when it lies under `/tmp`, `/var/tmp` or `/dev/shm`.
- The child's stdin is the prompt file for Codex and OpenCode, `/dev/null` for Grok.
  `_exec` first claims the run by publishing `exec.pid` atomically with link(2), and in tmux
  mode receives the caller's environment through a 0600 FIFO, not argv or tmux.
- States add `cancelled` and `incomplete`. `died` means no `exit` and the recorded
  `exec.pid` process is gone; a run with no `exec.pid` reads `running` for 30 s after
  creation (launch timeout plus grace). `STALLED` is as designed (idle > 600 s).
- `wait` exits 1 when any run is not `ok` (including `cancelled`, `incomplete`,
  `timeout`). `stop` on a run whose supervisor is gone signals the recorded harness
  group directly. `close` also accepts run directories.
- Adapter contract: `parse_line` became `parse_record(dict)` (the core decodes JSON and
  turns non-JSON lines into notes); adapters add `resolve_binary` and `preflight`
  (Codex leaf-profile, MCP and hook checks; the OpenCode training guard);
  `env_overrides` values may be `None` to unset an inherited variable.
- When a run completes, anything the harness left running in its process group is
  ended (SIGTERM, then SIGKILL) and noted in `result.json`; the run state is
  unchanged. Harness text is rendered with control characters escaped (`\xNN`), so
  model output cannot drive the terminal. `--timeout` must be finite.
- `Event` has a `partial` flag for streaming deltas. `result.json` adds `notes`,
  `stop_reason`, `final_path` and `has_final_message`.
- Codex sandbox-denial counting from the rollout is not implemented.
- 2026-11-13 (Claude Code and Antigravity adapters):
  - Protocol: `stdin_is_prompt` became `stdin_path(spec)`, and adapters gained `verify_run(spec, env)` (post-`prepare` checks in the leaf environment) and `veto(spec, events, record)` (end a run from its stream).
  - Core: a start that fails setup removes its run directory, and the end of every run sweeps processes that carry the run's `TMPDIR` but left its process group.
  - Rationale and alternatives: `DESIGN-NOTES-2026-11-13.md` beside this file.
