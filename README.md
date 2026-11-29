# cross-harness-agents (`agentctl`)

**Launch, confine, monitor, and collect isolated headless leaf workers across Codex, Claude Code, Antigravity, Grok, and OpenCode from a single zero-dependency Python CLI and portable agent skill.**

Instead of letting delegated subprocesses inherit unrelated MCP servers, user hooks, global skills, ambient credentials, or background daemons, `agentctl` runs each unit as an explicit, single-purpose leaf worker inside a detached `tmux` window and writes structured run receipts to disk.

## Why `agentctl` exists

When orchestrating work across coding agents:
- A plain headless CLI call often loads personal extensions (`~/.claude`, `~/.codex`, project `opencode.json`, `.agents/`), background hooks, and unrelated environment secrets.
- `tmux` windows give a human operator live observability (`tmux attach -t agents`) without polling inside the parent agent's context.
- A uniform run directory (`spec.json`, `prompt.txt`, `events.jsonl`, `final.md`, `result.json`, `exit`) keeps the parent session's context small while recording runtime-observed model/effort receipts and token usage.

## Supported harnesses and confinement summary

| Harness | Task routes (`--task`) | Read-only mechanism | Write confinement | Auth / key isolation |
|---|---|---|---|---|
| **Codex** (`codex`) | Built-in (`smoke`..`hardest`, `review`) | `-s read-only --ignore-rules` (kernel-enforced) | `-s workspace-write` (excludes `/tmp`; workspace `PATH`/hook exposure refused) | Inherits `CODEX_HOME` (`auth.json`) |
| **Claude Code** (`claude`) | Built-in (`smoke`..`hardest`, `review`) | `--tools` read-only list + Bubblewrap read-only workspace + `dontAsk` | Requires `--allow-unconfined-write` (Bubblewrap shell sandbox; helper/hooks run outside sandbox) | Uses `~/.claude` subscription login; unsets `ANTHROPIC_API_KEY` etc. |
| **Antigravity** (`agy`) | Built-in (`smoke`..`hardest`, `review`) | Custom `leaf-ro` agent + sandbox read-only mount + `write_file(*)` deny | Requires `--allow-unconfined-write` (workspace `.agents/hooks.json` loaded outside sandbox) | Inherits `DBUS_SESSION_BUS_ADDRESS` (keyring); unsets `SSH_*`, `GEMINI_API_KEY` |
| **Grok** (`grok`) | User-configured in `routes.json` or explicit `--model`/`--effort` | Deny rules (`Bash`, write tools) + `--disable-web-search` + empty isolated `HOME` | Requires `--allow-unconfined-write` (no kernel write confinement) | Passes `XAI_API_KEY` only |
| **OpenCode** (`opencode`) | User-configured in `routes.json` or explicit `--model`/`--effort` | `OPENCODE_CONFIG_CONTENT` read-only permissions + `"mcp": {}` + `OPENCODE_DISABLE_PROJECT_CONFIG=1` | Requires `--allow-unconfined-write` (no kernel write confinement) | Dynamically resolves provider env vars from `~/.cache/opencode/models.json` + provider table |

> [!NOTE]
> Models whose inputs may be used for training (`-free`, `contributor`, or `big-pickle` identifiers on OpenCode) are refused by default. Pass `--allow-training-data` only for public or synthetic workloads.

## Requirements

- Linux (POSIX process groups, `os.pidfd_open`, Bubblewrap/user-namespace checks for Claude Code & Antigravity)
- Python **3.12+** (zero third-party runtime dependencies; stdlib only)
- `tmux` (optional if using `--foreground`, required for detached leaf windows)
- One or more supported target CLIs installed (`codex`, `claude`, `agy`, `grok`, `opencode`)

## Installation

### As a CLI (`uv` or `pip`)

```bash
uv tool install .
# or inside a virtualenv:
pip install .
```

### Without installing (directly from a checkout)

```bash
./scripts/agentctl --version
```

### Bootstrap Codex leaf profile and install the agent skill

```bash
# Preview generated files without changing disk:
agentctl init --codex-profile --install-skill all --dry-run

# Generate ~/.codex/leaf.config.toml (disabling user MCPs and non-safety hooks)
# and install the cross-harness-agents skill across installed harnesses:
agentctl init --codex-profile --install-skill all
```

Individual `--install-skill` targets: `claude`, `codex`, `opencode`, `grok`, `agy`, `agents` (`~/.agents/skills/cross-harness-agents`), or `all` (the five per-harness native directories). Add `--symlink` to link instead of copying, and `--force` to replace existing destinations.

## Quick start

```bash
# 1. Inspect available task routes (built-in + optional ~/.config/agentctl/routes.json)
agentctl routes

# 2. Launch a read-only routed worker in a detached tmux window
RUN=$(agentctl start --harness codex --task review --mode read-only \
  --unit review-auth --cwd /path/to/repo --prompt-file brief.md)

# 3. Monitor live output in tmux (optional)
tmux attach -t agents

# 4. Wait for completion and close the finished tmux window
agentctl wait "$RUN"
cat "$RUN/result.json"
cat "$RUN/final.md"
```

### Running OpenCode workers

OpenCode has no built-in default routes (so proprietary code is never silently routed to a training-enabled free tier). Supply an explicit `provider/model` and `--effort` (`none` when the catalog model defines no `variants`), or configure your preferred routes in `~/.config/agentctl/routes.json`:

```bash
# Explicit model + effort (paid provider key picked up selectively from env)
RUN=$(agentctl start --harness opencode --model openrouter/qwen/qwen3-coder-flash \
  --effort low --mode read-only --unit check-parser --cwd /path/to/repo --prompt "Summarize parser.py")

# Zero-cost free Zen tier (public/synthetic data only)
RUN=$(agentctl start --harness opencode --model opencode/deepseek-v4.1-flash-free \
  --effort low --allow-training-data --mode read-only --unit smoke \
  --cwd /path/to/repo --prompt "Reply with pong")
```

## Configuration

All configuration is optional:

- `AGENTCTL_RUNS_DIR` (or `runs_dir` in `config.json`): run artifact directory. Defaults to `$XDG_STATE_HOME/agentctl/runs` (`~/.local/state/agentctl/runs`).
- `AGENTCTL_TMUX_SESSION` (or `tmux_session` in `config.json`): `tmux` session name. Defaults to `agents`.
- `AGENTCTL_ROUTES_FILE` (default `~/.config/agentctl/routes.json`): user-defined `--task` routes and step-up settings. See [`examples/routes.json`](examples/routes.json).
- `AGENTCTL_CONFIG_FILE` (default `~/.config/agentctl/config.json`): defaults and optional opt-in host safety hooks (`claude_hooks`, `agy_hooks`) enforced fail-closed when enabled. See [`examples/config.json`](examples/config.json).
- `AGENTCTL_SHORT_TMP_ROOT`: preferred short physical scratch root for Claude Code's sandbox socket bridge (`$XDG_RUNTIME_DIR` and `/var/tmp` are checked automatically).

## Run lifecycle & commands

- `agentctl start` — run preflight & leaf verification, reserve private `TMPDIR`, launch in `tmux` (or `--foreground`), print run directory.
- `agentctl wait RUN_DIR ... [--timeout S] [--keep-window]` — wait until all listed runs write `exit`, then close those exact windows unless `--keep-window` or timed out.
- `agentctl status [--all] [--json]` — show active and recent (24h) runs, states (`running`, `ok`, `failed`, `incomplete`, `cancelled`, `timeout`, `stopped`, `died`), idle/stalled status, and token counts.
- `agentctl stop RUN_DIR` — terminate the harness process group and clean up escaped descendants holding the run's `TMPDIR`.
- `agentctl close [RUN_DIR ...] [--finished]` — close windows for finished runs while preserving all run artifacts and saved harness sessions.
- `agentctl routes [--harness H] [--json]` — print active `--task` mappings.
- `agentctl init [--codex-profile] [--install-skill ...]` — bootstrap local config/skill files.

## Development and checks

```bash
PYTHONPATH=src python3 -m unittest discover -s tests
uvx mypy --strict src/agentctl
uvx ruff check src/agentctl
```

See [`SKILL.md`](SKILL.md), [`references/adapters.md`](references/adapters.md), [`references/DESIGN.md`](references/DESIGN.md), and [`SECURITY.md`](SECURITY.md) for deep technical details and verified adapter invariants.

## License

MIT — see [`LICENSE`](LICENSE).
