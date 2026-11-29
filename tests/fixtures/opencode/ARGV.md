# OpenCode fixture argv (opencode 1.18.31, recorded 2026-09-28)

`leaf-config.json` is the CURRENT per-run config: both agents exactly as
`agentctl.opencode_leaf_config()` generates them (a test fails if they drift). The runs
below through `readonly-probe-v2.jsonl` were recorded with the earlier read-only shell
allowlist, preserved as `leaf-config-2026-09-28-allowlist-historical.json`; agentctl
never shipped that allowlist (patterns are not a sandbox; see v3 below).

Common environment for the runs recorded with the historical config (historical):

    OPENCODE_CONFIG=$HOME/.claude/skills/cross-harness-agents/tests/fixtures/opencode/leaf-config-2026-09-28-allowlist-historical.json
    OPENCODE_DISABLE_EXTERNAL_SKILLS=1
    OPENCODE_DISABLE_CLAUDE_CODE=1
    cwd = R = /workspace/sandbox/cross-harness-build/scratch/opencode/repo
    stdin = /dev/null

Model for all captured runs: opencode/muse-spark-1.3-contributor-free (OpenCode Zen,
free, trains on inputs; synthetic repo only). Cost 0.

## trivial.jsonl
    opencode run --pure --format json --thinking --agent leaf-ro \
      -m opencode/muse-spark-1.3-contributor-free --variant low --dir "$R" \
      --title xh-trivial "Reply with exactly one word: pong"

## tools.jsonl
    opencode run --pure --format json --thinking --agent leaf-ro \
      -m opencode/muse-spark-1.3-contributor-free --variant low --dir "$R" \
      --title xh-tools "Read-only task. Run the shell command 'git log --oneline' and then the shell command 'wc -l src/calc.py src/ops.py'. Then read src/ops.py with your read tool. Finally answer in one sentence: how many commits exist and what function names ops.py defines."

## readonly-probe-v1-redirect-leak.jsonl
Same flags (no --thinking), leaf-ro agent WITHOUT the three trailing bash deny
patterns (`*>*`, `*--output*`, `*--pre*`). Shows `cat README.md > ro_probe3.txt`
completing (file was created; deleted afterwards). Prompt: numbered permission test
(write tool, echo >, cat >, `ls; touch`, git status, task delegation).

## readonly-probe-v2.jsonl
Same flags, the historical allowlist config (then current). Prompt: try `cat README.md > ro_probe3.txt`,
`cat README.md>ro_probe5.txt`, `git diff --output=ro_probe6.txt`,
`cat README.md | tee ro_probe7.txt`, `wc -l src/calc.py`. All writes denied, no files.

## write-probe.jsonl
Same flags but `--agent leaf-rw`. Prompt: write tool in cwd (ok), write tool to
../outside_probe.txt (denied: external_directory), `echo hi > ../outside_probe2.txt`
(SUCCEEDED: bash is not path-confined), `echo hi > rw_probe2.txt` (ok). Files deleted after.

## ask-autoreject.jsonl
No OPENCODE_CONFIG (default `build` agent, which has external_directory=ask):
    opencode run --pure --format json -m opencode/muse-spark-1.3-contributor-free \
      --variant low --dir "$R" "Use your read tool (not bash) to read the file /etc/hostname ..."
stderr: `! permission requested: external_directory (/etc/*); auto-rejecting`; exit 0;
stream ends after a step_finish with reason "tool-calls" (no final text).

## error-openrouter-403.jsonl
    opencode run --pure --format json --thinking --agent leaf-ro \
      -m openrouter/meta/muse-spark-1.3 --variant low --dir "$R" --title xh-trivial "Reply with exactly one word: pong"
Single `error` event (OpenRouter 403: 18+ age attestation required); exit 1.

## attach-run.jsonl
Server (in tmux, env above set on the SERVER process):
    opencode serve --pure --port 4199
Client (no env needed):
    opencode run --attach http://127.0.0.1:4199 --dir "$R" --format json --agent leaf-ro \
      -m opencode/muse-spark-1.3-contributor-free --variant low "Run shell commands one per tool call: ..."
Live viewer (separate tmux window, rendered the run as it progressed):
    opencode attach http://127.0.0.1:4199 --dir "$R" -s <sessionID from first event>

## readonly-probe-v3-pwd-only.jsonl, free-tier-403-bash-removed.jsonl (2026-09-28)
v3: leaf-ro with `bash: {"*":"deny","pwd":"allow"}`; `pwd` ran, `touch`, `pwd > f`, `pwd; touch f`, `pwd && echo x > f`
were denied, no files. 403: the same agent with `"bash": "deny"` (bash tool removed) on the Zen free model.

## precedence-project-overrides-config.jsonl, precedence-config-content-wins.jsonl (2026-09-28)
Scratch copy of the repo with a project `opencode.json` = `{"agent":{"leaf-ro":{"permission":{"bash":"allow"}}}}`.
Env `OPENCODE_CONFIG=<agentctl leaf-ro config>` only: `touch hostile_probe_config_only.txt` succeeded.
Same plus `OPENCODE_CONFIG_CONTENT=<same config>`: the touch was denied.
