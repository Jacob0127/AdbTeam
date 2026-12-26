"""Windows 客户端通信层。管理、心跳及每条 ADB 流复用一个 SSH transport。"""
import base64
import hashlib
import json
import os
import posixpath
import re
import shlex
import shutil
import socket
import subprocess
import threading
import time
import zipfile

import paramiko


class RequestError(Exception):
    pass


class TaskError(RequestError):
    def __init__(self, message, refresh=False, output="", error=""):
        super().__init__(message)
        self.refresh = refresh
        self.output = output
        self.error = error


class ServiceNotFound(TaskError):
    """No deployed ADB Team service was found on the remote host."""

    def __init__(self, message):
        super().__init__(message, refresh=False)


class NewHost(Exception):
    pass


class HostKeyChanged(Exception):
    """The host presented a key that differs from the trusted fingerprint."""

    def __init__(self, expected, actual):
        super().__init__("SSH 主机指纹发生变化")
        self.expected = str(expected or "")
        self.actual = str(actual or "")


def remote_directory(value):
    """Return a shell-safe path, expanding a leading tilde on the server."""
    value = str(value or "~/adb-team").strip()
    if value == "~":
        return '"$HOME"'
    if value.startswith("~/"):
        return '"$HOME"/%s' % shlex.quote(value[2:])
    return shlex.quote(value)


DISCOVER_SERVICE = r'''
import json
import os
from pathlib import Path

configured = os.environ.get("ADB_SERVICE_DIR", "").strip()
if configured:
    path = Path(configured).expanduser().resolve()
    if (path / "team_service.py").is_file():
        print(path)
        raise SystemExit(0)
procs = []
for entry in Path("/proc").iterdir():
    if not entry.name.isdigit():
        continue
    try:
        cwd = Path(str(entry / "cwd")).resolve()
        parts = (entry / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
    except OSError:
        continue
    for raw in parts:
        name = Path(raw.decode("utf8", "replace")).name
        if name != "team_server.py":
            continue
        value = Path(raw.decode("utf8", "replace"))
        directory = (value if value.is_absolute() else cwd / value).resolve().parent
        if (directory / "team_service.py").is_file():
            procs.append(str(directory))
        break
unique = sorted(set(procs))
if len(unique) == 1:
    print(unique[0])
    raise SystemExit(0)
if len(unique) > 1:
    raise SystemExit("MULTI:" + ",".join(unique))
roots = [Path.home(), Path("/opt"), Path("/work"), Path("/srv")]
matches = set()
for root in roots:
    if not root.is_dir():
        continue
    try:
        walker = os.walk(root)
        for current, dirs, files in walker:
            depth = len(Path(current).relative_to(root).parts)
            if depth >= 5:
                dirs[:] = []
            dirs[:] = [d for d in dirs if not d.startswith(".") and d not in {"node_modules", ".git", "__pycache__"}]
            if "team_service.py" in files:
                matches.add(str(Path(current).resolve()))
    except OSError:
        pass
if len(matches) == 1:
    print(matches.pop())
    raise SystemExit(0)
if len(matches) > 1:
    raise SystemExit("MULTI:" + ",".join(sorted(matches)))
raise SystemExit("NOTFOUND")
'''


def resolve_service_directory_connection(ssh, configured=""):
    """Find one deployed service directory over an existing SSH connection."""
    command = "ADB_SERVICE_DIR=%s python3 -c %s" % (
        shlex.quote(str(configured or "")), shlex.quote(DISCOVER_SERVICE))
    _, stdout, stderr = ssh.exec_command(command, timeout=30)
    output = stdout.read(4096).decode("utf8", "replace").strip()
    error = stderr.read(4096).decode("utf8", "replace").strip()
    code = stdout.channel.recv_exit_status()
    if code == 0 and output:
        return output, ""
    if output.startswith("MULTI:"):
        return "", "发现多个 ADB Team 安装目录：%s。请在“服务目录”中指定一个。" % (
            output[6:].replace(",", "\n"))
    detail = (error or output or "NOTFOUND").splitlines()[-1]
    if detail == "NOTFOUND":
        return "", "未找到 team_service.py。请填写该服务器上的服务目录。"
    return "", detail


def resolve_service_directory(cfg):
    """Convenience wrapper that opens and closes its own SSH connection."""
    ssh = login(cfg)
    try:
        return resolve_service_directory_connection(ssh, cfg.get("service_dir"))
    finally:
        ssh.close()


class CheckKey(paramiko.MissingHostKeyPolicy):
    def __init__(self, fingerprint):
        self.expected = fingerprint

    def missing_host_key(self, client, hostname, key):
        digest = hashlib.sha256(key.asbytes()).digest()
        actual = "SHA256:" + base64.b64encode(digest).decode().rstrip("=")
        if not self.expected:
            raise NewHost(actual)
        if self.expected != actual:
            raise HostKeyChanged(self.expected, actual)


def login(cfg):
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(CheckKey(cfg.get("fingerprint")))
    try:
        ssh.connect(cfg["host"], port=cfg["ssh_port"], username=cfg["ssh_user"],
                    password=cfg.get("password") or None, timeout=8,
                    banner_timeout=10, auth_timeout=12, channel_timeout=8,
                    key_filename=cfg.get("key") or None,
                    look_for_keys=not cfg.get("password"), allow_agent=not cfg.get("password"))
        tr = ssh.get_transport()
        tr.set_keepalive(10)
        return ssh
    except Exception:
        ssh.close()
        raise


def remote_service(cfg, action):
    """Run team_service.py over SSH and return a detached-process snapshot.

    The API health check stays authoritative for a running team_server.py.
    The PID file is used to report a separately started process and to avoid
    treating a stale process as healthy.
    """
    if action not in ("status", "start", "stop", "restart"):
        raise ValueError("unsupported service action")
    ssh = login(cfg)
    try:
        directory, error = resolve_service_directory_connection(
            ssh, cfg.get("service_dir"))
        if error:
            raise TaskError(error, refresh=False)
        command = "cd -- %s && python3 team_service.py %s" % (
            remote_directory(directory), shlex.quote(action))
        _, stdout, stderr = ssh.exec_command(command, timeout=18)
        output = stdout.read(1024 * 1024).decode("utf8", "replace").strip()
        error = stderr.read(1024 * 1024).decode("utf8", "replace").strip()
        code = stdout.channel.recv_exit_status()
    finally:
        ssh.close()
    if code != 0:
        detail = (error or output).splitlines()[-1:] or ["远程管理命令失败"]
        raise TaskError(detail[0], refresh=True, output=output, error=error)
    running = bool(code == 0 and output.startswith("running")) if action in (
        "status", "stop") else bool(code == 0 and "started" in output.lower())
    return {
        "running": running,
        "output": output,
        "error": error,
        "exit_code": code,
    }


def service_status(cfg):
    """Read manager version, PID and logs through one SSH connection."""
    ssh = login(cfg)
    try:
        directory, error = resolve_service_directory_connection(
            ssh, cfg.get("service_dir"))
        if error:
            raise TaskError(error, refresh=False)
        command = ("cd -- %s && python3 team_service.py --json status" %
                   remote_directory(directory))
        _, stdout, stderr = ssh.exec_command(command, timeout=12)
        output = stdout.read(1024 * 1024).decode("utf8", "replace").strip()
        error = stderr.read(1024 * 1024).decode("utf8", "replace").strip()
        code = stdout.channel.recv_exit_status()
    finally:
        ssh.close()
    if code not in (0, 1):
        raise TaskError((error or output or "无法读取服务运行信息").splitlines()[-1],
                        refresh=True, output=output, error=error)
    try:
        state = json.loads(output)
    except ValueError:
        raise TaskError("服务端 team_service.py 不是当前版本", refresh=True,
                        output=output, error=error)
    state["version"] = str(state.get("version", ""))
    state["directory"] = directory
    return state


SERVER_PACKAGE_FILES = ("team_server.py", "team_service.py", "ai_adb.py", "README.md")
MAX_SERVER_PACKAGE_SIZE = 20 * 1024 * 1024
PREPARE_REMOTE_DIRECTORY = r'''
import os
from pathlib import Path
path = Path(os.environ["ADB_TARGET_DIR"]).expanduser()
path.mkdir(parents=True, exist_ok=True)
print(path.resolve())
'''


def validate_server_package(path):
    """Validate the release archive before uploading anything to a server."""
    path = os.fspath(path)
    if not os.path.isfile(path):
        raise ValueError("未找到 adb-team-server.zip")
    size = os.path.getsize(path)
    if not 0 < size <= MAX_SERVER_PACKAGE_SIZE:
        raise ValueError("服务端压缩包大小异常")
    try:
        with zipfile.ZipFile(path) as archive:
            entries = archive.infolist()
            names = [entry.filename for entry in entries]
            if len(names) != len(set(names)):
                raise ValueError("服务端压缩包包含重复文件")
            total = 0
            for entry in entries:
                normalized = entry.filename.replace("\\", "/")
                if (normalized.startswith("/") or ".." in normalized.split("/") or
                        "\x00" in normalized):
                    raise ValueError("服务端压缩包包含不安全路径")
                if entry.flag_bits & 1:
                    raise ValueError("服务端压缩包包含加密文件")
                total += entry.file_size
            if total > 100 * 1024 * 1024:
                raise ValueError("服务端压缩包解压后过大")
            names = set(names)
            missing = [name for name in SERVER_PACKAGE_FILES if name not in names]
            if missing:
                raise ValueError("服务端压缩包缺少：%s" % ", ".join(missing))
            unexpected = sorted(names - set(SERVER_PACKAGE_FILES))
            if unexpected:
                raise ValueError(
                    "服务端压缩包只能包含 team_server.py、team_service.py、"
                    "ai_adb.py 和 README.md；发现其他文件：%s" %
                    ", ".join(unexpected))
            if archive.testzip() is not None:
                raise ValueError("服务端压缩包已损坏")
            release = ""
            try:
                source = archive.read("team_service.py").decode("utf8", "replace")
                match = re.search(r'^RELEASE\s*=\s*["\']([^"\']+)["\']',
                                  source, re.MULTILINE)
                release = match.group(1).strip() if match else ""
            except (KeyError, RuntimeError, NotImplementedError):
                pass
    except (zipfile.BadZipFile, zipfile.LargeZipFile, RuntimeError, NotImplementedError):
        raise ValueError("服务端压缩包格式无效")
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return {"size": size, "sha256": digest.hexdigest(), "release": release}


REMOTE_UPDATE_PACKAGE = r'''
import json
import os
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

required = ("team_server.py", "team_service.py", "ai_adb.py", "README.md")
root = Path.cwd().resolve()
archive_path = Path(os.environ["ADB_UPDATE_ZIP"])
token = "%s-%s" % (int(time.time()), os.getpid())
stage = root / (".adb-team-update-" + token)
backup = root / (".adb-team-backup-" + token)
lock_path = root / ".adb-team-update.lock"
lock_handle = None

def run(*args):
    return subprocess.run(
        [sys.executable] + list(args), cwd=str(root),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        universal_newlines=True, timeout=60)

def is_running():
    result = run("team_service.py", "status")
    return result.returncode == 0 and result.stdout.strip().lower().startswith("running")

def acquire_lock():
    handle = lock_path.open("a+b")
    try:
        handle.seek(0)
        if not handle.read(1):
            handle.seek(0)
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise RuntimeError("已有另一个服务端更新正在进行，请稍后重试")
    return handle

def release_lock():
    if lock_handle is None:
        return
    try:
        lock_handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock_handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    lock_handle.close()

try:
    lock_handle = acquire_lock()
    was_running = is_running()
    force_start = os.environ.get("ADB_FORCE_START") == "1"
    try:
        with zipfile.ZipFile(str(archive_path)) as archive:
            entries = archive.infolist()
            archive_names = [entry.filename for entry in entries]
            if len(archive_names) != len(set(archive_names)):
                raise RuntimeError("压缩包包含重复文件")
            total = 0
            for entry in entries:
                normalized = entry.filename.replace("\\", "/")
                if (normalized.startswith("/") or
                        ".." in normalized.split("/") or "\x00" in normalized):
                    raise RuntimeError("压缩包包含不安全路径")
                if entry.flag_bits & 1:
                    raise RuntimeError("压缩包包含加密文件")
                total += entry.file_size
            if total > 100 * 1024 * 1024:
                raise RuntimeError("压缩包解压后过大")
            names = set(archive_names)
            missing = [name for name in required if name not in names]
            if missing:
                raise RuntimeError("压缩包缺少文件：%s" % ", ".join(missing))
            unexpected = sorted(names - set(required))
            if unexpected:
                raise RuntimeError("压缩包包含其他文件：%s" % ", ".join(unexpected))
            if archive.testzip() is not None:
                raise RuntimeError("压缩包已损坏")
            stage.mkdir()
            for name in required:
                value = archive.read(name)
                if len(value) > 100 * 1024 * 1024:
                    raise RuntimeError("压缩包文件过大：%s" % name)
                (stage / name).write_bytes(value)
        if was_running:
            stopped = run("team_service.py", "stop")
            if stopped.returncode != 0:
                raise RuntimeError((stopped.stderr or stopped.stdout or "停止旧服务失败").strip())
        installing = False
        try:
            backup.mkdir()
            for name in required:
                target = root / name
                if target.is_file():
                    shutil.copy2(str(target), str(backup / name))
            installing = True
            for name in required:
                temporary = root / (name + ".update")
                shutil.copy2(str(stage / name), str(temporary))
                os.replace(str(temporary), str(root / name))
            if was_running or force_start:
                started = run("team_service.py", "start")
                healthy = False
                for unused in range(10):
                    if started.returncode == 0 and is_running():
                        healthy = True
                        break
                    time.sleep(.3)
                if not healthy:
                    raise RuntimeError((started.stderr or started.stdout or "新服务启动失败").strip())
        except Exception:
            if installing:
                for name in required:
                    old = backup / name
                    target = root / name
                    if old.is_file():
                        temporary = root / (name + ".restore")
                        shutil.copy2(str(old), str(temporary))
                        os.replace(str(temporary), str(target))
                    else:
                        try:
                            target.unlink()
                        except OSError:
                            pass
            if was_running:
                run("team_service.py", "stop")
                run("team_service.py", "start")
            raise
        print(json.dumps({
            "running": is_running(), "was_running": was_running,
            "directory": str(root), "backup": str(backup),
        }, ensure_ascii=False))
    finally:
        try:
            archive_path.unlink()
        except OSError:
            pass
        shutil.rmtree(str(stage), ignore_errors=True)
finally:
    release_lock()
'''


def update_server_package(cfg, package_path, target_directory=None,
                          start_if_stopped=False):
    """Upload and atomically replace the service package, with rollback on failure."""
    info = validate_server_package(package_path)
    ssh = login(cfg)
    remote_zip = ""
    try:
        if target_directory:
            prepare = "ADB_TARGET_DIR=%s python3 -c %s" % (
                shlex.quote(str(target_directory)),
                shlex.quote(PREPARE_REMOTE_DIRECTORY))
            _, stdout, stderr = ssh.exec_command(prepare, timeout=20)
            directory = stdout.read(4096).decode("utf8", "replace").strip()
            error = stderr.read(4096).decode("utf8", "replace").strip()
            code = stdout.channel.recv_exit_status()
            if code != 0 or not directory:
                raise TaskError(
                    (error or "无法创建远端服务目录").splitlines()[-1],
                    refresh=True, error=error)
        else:
            directory, error = resolve_service_directory_connection(
                ssh, cfg.get("service_dir"))
            if error:
                if "未找到 team_service.py" in error:
                    raise ServiceNotFound(error)
                raise TaskError(error, refresh=False)
        remote_zip = posixpath.join(
            directory, ".adb-team-update-%s-%s.zip" % (int(time.time()), os.getpid()))
        sftp = ssh.open_sftp()
        try:
            sftp.put(os.fspath(package_path), remote_zip)
        finally:
            sftp.close()
        command = "cd -- %s && ADB_UPDATE_ZIP=%s ADB_FORCE_START=%s python3 -c %s" % (
            remote_directory(directory), shlex.quote(remote_zip),
            "1" if start_if_stopped else "0",
            shlex.quote(REMOTE_UPDATE_PACKAGE))
        _, stdout, stderr = ssh.exec_command(command, timeout=120)
        output = stdout.read(1024 * 1024).decode("utf8", "replace").strip()
        error = stderr.read(1024 * 1024).decode("utf8", "replace").strip()
        code = stdout.channel.recv_exit_status()
    except NewHost:
        raise
    finally:
        ssh.close()
    if code != 0:
        detail = (error or output or "服务端更新失败").splitlines()[-1]
        raise TaskError(detail, refresh=True, output=output, error=error)
    try:
        result = json.loads(output.splitlines()[-1])
    except (ValueError, IndexError):
        raise TaskError("服务端更新结果无法解析", refresh=True,
                        output=output, error=error)
    result.update(info)
    return result


REMOTE_AUTOSTART = r'''
import hashlib
import json
import os
import pwd
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

action = os.environ["ADB_AUTOSTART_ACTION"]
root = Path(os.environ["ADB_SERVICE_DIR"]).resolve()
service = root / "team_service.py"
python = sys.executable
key = hashlib.sha256(str(root).encode()).hexdigest()[:10]
unit_name = "adb-team-" + key + ".service"
unit_dir = Path.home() / ".config" / "systemd" / "user"
unit_path = unit_dir / unit_name
marker = "# ADB_TEAM_AUTOSTART:" + key
user_name = os.environ.get("USER") or pwd.getpwuid(os.getuid()).pw_name

def run(command, data=None, timeout=25, env=None):
    try:
        return subprocess.run(command, input=data, cwd=str(root),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True, timeout=timeout, env=env)
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(command, 1, "", str(exc))

def systemd_env():
    env = os.environ.copy()
    runtime = Path("/run/user/%s" % os.getuid())
    if runtime.is_dir():
        env["XDG_RUNTIME_DIR"] = str(runtime)
    return env

def systemd_available():
    if not shutil.which("systemctl"):
        return False
    result = run(["systemctl", "--user", "show-environment"],
                 env=systemd_env(), timeout=10)
    return result.returncode == 0

def linger_enabled():
    if not shutil.which("loginctl"):
        return False
    result = run(["loginctl", "show-user", user_name, "-p", "Linger", "--value"],
                 timeout=10)
    return result.returncode == 0 and result.stdout.strip().lower() == "yes"

def ensure_linger():
    if linger_enabled():
        return True
    if not shutil.which("loginctl"):
        return False
    result = run(["loginctl", "enable-linger", user_name], timeout=15)
    return result.returncode == 0 or linger_enabled()

def unit_value(value):
    return '"%s"' % str(value).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")

def cron_listing():
    cron = shutil.which("crontab")
    if not cron:
        return None, None
    result = run([cron, "-l"], timeout=10)
    if result.returncode == 0:
        return cron, result.stdout
    if result.returncode == 1 and "no crontab" in result.stderr.lower():
        return cron, ""
    if not result.stdout and not result.stderr:
        return cron, ""
    return None, None

def cron_state():
    cron, text = cron_listing()
    return bool(cron and marker in text and "@reboot" in text)

def remove_cron():
    cron, text = cron_listing()
    if not cron:
        return True
    lines = [line for line in text.splitlines() if marker not in line]
    payload = "\n".join(lines)
    if payload:
        payload += "\n"
    return run([cron, "-"], data=payload, timeout=10).returncode == 0

def install_cron():
    cron, text = cron_listing()
    if not cron:
        return False
    lines = [line for line in text.splitlines() if marker not in line]
    command = "@reboot cd %s && %s %s start >> %s 2>&1 %s" % (
        shlex.quote(str(root)), shlex.quote(python), shlex.quote(str(service)),
        shlex.quote(str(root / "server.log")), marker)
    lines.append(command.replace("%", "\\%"))
    return run([cron, "-"], data="\n".join(lines) + "\n", timeout=10).returncode == 0

def status():
    sd = False
    if unit_path.is_file() and systemd_available():
        result = run(["systemctl", "--user", "is-enabled", unit_name],
                     env=systemd_env(), timeout=10)
        sd = result.returncode == 0 and result.stdout.strip() == "enabled" and linger_enabled()
    cron_on = cron_state()
    return {"enabled": bool(sd or cron_on), "mode": "systemd" if sd else
            ("cron" if cron_on else "disabled"), "unit": unit_name}

try:
    if action == "status":
        info = status()
    elif action == "enable":
        enabled = False
        mode = "disabled"
        systemd_ready = False
        if shutil.which("systemctl") and ensure_linger():
            for unused in range(5):
                if systemd_available():
                    systemd_ready = True
                    break
                time.sleep(1)
        if systemd_ready:
            unit_dir.mkdir(parents=True, exist_ok=True)
            content = "\n".join([
                "[Unit]", "Description=ADB Team server " + key,
                "After=network-online.target", "Wants=network-online.target", "",
                "[Service]", "Type=oneshot", "RemainAfterExit=yes",
                "WorkingDirectory=" + unit_value(root),
                "ExecStart=" + unit_value(python) + " " + unit_value(service) + " start",
                "ExecStop=" + unit_value(python) + " " + unit_value(service) + " stop", "",
                "[Install]", "WantedBy=default.target", ""])
            unit_path.write_text(content, encoding="utf8")
            reloaded = run(["systemctl", "--user", "daemon-reload"], env=systemd_env())
            started = reloaded.returncode == 0 and run(
                ["systemctl", "--user", "enable", "--now", unit_name],
                env=systemd_env(), timeout=35).returncode == 0
            if started:
                remove_cron()
                enabled, mode = True, "systemd"
            else:
                try:
                    unit_path.unlink()
                    run(["systemctl", "--user", "daemon-reload"], env=systemd_env())
                except OSError:
                    pass
        if not enabled and install_cron():
            run([python, str(service), "start"], timeout=25)
            enabled, mode = True, "cron"
        info = {"enabled": enabled, "mode": mode, "unit": unit_name}
        if not enabled:
            raise RuntimeError("服务器不支持 systemd 用户自启动或 crontab，开启失败")
    elif action == "disable":
        manager = systemd_available()
        if manager:
            run(["systemctl", "--user", "disable", unit_name], env=systemd_env(), timeout=20)
        try:
            unit_path.unlink()
        except OSError:
            pass
        if manager:
            run(["systemctl", "--user", "daemon-reload"], env=systemd_env())
        remove_cron()
        info = {"enabled": False, "mode": "disabled", "unit": unit_name}
    else:
        raise RuntimeError("未知自启动操作")
    print(json.dumps(info, ensure_ascii=False))
except Exception as exc:
    print(json.dumps({"enabled": False, "mode": "error", "error": str(exc)},
                     ensure_ascii=False))
    sys.exit(1)
'''


def remote_autostart(cfg, action="status"):
    if action not in ("status", "enable", "disable"):
        raise ValueError("unsupported autostart action")
    ssh = login(cfg)
    try:
        directory, error = resolve_service_directory_connection(
            ssh, cfg.get("service_dir"))
        if error:
            if "未找到 team_service.py" in error:
                raise ServiceNotFound(error)
            raise TaskError(error, refresh=False)
        command = "ADB_SERVICE_DIR=%s ADB_AUTOSTART_ACTION=%s python3 -c %s" % (
            shlex.quote(directory), shlex.quote(action),
            shlex.quote(REMOTE_AUTOSTART))
        _, stdout, stderr = ssh.exec_command(command, timeout=75)
        output = stdout.read(1024 * 1024).decode("utf8", "replace").strip()
        error = stderr.read(1024 * 1024).decode("utf8", "replace").strip()
        code = stdout.channel.recv_exit_status()
    finally:
        ssh.close()
    try:
        info = json.loads(output.splitlines()[-1])
    except (ValueError, IndexError):
        raise TaskError((error or output or "自启动状态无法解析").splitlines()[-1],
                        refresh=True, output=output, error=error)
    if code != 0:
        raise TaskError(info.get("error") or error or output or "自启动操作失败",
                        refresh=True, output=output, error=error)
    return info


def exact(sock, n):
    data = bytearray()
    while len(data) < n:
        part = sock.recv(n - len(data))
        if not part:
            raise OSError("连接已关闭")
        data.extend(part)
    return bytes(data)


def devices(adb="adb"):
    # 如果 5037 上已经有 adb，直接枚举，避免用另一版 adb.exe 重启用户的服务。
    try:
        sock = socket.create_connection(("127.0.0.1", 5037), 3)
    except ConnectionRefusedError:
        exe = shutil.which(adb)
        if not exe:
            raise RequestError("未找到 adb.exe，请安装 Android platform-tools 或设置 adb 路径")
        env = os.environ.copy()
        for key in ("ADB_SERVER_SOCKET", "ANDROID_ADB_SERVER_ADDRESS", "ANDROID_ADB_SERVER_PORT"):
            env.pop(key, None)
        subprocess.run([exe, "start-server"], timeout=12, check=True, capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), env=env)
        sock = socket.create_connection(("127.0.0.1", 5037), 3)
    with sock:
        sock.settimeout(5)
        sock.sendall(b"000chost:devices")
        if exact(sock, 4) != b"OKAY":
            raise RequestError("本机 5037 未返回有效 ADB 响应")
        raw = exact(sock, int(exact(sock, 4), 16)).decode("utf8", "replace")
    rows = [line.split() for line in raw.splitlines() if line.strip()]
    ready = [row[0] for row in rows if len(row) > 1 and row[1] == "device"]
    warnings = {"unauthorized": "请在手机上允许 USB 调试", "offline": "设备离线"}
    errors = [warnings.get(row[1], row[1]) for row in rows if len(row) > 1 and row[1] != "device"]
    return ", ".join(ready)[:512], "，".join(errors)


def encode(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"


def read_line(sock, limit=8192):
    # 不预读：CONNECT 响应头后可能紧跟首包 ADB 数据。
    data = bytearray()
    while len(data) < limit:
        data += exact(sock, 1)
        if data[-1] == 10:
            return bytes(data)
    raise OSError("服务器响应过长")


def request(open_channel, path, payload=None):
    channel = open_channel()
    try:
        channel.settimeout(10)
        method = "GET" if payload is None else "CONNECT"
        header = ("%s %s HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
                  % (method, path)).encode("ascii")
        channel.sendall(header + (b"" if payload is None else encode(payload)))
        status = read_line(channel).split()
        if len(status) < 2 or not status[0].startswith(b"HTTP/"):
            raise RequestError("请检查管理端口，服务端没有响应 HTTP")
        code = int(status[1])
        length = 0
        for _ in range(50):
            line = read_line(channel)
            if line == b"\r\n":
                break
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":", 1)[1])
        if code == 200 and payload is not None:
            return channel
        if not 0 < length <= 1024 * 1024:
            raise RequestError("服务端响应无效，请确认运行的是 team_server.py")
        result = json.loads(exact(channel, length))
        if code != 200:
            raise RequestError(result.get("detail") or "管理请求失败 %s" % code)
        channel.close()
        if result.get("protocol") != 3:
            raise RequestError("服务端版本不兼容，请运行 team_server.py")
        return result
    except Exception:
        channel.close()
        raise


def shutdown(sock, how):
    try:
        sock.shutdown(how)
    except (OSError, EOFError):
        pass


def copy_bytes(src, dst):
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except (OSError, EOFError):
        shutdown(src, socket.SHUT_RDWR)
        shutdown(dst, socket.SHUT_RDWR)
    finally:
        shutdown(dst, socket.SHUT_WR)


class Link:
    def __init__(self, ssh, cfg):
        self.ssh = ssh
        self.cfg = cfg
        self.control = None
        self.lease = None
        self.last_ping = self.last_pong = 0
        self.adb_port = 5037

    def open_channel(self):
        dest = ("127.0.0.1", self.cfg["api_port"])
        try:
            return self.ssh.get_transport().open_channel(
                "direct-tcpip", dest, ("127.0.0.1", 0), timeout=7)
        except paramiko.ChannelException as exc:
            raise RequestError("无法通过 SSH 连接服务，请检查 team_server.py、管理端口和 SSH 转发权限：%s" % exc)

    def status(self):
        return request(self.open_channel, "/status")

    def attach(self, serial, port=None, expected="", resume=""):
        if self.control is not None:
            raise RequestError("请先断开当前转发")
        data = dict(username=self.cfg["username"], hostname=socket.gethostname()[:64],
                    device_serial=serial, port=port, expected_lease_id=expected,
                    force=bool(expected), resume=resume)
        channel = request(self.open_channel, "/v2/control", data)
        try:
            grant = json.loads(read_line(channel))
            if grant["type"] != "attached":
                raise RequestError("服务器没有确认转发")
        except Exception:
            channel.close()
            raise
        self.control = channel
        self.lease = grant
        self.last_ping = self.last_pong = time.monotonic()
        return grant

    def forward(self, ticket, report):
        try:
            with request(self.open_channel, "/v2/stream", {"ticket": ticket}) as channel:
                with socket.create_connection(("127.0.0.1", self.adb_port), 4) as local:
                    local.settimeout(None)
                    local.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    channel.settimeout(None)
                    up = threading.Thread(target=copy_bytes, args=(local, channel), daemon=True)
                    up.start()
                    copy_bytes(channel, local)
                    if not channel.closed:
                        up.join()
                    shutdown(local, socket.SHUT_RDWR)
        except (OSError, RequestError, EOFError, paramiko.SSHException) as exc:
            report("ADB 通道已关闭：%s" % exc)

    def tick(self, serial, report):
        channel = self.control
        if channel is None:
            return
        while channel.recv_ready():
            msg = json.loads(read_line(channel))
            if msg["type"] == "open":
                threading.Thread(target=self.forward, args=(msg["ticket"], report), daemon=True).start()
            elif msg["type"] == "pong":
                self.last_pong = time.monotonic()
            elif msg["type"] == "taken":
                port = self.lease["port"]
                self.clear()
                raise RequestError("端口 %s 已由 %s 接管，已停止转发" % (port, msg["username"]))
        now = time.monotonic()
        if channel.closed or channel.eof_received or now - self.last_pong > 18:
            raise OSError("转发连接中断")
        if now - self.last_ping >= 5:
            channel.sendall(encode({"type": "ping", "device_serial": serial}))
            self.last_ping = now

    def clear(self):
        channel, self.control, self.lease = self.control, None, None
        if channel is not None:
            channel.close()

    def release(self):
        if self.control is not None:
            try:
                self.control.settimeout(2)
                self.control.sendall(encode({"type": "release"}))
                while json.loads(read_line(self.control))["type"] != "released":
                    pass
            except (OSError, ValueError, EOFError):
                pass
            finally:
                self.clear()

