# Security

## Reporting a vulnerability

Please report security issues privately through GitHub's **Security -> Report a vulnerability** advisory flow on this repository rather than opening a public issue. Include the affected file, line number, target harness/version, and minimal reproduction steps.

## Threat model and trust boundaries

`agentctl` isolates delegated "leaf" coding-agent invocations from ambient user configuration and unintended lateral actions, within the limits of each underlying harness CLI:

1. **No prompt or secret in process arguments or run state**:
   - Prompts pass over stdin (`prompt.txt` / `prompt.jsonl`) or dedicated prompt files (`--prompt-file`), never argv.
   - `agentctl start` forwards only a strict environment allowlist (`PATH`, `HOME`, `USER`, locale, XDG paths, TLS trust stores, proxy variables, plus adapter-declared credential keys such as `XAI_API_KEY`, `CODEX_HOME`, `DBUS_SESSION_BUS_ADDRESS`, or provider-specific OpenCode variables) via a `0600` FIFO to `_exec`. Non-essential caller secrets stay out of `spec.json`, `tmux` global environment, and child processes.
2. **Scoped confinement per harness**:
   - **Codex** relies on kernel-enforced `-s read-only --ignore-rules` / `-s workspace-write` sandboxing and fails closed via preflight checks if any MCP server or non-safety hook would remain enabled. Write mode refuses workspaces exposed on `PATH` or via user hook paths (`refuse_exposed_workspace`). Trusted project `.codex/config.toml` hook-state overrides remain a residual workspace trust assumption.
   - **Claude Code** runs Bash commands inside Bubblewrap with network disabled (`allowUnsandboxedCommands: false`, `failIfUnavailable: true`, verified via `bwrap` nested-userns check and `initialize` mode verification before run creation). Because helper binaries and optional configured safety hooks run outside Bubblewrap, write mode retains a declared `write_confinement_gap` requiring `--allow-unconfined-write` and refuses exposed workspace paths.
   - **Antigravity** runs inside a dedicated leaf `HOME` (`agy-home`) checked for tampering before every launch and refuses repositories containing workspace hooks, MCP configs, plugins, or shadow agents (`.agents/`, `.agent/`, `_agents/`, `_agent/`, `.gemini/config.json`). Write mode retains a declared `write_confinement_gap` requiring `--allow-unconfined-write` because `.agents/hooks.json` created mid-run executes outside the sandbox.
   - **Grok** and **OpenCode** apply permission/tool deny rules, disable MCPs/web/project config (`OPENCODE_DISABLE_PROJECT_CONFIG=1`, `OPENCODE_CONFIG_DIR`, `"mcp": {}`), and refuse write mode unless `--allow-unconfined-write` is explicitly supplied.
3. **Training-data guard**:
   - OpenCode free/contributor model IDs (`-free`, `contributor`, `big-pickle`) are refused unless `--allow-training-data` is passed explicitly.
4. **Opt-in host safety hooks**:
   - By default, Claude Code and Antigravity leaves do not require custom host Python hook scripts. When `claude_hooks` or `agy_hooks` are explicitly enabled in `~/.config/agentctl/config.json`, `agentctl` validates matchers, startability, workspace exposure, and runtime hook counts fail-closed without echoing raw hook commands that could contain credentials.
5. **Process teardown**:
   - On completion, timeout, veto, or `stop`, `agentctl` terminates the harness process group (`SIGTERM` then `SIGKILL`) and sweeps escaped same-user processes carrying the run's private `TMPDIR` using `pidfd_open` + `pidfd_send_signal` re-verification.

Known limits and per-adapter caveats are documented in full in [`references/adapters.md`](references/adapters.md) ("Open issues").
