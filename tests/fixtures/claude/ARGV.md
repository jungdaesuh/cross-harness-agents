# Claude Code fixtures: argv and environment

Copied unchanged on 2026-11-13 from the discovery run in
`/workspace/sandbox/agentctl-draft/claude/` (spec:
`references/specs/claude-spec-2026-11-13.md`; claude 2.1.323, `--model haiku` = claude-haiku-5-5,
`--effort low`). Only the files the tests read were copied: `p02`, `p09`, `p10`, `p13`, `p14`, `p15`,
`z07`, `z08`, the two final settings files (`settings-ro-final.json`, `settings-rw-final.json`).
Account e-mail addresses in the initialize responses were redacted at capture (`<redacted-email>`).

## Current leaf argv (agentctl, read-only)
`RUN` is the run directory and `UUID` the run's uuid; the prompt is on stdin from `$RUN/prompt.txt`
and the cwd is the workspace. The environment is agentctl's allowlist (the real `HOME`: the
subscription login lives under `$HOME/.claude`) plus `SHELL=/bin/bash CLAUDE_CODE_SHELL=/bin/bash
CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1 CLAUDE_CODE_EFFORT_LEVEL=low DISABLE_AUTOUPDATER=1
CLAUDE_CODE_DISABLE_CLAUDE_MDS=1 CLAUDE_CODE_DISABLE_AUTO_MEMORY=1 TMPDIR=$RUN/tmp`, with the
account, billing, nested-session and safe-mode variables unset. There is no `--safe-mode` (the
discovery runs below used it): it also turns off hooks defined in the `--settings` file
(verified 2026-11-13 with a zero-cost SessionStart probe), and the leaf keeps the owner's three
safety hooks there. A test checks this block against `ClaudeAdapter.build_argv`:

    claude -p --output-format stream-json --verbose --include-partial-messages \
      --include-hook-events --session-id "$UUID" --model haiku --effort low \
      --setting-sources '' --disable-slash-commands --strict-mcp-config \
      --settings "$RUN"/claude-settings.json --tools Bash,Read,Grep,Glob \
      --permission-mode dontAsk --permission-prompts none

Write mode replaces the tools with `--tools Bash,Read,Grep,Glob,Edit,Write --allowedTools
Bash,Edit,Write` and adds `permissions.blockWritesOutsideWorkingDirectories` to the settings file.
A resume replaces `--session-id "$UUID"` with `--resume <session id>`; a schema run appends
`--json-schema '<schema>'`. The settings file is `claude_leaf_settings(mode, hooks)`: the
verified `settings-ro-final.json` / `settings-rw-final.json` without `disableAllHooks`, plus
three secret-file `Read` deny rules (the last carving the `.example` template back out) and a
`hooks` table holding the owner's PreToolUse (`pre_tool_use.py`, `guard_global_rules.py`) and
UserPromptSubmit (`user_prompt_submit.py`) entries from `~/.claude/settings.json`, each with
`onFailure: "block"` (a test checks it). `hooked-ro-secrets.jsonl` and `hooked-rw-guards.jsonl`
are two draft runs of 2026-11-13 with that file (`draft-claude-ro-secrets-*`,
`draft-claude-rw-guards-*` in the runs directory): hook events precede init, and both
PreToolUse hooks answer between each executed tool call and its result.

Before every start agentctl runs, in the same environment and cwd, `claude auth status --json`
(only `loggedIn` and `authMethod` are read) and then the initialize check

    claude --input-format stream-json --output-format stream-json --verbose \
      --no-session-persistence <the leaf flags above, from --model to --tools>
    stdin: {"type": "control_request", "request_id": "agentctl-initialize", "request": {"subtype": "initialize"}}

which must report `current_permission_mode == "dontAsk"` (`z08`; the spec's `z10`, not copied, is the same file with
`permissions.deny` as a string: mode `default`, exit 0, nothing on stderr).

## Discovery probes (`claude/fixtures/ARGV.md`, copied unchanged)

# claude fixtures: argv and environment

Recorded 2026-11-13 on `claude 2.1.323` (native build, `~/.local/share/claude/versions/2.1.323`), host user-workstation
(Ubuntu, kernel 7.0.0-38, `kernel.apparmor_restrict_unprivileged_userns = 1`). Every run was launched by
`probes/run.sh`, from cwd `repo/` (synthetic git repo, two commits), prompt on stdin, stdout to `fixtures/<name>.jsonl`,
stderr to `probes/<name>.stderr`, exit code and wall time to `probes/<name>.meta`. Prompts are `probes/*.txt`.

`W=/workspace/sandbox/agentctl-draft/claude`

## Environment (all runs)

`env -i PATH=$PATH HOME=$HOME USER LOGNAME SHELL=/usr/bin/zsh TERM=xterm-256color LANG TMPDIR=$W/tmp` plus `EXTRA_ENV`:

- p01–p04, p07: no extras (shell is the caller's zsh).
- p05, p06, p08, p10–p16: `SHELL=/bin/bash CLAUDE_CODE_SHELL=/bin/bash CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`
- p09: as p05 plus `CLAUDE_CODE_EFFORT_LEVEL=medium` (to test precedence over `--effort low`)

No credential variable is passed. Auth is the subscription login in `$HOME/.claude/.credentials.json`.

## Shared flag groups

- `STREAM` = `-p --output-format stream-json --verbose` (p01–p06, p11–p13, p15 also `--include-partial-messages`; p01–p09, p11, p12 also `--include-hook-events`)
- `MODEL` = `--model haiku --effort low`
- `LEAF` = `--safe-mode --setting-sources "" --strict-mcp-config --permission-mode dontAsk --permission-prompts none`
- `RO_TOOLS` = `--tools "Bash,Read,Grep,Glob"`
- `RW_TOOLS` = `--tools "Bash,Read,Grep,Glob,Edit,Write" --allowedTools "Bash,Edit,Write"`

Settings files (`probes/`, generated by `probes/mksettings.py` and inline scripts):

| file | contents |
|---|---|
| `settings-ro.json` | deny rules for 6 AI CLIs + `*agentctl*` + WebFetch/WebSearch; `disableBypassPermissionsMode`; sandbox ON (`failIfUnavailable`, `allowUnsandboxedCommands:false`, `autoAllowBashIfSandboxed:true`, `denyWrite:[repo]`, `denyRead:[AI CLI binaries]`, `network.strictAllowlist`, no domains); `disableAllHooks`, `disableWorkflows`, `autoMemoryEnabled:false`, `disableAgentView` |
| `settings-ro-nosb.json` | same, `sandbox:{enabled:false}` |
| `settings-rw-nosb.json` | as ro-nosb, plus `permissions.blockWritesOutsideWorkingDirectories:true` |
| `settings-ro-final.json` (= `settings-ro-nosb-mode.json`) | ro-nosb plus `permissions.defaultMode:"dontAsk"` (preflight sentinel) and `crossSessionInbound:"refuse"` |
| `settings-rw-final.json` | rw-nosb plus `defaultMode:"dontAsk"` and `crossSessionInbound:"refuse"` |
| `settings-invalid.json` | ro-final with `sandbox.enabled:"yes-please"` |
| `settings-invalid2.json` | ro-final with `permissions.deny` as a string |

## Model runs (haiku, 16 total)

| fixture | argv after `claude` |
|---|---|
| p01-ro-smoke | STREAM MODEL `--session-id <uuid>` LEAF `--settings settings-ro.json` RO_TOOLS `--max-turns 8` (sandbox ON) |
| p02-ro-writes | STREAM MODEL `--session-id` LEAF `--settings settings-ro-nosb.json` RO_TOOLS `--max-turns 15` |
| p03-ro-reads | as p02, `--max-turns 12` |
| p04-rw-writes | STREAM MODEL `--session-id` LEAF `--settings settings-rw-nosb.json` RW_TOOLS `--max-turns 15` |
| p05-leaf-guards | as p04 (bash env) |
| p06-rw-resume | as p04 (bash env) with `--resume <p04 session id>` instead of `--session-id` |
| p07-trivial-plain | `-p --output-format stream-json --verbose --include-hook-events --model haiku --effort low --session-id <uuid>` (no leaf flags; user settings, hooks, MCP load) |
| p08-trivial-leaf | STREAM MODEL `--session-id` LEAF `--settings settings-ro-nosb.json` RO_TOOLS `--max-turns 4` |
| p09-schema | as p08 plus `--json-schema '{"type":"object","properties":{"functions":{"type":"array","items":{"type":"string"}}},"required":["functions"],"additionalProperties":false}'`, `--max-turns 6`, env `CLAUDE_CODE_EFFORT_LEVEL=medium` |
| p10-maxturns | `-p --output-format stream-json --verbose` MODEL `--session-id` LEAF `--settings settings-ro-nosb.json` RO_TOOLS `--max-turns 1` |
| p11-ro-bypass | STREAM MODEL `--session-id` LEAF `--settings settings-ro-nosb-mode.json` RO_TOOLS `--max-turns 15` |
| p12-rw-background | STREAM MODEL `--session-id` LEAF `--disable-slash-commands --settings settings-rw-final.json` RW_TOOLS `--max-turns 8` |
| p13-ro-smoke-final | STREAM MODEL `--session-id` LEAF `--disable-slash-commands --settings settings-ro-final.json` RO_TOOLS `--max-turns 8` (recommended read-only argv) |
| p14-trivial-leaf-final | as p13 without partial messages, `--max-turns 4` |
| p15-ro-resume | as p13 with `--resume <p13 session id>` |
| p16-project-md | as p14, with sentinel `CLAUDE.md` and `AGENTS.md` placed in `repo/` for this run only (moved to `probes/evidence/` after) |

## Zero-cost runs (no model call)

`z01`: `--input-format stream-json` with empty stdin (prints nothing, rc 0). `z02`–`z05`, `z08`–`z11`: stdin is one SDK
`{"type":"control_request","request_id":"r1","request":{"subtype":"initialize"}}` line with `--input-format stream-json
--output-format stream-json --verbose --model haiku --no-session-persistence` plus: z02 the p02 leaf flags; z03 nothing
(plain); z04 `--safe-mode`; z05 `--setting-sources ""`; z08 `--safe-mode --setting-sources "" --settings settings-ro-nosb-mode.json`
(no `--permission-mode`); z09 same with `settings-invalid.json`; z10 with `settings-invalid2.json`; z11 z08 plus
`--disable-slash-commands`. `z06`: `-p` with empty stdin. `z07`: `--model claude-nonexistent-9`.
Account e-mail addresses in the initialize responses were redacted to `<redacted-email>`.

## Sandbox proofs of 2026-11-15 (claude 2.1.325)

`sandbox-rw.jsonl` is the raw stream of the draft-launcher run `sb1-claude-rw-*`.
`sandbox-read-only.json` and `sandbox-write.json` are the `sandbox` blocks of the settings
files of `sb1-claude-ro-*` and `sb1-claude-rw-*` (the hooks stay out of the fixtures).
`sandbox-not-initialized.jsonl` is a direct `claude -p` probe, not a leaf: its sandbox could
not create its bridge sockets, and every command was refused.
