#!/usr/bin/env python3
"""Manage the ADB Team server as a detached Linux process."""
import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path


HERE = Path(__file__).resolve().parent
SERVER = HERE / "team_server.py"
PID_FILE = HERE / "server.pid"
LOG_FILE = HERE / "server.log"
STATE_FILE = HERE / "server.json"


def read_pid():
    try:
        pid = int(PID_FILE.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None
    try:
        os.kill(pid, 0)
    except OSError:
        return None
    return pid


def command_line(pid):
    try:
        raw = Path("/proc/%s/cmdline" % pid).read_bytes()
        return raw.replace(bytes([0]), b" ").decode("utf8", "replace")
    except OSError:
        return ""


def team_token(args):
    supplied = os.environ.get("ADB_TUNNEL_TOKEN", "").strip()
    if supplied:
        return supplied
    token_file = Path.home() / ".adb-team" / "token"
    for index, item in enumerate(args):
        if item == "--token-file" and index + 1 < len(args):
            token_file = Path(args[index + 1]).expanduser()
        elif item.startswith("--token-file="):
            token_file = Path(item.split("=", 1)[1]).expanduser()
    try:
        return token_file.read_text(encoding="ascii").strip()
    except OSError:
        return ""

def start(args):
    pid = read_pid()
    if pid:
        print("ADB Team is already running (pid %s)" % pid)
        return 0
    cmd = [sys.executable, str(SERVER)] + list(args)
    with LOG_FILE.open("ab", buffering=0) as log:
        process = subprocess.Popen(
            cmd, cwd=str(HERE), stdin=subprocess.DEVNULL,
            stdout=log, stderr=subprocess.STDOUT,
            start_new_session=True, close_fds=True)
    PID_FILE.write_text(str(process.pid), encoding="ascii")
    state = {"pid": process.pid, "started": time.time(), "command": cmd}
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2),
                          encoding="utf8")
    time.sleep(.6)
    if process.poll() is not None:
        try:
            PID_FILE.unlink()
        except OSError:
            pass
        print("ADB Team failed to start; see %s" % LOG_FILE, file=sys.stderr)
        return 1
    token = team_token(args)
    print("Team token: %s" % token if token else "Team token: unable to read token file")
    print("ADB Team started (pid %s)" % process.pid)
    print("View status: python3 team_service.py status")
    print("Stop service: python3 team_service.py stop")
    print("Auto-stop: default 7200 seconds; disable: --auto-stop-after 0")
    print("Change interval: python3 team_service.py restart --auto-stop-after 1800")
    print("Log: %s" % LOG_FILE)
    return 0


def stop():
    pid = read_pid()
    if not pid:
        print("ADB Team is not running")
        return 0
    cmd = command_line(pid)
    if cmd and "team_server.py" not in cmd:
        print("Refusing to stop unrelated process %s (%s)" % (pid, cmd),
              file=sys.stderr)
        return 2
    os.kill(pid, signal.SIGTERM)
    for unused in range(50):
        try:
            os.kill(pid, 0)
        except OSError:
            break
        time.sleep(.1)
    else:
        os.kill(pid, signal.SIGKILL)
    try:
        PID_FILE.unlink()
    except OSError:
        pass
    print("ADB Team stopped")
    return 0


def status():
    pid = read_pid()
    if not pid:
        print("stopped")
        return 1
    print("running (pid %s)" % pid)
    if LOG_FILE.exists():
        lines = LOG_FILE.read_text(encoding="utf8", errors="replace").splitlines()[-10:]
        for line in lines:
            print(line)
    return 0


def main():
    parser = argparse.ArgumentParser(description="ADB Team server process manager")
    parser.add_argument("action", choices=("start", "stop", "restart", "status"))
    parser.add_argument("server_args", nargs=argparse.REMAINDER)
    ns = parser.parse_args()
    if ns.action == "start":
        return start(ns.server_args)
    if ns.action == "stop":
        return stop()
    if ns.action == "restart":
        stop()
        return start(ns.server_args)
    return status()


if __name__ == "__main__":
    sys.exit(main())
