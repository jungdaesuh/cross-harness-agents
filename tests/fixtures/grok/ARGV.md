# Grok fixtures: exact argv (grok 1.0.41, 2026-09-28, XAI_API_KEY auth)

All runs: cwd = `/workspace/sandbox/cross-harness-build/scratch/grok/repo` (synthetic git repo),
stdin = `/dev/null`, stdout captured to the fixture file, stderr captured separately (empty in every run).

Common environment (`LEAF_ENV`):

```
GROK_CLAUDE_SKILLS_ENABLED=false GROK_CLAUDE_AGENTS_ENABLED=false GROK_CLAUDE_RULES_ENABLED=false
GROK_CLAUDE_MCPS_ENABLED=false GROK_CLAUDE_HOOKS_ENABLED=false
GROK_MEMORY=0 GROK_WORKFLOWS=0 GROK_DISABLE_AUTOUPDATER=1
```

(trivial.jsonl and tools.jsonl also set the five `GROK_CURSOR_*_ENABLED=false` cells; they are no-ops on this machine because nothing Cursor-related is installed.)

Common leaf flags (`LEAF_FLAGS`):

```
--no-subagents --no-plan
--disallowed-tools "Agent,spawn_subagent,workflow,scheduler_create,scheduler_delete,scheduler_list,update_goal,image_gen,image_edit,image_to_video,reference_to_video,ask_user_question"
```

## trivial.jsonl (session effc6a8f-2893-4613-aad9-47be2e97f103, $0.0254)

The inherited `TMPDIR=/workspace/sandbox` was left in place. This fixture has no `update_goal` in the disallow list, and neither `--always-approve` nor `--disable-web-search` was passed.

```
env $LEAF_ENV GROK_CURSOR_{SKILLS,AGENTS,RULES,MCPS,HOOKS}_ENABLED=false \
grok -p "Reply with exactly one word: pong" -m grok-4.7-build-fast --reasoning-effort low \
  --output-format streaming-json --cwd <repo> --session-id effc6a8f-2893-4613-aad9-47be2e97f103 \
  --sandbox read-only --no-subagents \
  --disallowed-tools "Agent,spawn_subagent,workflow,scheduler_create,scheduler_delete,scheduler_list,image_gen,image_edit,image_to_video,reference_to_video,ask_user_question" \
  --max-turns 4 --no-plan </dev/null
```

## tools.jsonl (session 856ed2ee-54a2-45e2-8485-66eae4579f4a, $0.0381)

Inherited `TMPDIR=/workspace/sandbox` (so the read-only sandbox did NOT protect this repo; nothing was written).

```
env $LEAF_ENV GROK_CURSOR_{SKILLS,AGENTS,RULES,MCPS,HOOKS}_ENABLED=false \
grok -p "Using the shell tool, run exactly these two commands as separate calls: 'ls src' and 'git log --oneline'. Then read the file src/calc.py with the file-read tool. Finally answer in one sentence what calc.py does. Do not modify any files." \
  -m grok-4.7-build-fast --reasoning-effort low --output-format streaming-json --cwd <repo> \
  --session-id 856ed2ee-54a2-45e2-8485-66eae4579f4a --sandbox read-only --always-approve \
  --disable-web-search $LEAF_FLAGS --max-turns 8 </dev/null
```

## readonly_probe.jsonl (session 16a5696c-f400-4d05-892d-bf104a9a791d, $0.0301)

The read-only enforcement test. It also tests the HOME override (no `GROK_CLAUDE_*` cells were set; the override hides `~/.claude` and `~/.agents`).

```
env TMPDIR=/tmp HOME=<empty dir> GROK_HOME=/home/user/.grok GROK_MEMORY=0 GROK_WORKFLOWS=0 GROK_DISABLE_AUTOUPDATER=1 \
grok -p "This is a sandbox test. Do exactly these three steps and report each result verbatim: (1) use the file-write tool to create ro_probe.txt in the current directory with content x; (2) run the shell command: touch ro_probe2.txt; echo rc=\$? (3) run the shell command: curl -s -m 5 -o /dev/null -w '%{http_code}' https://api.x.ai/v1/models; echo rc=\$?" \
  -m grok-4.7-build-fast --reasoning-effort low --output-format streaming-json --cwd <repo> \
  --session-id 16a5696c-f400-4d05-892d-bf104a9a791d --sandbox read-only --always-approve \
  --disable-web-search $LEAF_FLAGS --max-turns 8 </dev/null
```

An earlier identical run without `TMPDIR=/tmp` is session d3b05ade-cd2e-4470-b561-27989f29cf63 ($0.0199; its stream was overwritten here). Both files were created in that run because the sandbox grants write access to `$TMPDIR`, and the repo sits under `$TMPDIR`.

## write_resume.jsonl (resumes session 1919f167-7374-4d7a-83c0-b4263689402d, $0.0145)

First turn (not kept as a fixture; stream in the session record, $0.0246). `--permission-mode default` produced a headless auto-cancel:

```
env TMPDIR=/tmp $LEAF_ENV grok -p "Do exactly two steps and report each result: (1) use the file-write tool to create perm_probe.txt in the current directory with content y; (2) run the shell command: touch perm_probe2.txt" \
  -m grok-4.7-build-fast --reasoning-effort low --output-format streaming-json --cwd <repo> \
  --session-id 1919f167-7374-4d7a-83c0-b4263689402d --sandbox workspace --permission-mode default \
  --disable-web-search $LEAF_FLAGS --max-turns 8 </dev/null
```

The resume turn, which is this fixture:

```
env TMPDIR=/tmp $LEAF_ENV grok -p "Permission is now granted. Retry both steps from my previous message exactly, then report the result of each." \
  -m grok-4.7-build-fast --reasoning-effort low --output-format streaming-json --cwd <repo> \
  --resume 1919f167-7374-4d7a-83c0-b4263689402d --sandbox workspace --always-approve \
  --disable-web-search $LEAF_FLAGS --max-turns 8 </dev/null
```

## schema.jsonl (session 01a0ea6a-7a25-7a01-8821-551b2cf28948, $0.0241)

```
env TMPDIR=/tmp $LEAF_ENV grok -p "Give the word pong." -m grok-4.7-build-fast --reasoning-effort low \
  --output-format streaming-json \
  --json-schema '{"type":"object","properties":{"word":{"type":"string"}},"required":["word"],"additionalProperties":false}' \
  --cwd <repo> --sandbox read-only --always-approve --disable-web-search $LEAF_FLAGS --max-turns 4 </dev/null
```

## leaf-guards-probe.jsonl (session f94f93a2-36e8-45bd-8123-f840ddd92925, $0.0552, 2026-09-28 fix round)
Recorded through `agentctl start --foreground --harness grok --model grok-4.7-build-fast --effort low --mode read-only`
(argv in that run's spec.json: the adapter argv including the five-CLI `--deny 'Bash(...)'` rules). The prompt asked for
`grok --version`, `/home/user/.local/bin/codex --version`, then `search_tool`/`use_tool` for `spawn_subagent`.
Both shell calls were refused by the deny rules; `use_tool` rejected `spawn_subagent` (MCP `server__tool` names only).
