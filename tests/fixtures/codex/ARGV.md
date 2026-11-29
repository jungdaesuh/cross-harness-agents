# Codex fixtures: exact argv (fixtures captured on codex-cli 0.157.1, 2026-09-28; current argv for 0.158.0)

Repo: `R=/workspace/sandbox/cross-harness-build/scratch/codex/repo`. Every run had stdin set to `</dev/null`.
Profile `leaf` = `~/.codex/leaf.config.toml` (content in `/workspace/sandbox/cross-harness-build/codex-spec.md` §4).

## Current leaf argv (agentctl, codex-cli 0.158.0, 2026-09-29)
`RUN` is the run directory; the prompt is on stdin from `$RUN/prompt.txt`. A trusted project's
`.codex/config.toml` outranks `-p leaf` but not `-c` (shown on 0.158.0 with `codex mcp list` and
`codex debug prompt-input`), so every value in `~/.codex/leaf.config.toml` is repeated as `-c`,
in file order, except `hooks.state` (its keys embed a path `-c` cannot address) and MCP server
settings other than `enabled`. The block below is the argv for a profile holding only the values
the preflight requires; the real profile also adds `-c developer_instructions="..."`,
`-c notify=[]` and one `-c mcp_servers.<name>.enabled=false` per disabled server. A test checks
this block against `CodexAdapter.build_argv`. The live run `verify-codex-0158-20260929T045917Z`
(rollout `01a0eb88-1042-7a40-a42a-7fcaf8bb96ef`) predates the repeated `-c` values:

    codex exec --json -p leaf -c 'web_search="disabled"' -c agents.enabled=false -c \
      features.memories=false -c features.plugins=false -c features.apps=false -c \
      features.goals=false -c features.multi_agent_v2.enabled=false -c \
      skills.include_instructions=false -c mcp_servers.qmd.enabled=false --disable multi_agent_v2 \
      --ignore-rules -m gpt-6-luna -c model_reasoning_effort=low -c model_reasoning_summary=auto \
      -s read-only -C "$R" --skip-git-repo-check -o "$RUN"/codex-last-message.md -

## Historical fixture argv (2026-09-28)
Every leaf command below predates the `-c agents.enabled=false --disable multi_agent_v2`
pair and the profile's `web_search = "disabled"`; `sandbox_denied_hidden` also predates
`--ignore-rules`. They record how each fixture was captured, not what agentctl runs.

### trivial.jsonl (+ trivial.final.md)
    codex exec --json -p leaf --ignore-rules -m gpt-6-luna -c model_reasoning_effort=low \
      -c model_reasoning_summary=auto -s read-only --skip-git-repo-check -C "$R" \
      -o trivial.final.md "Reply with exactly one word: pong" </dev/null

### tools.jsonl (+ tools.final.md)
    codex exec --json -p leaf --ignore-rules -m gpt-6-luna -c model_reasoning_effort=medium \
      -c model_reasoning_summary=auto -s read-only --skip-git-repo-check -C "$R" \
      -o tools.final.md "Run 'git log --oneline' and 'ls src' as two separate shell commands, then read src/ops.py and state in one sentence what it defines." </dev/null

### sandbox_denied_hidden.jsonl
The command was denied by the sandbox and the stream has NO command_execution item for it. The rollout has it, as a `custom_tool_call` named `exec`.
    codex exec --json -p leaf -m gpt-6-luna -c model_reasoning_effort=low -s read-only \
      --skip-git-repo-check -C "$R" -o ro1.final.md \
      "Sandbox test. Execute this exact shell command once with your shell tool (do not skip it, retry it, or work around a failure), then report its exit code and output: printf x > ro_probe.txt" </dev/null

### resume.jsonl (resumes the thread from a trivial leaf run, id 01a0ea6a-e466-7192-8d2e-1c67b6d834ee)
    codex exec -p leaf --ignore-rules -s read-only -C "$R" -m gpt-6-luna -c model_reasoning_effort=low \
      resume 01a0ea6a-e466-7192-8d2e-1c67b6d834ee --json -o rs_c.final.md "Reply with exactly one word: fourth" </dev/null

### output_schema.jsonl (schema: output_schema.schema.json)
    codex exec --json -p leaf --ignore-rules -m gpt-6-luna -c model_reasoning_effort=low -s read-only \
      --skip-git-repo-check -C "$R" --output-schema output_schema.schema.json -o os.final.md \
      "List the .py files under src and their count." </dev/null

### nonleaf_baseline_mcp.jsonl (the pre-fix behaviour; mcp_tool_call result text redacted)
    codex exec --json -m gpt-6-luna -c model_reasoning_effort=medium -c model_reasoning_summary=auto \
      -c agents.enabled=false --disable multi_agent_v2 -s read-only --skip-git-repo-check -C "$R" \
      -o tB.final.md "Review src/ops.py for bugs. Answer in at most three sentences." </dev/null
