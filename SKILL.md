---
name: cross-harness-agents
description: "Run one unit on a different harness than the one reading this skill, never its own, as a headless leaf worker in a watchable tmux window: Codex (GPT-6.2 Sol and Astra, GPT-6.1 Sol and Terra, GPT-6 Luna and Astra), Claude Code (Opus, Sonnet, Haiku, Fable), Antigravity (Gemini 4), Grok, or OpenCode (multi-provider catalog), through the bundled `agentctl` launcher, with task routes, optional custom routes, adapter-specific leaf and read-only controls, and a run directory holding the raw stream, final message, usage and outcome. Use for a cross-lab second opinion, for bulk, literal or judgment units up to hard when this harness's usage pools are the binding constraint, or when the user asks for a worker on another named harness or model. Models this harness serves itself are spawned in-harness, not here; the Harness bindings table lists the lanes open from each harness."
---

# Cross-Harness Agents

Hand one unit to a different harness's CLI agent, watch it live, and read back
one capped result. `agentctl` owns every harness-specific flag; this file says
when a lane pays, how to brief it, and how to run it without flooding the
orchestrator's context. Verified per-harness facts, enforcement levels and
routing evidence: `references/adapters.md`. A lane always targets a harness
other than the one running this session; which lanes are open from here is
the Harness bindings row.

Session reuse and closeout below apply to Codex, Grok Build, Claude Code,
OpenCode and Antigravity orchestrators, including their in-harness agents. Keep
the lane restrictions in Harness bindings: `claude` and `agy` are lanes for
sessions on another harness, and no session starts its own harness as a lane.

## When a lane pays

A cross-harness worker costs a whole CLI session: about 2k to 23k tokens of
fixed context before any work (per harness in `references/adapters.md`), its
own billing, and no cache shared with this session. It pays only in these
cases:

- **Cross-lab second opinion.** An independent model family catches what the
  session's family misses; a cross-lab reviewer often catches overclaims or
  omissions that an in-harness review misses. Use one lane per opinion (inside
  a formal review pass or investigation), never a redundant panel of them.
- **Bulk, literal, or judgment units up to Hard when this harness's pools
  are the constraint**, and only on a lane that costs no more per task than
  the in-harness setting it matches (`references/adapters.md` summarizes the
  measured evidence and caveats). Two kinds of unit stay in-harness: the
  hardest unit whose required quality is not established for a lane, and any unit
  that needs this session's MCP servers, memory or web access, which a
  leaf run does not have. Batch small units into one run so the fixed
  context is paid once.
- **The user asks for a named harness or model.**

A lane that costs more per task than an in-harness or other-lane setting
scoring as high serves only as a second opinion; the routing evidence in
`references/adapters.md` says which lanes that currently covers. The
`claude` and `agy` lanes are among them: at equal scores an Opus setting
costs several times a GPT-6.1 Sol setting per task in the dated comparison.
The Gemini 4 Carbon and Neon comparison covers one synthetic archive review.
Do not transfer those historical rankings to GPT-6.2 or infer a universal winner.
Each also
draws on a plan the user's own sessions share: the Claude plan, and the
Google account in the machine's keyring. A model that
trains on its inputs — OpenCode Zen `-free` tiers, `contributor`, and `big-pickle`
models are flagged — gets public or synthetic material only, never user code or
unpublished research, and `agentctl` refuses it unless the run passes
`--allow-training-data`, which is that confirmation.

Model and effort: a Codex, Claude Code or Antigravity lane must name the unit's
task class with `--task` (`agentctl` refuses such a start without one), and
`agentctl` takes the model and effort from that class's route for the harness
(`agentctl routes` prints them). The classes are task complexity grades
(`mechanical`, `literal`, `routine`, `standard`, `hard`) and `hardest` for the
single hardest unit, plus `review` for a second opinion and `smoke` for a
connectivity check. Add `--step-up` for the
route's next setting once a result has failed its check, or from the start
when a miss would be costly and no check would catch it, as in a review of
shared tooling, numerics or security. With `--task`, `--effort` alone replaces
the route's effort, and `--model` needs `--effort` too, because a route's
effort belongs to its model; pass either only for a setting the user names,
and the run records the override. Why each route holds, and the limits of that
evidence: `references/adapters.md`, Codex, Claude Code and Antigravity task
routes. No model is banned: each job takes the setting with the best measured
result for its cost, easiest to hardest:

- Codex: Luna, Terra, then Sol 6.2 from `routine` to `hard`, and GPT-6.2
  Astra, the strongest Codex model on hard reasoning, for `hardest` only (three
  to four times Sol 6.2's cost per task at high effort); a costly review
  (`--task review --step-up`) runs GPT-6.1 Sol at max, the best measured
  setting for repository questions.
- Claude Code: Haiku, Sonnet, then Opus at rising effort up to `hard`, and
  Fable 5.2, the strongest Claude model, for `hardest` only because it draws on
  a separate higher-cost pool.
- Antigravity: Gemini 4 Hydrogen, Google's fast model, for mechanical and
  literal work, then Gemini 4 Neon at rising effort. No route picks Carbon,
  which scores like Neon at high in over twice the time at a higher price.

Grok and OpenCode have no built-in routes: pass explicit `--model` and
`--effort` (for OpenCode, `provider/model` from `opencode models` and a
supported `--variant` or `none` when a model defines no variants), or
configure optional `--task` routes in `~/.config/agentctl/routes.json`
(`$AGENTCTL_ROUTES_FILE`). Set `--timeout` when a unit should end sooner than
the one-hour default.

## Reuse before starting

Before spawning, check the current task's agent handles and `agentctl status`
for existing work. Use `status --all --json` when relevant earlier runs are
outside the default 24-hour view. For candidates, read `spec.json` (including
workspace and lane), the task in `prompt.txt`, and the capped result in
`final.md`/`result.json`; do not load whole histories to find a match.

- Prefer an existing agent when it covers the same project/worktree and a
  related unit, its accumulated context helps, and its role, model/effort,
  permissions and data policy fit the incoming task. A matching name or the
  most recent session alone is insufficient. Recheck the current files and
  constraints; earlier findings are not current verification.
- For an idle in-harness agent, use the exposed follow-up/resume operation
  with its exact handle. For an agent still working on the same unit, send a
  supported follow-up or wait for completion; do not start a competing writer.
  Leave agents owned by other tasks alone.
- For a finished CLI run, use `start --resume <session id>` with the observed
  harness session ID from `result.json` and a new prompt file. Pass the task
  class (or the model and effort), mode, cwd and leaf restrictions again. `agentctl` creates a new run directory and
  tmux window while continuing the saved conversation. A tmux window name or
  run ID is not the harness session ID. Do not concurrently resume a live
  session or type a new prompt into the headless run's pane.
- **A resume re-sends the session's whole history as input on every turn**,
  so its cost grows with each follow-up. Measured 2026-10-22: a Codex Astra
  thread resumed three times for plan reviews cost 5.60M, 6.66M and 6.99M
  input tokens per turn; a GPT-6.1 Sol session resumed four times grew from
  1.70M to 3.86M. About 90-95% came from the provider cache, and every token
  still counted against the plan. `agentctl start --resume` records the
  session's last recorded turn as `resume_prior_input` in `spec.json` and in
  `status --json`, and above 1,000,000 input tokens prints one stderr line
  (`agentctl: large resume: …`); it never refuses, because the launcher is
  shared by every session on the machine. Above that threshold, start a fresh
  session briefed by pointer to the saved `final.md` and the files it cites:
  the facts travel in a few thousand tokens. Resume past it only when the
  accumulated context is itself the deliverable (a co-author's
  countersignature on text it helped write, an investigation whose
  intermediate state is not in `final.md`), and then with a brief of a few
  hundred words. A session created outside agentctl has no recorded usage and
  gets no notice; read its own `events.jsonl` usage before resuming it.
- Start fresh when context is unrelated, the required lane or constraints
  are incompatible, the saved session is unavailable, or the unit requires
  an independent review. State the reason briefly; do not silently substitute
  a fresh run after a failed resume.

Track task-owned agent handles, run directories, harness session IDs and tmux
targets so follow-ups and cleanup address the exact resources. Reusing a
borrowed live agent does not transfer its lifecycle ownership. Retain an idle
task-owned agent only for a concrete follow-up in the current task. Once the
task is finished, close its live resources and preserve the saved session for
later.

## Brief

The brief carries the parent session's instructions for the unit. Give the
unit's scope, definition of done and reason, pointers to files the worker can
read, and the expected deliverable. Report findings or changes with
`file:line` evidence, confidence and what was verified. Keep transcripts out of
the deliverable.

Put any workspace-specific rules, scheduler constraints, and stop conditions
directly in every brief, including when resuming a session. Use the repository
or workstation's maintained policy files for the current wording.

Record the requested model and effort, validate them against the target model's
capabilities, and record runtime-observed values when available. A successful
process or CLI flag proves neither effective setting. If exact settings are
required, unknown or mismatched observations leave the setting unverified.

Two results call for explicit completeness criteria in a GPT-6.2 brief.
Artificial Analysis attributes Sol 6.2's lower score on repository questions
at max effort, against GPT-6.1 Sol, to omitted key facts (the reason the
`review` step-up is GPT-6.1 Sol at max). In OpenAI's own
test, both 6.2 models failed to report a blocker, such as a missing file, in
22-24% of runs without the instruction Codex adds, and 8-9% with it. Codex
lanes get that instruction: a 2026-11-28 review run's session record holds the
6.2-only line asking the model to state clearly when it is blocked. So a
Codex brief that asks for findings lists what a complete answer covers and
asks for every blocker by name.

Two lanes run every shell command inside the harness's own sandbox, and the
brief has to fit that:

- **`agy`**: the shell has no network and sees only the workspace and system
  folders; the rest of the machine is hidden. It can search and read (`rg`,
  `git log`, `ls`), in read-only mode nothing in the workspace is writable,
  and even in write mode `git add` fails, because `.git` stays read-only, so
  the leaf cannot commit. Tell it never to ask to run a command outside the
  sandbox: that request is refused and ends the run as `incomplete`, as any
  refused action does.
- **`claude`**: the shell has no network either and writes only inside
  `--cwd` (read-only mode: nowhere in it). A read-only leaf reads only inside
  `--cwd` and runs only Claude Code's built-in read-only commands. Tell it to
  run `git` from the working directory: `git -C <path>` is refused.

So a unit that must fetch something or install a package is not a unit for
these two lanes; do that part in the session first.

Mode is `read-only` unless the unit owns files. `write` is refused for a
harness that cannot confine shell writes to the workspace unless the run passes
`--allow-unconfined-write`; take that only for a throwaway worktree. On this
machine only Codex confines them. Claude Code and Antigravity write leaves
run their commands inside a sandbox that keeps ordinary writes and network in
the workspace, but neither is a boundary, so both need the flag: an
Antigravity write leaf can create a hooks file in the workspace, which
Antigravity then runs outside the sandbox, and Claude Code runs any
configured safety hooks and its own helper programs outside the sandbox. A
`claude` or `codex` write start is also refused, flag or not, when a folder
inside the workspace is on `PATH` (an activated in-repo virtual environment,
for example), because hooks run outside the sandbox would execute programs from
it: start it with that entry taken out of `PATH`. Read-only leaves of both are
confined. When configured in `~/.config/agentctl/config.json`, Claude and
Antigravity leaves copy and enforce only the user's configured safety hooks
(leaving all other personal hooks, MCPs, skills, and plugins off).

## Run

```bash
A=agentctl   # or /path/to/cross-harness-agents/scripts/agentctl
$A status --all --json    # select relevant existing context before starting
# A lane open from this harness (Harness bindings). A Codex, Claude Code or
# Antigravity lane names its task class ($A routes lists each class's model and
# effort); a Grok or OpenCode lane passes --model and --effort (or --task if
# configured in ~/.config/agentctl/routes.json). The example is a Codex lane,
# so it applies from Claude Code, Grok, OpenCode or Antigravity (a Codex session
# uses its native workers instead).
# First-time setup for Codex leaves or copying this skill across harnesses:
# $A init --codex-profile --install-skill all
# For relevant saved context, add --resume SESSION_ID to this start command.
RUN=$($A start --harness codex --task review --mode read-only \
        --unit review-lens2 --cwd /path/to/repo --prompt-file brief.md)
$A wait "$RUN"            # in the background; closes windows when ALL end
$A status                 # running and last-24h runs (--all for every run)
$A stop "$RUN"            # terminate a runaway; nothing is deleted
$A close "$RUN"           # a window wait left open (Close out, step 3)
# To read a window later (scrollback, failure):
# $A wait --keep-window "$RUN", then $A close "$RUN".
```

- `agentctl` writes run directories under `$XDG_STATE_HOME/agentctl/runs`
  (default `~/.local/state/agentctl/runs`, overridable via `$AGENTCTL_RUNS_DIR`
  or `~/.config/agentctl/config.json`) and opens one tmux window per unit in
  session `agents`. If the sandbox blocks either, report that as the failure
  instead of running the worker another way.
- The user watches with `tmux attach -t agents`: one window per unit, live
  commands, tool calls, reasoning summaries and token counts. Say that when a
  run starts.
- Launch, then keep working; run `wait` in the background rather than
  polling. A `STALLED` row in `status` (no event for 10 minutes) or a `died`
  state is the signal to intervene.
- For results, read only `final.md` and `result.json`; candidate selection also
  uses the metadata listed above. The raw `events.jsonl` stays out of this
  session; query it with `jq` counts when a specific question needs it.
- Claims about what a worker could or could not do (spawn, write, read) are
  checked in its own session record, never taken from its self-report.
- When a run ends, `agentctl` ends anything the worker left running, in its
  process group or outside it (found by the run's private `TMPDIR`), and
  notes it in `result.json`; the pane shows worker text with control
  characters escaped.
- A `claude` or `agy` start first checks, without a model request, the
  login, the leaf settings and any configured safety hooks, and ends a run whose
  first record does not show the leaf. Both lanes need their sandbox: a
  `claude` start is refused, and an `agy` run ends `failed` at its first
  record, on a host where the sandbox cannot work (the host fix is in
  `references/adapters.md`, Open issues). An `agy` start also refuses a workspace
  that carries Antigravity hooks, MCP servers, plugins or agents of its own
  (`.agents/` and its alternate names, or a root `.gemini/config.json`),
  because the leaf would load them. A refusal names its reason; report it
  instead of running the worker another way.

## Close out every task

Cleanup is part of completion on success, failure, cancellation and blockers;
do it before the final report. Preserve resumable history, run directories,
logs and deliverables. Closing live resources never means deleting saved
Codex, Grok, Claude, OpenCode or Antigravity conversations, memories or
worktrees.

1. Collect the owned units' results and session IDs first. Finish any concrete
   follow-up, then end task-owned agents that are no longer needed. Use the
   harness's exposed close/shutdown operation. In Codex, follow
   its native subagent close/lifecycle rules. In Claude Code, a
   foreground Agent ends with its result; stop a still-running background
   agent or shell with `TaskStop`, and continue an idle one with `SendMessage`
   to its ID rather than spawning a new one. In Grok, use its native agent
   controls. In OpenCode, `task` subagents finish with their call; verify no
   background work remains and preserve saved `opencode.db` sessions. In
   Antigravity, use `manage_subagents`. If no close operation exists, interrupt
   only still-running owned agents, stop follow-ups and verify they are
   completed/idle. Report that as quiescent, not hard-closed.
2. For each owned CLI run, confirm terminal state. If still running and no
   longer needed, use `agentctl stop RUN_DIR`, then wait for termination.
   A stalled run needs investigation; it is not proof of completion. Check
   recorded process identity when the supervisor died or cleanup is uncertain.
3. `wait` closes the windows of its runs once all have finished; one ending
   on its own `--timeout` closes none. A window stays with `wait
   --keep-window`, when the harness outlived its supervisor, or when nobody
   waited on the run; if tmux did not confirm, it may or may not remain
   (`tmux list-windows -t =agents` shows it). For those, run
   `agentctl close RUN_DIR [RUN_DIR ...]` for the exact finished runs
   created or explicitly adopted for this task. Do not add `--finished`:
   that flag sweeps the shared tmux session even when run paths are supplied.
   Leave unrelated and ambiguously owned windows/agents alone. Do not use
   broad process-name kills or kill the shared tmux server/session. Removing
   its last window lets tmux remove the empty session naturally.
4. Verify the owned agents/processes are inactive and the exact tmux targets
   are gone. A successful `close` exit alone is not verification. If a run is
   still active or cleanup could not be verified, report the remaining handle
   and reason; never claim it was closed. Do not terminate the orchestrator or
   the application hosting the user's conversation.

## Report

Record each lane as `<harness>:<model>/<effort>` with mode, final state
(`ok`, `failed`, `cancelled`, `incomplete`, `timeout`, `stopped`, `died`), its
task class (`task` in `result.json` and `status --json`; null when the start
named no class), and
tokens from `result.json`. Label that lane string as requested settings.
`requested_model` and `requested_effort` preserve the request; legacy `model`
and `effort` retain that meaning. Report `observed_model`, `observed_effort`,
`observed_model_source`, and `observed_effort_source` separately; unavailable
values and sources are null (unknown). Never infer effort from request flags,
a requested model suffix, a successful process, or the worker's self-identification.
An adapter may parse a documented effort suffix from a runtime record, such
as agy `init.model`, and must cite that field as its observation source. Older receipts
without observed fields leave effective settings unknown. For exact-setting
work, unknown or mismatched observations prevent counting the requirement as
verified, even with an `ok` state. A state other than `ok` is a failed unit even when
the CLI exited 0. Include whether context was reused/resumed or why a fresh
session was needed, its resumable session ID, the input tokens of each
resumed turn (`result.json` usage, so growth is visible), and the verified
cleanup state (closed, quiescent without a close API, or still active with a
reason).

## Harness bindings

Pick the row for the harness running this session. It says which lanes are
open from here; model and effort per lane come from `agentctl routes` and
`references/adapters.md`.

| Harness | Lanes open from here | Stays in-harness | Notes |
|---|---|---|---|
| Claude Code | `codex`, `agy` (Gemini 4), `grok`, `opencode` | Claude models use native Agent or Workflow tools, never `--harness claude`. | Codex lanes take their model and effort from `--task` routes (`agentctl routes`). Dated Opus/Sol cost comparisons do not rank GPT-6.2; use other labs for a scoped second opinion or an explicitly named model, keeping an unvalidated hardest unit native. The Workflow tool cannot target an external lane. Never run Claude models through agy. |
| Codex | `claude` (Opus, Sonnet, Haiku, Fable), `agy` (Gemini 4), `grok`, `opencode` | GPT workers use native collaboration/subagent tools; never `--harness codex`, which pays another session's fixed context. | Routed external harnesses are Claude and Antigravity; Grok and OpenCode take explicit `--model`/`--effort` or optional custom routes in `~/.config/agentctl/routes.json` (any OpenCode `-free`/`contributor`/`big-pickle` route stays public/synthetic-only under `--allow-training-data`). Select external opinions for independent evidence or a user-named model, not a blanket ranking claim. See `references/adapters.md` for task route evidence. Fable runs on the `claude` lane's `hardest` route or when named. A sandbox block is a reported blocker, never a reason to bypass the launcher. |
| Grok Build | `codex`, `claude`, `agy`, `opencode` | Grok models: spawn them in-harness. | `claude` and `agy` lanes were started from a Grok session on 2026-11-14 and ended `ok` (`references/adapters.md`); a `codex` or `opencode` lane from here is untested, so confirm its first run's state. The `claude` and `agy` lanes are opinions or user-named models, as in the Codex row. |
| OpenCode | `codex`, `grok`, `claude`, `agy` | The session model (plus built-in `general`/`explore` via `task`). | Multi-provider catalog configured via provider API keys in env (`openrouter`, `google`, `xai`, `nvidia`, `moonshotai`, `kimi-code-plan-global`, `huggingface`, `gitlab`, `sakana`, `thinkingmachines`) plus OpenCode Zen; `muse-spark-1.3-contributor-free` was removed in 2026-11. GPT models go through `--harness codex` (no OpenAI credential is configured in OpenCode here). If the session uses a `-free`, `contributor`, or `big-pickle` model, it trains on its inputs, so whatever a lane returns to it must be public or synthetic too. `claude` and `agy` lanes from an OpenCode session are untested. |
| Antigravity | `codex`, `claude`, `grok`, `opencode` | The session model, whichever family it is: use native `invoke_subagent`, `research` for investigation and `self` for implementation, with `Model: "inherit"` by default. Other exposed selections are model classes (`pro`, `flash`, `flash_lite`), not exact serving IDs or separate effort controls. Record requested class/depth separately from observed identity. A named Claude model is a `claude` lane. Never `--harness agy`. | `codex` and `grok` lanes have been started from Antigravity sessions (session transcripts, 2026-10 to 2026-11), and a `claude` lane on 2026-11-14 (`references/adapters.md`); an `opencode` lane from here is untested. A headless `agy -p` session refuses the launcher command unless a `command(...)` allow rule covers it; an interactive session asks. |
