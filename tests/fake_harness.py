#!/usr/bin/env python3
"""Stand-in harness for agentctl tests (stdlib only).

The scenario is argv[1] when it names one, else the SCENARIO setting (so it works behind a
real adapter's argv). Settings $AGENTCTL_FAKE_* come from the environment or from
./agentctl-fake.json (see setting()). Scenarios:
  ok            JSON lines, one non-JSON line, a line echoing TMPDIR/HOME and stdin, exit 0
  hang          start a grandchild `sleep` in the same process group (pid written to
                $AGENTCTL_FAKE_PIDFILE), emit one line, then sleep
  replay:PATH   print PATH's lines, exit with $AGENTCTL_FAKE_EXIT (default 0)
  replay-escape:PATH  replay, then leave a setsid'd `sleep` holding stdout (pid written to
                $AGENTCTL_FAKE_PIDFILE) and exit 0
  replay-hang:PATH  print PATH's first line, then sleep (a harness still working after it)
  close-stdout  emit one line, close stdout, keep running
  stubborn      ignore SIGTERM, emit one line, keep running
  orphan-holder leave a same-group shell holding stdout (pid written to $AGENTCTL_FAKE_PIDFILE)
                that prints one line after 1 s and then sleeps; exit 0 at once
  background    start a same-group `sleep` detached from stdout (pid written to
                $AGENTCTL_FAKE_PIDFILE), as a shell tool's `cmd &` would; finish ok, exit 0
  detached      start a `sleep` in its own session (setsid, as agy's run_command does),
                detached from stdout (pid written to $AGENTCTL_FAKE_PIDFILE); finish ok
"""

import json
import os
import signal
import subprocess
import sys
import time

SCENARIOS = (
    "ok",
    "hang",
    "close-stdout",
    "stubborn",
    "orphan-holder",
    "background",
    "detached",
)


SETTINGS_FILE = "agentctl-fake.json"


def setting(name: str) -> str | None:
    """$AGENTCTL_FAKE_<name>, else that key of ./agentctl-fake.json. Behind a real adapter
    agentctl passes only allowlisted variables, so tests write the file in the workspace."""
    key = f"AGENTCTL_FAKE_{name}"
    if key in os.environ:
        return os.environ[key]
    if os.path.exists(SETTINGS_FILE):
        with open(SETTINGS_FILE) as settings:
            value = json.load(settings).get(key)
            return value if isinstance(value, str) else None
    return None


def pidfile_path() -> str:
    path = setting("PIDFILE")
    if path is None:
        raise SystemExit(
            "fake harness: AGENTCTL_FAKE_PIDFILE is required for this scenario"
        )
    return path


def emit(line: str) -> None:
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def main() -> int:
    requested = sys.argv[1] if len(sys.argv) > 1 else ""
    scenario = (
        requested
        if requested in SCENARIOS or requested.startswith("replay")
        else (setting("SCENARIO") or "ok")
    )
    if scenario.startswith("replay-hang:"):
        with open(scenario.partition(":")[2]) as replay:
            emit(replay.readline().rstrip("\n"))
        time.sleep(60)
        return 0
    if scenario.startswith(("replay:", "replay-escape:")):
        with open(scenario.partition(":")[2]) as replay:
            for line in replay:
                emit(line.rstrip("\n"))
        if scenario.startswith("replay-escape:"):
            escaped = subprocess.Popen(["sleep", "30"], start_new_session=True)
            with open(pidfile_path(), "w") as pidfile:
                pidfile.write(str(escaped.pid))
        return int(setting("EXIT") or "0")
    if scenario == "close-stdout":
        emit(json.dumps({"type": "msg", "text": "closing stdout"}))
        os.close(1)
        time.sleep(60)
        return 0
    if scenario == "orphan-holder":
        holder = subprocess.Popen(
            [
                "sh",
                "-c",
                'sleep 1; echo \'{"type": "msg", "text": "late"}\'; exec sleep 60',
            ]
        )
        with open(pidfile_path(), "w") as pidfile:
            pidfile.write(str(holder.pid))
        return 0
    if scenario in ("background", "detached"):
        job = subprocess.Popen(
            ["sleep", "60"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=scenario == "detached",
        )
        with open(pidfile_path(), "w") as pidfile:
            pidfile.write(str(job.pid))
        emit(json.dumps({"type": "msg", "text": "started a background job"}))
        emit(json.dumps({"type": "end", "input": 1, "cached": 0, "output": 1}))
        return 0
    if scenario == "stubborn":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        emit(json.dumps({"type": "msg", "text": "ignoring SIGTERM"}))
        time.sleep(60)
        return 0
    if scenario == "hang":
        child = subprocess.Popen(["sleep", "60"])
        with open(pidfile_path(), "w") as pidfile:
            pidfile.write(str(child.pid))
        emit(json.dumps({"type": "msg", "text": "working"}))
        time.sleep(60)
        return 0
    sys.stderr.write("fake harness stderr line\n")
    emit(json.dumps({"type": "session", "id": "fake-session-1"}))
    emit(json.dumps({"type": "msg", "text": "hello"}))
    emit("this line is not JSON")
    emit(
        json.dumps(
            {
                "type": "env",
                "tmpdir": os.environ.get("TMPDIR"),
                "override": os.environ.get("AGENTCTL_FAKE_OVERRIDE"),
                "unset_present": "AGENTCTL_FAKE_UNSET" in os.environ,
                "names": sorted(os.environ),
                "values": {
                    name: os.environ.get(name)
                    for name in (
                        "HOME",
                        "SHELL",
                        "CLAUDE_CODE_SHELL",
                        "CLAUDE_CODE_EFFORT_LEVEL",
                        "DBUS_SESSION_BUS_ADDRESS",
                    )
                },
                "stdin": sys.stdin.read(),
            }
        )
    )
    emit(json.dumps({"type": "cmd", "command": "ls", "exit": 0}))
    emit(json.dumps({"type": "msg", "text": "final answer"}))
    sys.stdout.write(
        json.dumps({"type": "end", "input": 10, "cached": 4, "output": 3})
    )  # no newline
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
