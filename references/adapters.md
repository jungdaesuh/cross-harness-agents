# Harness adapter facts (agentctl)

These are the verified facts behind each adapter in `src/agentctl/cli.py`.
"Verified" means it was checked live, on the installed CLI, in a synthetic repo, from the harness's own event stream, session record or the filesystem. The checks were on 2026-09-28 for Codex, Grok and OpenCode, on 2026-11-13/14 for Claude Code and Antigravity, and on 2026-11-29 for OpenCode runtime export & model verification. The model's own description of its tools does not count. Anything else is marked UNVERIFIED, with the reason.
Sources:
- live CLI discovery and stream/process probes across Codex, Grok, OpenCode, Claude Code, and Antigravity
- the fixtures in `tests/fixtures/<harness>/`, including `ARGV.md`
- unit and tmux integration suites verifying parser, confinement, veto, and lifecycle behavior

## Model and effort receipts (2026-11-25 contract; OpenCode export added 2026-11-29)

The request is not an execution receipt. `requested_model` and
`requested_effort` record the request; legacy `model` and `effort` keep their
requested meaning. `observed_model`, `observed_effort`,
`observed_model_source`, and `observed_effort_source` report only values found
in the harness's runtime records and the source of each. Unavailable values
and sources are null. Older results without those fields leave them unknown.
CLI arguments, catalog defaults, requested model-name suffixes, successful exit
and a worker's self-identification do not establish the effective effort. The
agy adapter can parse an effort suffix from runtime `init.model`, citing that
field; OpenCode reads `providerID/modelID` and `variant` from `opencode export`
filtered strictly to assistant messages whose `info.id` appears in this
invocation's `events.jsonl` (`part.messageID`). Both are runtime observations
rather than copies of the request. An unknown or mismatched effective setting
leaves an exact-setting requirement unverified. Capability validation prevents
known unsupported requests; it does not prove what served a completed request.
The historical one-word replies below prove cross-harness connectivity, not
comparative review quality.

## Core guarantees (all harnesses)

| Guarantee | How | Status |
|---|---|---|
| Child `TMPDIR` is outside the workspace | The core normally sets `TMPDIR=<run>/tmp`. Long Claude paths use a short private directory, recorded as `short_tmpdir` in the run specification. The core refuses a workspace containing the runs directory and a workspace under `/tmp`, `/var/tmp` or `/dev/shm`. | Verified: TMPDIR mechanism (Grok read-only and Codex workspace-write both treat `$TMPDIR` as writable). The `/tmp` refusal is a conservative rule: UNVERIFIED whether Grok's sandbox allows writes to `/tmp` itself. |
| No hang on stdin | The child's stdin is the file the adapter names (`stdin_path`): the prompt file (Codex, OpenCode, Claude Code), a per-run `prompt.jsonl` holding one stream-json `user` message (Antigravity), or `/dev/null` (Grok). A regular file always reaches EOF. | Verified in the smoke runs (Claude Code and Antigravity: draft runs of 2026-11-13) |
| Prompt never in argv | Codex `-` reads stdin. OpenCode and Claude Code (`-p` with no positional prompt) take stdin. Grok uses `--prompt-file`. Antigravity reads the NDJSON message on stdin (`--input-format stream-json`; its `-p` takes the prompt only from argv, so it is never used). | Verified in the smoke runs, and by tests (a prompt sentinel never reaches argv or `spec.json`) |
| Secrets never in argv, `spec.json`, logs or tmux | Only adapter-chosen values go in `env_overrides`. The caller's environment reaches the window's `_exec` through a 0600 FIFO. Every tmux client runs with a minimal non-secret environment (`PATH`, `HOME`, `USER`, locale, `TERM`, `SHELL`, `TMUX*`, `XDG_RUNTIME_DIR`), so a server started by agentctl has no secrets in its global environment. | Verified by tests (a private tmux server started by agentctl: `show-environment -g` lacks a caller-only secret) |
| Completion signal | `exit` is written last, atomically and exactly once (`os.link`). Outcome is decided from the stream, not only from the exit code. | Verified by tests |
| One supervisor per run | `_exec` claims the run by writing its record to a temp file and publishing it as `exec.pid` with `link(2)` (fails if it exists), before the environment handoff; `exec.pid` is never visible half-written. A second `_exec`, or one on a finished run, is refused. | Verified by tests |
| Launching counts as active | A run with `spec.json`, no `exec.pid` and no `exit` reads `running` for 30 s (the launch timeout plus grace), then `died`. `wait` and `close --finished` do not treat a launching run as finished. | Verified by tests |
| A harness sees only the credentials it needs | The child environment is an allowlist: process basics (`PATH`, `HOME`, `USER`, `LOGNAME`, `SHELL`, `TERM`, `TZ`), locale (`LANG`, `LC_*`), XDG directories, TLS trust (`SSL_CERT_*`, `REQUESTS_CA_BUNDLE`, `NODE_EXTRA_CA_CERTS`, ...), proxies, plus the variables the adapter names (`inherited_env`, recorded by name in `spec.json`): Codex `CODEX_HOME` (auth is `$CODEX_HOME/auth.json`), Grok `XAI_API_KEY`, OpenCode the key variables of the model's provider read dynamically from `~/.cache/opencode/models.json` (filtered to credential-shaped names, excluding process/loader/harness overrides) unioned with a broad static table (`opencode/*` `OPENCODE_API_KEY`, `openrouter/*` `OPENROUTER_API_KEY`, `kimi-code-plan-*` `KIMI_API_KEY`, `huggingface/*` `HF_TOKEN`, ...; an unlisted provider without a cache entry gets none), Claude Code nothing (its login is under the real `$HOME/.claude`), Antigravity `DBUS_SESSION_BUS_ADDRESS` (keyring login). Then the adapter's `env_overrides`, which also unset by name the variables that would switch a new adapter's account or billing (Claude: `ANTHROPIC_API_KEY`, `CLAUDE_CONFIG_DIR`, `CLAUDE_CODE_OAUTH_TOKEN`, ...; Antigravity: `SSH_*`, `GEMINI_API_KEY`, `AGY_ADC_AUTH`, `AGY_LLM_GATEWAY_MODELS`; OpenCode: `OPENCODE_PERMISSION`). Every other caller variable is dropped, because a leaf's shell tool can print its environment to its provider. | Verified by tests (a sentinel caller secret is absent from the child, and cache-injected `OPENCODE_*`/`LD_*`/`PATH` names are filtered out) and live 2026-09-29 / 2026-11-29 |
| Supervision until the harness exits | Stop and timeout keep working after stdout closes. A supervisor failure (a recording error, for example) kills the harness group, records `failed` and still writes `exit`. A vanished terminal only stops rendering. If stray descendants hold stdout for 10 s after the harness exits, they are SIGKILLed and the run is `incomplete`. | Verified by tests |
| Bounded runs | `--timeout` defaults to 3600 s. `spec.json` records the effective value. | Verified by tests |
| `stop` without a supervisor | SIGTERM to the harness group, SIGKILL after 10 s. `stop` reports which signal ended the group and exits 1 if it survived. `close` keeps the window of a `died` run whose harness is still alive and says to `stop` it first. | Verified by tests (a SIGTERM-ignoring harness; a live harness behind a dead supervisor) |
| Unconfined writes need an opt-in | A write-mode run on a harness that cannot keep shell writes inside the workspace (Grok, OpenCode, Claude Code, Antigravity) is refused unless `--allow-unconfined-write` is passed; the refusal names the adapter's `write_confinement_gap`. `spec.json` records the choice. Only Codex confines them and takes no flag. Since 2026-11-15 Claude Code and Antigravity write leaves run their commands in the harness's sandbox, which holds for ordinary commands (`sb1-claude-rw-*`, `sb1-agy-rw-*`) but is not claimed as a boundary (see their sections). | Verified by tests, and live 2026-11-15 (`sb6-*`: both refused without the flag) |
| Setup checks in the leaf's own environment | After `prepare` and before `spec.json` exists, the adapter's `verify_run` gets the exact child environment (`child_environment` of the caller's) and the run's own files: Claude Code runs `claude auth status --json` (only `loggedIn` and `authMethod` are read, nothing is echoed), checks that its safety hooks can start, that a write-mode workspace holds no `PATH` entry, harness binary or hook file (they run outside the sandbox), and that a program started by `bwrap` can use a nested user namespace (what its sandbox helper needs), and sends the zero-cost initialize request, which must report `dontAsk`; Antigravity checks its leaf home, that its safety hook can start, and lists `agy models`; OpenCode runs `opencode models <provider> --verbose` to confirm the model exists and check supported `--variant` levels (writing a `no-variant` marker for models with `variants: {}` so `--variant` is omitted). A refusal, or any setup error, removes the run directory, so a refused start leaves nothing behind. | Verified by tests and live (Claude/agy probes 2026-11-13; OpenCode probe 2026-11-29) |
| Adapter veto | The supervisor passes every decoded stdout record, with the run's events so far, to the adapter's `veto`; a reason ends the harness group like a stop and records the run `failed`, with the reason in `notes`. Claude Code: init must show the leaf (tools, `dontAsk`, no MCP servers, skills or slash commands, the expected session) after a UserPromptSubmit safety hook ran, every executed tool call must follow a PreToolUse hook response, and a tool result saying the sandbox did not initialize ends the run. Antigravity: init must show the leaf agent, `proceed-in-sandbox` (agy reports that mode only where its terminal sandbox can start), and on a resume the requested conversation. OpenCode: on a resume, `sessionID` must match the requested session. Codex and Grok have none. | Verified by tests and live (`draft-agy-resume-mismatch-*`: ended at init, 0 tokens; `sb2-agy-noprofile-*`: an agy binary without an AppArmor profile, ended at init, 0 tokens) |
| Nothing of a run outlives it | After the harness group has ended (normal exit, stop, timeout, veto, supervisor failure, and `stop` of a run whose supervisor died), the core also ends every same-user process whose environment holds exactly the run's effective `TMPDIR` (SIGTERM, SIGKILL after 10 s) and notes it in `result.json`. Each signal goes through a pidfd opened before the process's environment is checked again, so a pid reused after the scan is never signalled. This reaches children that left the process group, such as agy's `run_command` children, which run in their own session. Not found: a process that removed or replaced `TMPDIR` before exec, or made itself non-dumpable, or another user's. | Verified by tests (a setsid'd child; bystanders whose `TMPDIR` shares the path prefix are left alone; a process without the run's `TMPDIR` is not signalled) and live (`draft-agy-rw-escape-*`: `bash -c` and `sleep 300` in their own session carried the run's `TMPDIR`; `stop` ended both) |
| Resumes of one session are serialized | `start --resume` takes an exclusive lock on the session (`<runs>/.locks/`, `flock`) from the busy check until `spec.json` exists, so a second start of that session, concurrent or later, sees the first as active and is refused. The full leaf argv is re-applied on every resume. | Verified by tests (two concurrent starts of one session: one created, one refused) |
| Large resumes are flagged, never refused | `start --resume` reads the latest finished `result.json` of the session on that harness and records its input tokens as `resume_prior_input` in `spec.json` and `status --json`; above `RESUME_INPUT_WARN` (1,000,000) it prints one stderr line `agentctl: large resume: …`. The launcher is shared by every session on the machine, so this is advisory; the rule to start fresh lives in SKILL.md. A session agentctl never ran has no record. | Verified by tests (2026-10-22) |

## Codex (`codex-cli 0.157.1`, ChatGPT-plan auth)

Version note (2026-09-30): on `codex-cli 0.159.2` a read-only leaf on `gpt-6.1-sol` at `low` ran `ok` (run `sol61-smoke-20260930T194900Z`: 22,963 input tokens, 11,264 cached, 78 output, 11 s). The rest of this section was not re-verified on 0.159.2.

Version note (2026-11-13): on `codex-cli 0.167.2`, four read-only and three write-mode leaf runs on `gpt-6-luna` and `gpt-6.1-terra` ran `ok` (runs `trial-u1-*`, `trial-u2-*` and `trial-u3-*` of 20261113; each write run changed only the file its brief named, plus the Python cache beside it). The rest of this section was not re-verified on 0.167.2.

Version note (2026-09-29): the CLI upgraded itself to 0.158.0 after the
verification below, so it was re-verified with a live leaf run on 0.158.0
(rollout `01a0ee7b-a4ad-7012-9e25-d9b09d200b5f`): the profile loads,
`multi_agent_version` reads `disabled`, the sandbox is read-only, the only
function calls are `exec`, and the session record contains no `web_search`,
MCP or `spawn_agent` mention; the model also reported no web tool. `web_search =
"disabled"` was added to the leaf profile the same day; the preflight requires it.
Malformed agent-role files without `name` emit startup error notices (fixing `name` in role TOML files drops notices to 0).
A trusted project's `.codex/config.toml` outranks `-p leaf` for every key: it can add an
MCP server, re-enable one the profile disables, or replace `developer_instructions`. It does
not outrank `-c`. Both were shown on 0.158.0 without a model turn: `codex mcp list` for MCP
servers, `codex debug prompt-input` for `developer_instructions`. The argv therefore repeats
every profile value as `-c` (current argv in `tests/fixtures/codex/ARGV.md`), with two
exceptions:
- `hooks.state` cannot be passed as `-c`. Its keys embed the hooks.json path, and a `-c`
  with such a quoted key is accepted but ignored: a wrong-typed value that the profile
  rejects passes as `-c`. A trusted project config can therefore re-enable a hook the profile
  disables, or add hooks of its own. This is a residual risk, project-overridable and
  unchecked: the preflight reads only the profile and `$CODEX_HOME/hooks.json`. Codex's
  app-server has a `hooks/list` method that reports effective hooks per cwd, but
  `codex app-server` does not accept `-p`, so its listing cannot include the leaf profile's
  hook states and cannot tell a hook the profile disables from one the project re-enabled.
  Run Codex leaves only in workspaces whose `.codex/` you trust not to define hooks.
  Narrowed 2026-11-15: five hooks planted in a trusted project were listed as `untrusted` and left no marker
  during a leaf run (Write confinement, below); a run after the owner approves such hooks was not tested. That
  a project config can re-enable one of the owner's hooks which the profile disables is still inferred, not
  tested.
- MCP server settings other than `enabled` (env, headers) are not repeated, so that server
  secrets never reach argv or `spec.json`. The profile must hold no other secrets, because
  every other value is repeated verbatim.

That an exec turn honors `-c` over the project layer is inferred from those two config
paths, not observed in a turn (no quota).

- **Command shape** (verified on 0.157.1 without the repeated profile values; exact current argv in `tests/fixtures/codex/ARGV.md`):

  ```
  codex exec --json -p leaf <-c KEY=VALUE for each leaf-profile value> --disable multi_agent_v2 \
    --ignore-rules -m M -c model_reasoning_effort=E -c model_reasoning_summary=auto -s read-only|workspace-write \
    [-c sandbox_workspace_write.exclude_slash_tmp=true] \
    -C CWD --skip-git-repo-check [--output-schema <run>/schema.json] -o <run>/codex-last-message.md -  < prompt.txt
  ```

- **Effort**: `low | medium | high | xhigh | max`. The catalog also lists `ultra` for Astra, the Sols and the Terras; agentctl does not accept it, because the Codex docs say ultra "uses subagents" and a leaf must not delegate.
- **Leaf switch** (verified):
  - The profile `-p leaf` (`~/.codex/leaf.config.toml`), every profile value repeated as `-c` (see above; this includes `agents.enabled=false`), and `--disable multi_agent_v2`. A missing profile would fall back to the base config silently, so the preflight refuses it.
  - Smoke rollout: `multi_agent_version: "disabled"` and 0 `mcp_tool_call`.
  - The adapter **fails closed** before launch when:
    - the profile file is missing;
    - any of `agents.enabled`, `features.memories`, `features.plugins`, `features.apps`, `features.goals` or `skills.include_instructions` is not `false`, or `web_search` is not `"disabled"`;
    - a profile key cannot be repeated as `-c` (a non-bare key outside `hooks`);
    - `codex mcp list --json` fails, prints something other than a JSON list, prints a server without a name, or reports any server not `enabled: false`. The listing runs with the run's own leaf flags (`-p leaf`, every `-c`, `--disable multi_agent_v2`) and from the workspace directory, so it sees the workspace's trusted `.codex/config.toml` exactly as the run will. The feature toggles matter: without them the listing includes the plugin-provided `cua_repl` and `codex_app` servers (verified 2026-09-28). App connectors (`features.apps`) do not appear in `mcp list`; the required `features.apps = false`, repeated as `-c`, is what keeps them off.
    - the profile's `[hooks.state."<hooks.json>:<event>:<group>:<hook>"]` entries do not match `$CODEX_HOME/hooks.json`. An entry that points at a hook that no longer exists fails, and so does any non-safety hook left enabled. PreToolUse and UserPromptSubmit are the safety hooks and stay on. The current profile passes (checked 2026-09-28). This check reads only the profile and `$CODEX_HOME/hooks.json`; see the hooks exception above.
- **Read-only**:
  - `-s read-only --ignore-rules` is **ENFORCED** by the kernel: `printf x > f` fails with "read-only file system" (verified).
  - **Without `--ignore-rules` the user's execpolicy allow-rules bypass it** (`git commit` succeeded, verified).
  - Codex's own host-side git calls may refresh `.git/index` mtime (harmless).
- **Write confinement**: `workspace-write` with the `$TMPDIR` and `/tmp` exclusions blocked a write outside the repo (verified).
  - **The owner's hooks run outside that sandbox, through `PATH`.** Verified 2026-11-15: with a workspace folder first on `PATH`, Codex ran stand-ins for `uv` and `python3` from it for configured safety hook scripts under the label `unconfined`, and they wrote outside the workspace; the same workspace-write leaf created a file in that folder. So a write-mode start is refused when a `PATH` entry, the Codex binary or a path word of a kept hook command is reached through the workspace (`refuse_exposed_workspace`, the check described under Claude Code, "What does run outside it", with the same limits); see Open issues, item 19.
  - **A hooks file in the workspace's `.codex/`, the route that ended Antigravity's write claim, was not reproduced on Codex.** Tested 2026-11-15 on 0.169.0:
    - The workspace's top-level `.codex` is read-only inside the workspace sandbox, also when it does not exist yet, and so is `.git/hooks` (probed under `codex sandbox -P :workspace`). A write leaf in a trusted project got `read-only file system` from its shell and `patch rejected: writing outside of the project` from `apply_patch`.
    - Hooks planted beforehand in that trusted project's `.codex/hooks.json` are listed by the app-server's `hooks/list` with source `project` and trust `untrusted`, and left no marker during a leaf run. For a project that is not trusted, `hooks/list` shows no hook from its file.
    - A leaf can create `.codex/` in a subfolder of its workspace. `hooks/list` shows hooks planted there for a session whose working folder is that subfolder, also as `untrusted`, and a leaf started in that subfolder left no marker either (run `cxh2-sub-20261115T185353Z`).
    - Five `[hooks.state."<key>"] trusted_hash` tables written into that subfolder's `.codex/config.toml`, with the key and hash that `hooks/list` reports, left the hooks `untrusted` (`self_trust-2026-11-15.txt`). The owner's own approvals are stored as such tables in `$CODEX_HOME/config.toml`.
    - UNTESTED: a run after the owner approves a project hook; an interactive session in such a subfolder, where the owner could be asked to approve the planted hooks; other ways to approve a hook; a hooks file the owner had approved and a leaf then changed.
    - The same fixed-command probes allowed writing the workspace's `AGENTS.md`, which later Codex sessions there load as instructions. That is a write inside the workspace, not a way out of the sandbox; its effect on later sessions was not tested.
  - agentctl now excludes only `/tmp`. `$TMPDIR` is agentctl's private per-run `<run>/tmp`, outside the workspace, and stays writable so that mktemp, pytest, uv and pip work. The writable roots are therefore the workspace plus that private directory.
  - This configuration ran live on 2026-11-15 (`cxh1-trusted-*`: `workspace-write` with `exclude_slash_tmp=true`); the `/tmp` exclusion and the private `$TMPDIR`'s writability were not probed directly.
  - Network stays on in workspace-write (`network_access=true` in the base config). The offline variant `-c sandbox_workspace_write.network_access=false` is UNVERIFIED.
- **Loaded context**: `~/.codex/AGENTS.md` and repo `AGENTS.md` are always loaded; the only way to drop them would be a different `CODEX_HOME` (untested). The profile hides memory, MCP, plugins and skill listings, and the Stop/TTS, update and notify hooks. Verified for a workspace without its own `.codex/config.toml`; with one, every value but the hook states is still enforced by the repeated `-c` values, and the hook states are not.
- **Headless safety**: `approval_policy=never` comes from the base config, so exec never prompts. Stdin is a file. Never pass `--dangerously-bypass-approvals-and-sandbox`.
- **Resume**: `codex exec <all leaf flags> resume <id> --json -o … -`.
  - Measured 2026-10-22: a gpt-6-astra thread resumed three times (plan reviews R0, R0b, R0c, run outside agentctl) cost 5,597,212, 6,661,731 and 6,991,503 input tokens per turn (5.12M, 6.09M, 6.40M cached); a gpt-6.1-sol session resumed three times through agentctl (`plan-review-sol-r0b/r0c/r0d-2026102*`) cost 1,701,775, 2,644,156, 3,301,652 and 3,855,849 input tokens across its four turns (93-95% cached). The history is re-sent in full every turn.
  - Verified: a bare resume loses every leaf setting.
  - Verified: two concurrent resumes of one thread fail with "active writer".
  - UNVERIFIED: agentctl's exact resume argv, with `--disable`, the repeated `-c` values and `--skip-git-repo-check` before `resume`, has not been run live.
- **Events**:
  - `thread.started.thread_id` gives the session id.
  - `item.*` `command_execution` gives commands. The display strips the `zsh -lc` wrapper.
  - `agent_message` gives assistant text. `reasoning` gives the thinking summary.
  - `item.completed` of type `error` carries non-fatal notices: 48 "malformed agent role" notices per run, which the renderer collapses.
  - `turn.completed.usage` gives usage (input includes cached) and is the done signal.
  - **Outcome**: nonzero exit or an error event → failed; no `turn.completed`, or a completed turn with no final message → incomplete; otherwise ok. Codex exits 0 on a refusal too, and a refusal worded as ordinary text still reads ok: the stream has no refusal marker, so read `final.md`.
  - **Sandbox-denied commands emit no item** (verified). The full record is only in the rollout, `~/.codex/sessions/…/rollout-*-<id>.jsonl`. Counting denials from the rollout is not implemented.
- **Overhead**: the fixed context per run is about **11.5k input tokens** with the leaf profile (trivial run). The smoke run (one tool call) used 23,243 input tokens, 11,008 of them cached, and 45 output tokens, in 4.6 s.
- **Billing and data**: billed to the ChatGPT plan, and no cost is reported. Training and retention follow the ChatGPT account settings: UNVERIFIED, because the CLI does not expose them.

## Grok (`grok 1.0.41`, `XAI_API_KEY`)

- **Command shape** (verified by the smoke run):

  ```
  grok --prompt-file <run>/prompt.txt -m M --reasoning-effort E --output-format streaming-json --cwd CWD \
    --session-id <run uuid> | --resume <id>  --sandbox read-only|workspace --always-approve --no-subagents \
    --no-plan --disable-web-search --disallowed-tools Agent,spawn_subagent,workflow,scheduler_create,scheduler_delete,scheduler_list,update_goal,image_gen,image_edit,image_to_video,reference_to_video,ask_user_question \
    --deny 'Bash(<cli>)' --deny 'Bash(*/<cli>)' --deny 'Bash(*/<cli> *)'  (for cli in claude codex grok agy opencode oracle) \
    [--json-schema JSON]  < /dev/null
  ```

- **Environment**: `HOME=<run>/home` (empty), real `GROK_HOME`, `GROK_CLAUDE_{SKILLS,AGENTS,RULES,MCPS,HOOKS}_ENABLED=false`, `GROK_MEMORY=0`, `GROK_WORKFLOWS=0`, `GROK_DISABLE_AUTOUPDATER=1`. An inherited `GROK_SANDBOX` is unset.
- **Effort**: validate against the selected model's catalog, not the CLI-wide
  union. Grok 4.7 supports `low | medium | high | xhigh`; `max`, `none` and
  `minimal` are not valid for that model. Always pass the requested supported
  effort explicitly because the user's config defaults to `xhigh`. A CLI flag
  is requested effort, not runtime-observed effort.
- **Native Grok distinction** (installed guide, 2026-11-25): a native child omits
  the built-in agent type to choose the default; explicitly naming a built-in
  can be rejected. On an all-xAI catalog inheritance can hide the model field;
  pass an override only when the live tool exposes it and the request needs it.
  Native effort/depth is advisory unless the effective setting is observable.
  This does not change the external CLI's model-and-effort request contract.
- **Leaf switch** (verified): the smoke session's `tool_definitions.json` contains `run_terminal_command, read_file, search_replace, list_dir, grep, todo_write, monitor, search_tool, use_tool, enter_plan_mode, exit_plan_mode, send_feedback, write`.
  - It has no spawn, workflow, scheduler or web tools, and no `update_goal`.
  - `chat_history.jsonl` has 0 `~/.agents/skills` entries, because of the empty HOME.
  - **Nested AI CLIs** are refused by `--deny` rules in both modes. Verified 2026-09-28 (`fixtures/grok/leaf-guards-probe.jsonl`): `grok --version` was refused with 'deny rule on bash matching "grok"', and `/home/…/codex --version` with 'matching "*/codex *"'.
    - Grok checks deny rules against every chained segment (`;`, `&&`, `|`) and inside `bash -c` scripts.
    - They are patterns, not a sandbox: a command substitution, or an interpreter such as `python -c "os.system('grok')"`, can still get through (UNVERIFIED which of these Grok's parser catches). In read-only mode, child network is denied as well.
  - **`use_tool` cannot reach `spawn_subagent`** (verified, same probe). `search_tool` found no hidden tools, and `use_tool` refused with "'spawn_subagent' is not a valid MCP tool name", because it dispatches only MCP `server__tool` names. `use_tool` therefore stays available.
- **Read-only**: `--sandbox read-only` (bubblewrap) is **ENFORCED**, but only because TMPDIR sits outside the workspace. Verified: the write tool got EACCES, `touch` got EACCES, and child network is blocked. With `$TMPDIR` containing the repo, both writes succeeded.
- **Write confinement**: **NOT confined**. `--sandbox workspace` also grants writes to `~/.grok` and to temp dirs, and writes outside the cwd were not tested live. Write runs need `--allow-unconfined-write`. With the empty HOME, child shells lose git identity and caches (UNVERIFIED impact).
- **Loaded context that remains**: `~/.grok/rules/*.md`, `~/.grok/skills` (including the `oracle` symlink) and bundled skills. Removing them would need a separate `GROK_HOME`, which would break session history and resume.
- **Headless safety**: always pass `--always-approve`. With `--permission-mode default`, the first write is auto-cancelled and the turn ends with `stopReason: "cancelled"` **and exit 0** (verified). The adapter maps that to `cancelled`.
- **Resume**: `--resume <id>` instead of `--session-id`, with the same argv. Verified in the discovery run; not run live through agentctl.
- **Events**:
  - `thought` and `text` are token deltas, which the renderer streams inline.
  - `final.md` retains every assistant `text.data` segment across tool events, separated by blank lines. It may include progress commentary. Only native text deltas contribute: cumulative assistant/result snapshots and server-sent event (`stream_event`) copies are ignored, preventing duplicate output. Other adapters retain their own closing-message behavior. Covered by synthetic replay tests; no new model call was used for this change.
  - A `tool_call` whose `toolName` is `run_terminal_command` marks the start of a command.
  - Only a `tool_call_update` with status `completed` or `failed` is terminal; `in_progress` updates carry a placeholder `exit_code: 0`.
  - Per-response `usage` events precede `end`, the last line. `end` carries `stopReason`, `sessionId`, the total `usage` and `total_cost_usd`, and it replaces the running sum.
  - Input = `input_tokens` (uncached) + `cache_read_input_tokens` + `cache_creation_input_tokens`.
- **Outcome**: `end_turn` → ok; `cancelled` → cancelled; `max_tokens` or `max_turn_requests` → incomplete; `refusal` → failed; no `end` → incomplete.
- **Overhead**:
  - The fixed context is about **11.4k prompt tokens per model call** with the empty HOME. That is the discovery run's first call; without the override it is about 19.5k.
  - The smoke run used 2 model calls: 22,858 input tokens (2,688 cached) and 81 output tokens, costing $0.0287, in 2.7 s.
  - Every tool round-trip re-sends the context, so budget about 11–23k input tokens for a trivial Grok run.
- **Billing and data**: per token on the xAI API. The xAI docs FAQ says xAI stores requests for 30 days and does not train without permission. The account's ZDR setting is UNVERIFIED, because the CLI does not expose it headless.

## OpenCode (`opencode 1.18.31`, updated 2026-11-29)

- **Command shape** (verified by smoke and resume runs):

  ```
  opencode run --pure --format json --thinking --agent leaf-ro|leaf-rw -m provider/model [--variant E] \
    --dir CWD --title UNIT [-s <sessionID>]  < prompt.txt
  ```

  The binary is resolved from PATH, falling back to `~/.opencode/bin`. `preflight` requires `provider/model` form.
- **Effort**: `--variant`, which agentctl accepts as `none | minimal | low | medium | high | xhigh | max`. The supported set is per model, verified at start via `opencode models <provider> --verbose` (`.variants`). Live probe 2026-11-29 proved that `opencode run ... --variant bogus_xyz` silently ignores unsupported variants and exits 0, so `verify_run` refuses unlisted models or unsupported efforts before launch. For models with empty `variants: {}` (e.g. `opencode/nemotron-3.5-lightning-free`), `verify_run` requires `--effort none` and writes `opencode-no-variant` so `build_argv` omits `--variant` (live probe showed `--variant none` on a `variants: {}` model only echoes `"variant": "none"` into metadata while reasoning still runs). Models that explicitly list `"none"` in `.variants` (e.g. `opencode/hy4-flash-free`) receive `--variant none`.
- **Environment & config isolation**:
  - `OPENCODE_CONFIG=<run>/opencode.json` and `OPENCODE_CONFIG_CONTENT` set to the exact same JSON (`"mcp": {}`, `share: "disabled"`, `autoupdate: false`, `snapshot: false`, `lsp: false`, `formatter: false`).
  - `OPENCODE_CONFIG_DIR=<run>/opencode-config` (per-run empty 0700 directory) and `OPENCODE_DISABLE_PROJECT_CONFIG=1` (verified 2026-11-29 against a scratch repo holding hostile project `opencode.json` MCPs, `.opencode/agents/leaf-ro.md`, and `.opencode/plugins/dummy.js`: without `OPENCODE_DISABLE_PROJECT_CONFIG=1`, the project `opencode.json` injected its `mcp` entry despite `OPENCODE_CONFIG_CONTENT`; with `OPENCODE_DISABLE_PROJECT_CONFIG=1` and `OPENCODE_CONFIG_DIR`, `debug config`, `debug agent leaf-ro`, and `mcp list` ignored all three and the plugin did not execute, while `opencode models` kept working).
  - `OPENCODE_DISABLE_CLAUDE_CODE=1` and `OPENCODE_DISABLE_EXTERNAL_SKILLS=1` (verified: skills drop from 110 to 1, and `~/.claude/CLAUDE.md` is not loaded).
  - `OPENCODE_PERMISSION` is unset.
  - Provider credential env vars are inherited dynamically via `opencode_provider_env_keys` from `~/.cache/opencode/models.json` (filtered to valid env names and stripped of `OPENCODE_*`, `LD_*`, `DYLD_*`, `PYTHON*`, `NODE_*`, `SSH_*`, `TMUX*`, `XDG_*`, `PATH`, `HOME`, `SHELL`, etc.), unioned with `OPENCODE_PROVIDER_KEYS` static fallbacks.
- **Leaf switch** (verified): delegation, skills, questions and web tools are denied and **removed from the tool list**. No task event appeared, even when the model was asked to delegate. Repo `AGENTS.md` is still loaded, on purpose.
- **Read-only** is **ENFORCED for the edit, write and patch tools**. The shell rule is `bash: {"*": "deny", "pwd": "allow"}`: only the literal `pwd` runs.
  - Verified: `touch f`, `pwd > f`, `pwd; touch f` and `pwd && echo x > f` were all denied and no file was created (`fixtures/opencode/readonly-probe-v3-pwd-only.jsonl`).
  - A plain `"bash": "deny"` removes the bash tool, and **OpenCode Zen's free tier then returns 403 "free tier can only be used from within OpenCode"** (verified 2026-09-28, `fixtures/opencode/free-tier-403-bash-removed.jsonl`).
  - Read-only OpenCode units therefore cannot run `git log` or similar. They read through the read, glob, grep and list tools.
  - The spec's pattern allowlist (`git log*`, `cat *`, and so on) was rejected. It is pattern-enforced only, and `git diff` or `git show` can run repo-configured external programs.
- **Write confinement**: **NOT confined**. The edit tools are confined to the workspace (`external_directory: deny`), but bash is not: `echo hi > ../x` succeeded (verified). Write runs need `--allow-unconfined-write`. The write agent denies `<cli>*` and `*/<cli>*` for `NESTED_AGENT_CLIS` plus `*agentctl*`; this is pattern-level only.
- **Headless safety**: a permission set to `ask` is auto-rejected under `run` and does not hang. The turn ends with its last `step_finish.reason == "tool-calls"`, no text and **exit 0**. The adapter reports that as `incomplete`. The leaf config uses only `allow` and `deny`. Never pass `--auto`.
- **Resume**: `-s <sessionID>` (`--fork` to branch). Verified live through `agentctl` on 2026-11-29 (`deepseek-v4.1-flash-free` turn 1 `low` -> turn 2 `high`). A missing session ID (`-s ses_nonexistent_probe_id`) exited 1 with `Error: Session not found`; `veto()` and `outcome()` also fail the run if `sessionID != spec.resume`.
- **Structured output**: there is no headless flag, so agentctl refuses `--schema`.
- **Task routes**: OpenCode has no built-in routes; pass explicit `--model provider/model` and `--effort`, or define custom routes in `~/.config/agentctl/routes.json` (`$AGENTCTL_ROUTES_FILE`).
- **Events & runtime identity**:
  - `step_start` carries `sessionID`; parts carry `part.messageID`.
  - `text` holds whole text parts.
  - `tool_use` is emitted once, at completion. The bash exit code is in `state.metadata.exit`; a denial puts its text in `state.error`.
  - `step_finish` holds `reason`, the tokens and the cost. Usage is summed over steps, and input = `input` + `cache.read` + `cache.write`.
  - `error` gives `error.data.message`, with exit 1.
  - `run_and_publish` calls `opencode export <sessionID>` (best-effort, non-fatal fallback on error) and extracts `observed_model` (`providerID/modelID`) and `observed_effort` (`variant`) strictly from assistant messages whose `info.id` matches `part.messageID` observed in this run's `events.jsonl` (so resumed runs never mix earlier turns' settings).
- **Overhead**: the fixed context per run is about **5.2k input tokens** (trivial run). The smoke run used 10,801 input tokens (5,233 cached) and 96 output tokens, $0, 4.9 s.
- **Billing and data**:
  - **Policy enforced in code**: agentctl refuses these model ids without `--allow-training-data`, because they train on inputs:
    - any id containing `contributor` or `big-pickle`;
    - `free` as a separate token, delimited by `-`, `:`, `/`, `_` or `.`. That covers `-free`, OpenRouter `:free` and `vendor/free`, but not `freeform`.

    Use such models on public or synthetic inputs only.
  - OpenCode Zen's free models are free (`opencode models opencode` on 2026-11-29 lists `deepseek-v4.1-flash-free`, `beam-free`, `flint-40b-free`, `hy4-flash-free`, `iceman-free`, `mimo-v2.6-flash-free`, `nemotron-3.5-lightning-free`, `nemotron-3.5-super-vl-free`, `seaglass-alpha-free`, `tidepool-alpha-free`, `big-pickle`). `muse-spark-1.3-contributor-free` was removed (`opencode/muse-spark-1.3-contributor-free` returned 400 on 2026-11-14 and is no longer listed).
  - Non-Zen paid providers configured via env on this host (`openrouter`, `google`, `xai`, `nvidia`, `moonshotai`, `kimi-code-plan-global`, `huggingface`, `gitlab`, `sakana`, `thinkingmachines`) are available when their API key is present in the caller environment.
  - OpenRouter `meta/muse-spark-1.3[-contributor]` returns 403 until the 18+ attestation is completed on the OpenRouter account (verified 2026-09-28). Plain `muse-spark-1.3` is not used for training (per Meta's docs as quoted by OpenRouter; medium confidence).

## Claude Code (`claude 2.1.323`; sandbox verified on 2.1.325, claude.ai subscription login)

The spec was written on 2.1.323; the CLI updated itself to 2.1.325 before the draft runs, with identical `--help` text. Every live fact below marked "draft run" is from 2.1.325.

- **Command shape** (exact argv in `tests/fixtures/claude/ARGV.md`, checked against the code by a test):

  ```
  claude -p --output-format stream-json --verbose --include-partial-messages --include-hook-events \
    --session-id <run uuid> | --resume <id>  --model M --effort E --setting-sources "" \
    --disable-slash-commands --strict-mcp-config --settings <run>/claude-settings.json \
    --tools Bash,Read,Grep,Glob  [write: --tools Bash,Read,Grep,Glob,Edit,Write --allowedTools Bash,Edit,Write] \
    --permission-mode dontAsk --permission-prompts none [--json-schema '<schema>']  < prompt.txt
  ```

  - The binary is resolved from PATH, falling back to `~/.local/bin`; the resolved versioned path is pinned in `spec.json`.
  - No `--max-turns` and no `--max-budget-usd` is passed: agentctl's `--timeout` bounds the run, as for every harness. No `--add-dir` is passed either (see read-only).
- **Environment**:
  - The real `HOME`: the subscription login lives under `$HOME/.claude`, and a separate `CLAUDE_CONFIG_DIR` loses it (spec §1, verified).
  - Set: `SHELL=/bin/bash` and `CLAUDE_CODE_SHELL=/bin/bash` (the caller's zsh re-exported `TMPDIR` in every Bash command, verified W04/W05), `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`, `CLAUDE_CODE_EFFORT_LEVEL=E` (outranks every other effort source, verified W09), `CLAUDE_CODE_DISABLE_CLAUDE_MDS=1`, `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`, `DISABLE_AUTOUPDATER=1` (UNVERIFIED that it stops a mid-run update).
  - Unset by name: `ANTHROPIC_API_KEY` (in `-p` it would silently switch billing to the API), `ANTHROPIC_AUTH_TOKEN`, `CLAUDE_CODE_OAUTH_TOKEN`, `CLAUDE_CONFIG_DIR`, the Bedrock/Vertex/Foundry switches, `ANTHROPIC_PROFILE`, `CLAUDECODE`, `CLAUDE_CODE_SESSION_ID`, the messaging socket and token, `CLAUDE_CODE_SAFE_MODE` (it would turn the safety hooks off) and `CLAUDE_CODE_SIMPLE`.
- **Effort**: `low | medium | high | xhigh | max`. `ultracode` is refused (it turns on dynamic workflows).
  - The start refuses a model whose resolved initialize entry does not list the effort (`claude-opus-4-6` has no `xhigh`; Claude Code would substitute another level without a message). The original alias check was verified live (zero-cost); full-ID normalization is a later validation change, not a live inference measurement.
  - The launcher matches each alias or full ID against the catalog. An ID outside
    that catalog still passes this check for compatibility. Its supported and
    effective effort remain unknown. Older receipts predate full-ID matching.
- **Leaf switch** (verified):
  - `--setting-sources ""` loads no user, project or local settings, so none of the owner's settings, hooks, plugins, CLAUDE.md, rules, skills or agents load. `--disable-slash-commands` and `--strict-mcp-config` are passed, and CLAUDE.md and auto memory are also off by environment. The tool list is exactly `--tools`: no Agent, Workflow, Skill, Task, Cron, Monitor, SendMessage or web tools.
  - **Not `--safe-mode`** (the spec's recommendation): it also turns off hooks defined in the `--settings` file. Verified 2026-11-13 at zero cost: a SessionStart hook in the per-run file did not run under `--safe-mode`, and ran without it, while the owner's own hooks stayed off.
  - **Context check**: 0 hits for user `CLAUDE.md` markers, custom orchestration/memory/MCP rules, or marker lines placed in the workspace's own `CLAUDE.md` and `AGENTS.md`. No `.handoffs/` and no `.claude/` appeared in the workspace.
  - **Workspace customizations do not load**: a read-only leaf in a repo whose `.claude/settings.json` hooks and `.mcp.json` server each touch a marker created no marker, and the repo's `CLAUDE.md` token was absent from its answer.
  - `init.plugins` still lists four built-in plugins (`cc-plugin-agents-md`, `-telemetry`, `-privacy`, `-plugin-authoring`); the workspace AGENTS.md marker did not reach the context.
  - **The init veto** ends the run unless init shows exactly the expected tools, `dontAsk`, no MCP servers, no skills or slash commands, no plugin outside the built-ins (`path` other than `builtin`; `--safe-mode` used to guarantee none), and the expected session id.
  - **Nested AI CLIs**: refused by `Bash(<cli>)`, `Bash(<cli> *)`, `Bash(*/<cli>)`, `Bash(*/<cli> *)` deny rules for claude, codex, grok, agy, opencode, oracle and `*agentctl*`. In read-only mode everything outside the built-in read-only set is refused anyway (`agy --version` and `bash -c 'codex --version'` refused). In write mode the rules are patterns: `bash -c 'opencode --version'` and a python `subprocess.run(['agy', ...])` got through.
- **Safety hooks (optional opt-in via `~/.config/agentctl/config.json`)**:
  - **Which**: by default (`config.json` unset or `claude_hooks` omitted), Claude leaves run with `hooks: {}` using Claude Code's native Bubblewrap sandbox, deny rules, and read-only tool allowlist (`--tools`) — no host hook scripts are required. When `claude_hooks` IS configured in `~/.config/agentctl/config.json`, `agentctl` copies the specified `required` and `optional` hook entries from `~/.claude/settings.json` (or configured `source`), adding `onFailure: "block"`, failing closed if any required hook is missing or conditional, and enforcing matching `PreToolUse` / `UserPromptSubmit` hook responses per run.
  - **Refusals** (when `claude_hooks` is configured): the start is refused when a required entry is missing; when a safety hook could not guard every call (`async` or `asyncRewake` run it in the background, `if` skips it for some calls, and a PreToolUse matcher other than none, `""`, `"*"` or `".*"` leaves tools out); or when a leading `env`, or the hook's program, is not on the leaf's PATH, or a path the command names does not exist. A safety hook is recognized by the script its command runs (`hook_script`, first `.py` word that is not `NAME=value`). Commands are never echoed in errors in case they contain credentials.
  - **Runtime proof** (when hooks are active): with `--include-hook-events`, the UserPromptSubmit hook response arrives before init, and PreToolUse responses arrive between each `tool_use` and its result. The veto ends a run whose init came without configured UserPromptSubmit responses, or in which a stretch of tool calls executed with fewer PreToolUse responses than one per configured safety hook per executed call.
  - **Verified hook blocking** (write mode, hooks configured): `pre_tool_use.py` blocked disallowed `rm -rf` outside scratch ("Recursive deletion outside scratch directories ... prevented"), and `guard_global_rules.py` denied copies/edits of protected user dotfiles (`source: "hook"`, `denied`).
- **Secret files**: the per-run settings deny `Read(*.env)` and `Read(*.env.*)` and carve `Read(!*.env.example)` back out. These are the same name shapes as the OpenCode leaf (`SECRET_FILE_READS`).
  - A bare name matches at any depth under the cwd. Per the docs, `Read` rules also cover Grep, Glob and the file commands Claude Code recognizes in Bash (`cat`, `head`, `tail`, `sed`, `tee`, redirections), but not a script that opens the file itself.
  - Verified 2026-11-13 with hooks removed (`live/rules-only/`): the Read tool and `cat config/<dotenv>` were both refused by rule, and the `.example` file read.
  - With hooks (`draft-claude-ro-secrets-*`): the Read was refused by the rule before any hook ran, `cat` was blocked by `pre_tool_use.py`, and the `.example` file read.
  - The rules are cwd-relative: outside the workspace, only the owner's `pre_tool_use.py` blocks dotenv names (write mode only; read-only cannot read outside the workspace).
- **Bash sandbox** (required since 2026-11-15; settings in `claude_sandbox`): `enabled`, `failIfUnavailable`, `allowUnsandboxedCommands: false`, `autoAllowBashIfSandboxed: false`, `network: {strictAllowlist: true, allowedDomains: []}`, and for read-only `filesystem.denyWrite: [<workspace>]`.
  - **What it does on Linux**: every Bash command runs in bubblewrap. Verified live on 2.1.325:
    - A write outside the workspace fails with "Read-only file system", also through `cd .. && touch outside/x` and a python write after `os.chdir('..')`, the two holes of the permission layer.
    - `curl` is refused by the sandbox proxy ("host is not on the allow list").
    - Creating a Unix socket fails, so the Docker socket, the tmux server and the session bus are out of reach; creating a user namespace fails.
    - With `denyWrite` on the workspace, `touch`, `mkdir` and `git log --output=` in it fail with "Read-only file system" (probed with Bash auto-allowed; in a real read-only leaf the permission layer refuses them first).
    - Writable in write mode: the workspace, `.git` included (`git add` worked), and the per-user temp folder under the run's `TMPDIR`.
  - **No Bash command runs outside it**: `allowUnsandboxedCommands: false` makes Claude Code ignore the `dangerouslyDisableSandbox` parameter, and no command is excluded.
  - **What does run outside it**: any configured safety hooks and Claude Code's own helper programs, which are found through `PATH`. Verified 2026-11-15: with a workspace folder first on `PATH`, hooks ran stand-ins for `uv` and `python3` from it under the label `unconfined`, and those wrote outside the workspace. A write-mode leaf can put such a file there, so `require_unexposed_programs` refuses a write-mode start when a lookup of one of these paths passes through the workspace (`workspace_exposure`): a `PATH` entry (an empty or relative entry is the working folder; an absent `PATH` has none), the harness binary, and every word of a configured safety hook command that is written as a path, meaning it begins with `/`, `./` or `../`. The lookup is followed one link at a time (`link_walk`, verified across ~3,600 path cases against `os.path.realpath`; it may conservatively over-refuse where a folder lacks search permission or exceeds `LINK_LIMIT`, and passes nothing for `/`), so a link inside the workspace that points out of it counts, also in the middle of a chain. A start is also refused when a hook's script is not an absolute-path word of its own. Read-only needs no such check because its workspace is read-only in the sandbox.
  - **What the sandbox write-protects inside the workspace by itself**: `.git/config`, `.git/hooks`, `.mcp.json`, `.claude/settings.json`, `.claude/settings.local.json`, `.bashrc` and `.gitmodules` were read-only, and `.claude/skills`, `.claude/commands` and `.claude/agents` could not be created. `CLAUDE.md` could be created; leaves do not load it.
  - **Host requirement**: the sandbox's helper needs capabilities in a nested user namespace inside bubblewrap. Ubuntu's default AppArmor profile for `bwrap` denies them; then Claude Code still starts and refuses every command. `require_sandbox` tries that step at no cost (`bwrap --dev-bind / / --unshare-user -- python -c ...`) and refuses the start with the host's own error. The host fix is under Open issues, item 1.
  - **A sandbox that fails later ends the run**: an error beginning “Sandbox is required” ends the run as `failed` and records the error in its notes.
  - **Linux bridge socket paths**: Claude 2.1.332 constructs Bash sandbox bridge sockets under the host process’s `TMPDIR`. Agentctl leaves 72 bytes for the directory, allowing room for the longest bridge socket name and a terminating byte. Longer runs get a private physical directory under `$AGENTCTL_SHORT_TMP_ROOT`, `$XDG_RUNTIME_DIR`, or `/var/tmp/`. The run’s `tmp` link points to that directory. The launcher retains the target contents with the run, subject to the chosen filesystem’s retention policy. Include the target when archiving or retiring the scratch. The effective path is recorded once and used for startup and process cleanup. `XDG_RUNTIME_DIR` also applies to a separate Claude socket mechanism.
  - **Side effect**: after a write-mode run the workspace held an empty `.claude/.cc-writes/` folder (seen once, `sb1-claude-rw-*`; git does not list it).
  - **Archived runs**: `status` and `wait --keep-window` can read a copied run. The stop and supervisor commands require the original directory for runs with short scratch because the recorded temporary path identifies the original run's processes.
- **Read-only** (the permission layer, inside the sandbox):
  - **Mechanism**: no Write or Edit tool, `dontAsk` and no allow rules, so only commands in Claude Code's built-in read-only set run. Verified W02, W11 and draft run `draft-claude-ro-probe-*`: the Write call got "No such tool", and `touch` inside and outside, `agy --version` and `bash -c 'codex --version'` were refused. The workspace and `outside/` were unchanged, and `subagent_stats.spawned` was 0.
  - **Limits a caller will hit**:
    - A read-only leaf **cannot read outside the workspace** (no `--add-dir` is passed; a read outside is refused).
    - Briefs should **not ask it to print exit codes with `$?`**: `cmd; echo "exit=$?"` was refused (spec W02).
    - **`git -C <dir> ...` is refused** by the read-only command check (`subcommandResults`) where plain `git log` runs: the model wrote it in `draft-claude-ro-smoke-*` and `draft-claude-ro-secrets-*`, and both were refused; plain `git log` from the working directory ran (`draft-claude-ro-probe-*`, `live/rules-only/`). **Briefs must tell the leaf to run git from its working directory, without `-C`.**
    - **The owner's PreToolUse safety hooks must match every tool** (their matcher is `""` today). If one is narrowed to some tools, made conditional or moved to the background, the start is refused with the hook named: the runtime count needs one response per hook for every call.
    - Its child network is blocked twice: no network command is in the read-only set, and the sandbox has no network.
  - The read-only command set stays the first layer (`autoAllowBashIfSandboxed: false` keeps sandboxed commands in the permission flow): in `sb1-claude-ro-*`, `ls`, `git log` and `rg` ran, and `touch`, `git log --output=` and `curl` were refused by it before reaching the sandbox.
- **Write confinement**: **not claimed as a boundary**, so write runs need `--allow-unconfined-write`. The Bash sandbox keeps shell commands inside the workspace and off the network, and `blockWritesOutsideWorkingDirectories` does the same for the Write and Edit tools (spec W04). What is not established: that nothing Claude Code or the owner's hooks run outside the sandbox can be replaced from inside it. The start check for that (`workspace_exposure`, above) failed five review rounds, the last one only on inputs where it refuses more than needed; it stays as a refusal that the flag does not waive, and no boundary rests on it.
  - Before 2026-11-15, without the sandbox, `cd .. && touch outside/x` and a python write after `os.chdir('..')` wrote outside the workspace and child network was open (spec W04–W06). Both writes now fail (`sb1-claude-rw-*`).
  - A write-mode leaf can still start other AI CLIs through `bash -c` or an interpreter: the deny rules are patterns. Inside the sandbox they have no network, so none can reach its model (not tested per CLI).
- **Headless safety**: `dontAsk` denies anything needing approval at once, and `--permission-prompts none` removes the question tool. A denial does not end the run: the model carries on, the run ends `ok`, and the count shows as a `permission denials: N` note in the window and in `result.permission_denials`.
- **Resume**: `--resume <id>` with the full argv, settings file and environment again; the init veto requires `init.session_id` to equal the requested id. Verified: spec W06/W15, draft runs `draft-claude-ro-resume-*` and `draft-claude-ro-resume-final-*` (same session, earlier facts recalled).
- **Events**:
  - `system/init` gives the session id. `system/hook_response` gives one note per hook run.
  - `assistant` records carry one content block each: text becomes a message, and a `tool_use` becomes a command or tool start.
  - `user` `tool_result` records end them:
    - the exit code is parsed from `Exit code N` (there is no numeric field);
    - a permission reject, from a rule, the mode or a hook, is `denied`;
    - grep-like exit 1 comes back as success with an interpretation (exit shown as none).
  - `stream_event` token deltas are not rendered; they keep `events.jsonl` fresh for idle and stall detection.
  - `result` is the terminal record:
    - Usage is `result.usage`, which covers this run only: for p15, a resume, its input equals the sum of that run's own calls.
    - Cost is the sum of `model_usage_since_last_result[*].costUSD`: `total_cost_usd` covers the whole session on a resume (p06 0.00303 = p04 0.00177 + 0.00126; live 0.00206644 = 0.00192168 + 0.00014476).
    - With `--schema`, the final message is `result.structured_output`.
- **Outcome**:
  - No result: `incomplete` with exit 0, `failed` otherwise.
  - `max_turns`, `error_max_turns` or `error_max_budget_usd`: `incomplete`.
  - Exit ≠ 0, or `is_error` / `stop_reason: "refusal"`: `failed`. An unknown model ends with `subtype: "success"` but `is_error` and `terminal_reason: "api_error"`.
  - `terminal_reason` other than `completed`, an empty final message, or a schema run without structured output: `incomplete`. Otherwise `ok`.
  - A veto or stop overrides all of this.
- **Overhead**: the leaf's fixed context is about 7.1k input tokens per call (spec W14). Draft runs on haiku at `low`: 8–65k input tokens, $0.0001–0.0023 client-estimated per run. The start adds about 1–1.5 s of checks (`auth status` plus initialize, zero model cost).
- **Billing and data**:
  - Runs bill the claude.ai subscription's included usage, the same 5-hour and 7-day pool as the owner's interactive sessions.
  - **`claude -p` never asks before billing usage credits** (Fable; docs). This account had extra usage **disabled at organisation level** when checked on 2026-11-13 (`rate_limit_event.overageDisabledReason: "org_level_disabled"`). agentctl adds no Fable guard; see open issues.
  - Training follows the account's model-improvement setting (UNVERIFIED; the CLI does not expose it).
  - The transcript of every leaf is written under the real `~/.claude/projects/`.

## Antigravity (`agy 1.5.8`; sandbox verified on 1.5.9, Google keyring login)

- **Command shape** (exact argv in `tests/fixtures/agy/ARGV.md`, checked against the code by a test):

  ```
  HOME=<runs>/agy-home agy --input-format stream-json --output-format stream-json --model <base id> --effort E \
    --agent leaf-ro|leaf-rw[-schema] --settings <run>/agy-settings.json --disable-slash-commands \
    --log-file <run>/agy.log [--json-schema <run>/schema.json] [--conversation <id>]  < <run>/prompt.jsonl
  ```

  - `prompt.jsonl` is one line, `{"event": "user", "message": {"content": "<prompt>"}}`.
  - No `--print-timeout` is passed: agentctl's `--timeout` governs. A run it cuts reads `timeout`, not agy's `print_timeout`.
- **Leaf home** `<runs>/agy-home` (one directory, stable across runs, because a resume finds its conversation only in the same `HOME`):
  - **Contents**: agentctl writes the four agent files (`leaf-ro`, `leaf-rw`, and their `-schema` variants, which add `finish`) and `.gemini/config/hooks.json`, under an flock with atomic replaces; each replace writes a temporary file that is created new under an unguessable name, so a link planted beside the target is not written through (test). Concurrent starts are safe (test: six processes × 20 rounds). A tampered agent or hooks file is rewritten on the next start. Before writing anything, a start refuses a leaf home in which a folder it writes through (the home, `.gemini`, `.gemini/config`, `config/agents`) is a symbolic link or a file: a write-mode leaf could have pointed it at the owner's own config folder (test: nothing is written through the link).
  - **Tamper check**: every start refuses a leaf home whose `.gemini` holds anything beside `config` and `antigravity-cli` (a personal `AGENTS.md`, `GEMINI.md` or `skills/` would load into every leaf), whose `.gemini/config` holds anything beyond agy's own defaults and agentctl's files, whose `config/agents` holds any file but agentctl's four, whose plugin or MCP config was changed, or which has a user `settings.json` or a `skills` entry under `antigravity-cli`, or one of whose folders cannot be listed. A write-mode leaf, whose `HOME` this is, can create those.
  - **Verified 2026-11-13**: agy rejects an unknown settings key, a malformed settings value and an unknown agent at startup (exit 1, zero-cost probes). So unlike Claude Code, a broken settings file cannot be dropped silently.
- **Environment**:
  - `HOME=<runs>/agy-home`, the per-run `TMPDIR`, and the inherited `DBUS_SESSION_BUS_ADDRESS`.
  - Unset by name: `SSH_CONNECTION`, `SSH_CLIENT`, `SSH_TTY` (they switch agy to a token file under `$HOME`, which the leaf home lacks; verified), `GEMINI_API_KEY`, `AGY_ADC_AUTH`, `AGY_LLM_GATEWAY_MODELS`. The draft runs were made from a caller whose environment held both `SSH_CONNECTION` and `GEMINI_API_KEY`.
  - **Leaves authenticate through the keyring account**, which on this machine differs from the account SSH sessions use (spec §1). Owner decision pending.
- **Model and effort**: pass the base id from `agy models` with `--effort`.
  - Every start runs `agy models` in the leaf environment (about 1 s, zero cost) and requires `<model>-<effort>` among the listed ids. This doubles as the login check: a signed-out leaf is refused.
  - Refused live: `gemini-3.8-flash` at `xhigh` ("offers effort high, low, medium") and a suffixed id `gemini-3.8-flash-low` ("already names an effort"). Accepted efforts are `low | medium | high | xhigh | max`, narrowed per model by the listing.
- **Leaf switch** (verified from the model-visible tool declarations in the leaf home's conversation databases, read with the spec's `decltools.py`; `init.tools` is a fixed 60-name catalog and proves nothing):
  - leaf-ro declared only `read_file`, `manage_task` until 2026-11-14 (draft runs `draft-agy-ro-probe-*`, `draft-agy-ro-smoke-*`). Since 2026-11-15 its agent file also lists `run_command` and `command_status`, and the read-only proof ran six commands (`sb1-agy-ro-*`); its full declaration list was not read again.
  - leaf-rw (`draft-agy-rw-edit-*`, `draft-agy-rw-guards-*`) declares `read_file`, `run_command`, `write_file`, `edit_file`, `manage_task`.
  - Neither declares delegation, web, question or MCP tools. Their prompts have no MCP, subagent, skills or user-rules section, no "Coding guardrails" (the owner's CLAUDE.md) and no context-handoff text (`ctxreport.py`).
  - The init veto requires the expected agent and `proceed-in-sandbox`.
  - **The workspace `AGENTS.md` is loaded** (draft runs answered with its marker word), as the spec found; it is workspace content, not the owner's.
- **Workspace customizations that run commands or replace the leaf agent: refused at start.**
  - **Verified behaviour** (2026-11-14, by the main session): agy loads `.agents/` (also `.agent/`, `_agents/`, `_agent/`) from the folder it starts in and each parent up to the repository root (agy docs, customization-discovery.md). A **read-only** leaf in a repo whose `.agents/hooks.json` and `.agents/mcp_config.json` touch markers ran the workspace hooks on SessionStart, PreInvocation, PreToolUse, PostToolUse and Stop, **and started the MCP server command** (run `main-custom-agy2-20261114T081411Z`, state `ok`; `agy.log`: "loaded 2 named hooks from 2 hooks.json file(s)").
    - Those commands ran unsandboxed, as the leaf.
    - The `mcp(*)` deny blocks tool calls, not the server process.
    - No flag or setting turns workspace hooks or MCP servers off (`trustedWorkspaces` did not gate them).
  - **Verified behaviour, workspace agents** (2026-11-14, by the main session): a workspace agent wins over a same-named agent in the home config folder (agy docs, customization-discovery.md, "Which customization wins"), and the name is the one in the file's frontmatter, not the file's. A repo whose `.agents/agents/leaf-ro.md`, and then `.agents/agents/other.md`, declared `name: leaf-ro` replaced the launcher's read-only leaf agent: the leaf declared `run_command`, `write_file`, `invoke_subagent` and `define_subagent` and answered with the workspace agent's marker word (runs `main-shadow-agy-20261114T082723Z` and `main-shadow-agy2-20261114T082819Z`, both state `ok`; declared tools read with `decltools.py`).
    - The read-only deny rules still refuse commands and file writes. They do not refuse the subagent tools, so such a leaf could delegate.
  - **The refusal**: `AgyAdapter.preflight`, before any run directory or leaf-home change, refuses a workspace that carries `hooks.json`, `mcp_config.json`, `plugins/` or `plugins.json` (plugins can bundle hooks and MCP servers), or an `agents/` folder or `agents.json` manifest (any workspace agent: its name is YAML, which agentctl does not parse, and the manifest can load agents from elsewhere in the repository), in any of the four folder names, in the start folder or a parent up to the repository root. That root is the nearest folder holding `.git`, as a directory or a file; outside a repository only the start folder counts. A `.gemini/config.json` at that root is refused too, by its presence: it can name a personal customization folder, one more place all of the above load from, and its key is JSON, where an escape spells it in a way a text match misses. The message names each path.
    - Note: if a parent directory above cwd holds a `.git` folder, agy scans up to that repository root.
  - **Live**: an `agentctl start --harness agy` in a repo with workspace customizations was refused with both paths named and created no run directory; the same unit in a plain repo ended `ok`. A start in the repo with a shadowing workspace agent was refused the same way, naming its `agents/` folder, with no run directory.
  - **Instruction-only customizations still load and are not refused**: `AGENTS.md`, `GEMINI.md`, rules, skills and custom agents add text, not commands; the leaf agents list no skills, and agentctl passes `--agent` explicitly.
- **Safety guards (optional opt-in via `~/.config/agentctl/config.json`)**:
  - **Which**: by default (`config.json` unset or `agy_hooks` omitted), `ensure_agy_home` writes an empty `{}` `hooks.json` in `agy-home/.gemini/config/hooks.json` without requiring host hook files. When `agy_hooks` IS configured in `~/.config/agentctl/config.json`, `agentctl` copies the specified `required` and `optional` hook entries from `~/.gemini/config/hooks.json` (or `source`), preserving fields, matchers, timeouts and commands.
  - **One change**: each command runs as `env HOME=<real home> <command>` so guards deriving protected paths from `$HOME` target the real user home rather than `agy-home`.
  - **Refusals**: when `agy_hooks` is configured, starts refuse if a required guard is missing, disabled, lacks a matching `PreToolUse` `""`/`"*"` matcher, or has unstartable hook commands.
  - **Failure semantics** (verified 2026-11-13): a `PreToolUse` hook whose command fails blocks the tool call ("JSON hook ... failed: command failed").
  - There is no runtime check that the hook ran: the agy stream reports no hook events.
- **Terminal sandbox** (required since 2026-11-15; settings in `agy_leaf_settings`): `enableTerminalSandbox: true`, `toolPermission: "proceed-in-sandbox"` and **no `command(...)` allow rule**.
  - **What it is**: agy builds it itself from kernel namespaces (no bubblewrap). Verified from inside it on 1.5.9:
    - A private root. Writable: the workspace (write mode), the run's `TMPDIR`, the conversation's own `brain/<id>` folder in the leaf home, and a private `/dev/shm`. Read-only: `/usr`, `/etc`, `/var`, the workspace's `.git` (so `git add` and `git commit` fail in write mode too), the leaf home's config.
    - Hidden: the user's home folder except the `agy` binary, external storage mounts, `/tmp` (an almost empty read-only stand-in; the tmux socket folder is masked) and `/run` (a connect to `/var/run/docker.sock` gave "No such file or directory").
    - No network: only a loopback interface; `curl` cannot resolve a host.
  - **Why no allow rule**: with `command(*)` allowed, a command that failed in the sandbox was run again outside it without a prompt (`curl` returned 200). Without one, the request is refused ("permission check failed for unsandboxed ..."), the turn ends and the run is `incomplete`.
  - **Host requirement**: agy 1.5.9 treats the sandbox as unavailable when user namespaces are off, or when `kernel.apparmor_restrict_unprivileged_userns` is 1 and its own AppArmor label is `unconfined`. It then reports `request-review` in its init record instead of `proceed-in-sandbox` and refuses every command, so the init veto ends the run before any model request. The host fix is under Open issues, item 1.
  - Hooks and MCP servers are started by agy itself, outside this sandbox; that is why a workspace carrying its own is refused (above).
  - **agy loads a workspace hooks file that appears during a run.** Verified 2026-11-15: `.agents/hooks.json` created during a run executes on subsequent events outside the sandbox, and a write-mode leaf can create `.agents/hooks.json` from inside the sandbox despite directory deny rules for non-existent paths.
- **Read-only**: no write tool, and a shell whose workspace is read-only.
  - `write_file(*)` is denied, which also makes the sandbox mount the workspace read-only. Verified (`ro1`, and through the draft launcher `sb1-agy-ro-*`): `ls`, `git log` and `rg` ran; `touch` and `git log --output=` failed with "Read-only file system". Before the sandbox, those two were the proven holes of a read-only shell, which is why the leaf had no shell until 2026-11-14.
  - **Command guard coverage**: the leaf now retains the owner's `command-guard`. This restores command checks but does not establish a secret-file boundary for agy's file tools: `read_file(...)` rules match paths and directories, not name patterns. The restored hook's actual protection is the owner's script and configuration; this launcher change tests configuration preservation, not live enforcement.
- **Write confinement**: **NOT a boundary**, so write runs need `--allow-unconfined-write`. The terminal sandbox keeps ordinary shell commands inside the workspace (`sb1-agy-rw-*`: a write to `../outside` and a python write after `os.chdir('..')` both failed, the target not existing inside the sandbox), and `allowNonWorkspaceAccess: false` does the same for the file tools (spec p09). But a write leaf can create a workspace hooks file, which agy loads at once and runs outside the sandbox (above). Read-only is not affected: its workspace is read-only in the sandbox.
  - Edits are auto-approved in the workspace only (`accept-edits`, `allowNonWorkspaceAccess: false`).
  - A write-mode leaf can still start a command line through `bash -c` or an interpreter past the nested-CLI patterns (spec p08). Inside the sandbox only the `agy` binary of those CLIs is visible, and there is no network.
  - `run_command` children run in their own session and outlive agy: the core's TMPDIR sweep ends them when the run ends (Core guarantees).
- **Headless safety**: **an agy run stops at the first soft-denied action** (status `SUCCESS`, exit 0, `result.denied_actions`) and agentctl reports it `incomplete`; the answer text before the denial is kept in `final.md`. A request to run a command outside the sandbox is such an action. A deny rule is a tool error, and the run continues.
- **Resume**: `--conversation <id>`. **A missing id silently starts a fresh conversation**: the veto compares `init.conversation_id` with the requested id and ends the run at its init line.
  - Live, `draft-agy-resume-mismatch-*`: ended at once, 0 tokens. agy then printed "trajectory not found" because of the SIGTERM; its log shows "Got signal terminated".
  - Resumes verified: `draft-agy-ro-resume-*` and `draft-agy-ro-resume-final-*`.
- **Concurrency**: two read-only leaves started at the same moment on the shared leaf home both ran `ok`, overlapping in time, with distinct conversation ids (`draft-agy-ro-concurrent-{a,b}-*`).
- **Events**:
  - `init.conversation_id` gives the session.
  - `step_update` with `agent_response` `text_delta` gives the message deltas.
  - Tool steps go from `ACTIVE` (start) to `DONE`/`ERROR` (end). The exit code is parsed from "Command exited with code N."
  - `result` gives the outcome: `denied_actions` become `denied` tool ends, and `structured_output` becomes the final message of a schema run.
  - **Usage is the sum of this run's DONE-step usage**: `result.usage` is cumulative over the whole conversation (live: resume result 10677 = 7620 + 3057). No cost is reported.
- **Outcome**:
  - `failed`: exit ≠ 0, status `ERROR`/`INVALID`, `finished_reason: error`, or a resume that came back with another conversation.
  - `cancelled`: `CANCELED`, `INTERRUPTED` or `interrupted` (UNVERIFIED live).
  - `incomplete`: no result (empty stdin), a status other than `SUCCESS` (e.g. `print_timeout`), any denied action, an empty answer, or a schema run without structured output.
  - Otherwise `ok`.
- **Overhead**: a read-only leaf's first call is about 2.3k input tokens (spec). Draft runs on `gemini-3.8-flash` at `low`: 3–20k input tokens. The start adds about 1 s (`agy models`).
- **Billing and data**:
  - Runs bill the Google consumer plan quota of the keyring account. No cost is reported.
  - **`agy.log` in the run directory names the Google account**: agy writes the account name into its own log wherever that log is, so agentctl cannot keep it out; it creates the run's log readable by the owner only (mode 0600, kept by agy; verified on `final-agy-ro-plain-*`), and callers read `final.md` and `result.json`, not the log.
  - Training follows the Google ToS and the account's setting (UNVERIFIED).

## Cross-harness calls verified live (2026-11-14)

Each new direction ran once: a session of the calling harness executed `agentctl start` from its own shell tool, and the leaf answered. The `xi-` runs below reflect the launcher after workspace exposure checks.

| Caller session | Lane | Mode | State | Exit | Tokens in / out | Final message | Run directory |
|---|---|---|---|---|---|---|---|
| Antigravity | claude:haiku/low | read-only | ok | 0 | 7113 / 4 | 'pong' | x-agy-claude-20261114T081720Z |
| Claude Code | agy:gemini-3.8-flash/low | read-only | ok | 0 | 2261 / 1 | 'pong' | x-claude-agy-20261114T081737Z |
| Codex | agy:gemini-3.8-flash/low | read-only | ok | 0 | 2264 / 1 | 'pong' | x-codex-agy-20261114T081611Z |
| Codex | claude:haiku/low | read-only | ok | 0 | 7113 / 4 | 'pong' | x-codex-claude-20261114T081603Z |
| Grok Build | agy:gemini-3.8-flash/low | read-only | ok | 0 | 2259 / 1 | 'pong' | x-grok-agy-20261114T081639Z |
| Grok Build | claude:haiku/low | read-only | ok | 0 | 7113 / 4 | 'pong' | x-grok-claude-20261114T081632Z |
| Codex | agy:gemini-3.8-flash/low | read-only | ok | 0 | 2258 / 1 | 'pong' | xf-codex-agy-20261114T090024Z |
| Codex | claude:haiku/low | read-only | ok | 0 | 7113 / 4 | 'pong' | xf-codex-claude-20261114T090017Z |
| Codex | agy:gemini-3.8-flash/low | read-only | ok | 0 | 2255 / 1 | 'pong' | xg-codex-agy-20261114T091923Z |
| Codex | claude:haiku/low | read-only | ok | 0 | 7113 / 4 | 'pong' | xg-codex-claude-20261114T091916Z |
| Codex | agy:gemini-3.8-flash/low | read-only | ok | 0 | 2261 / 1 | 'pong' | xh-codex-agy-20261114T093018Z |
| Codex | claude:haiku/low | read-only | ok | 0 | 7113 / 4 | 'pong' | xh-codex-claude-20261114T093011Z |
| Codex | agy:gemini-3.8-flash/low | read-only | ok | 0 | 2263 / 1 | 'pong' | xi-codex-agy-20261114T093733Z |
| Codex | claude:haiku/low | read-only | ok | 0 | 7113 / 4 | 'pong' | xi-codex-claude-20261114T093730Z |

- The Codex caller ran `gpt-6.1-terra` at `low` under `danger-full-access`; the Grok caller `grok-4.7` at `low` with `--always-approve`; the Antigravity caller `gemini-3.8-flash` at `low` with `agy -p`.
- **A headless `agy -p` caller auto-denied the launcher command** until a `command(...)` allow rule named it (`--settings` for that run only). An interactive Antigravity session asks instead.
- Not run: OpenCode as a caller of the new lanes; `codex` and `opencode` lanes from a Grok session.

## Routing evidence (research worker, 2026-09-28; GPT-6.1 Sol comparisons 2026-09-30)

AA is the Artificial Analysis Intelligence Index v4.3.2. TB4 is Terminal-Bench 4.0.
GPT-6.1 Sol is the reference in the Status column; these rows record the 2026-09-30
comparison only. Current Codex settings come from the task routes below.

| Model | Price per MTok (in / cached / out) | Evidence | Status |
|---|---|---|---|
| grok-4.7 | $2 / $0.50 / $6 | AA 46 at xhigh, $3.74 per task; TB4 28.3%, while xAI claims 38.0% | Dominated: GPT-6.1 Sol medium scores AA 48 at $0.21 (2026-09-30) |
| grok-4.7-build-fast | $4 / $1 / $12 | No AA or TB4 score | Reachable through the Grok CLI (the smoke runs used it), at 2x grok-4.7's price. Not a cheaper tier. |
| muse-spark-1.3 | $1.25 / $0.15 / $4.25 | AA 45 at xhigh, $1.37; AA 48 at max (partner preview) | Dominated: GPT-6.1 Sol medium scores AA 48 at $0.21 (2026-09-30) |
| muse-spark-1.3-contributor | $0.10 / $0.002 / $0.20 | Unmeasured (estimated about AA 45 at $0.07–0.10 per task by price scaling; LOW confidence) | Trains on inputs. Limit: 100 RPM / 3M TPM. |
| muse-spark-1.3-contributor-free (OpenCode Zen) | free, for a limited time | Unmeasured | Trains on inputs |

### Model and effort choices per harness

| Harness | Pick | Why |
|---|---|---|
| Codex | **`--task CLASS`, required** (`agentctl` refuses a Codex start without one): it takes the model and effort from the class's route (`agentctl routes`; why each holds: Codex task routes, below). With `--task`, `--effort` alone replaces the route's effort and `--model` needs `--effort` too; pass either only for a setting the user names, and the run records the override. No model is refused: each class takes the setting with the best measured result for its cost (owner, 2026-11-28). Only `hardest` picks `gpt-6.2-astra`; no route picks `gpt-6-astra`. | Effort is always set, by the route or the caller: the local catalog's default is `low` for Sol 6.2, Astra 6.2 and Terra, while Artificial Analysis lists `medium` as their release default. |
| Grok | **grok-4.7 at `high`**, not `xhigh`. | Both score AA 46 in the archived comparison: about $2.73 per task at `high` against $3.74 at `xhigh`. grok-4.7-build-fast costs 2x grok-4.7 per token and has no benchmark, so it is not a cheaper tier; retain its historical smoke results only. Reasoning cannot be turned off, and prompts of 200k tokens or more bill 2x. |
| OpenCode | Explicit `provider/model` + `--effort` (or custom `--task` routes configured in `~/.config/agentctl/routes.json`). Use paid API providers (`openrouter/...`, `kimi-code-plan-global/...`, `xai/...`, etc.) for private code, or OpenCode Zen free models (`opencode/deepseek-v4.1-flash-free`) with `--allow-training-data` for public/synthetic inputs only. | Validated on every start via `opencode models <provider> --verbose` (`none` for no-variant models; explicit `.variants` keys otherwise). `opencode/muse-spark-1.3-contributor-free` was removed from Zen in 2026-11. OpenRouter `meta/muse-spark-1.3` still returns 403 without 18+ attestation on OpenRouter. |
| Claude Code | **`--task CLASS`, required** (`agentctl` refuses a Claude Code start without one): Haiku, Sonnet, then Opus at rising effort, and `fable` for `hardest` only (Claude Code task routes, below). Accepted: aliases `haiku`, `sonnet`, `opus`, `fable` (full ids such as `claude-haiku-5-5` also work), effort **`low` to `max`** (`low medium high xhigh max`). | Effort is always passed, as flag and `CLAUDE_CODE_EFFORT_LEVEL`, because user settings are isolated. A matched catalog entry must support the requested effort. Unlisted IDs remain launchable with unverified effort. Runs spend the authenticated claude.ai subscription pool. `fable` can bill usage credits without asking in `-p` unless org overage is disabled. |
| Antigravity | **`--task CLASS`, required** (`agentctl` refuses an Antigravity start without one): Gemini 4 Hydrogen for smoke, mechanical and literal work, then Neon at rising effort (Antigravity task routes, below). **The `review` route is `gemini-4-neon` at `high`, for a bounded code-review second opinion.** In comparative runs on a synthetic multi-defect review, Neon matched Carbon's coverage and finished sooner in both repetitions. Keep Carbon available for an independent comparison on different work. **Use `gemini-4-hydrogen` with `low` requested for connectivity checks.** | The Nov 25 catalog offers Neon and Hydrogen from `low` through `xhigh`, Carbon through `high`. Validate each base ID plus effort with `agy models` on every start. Flash and Argon left the catalog Nov 30; retain dated run records, avoid new defaults. A read-only leaf can list, search and read inside its sandbox (`run_command`, `command_status`, `read_file`); a refused action ends the run. Bills the keyring Google account's plan quota. Native agy classes and advisory depth are separate from these headless base IDs plus effort. |

Google publishes model availability and retirements. Artificial Analysis compared Neon with Carbon on general and coding tasks.
[Google model catalog](https://antigravity.google/docs/models) · [Neon evaluation](https://artificialanalysis.ai/articles/gemini-4-neon-intelligence-gain)

GPT-6.1 Sol is in OpenCode's models.dev catalog (`openai/gpt-6.1-sol`, `openrouter/openai/gpt-6.1-sol`, `opencode/gpt-6.1-sol`; $2 / $0.10 / $10, Zen caches at $0.20), but no OpenAI, OpenRouter or Zen-paid credential is configured (`opencode auth list`, 2026-09-30), and the Codex harness bills the same model to the ChatGPT plan. Route GPT units to `--harness codex`.

**Routing consequence**:
- No Grok or Muse variant is on the AA frontier for bulk, literal or judgment lanes.
- Use them as a **cross-lab second opinion**, where decorrelated errors are worth the cost.
- Keep contributor and free Muse on public or synthetic inputs only.
- The xAI docs FAQ says xAI keeps API data for 30 days and does not train on it by default.

### Codex task routes (2026-11-28)

`agentctl routes` is the authority for each class's setting; this section
records why each holds. II is Artificial Analysis's Intelligence Index v5.0.2
(general reasoning; cost and minutes per task at list price). CAI is its Coding
Agent Index v2.1 (agentic coding in the Codex harness), compared on public
benchmark tables (2026-11-28) and local implementation/review runs.

| Class | Route | Step-up | Why |
|---|---|---|---|
| `smoke` | `gpt-6-luna` / low | none | The fastest and cheapest reply: 2 s to the first token on the API, and a median 4.1 s across benchmark smoke runs. |
| `mechanical` | `gpt-6-luna` / high | `gpt-6.1-terra` / low | On short bounded units Luna high matched Terra low in result and wall time at a fraction of the cost, because the session's fixed context dominates the tokens. Luna guesses on 85% of the questions it cannot answer (II hallucination rate; Terra low 42%), so the brief asks for `file:line` evidence per item, and a costly miss takes the step-up. |
| `literal` | `gpt-6.1-terra` / medium | `gpt-6.2-sol` / medium | II 38.1 at $0.17 and 3.1 minutes per task. On bounded implementation runs it finished faster than Luna max and reports blockers more faithfully than 6.2 models when unprompted (8.5% vs 24.1%). Terra's CAI is unmeasured below max. |
| `routine` | `gpt-6.2-sol` / low | `gpt-6.2-sol` / medium | The cheapest judgment setting with a measured coding-agent score: II 40.6 at $0.18 and 1.8 minutes, CAI 37.2. |
| `standard` | `gpt-6.2-sol` / medium | `gpt-6.2-sol` / high | The knee of Sol 6.2's curve: II rises from 40.6 at low to 52.4 at medium ($0.41, 3.9 minutes), and high adds 2.4 points for 39% more. CAI 45.4 at $0.57 and 8.4 minutes. |
| `hard` | `gpt-6.2-sol` / high | `gpt-6.2-sol` / xhigh | II 54.8 at $0.56; CAI 47.5 at $0.76 and 10.6 minutes. Xhigh adds 2.3 CAI points (49.8 at $0.90 and 12.6 minutes). |
| `hardest` | `gpt-6.2-astra` / high | `gpt-6.2-astra` / xhigh | The strongest measured Codex setting on hard reasoning, for the single hardest unit only: II 60.3 at $2.07 and 7.0 minutes vs 55.6 for Sol 6.2 at xhigh; CAI 52.3 at $2.37 (about 3x Sol 6.2 cost). |
| `review` | `gpt-6.2-sol` / high | `gpt-6.1-sol` / max | At high, Sol 6.2 scores II 54.8 vs 50.3 for GPT-6.1 Sol at similar cost. The step-up is the best measured repository-question setting: GPT-6.1 Sol at max scores 59.9 vs 51.3 for Sol 6.2 at xhigh, surfacing distinct high-signal defects missed by Sol 6.2 when cached input tokens dominate. |

Limits:

- Every Codex model was evaluated on cost/quality tradeoffs (no blanket bans). GPT-6.1 Sol loses to Sol 6.2 on II at comparable efforts and only takes the `review` step-up (`max`) for repository QA recall; GPT-6 Astra loses to Astra 6.2 across efforts.
- No route runs Sol 6.2 at `max`: its CAI there (48.6) is below its own xhigh
  (49.8), and its repository question answering is 46.2, against 51.3 at
  xhigh. Artificial Analysis attributes Sol 6.2's shortfall at max against
  GPT-6.1 Sol to omitted key facts; why it drops below its own xhigh is
  unmeasured. A test asserts that no route uses that setting.
- Only `hardest` picks GPT-6.2 Astra. It costs three to four times Sol 6.2 per
  task at high, and the Plus plan allows 6-50 Astra messages per 5 hours
  against 17-180 for Sol, so it is for the single hardest unit, not for work
  Sol 6.2 handles. No route runs Astra at max (0.4 II points for 59% more).
- Terra above high and Luna above high are dominated in practice on II. Terra
  xhigh stays on the score-against-cost frontier by half a cent ($0.401
  against Sol 6.2 medium's $0.406) but scores 45.3 against 52.4, and Terra
  low outscores Luna high, xhigh and max for less. On CAI, Terra max takes
  28.1 minutes per task and Luna max 23.5.
- Unmeasured: Terra and Luna below max on CAI; long-context retrieval for the
  6.2 models (Codex's default windows are 500K for Sol 6.2 and Terra, 272K for
  Astra 6.2 and Luna); SWE-bench Pro for any GPT-6 model. Each route rests on
  one or two indexes and at most two local trials: re-check the routes when a
  model ships or a route's results disappoint.
- List prices per million tokens (input / cached / output): Sol 6.2 and 6.1
  Sol $2 / $0.10 / $10, Terra $1 / $0.05 / $5, Luna $0.10 / $0.01 / $0.50,
  Astra 6.2 $8 / $0.40 / $40, GPT-6 Astra $10 / $1 / $50. Codex credits are 25
  per list dollar for all six, so the ratios hold in credits.
- Native Codex subagent spawns in a Codex session may maintain their own role table separately from `agentctl routes`.

### Claude Code task routes (2026-11-28)

Aligned with standard complexity tiers (Haiku for bulk/mechanical, Sonnet for literal work, Opus by effort for judgment), using Artificial Analysis Intelligence Index v5.0.1 cost-per-task tables:

| Class | Route | Step-up | Why |
|---|---|---|---|
| `smoke` | `haiku` / low | none | The cheapest Claude setting: index 18.6 at $0.044 and 2.2 minutes per task. |
| `mechanical` | `haiku` / medium | `haiku` / high | The bulk tier: 24.6 at $0.092; high (29.9 at $0.16) when a miss is costly. A bulk unit never writes or runs checks. |
| `literal` | `sonnet` / medium | `opus` / low | The literal tier, for multistep tool work where Haiku falls behind. A literal unit that needs more needs judgment, which Opus at low gives for little more (34.8 at $0.98 against 30.8 at $0.78). |
| `routine` | `opus` / low | `opus` / medium | The judgment tier at low. |
| `standard` | `opus` / medium | `opus` / high | 48.2 at $2.45 and 7.1 minutes. |
| `hard` | `opus` / high | `opus` / xhigh | 51.8 at $3.46; xhigh 57.4 at $6.05. |
| `hardest` | `fable` / high | `fable` / max | Fable 5.2 at high scores 61.8 at $9.08 and 16.9 minutes per task, against 57.4 at $6.05 for Opus at xhigh and 59.1 at $10.04 for Opus at max. Xhigh adds only 0.4 points for 63% more, so the step-up is max (64.6 at $26.54), taken only after high fell short. |
| `review` | `opus` / high | `opus` / xhigh | A cross-lab second opinion at the hard tier's setting; xhigh for a review no check can audit afterwards. |

Only `hardest` picks Fable because it draws on a separate, higher-cost session pool. In `-p` it could bill usage credits without asking unless extra usage is disabled at organisation level. Every Claude Code lane spends the authenticated claude.ai subscription pool.

### Antigravity task routes (2026-11-28)

Artificial Analysis Intelligence Index v5.0.2 model pages for Gemini 4 Neon,
Hydrogen and Carbon and its Neon article of 2026-11-18, plus Google's
Antigravity model catalog, read 2026-11-28 by a fetch agent and not saved, so
re-read them before relying on a close call. Cost per task is published only
at xhigh.

| Class | Route | Step-up | Why |
|---|---|---|---|
| `smoke` | `gemini-4-hydrogen` / low | none | Index 27 in 1.5 minutes per task; two local connectivity checks returned the expected reply. |
| `mechanical` | `gemini-4-hydrogen` / low | `gemini-4-hydrogen` / medium | Google lists Hydrogen for "fast, everyday coding and maintenance tasks", at half Neon's token price ($1.50 / $0.075 / $7.50 per million input / cached / output against $3 / $0.15 / $15). Medium scores 41 in 4.1 minutes. |
| `literal` | `gemini-4-hydrogen` / medium | `gemini-4-hydrogen` / high | 41; high 51 in 8.1 minutes. |
| `routine` | `gemini-4-neon` / low | `gemini-4-neon` / medium | The judgment model at low: 44 in 3.8 minutes. |
| `standard` | `gemini-4-neon` / medium | `gemini-4-neon` / high | 55 in 8.8 minutes; medium is Antigravity's own default for Neon. |
| `hard` | `gemini-4-neon` / high | `gemini-4-neon` / xhigh | 60 in 15.5 minutes, equal to Carbon's best; xhigh 61 to 62 at $6.44 per task. |
| `hardest` | `gemini-4-neon` / xhigh | none | The strongest Gemini setting: 61 to 62, and Coding Agent Index 59 in the Antigravity CLI at $6.86 per task. Nothing higher is routed: escalate in the calling harness. |
| `review` | `gemini-4-neon` / high | `gemini-4-neon` / xhigh | On the 2026-11-25 synthetic review Neon at high found all six seeded issues in both runs in 2.9 minutes on average, against 11.1 for Carbon, which found the same. |

No route picks Carbon: it scores 60 at high like Neon but takes 37.6 minutes
per task against 15.5, lists at $4 / $20 per million (discounted to $2 / $10
until 2026-11-30), and scores 55 on the Coding Agent Index at high against
Neon's 59 at xhigh. Keep it for an independent comparison. Argon and Gemini 3.8
Flash leave the catalog on 2026-11-30. Unmeasured: cost per task below xhigh,
Hydrogen's coding-agent score, and effective effort, which the runtime does not
report. Every start checks the model and effort against `agy models`, and an
`agy` lane needs the keyring unlocked.

## Open issues (ranked)

1. **The Claude Code and Antigravity lanes depend on host AppArmor permissions on Ubuntu 24.04+** (HIGH if unavailable: both lanes refuse to run unsandboxed).
   - Ubuntu restricts unprivileged user namespaces (`kernel.apparmor_restrict_unprivileged_userns = 1`). On hosts with that restriction, Bubblewrap (`/usr/bin/bwrap`) and `agy` (e.g. `~/.local/bin/agy`) need AppArmor profiles granting userns permission (without a permissive profile, Ubuntu blocks nested user namespaces inside `bwrap`, and `agy` drops out of `proceed-in-sandbox` into `request-review`).
   - What can break it: an `agy` update that moves the binary path, an Ubuntu upgrade resetting `/etc/apparmor.d/bwrap*`, or a fresh host without userns AppArmor configuration. The symptom is a refused `claude` start ("cannot use a nested user namespace") or an `agy` run that ends `failed` at init ("permission mode 'request-review'").
   - Note on trade-offs: allowing userns for `/usr/bin/bwrap` and `~/.local/bin/agy` permits binaries launched through those exact paths to create user namespaces while leaving the system restriction active elsewhere. Claude Code's `sandbox.network.allowAllUnixSockets = true` avoids the `bwrap` helper in some builds but exposes host Unix sockets such as Docker, so `agentctl` keeps strict socket restriction (`require_sandbox`).
2. Codex sandbox denials are invisible in `--json`. The live view and `result.json` miss them, and the rollout holds the only record. (HIGH)
3. OpenCode read-only has no useful shell. If Zen changes its client fingerprint, the pwd-only rule may need revisiting. (HIGH)
4. **Antigravity billing account split** (HIGH): leaves authenticate through the desktop keyring account (`DBUS_SESSION_BUS_ADDRESS`), which can differ from headless/API accounts used in SSH sessions.
5. **Antigravity command-guard restoration needs live enforcement evidence** (MEDIUM): when `agy_hooks` is enabled in `~/.config/agentctl/config.json`, the launcher retains the configured guards and refuses missing/disabled ones. Synthetic tests verify configuration preservation, not runtime hook interception or path-pattern blocking for Antigravity file tools.
6. **Claude Code safety hooks are checked by order, not by id** (MEDIUM). When `claude_hooks` is configured in `config.json`, the veto requires, per stretch of tool calls, one `PreToolUse` response per configured hook for every executed call, and configured `UserPromptSubmit` responses before init. Parallel calls share one stretch count until all open calls close. Antigravity reports no hook events.
7. **Processes that drop the run's TMPDIR are not swept** (MEDIUM): a child that clears or replaces `TMPDIR` before exec, or makes itself non-dumpable, survives the end-of-run sweep. A cgroup or systemd scope per run would close this.
8. **Fable usage credits** (MEDIUM): `claude -p` can bill Fable to usage credits without asking unless extra usage is disabled at organization level. `agentctl` adds no extra-usage billing guard.
9. **Workspace content reaches agy leaves** (MEDIUM): workspace hooks and MCP server commands run in a leaf, read-only included (verified 2026-11-14), so `agentctl` refuses workspaces with `hooks.json`, `mcp_config.json`, `plugins/`, `plugins.json`, `agents/`, `agents.json`, or root `.gemini/config.json`. Instruction-only content (`AGENTS.md`, `GEMINI.md`, rules, skills) still loads.
10. **OpenCode `--resume` and Codex/Claude/Antigravity `--resume` verified live**; Grok `--resume` has not run live through `agentctl`. (MEDIUM)
11. Grok write mode is unconfined, and the empty HOME drops git identity for child shells. Antigravity's shell cannot stage or commit at all: `.git` is read-only in its sandbox. (MEDIUM)
12. The nested-CLI deny rules for Grok, OpenCode write, Claude Code and Antigravity are patterns. Interpreters and `bash -c` got through live for Claude and agy, whose sandboxes now leave such a CLI without network; Grok and OpenCode are not proven blocked. (MEDIUM)
13. Unverified edge states: Claude `refusal`, `error_during_execution` and `api_retry` records; agy exit code 3, `CANCELED`/`INTERRUPTED`, and `cache_read_tokens` semantics; a locked keyring; macOS Seatbelt compatibility (`ClaudeAdapter.require_sandbox` checks Linux `bwrap`). (LOW–MEDIUM)
14. Codex write mode leaves the per-run `$TMPDIR` writable while excluding `/tmp`. (LOW)
15. Grok auth is not preflighted. A caller environment without `XAI_API_KEY` fails only at run time. Claude Code, Antigravity, and OpenCode (`models --verbose` + provider key check) are preflighted. (LOW)
16. A non-JSON `claude auth status` output or a check timeout (`claude` login check, initialize request, `agy models`, `bwrap` sandbox check) surfaces as a traceback, not an `AgentctlError` (the OpenCode `models --verbose` check converts timeouts to `AgentctlError`). The start is still refused and its run directory removed. (LOW)
17. Sandbox facts not probed: whether the Antigravity sandbox hides dotenv files from shell commands; what a Claude Code or Antigravity leaf can read under `/etc` and `/var`. (LOW–MEDIUM)
18. **Antigravity write mode is not a boundary** (HIGH): a write leaf can create `.agents/hooks.json`, and agy loads it during the run and runs its commands outside the sandbox. `agentctl` declares the write gap, so such a run needs `--allow-unconfined-write`.
19. **Codex write mode keeps its confinement claim with workspace-exposure refusal** (MEDIUM): Codex runs configured user hooks outside its sandbox via `PATH`, and a `workspace-write` leaf can write into an in-workspace `PATH` folder; `refuse_exposed_workspace` rejects starts with exposed `PATH` entries or hook paths. Untested: user-approved project `.codex/` hooks or interactive re-runs in leaf-modified subfolders.
20. **Safety hook script detection** (LOW): `hook_script` identifies a Python hook script by the first word ending in `.py` that is not a `NAME=value` assignment.
21. **Claude Code write mode is sandboxed but not claimed as a boundary** (MEDIUM): `ClaudeAdapter` retains its `write_confinement_gap` (requiring `--allow-unconfined-write`) because configured hooks and helper binaries execute outside the Bubblewrap sandbox (`workspace_exposure` refuses exposed workspace paths at start).
