"""Windows 客户端通信层。管理、心跳及每条 ADB 流复用一个 SSH transport。"""
import base64
import hashlib
import json
import os
import shlex
import shutil
import socket
import subprocess
import threading
import time

import paramiko


class RequestError(Exception):
    pass


class TaskError(RequestError):
    def __init__(self, message, refresh=False, output="", error=""):
        super().__init__(message)
        self.refresh = refresh
        self.output = output
        self.error = error


class NewHost(Exception):
    pass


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
            raise RequestError("SSH 主机指纹发生变化，已停止登录。请联系管理员核对。")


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


def request(open_channel, token, path, payload=None):
    if not token or not all(32 < ord(c) < 127 for c in token):
        raise RequestError("请输入团队口令，不能包含空格或中文")
    channel = open_channel()
    try:
        channel.settimeout(10)
        method = "GET" if payload is None else "CONNECT"
        header = ("%s %s HTTP/1.1\r\nHost: 127.0.0.1\r\nX-API-Token: %s\r\n\r\n"
                  % (method, path, token)).encode("ascii")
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
        if result.get("protocol") != 2:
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
        return request(self.open_channel, self.cfg["token"], "/status")

    def attach(self, serial, port=None, expected="", resume=""):
        if self.control is not None:
            raise RequestError("请先断开当前转发")
        data = dict(username=self.cfg["username"], hostname=socket.gethostname()[:64],
                    device_serial=serial, port=port, expected_lease_id=expected,
                    force=bool(expected), resume=resume)
        channel = request(self.open_channel, self.cfg["token"], "/v2/control", data)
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
            with request(self.open_channel, self.cfg["token"], "/v2/stream", {"ticket": ticket}) as channel:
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

