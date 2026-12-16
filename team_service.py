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
VERSION = "3"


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


def process_matches(pid):
    try:
        cwd = Path(str(Path("/proc/%s/cwd" % pid))).resolve()
        raw = Path("/proc/%s/cmdline" % pid).read_bytes()
    except OSError:
        return False
    parts = raw.rstrip(bytes([0])).split(bytes([0]))
    for item in parts:
        value = Path(item.decode("utf8", "replace"))
        if value.name != "team_server.py":
            continue
        invoked = value if value.is_absolute() else cwd / value
        try:
            return invoked.resolve() == SERVER.resolve()
        except OSError:
            return False
    return False


def command_line(pid):
    try:
        raw = Path("/proc/%s/cmdline" % pid).read_bytes()
        return raw.replace(bytes([0]), b" ").decode("utf8", "replace")
    except OSError:
        return ""


def owned_processes():
    """Find team_server.py instances whose working directory is this install."""
    found = []
    server = SERVER.resolve()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cwd = Path(str(entry / "cwd")).resolve()
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        args = raw.replace(bytes([0]), b" ").decode("utf8", "replace")
        if "team_server.py" not in args:
            continue
        parts = raw.rstrip(bytes([0])).split(bytes([0]))
        try:
            index = next(i for i, item in enumerate(parts)
                         if Path(item.decode("utf8", "replace")).name == "team_server.py")
        except StopIteration:
            continue
        invoked = Path(parts[index].decode("utf8", "replace"))
        if not invoked.is_absolute():
            invoked = cwd / invoked
        if invoked.resolve() != server:
            continue
        found.append((int(entry.name), [x.decode("utf8", "replace")
                                        for x in parts[index + 1:]]))
    return found


def remember_args(args):
    try:
        previous = json.loads(STATE_FILE.read_text(encoding="utf8"))
    except (OSError, ValueError):
        previous = {}
    previous["args"] = [str(x) for x in args]
    STATE_FILE.write_text(json.dumps(previous, ensure_ascii=False, indent=2),
                          encoding="utf8")


def filter_removed_args(args):
    """Drop obsolete token options from previously persisted launch commands."""
    result = []
    skip = False
    for value in args:
        if skip:
            skip = False
            continue
        if value == "--token-file":
            skip = True
            continue
        if str(value).startswith("--token-file=") or value == "--show-token":
            continue
        result.append(value)
    return result


def start(args):
    pid = read_pid()
    processes = owned_processes()
    if processes:
        pid = pid if pid in {item[0] for item in processes} else processes[0][0]
        if not PID_FILE.exists():
            PID_FILE.write_text(str(pid), encoding="ascii")
        print("ADB Team is already running (pid %s)" % pid)
        return 0
    if pid:
        print("Refusing to start while server.pid belongs to an unrelated process "
              "(%s)" % command_line(pid), file=sys.stderr)
        return 2
    # Running the service commands again must preserve the launch arguments,
    # especially the custom port pool.
    if STATE_FILE.exists():
        try:
            previous = json.loads(STATE_FILE.read_text(encoding="utf8"))
            previous_args = [str(x) for x in previous.get("args", [])]
            if not previous_args:
                command = [str(x) for x in previous.get("command", [])]
                try:
                    command_index = next(i for i, item in enumerate(command)
                                         if Path(item).name == "team_server.py")
                except StopIteration:
                    pass
                else:
                    previous_args = command[command_index + 1:]
        except (OSError, ValueError, TypeError):
            previous_args = []
        if not args and previous_args:
            args = filter_removed_args(previous_args)
    args = filter_removed_args(args)
    cmd = [sys.executable, str(SERVER)] + list(args)
    with LOG_FILE.open("ab", buffering=0) as log:
        process = subprocess.Popen(
            cmd, cwd=str(HERE), stdin=subprocess.DEVNULL,
            stdout=log, stderr=subprocess.STDOUT,
            start_new_session=True, close_fds=True)
    PID_FILE.write_text(str(process.pid), encoding="ascii")
    state = {"pid": process.pid, "started": time.time(), "command": cmd,
             "args": list(args)}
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
    print("ADB Team started (pid %s)" % process.pid)
    print("View status: python3 team_service.py status")
    print("Stop service: python3 team_service.py stop")
    print("Auto-stop: default 7200 seconds; disable: --auto-stop-after 0")
    print("Change interval: python3 team_service.py restart --auto-stop-after 1800")
    print("Log: %s" % LOG_FILE)
    return 0


def stop():
    pid = read_pid()
    processes = owned_processes()
    if not pid and not processes:
        print("ADB Team is not running")
        return 0
    if pid and not process_matches(pid):
        print("Refusing to stop unrelated process %s (%s)" %
              (pid, command_line(pid)), file=sys.stderr)
        return 2
    if processes:
        remember_args(processes[0][1])
    pids = {item[0] for item in processes}
    if pid:
        pids.add(pid)
    for target in pids:
        try:
            os.kill(target, signal.SIGTERM)
        except OSError:
            pass
    for target in pids:
        for unused in range(50):
            try:
                os.kill(target, 0)
            except OSError:
                break
            time.sleep(.1)
        else:
            try:
                os.kill(target, signal.SIGKILL)
            except OSError:
                pass
    try:
        PID_FILE.unlink()
    except OSError:
        pass
    print("ADB Team stopped")
    return 0


def status():
    pid = resolved_pid()
    if not pid:
        print("stopped")
        return 1
    print("running (pid %s)" % pid)
    if LOG_FILE.exists():
        lines = LOG_FILE.read_text(encoding="utf8", errors="replace").splitlines()[-10:]
        for line in lines:
            print(line)
    return 0


def state_snapshot():
    pid = resolved_pid() or 0
    try:
        log = LOG_FILE.read_text(encoding="utf8", errors="replace")[-12000:]
    except OSError:
        log = ""
    return {"running": bool(pid), "pid": pid, "version": VERSION, "log": log}


def resolved_pid():
    pid = read_pid()
    if pid:
        return pid
    processes = owned_processes()
    return processes[0][0] if processes else None


def main():
    parser = argparse.ArgumentParser(description="ADB Team server process manager")
    parser.add_argument("--json", action="store_true", help="输出机器可读状态")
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
    if ns.json:
        state = state_snapshot()
        print(json.dumps(state, ensure_ascii=False))
        return 0 if state["running"] else 1
    return status()


if __name__ == "__main__":
    sys.exit(main())
