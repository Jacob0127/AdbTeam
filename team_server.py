#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多人 ADB 转发服务。仅监听服务器回环地址，兼容 Python 3.6+，无需 pip。"""

import argparse
import collections
import json
import logging
import os
import secrets
import select
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import ThreadingMixIn
from urllib.parse import unquote, urlsplit


LOOPBACK = "127.0.0.1"
DEFAULT_PORTS = tuple(p for p in range(5030, 5041) if p != 5037)
DEFAULT_CONTROL = 8000
MAX_LINE = 8192
OPEN_TIMEOUT = 12
HEARTBEAT_TIMEOUT = 25
MAX_STREAMS = 64
LOG = logging.getLogger("adb-team")


class Rejected(Exception):
    def __init__(self, message, code=409):
        super().__init__(message)
        self.code = code


def encode(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def read_message(reader):
    line = reader.readline(MAX_LINE + 1)
    if not line:
        raise EOFError()
    if len(line) > MAX_LINE or not line.endswith(b"\n"):
        raise Rejected("消息过长或不完整", 400)
    data = json.loads(line.decode("utf-8"))
    if not isinstance(data, dict):
        raise Rejected("请求应为 JSON 对象", 400)
    return data


def field(data, name, limit=64, required=False):
    value = data.get(name, "")
    if not isinstance(value, str) or len(value) > limit or any(not c.isprintable() for c in value):
        raise Rejected("%s 格式错误，最多 %s 个可打印字符" % (name, limit), 422)
    value = value.strip()
    if required and not value:
        raise Rejected("请填写 %s" % name, 422)
    return value


def close_socket(sock):
    if sock is None:
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    sock.close()


class Stream:
    """一次 adb TCP 连接。一次性 ticket 只会通过对应的 SSH 会话发给持有人。"""
    def __init__(self, frontend, owner):
        self.frontend = frontend
        self.owner = owner
        self.ticket = secrets.token_urlsafe(32)
        self.deadline = time.monotonic() + OPEN_TIMEOUT
        self.backend = None

    def close(self):
        close_socket(self.frontend)
        close_socket(self.backend)

    def relay(self):
        # 独立 TCP 流，保留半关闭，避免大文件和 adb shell 的尾部被截断。
        inputs = [self.frontend, self.backend]
        peers = {self.frontend: self.backend, self.backend: self.frontend}
        for sock in inputs:
            sock.settimeout(30)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        while inputs:
            for source in select.select(inputs, [], [], 5)[0]:
                chunk = source.recv(65536)
                if chunk:
                    peers[source].sendall(chunk)
                else:
                    inputs.remove(source)
                    peers[source].shutdown(socket.SHUT_WR)


class Session:
    def __init__(self, sock, request):
        self.control = sock
        self.port = None
        self.name = field(request, "username", required=True)
        self.hostname = field(request, "hostname")
        self.devices = field(request, "device_serial", 512)
        self.version = field(request, "adb_version")
        self.lease_id = secrets.token_hex(16)  # 公共版本号，用于核对确认框中的占用记录
        self.resume = secrets.token_urlsafe(32)  # 私有重连凭据，绝不放在 /status 里
        self.since = time.time()
        self.seen = time.monotonic()
        self.streams = set()
        self.writes = threading.Lock()

    def send(self, message):
        with self.writes:
            self.control.sendall(encode(message) + b"\n")

    def view(self):
        return {
            "port": self.port, "username": self.name, "hostname": self.hostname,
            "device_serial": self.devices, "adb_version": self.version,
            "lease_id": self.lease_id, "created_at": self.since,
            "age": int(time.monotonic() - self.seen), "streams": len(self.streams),
            "state": "active", "online": True,
        }


def bind_port(port):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name == "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((LOOPBACK, port))
        sock.listen(64)
        sock.setblocking(False)
        return sock
    except OSError:
        sock.close()
        raise


def reject_adb(sock, reason):
    # 即使空闲，端口也由本服务持有，避免 adb 客户端在该端口另起守护进程。
    try:
        sock.settimeout(2)
        if sock.recv(4096):
            message = reason.encode("utf-8")
            sock.sendall(b"FAIL%04x" % len(message) + message)
    except OSError:
        pass
    finally:
        close_socket(sock)


def background(target, *args):
    thread = threading.Thread(target=target, args=args, daemon=True)
    thread.start()
    return thread


class PortPool:
    """所有权切换与分派共用一把锁。只有本服务创建的 Stream 才能被接管操作断开。"""
    def __init__(self, ports, timeout=HEARTBEAT_TIMEOUT):
        self.ports = tuple(sorted(ports))
        self.timeout = timeout
        self.lock = threading.RLock()
        self.listeners = {}
        self.owners = {}
        self.previous = {}
        self.waiting = {}
        self.events = collections.deque(maxlen=100)
        self.stopping = threading.Event()
        self.thread = None

    def start(self):
        self.retry_busy_ports()
        self.thread = background(self.serve)

    def retry_busy_ports(self):
        with self.lock:
            for port in self.ports:
                if port not in self.listeners:
                    try:
                        self.listeners[port] = bind_port(port)
                    except OSError:
                        continue
                    LOG.info("已接管本服务的监听端口 %s", port)

    def record(self, action, owner, detail=""):
        self.events.appendleft(dict(ts=time.time(), port=owner.port, username=owner.name,
                                    action=action, detail=detail))
        LOG.info("%s  %s  %s  %s", owner.port, owner.name, action, detail)

    def status(self):
        with self.lock:
            ports = []
            leases = []
            blocked = []
            for port in self.ports:
                owner = self.owners.get(port)
                if owner:
                    state = "used"
                    leases.append(owner.view())
                elif port not in self.listeners:
                    state = "occupied"
                    blocked.append(port)
                else:
                    state = "free"
                ports.append({"port": port, "state": state})
            return {
                "ok": True, "protocol": 2, "server_time": time.time(),
                "heartbeat_timeout": self.timeout,
                "expected_adb_version": os.getenv("ADB_TUNNEL_ADB_VERSION", ""),
                "pool": {"ports": ports, "start": self.ports[0], "end": self.ports[-1],
                         "total": len(ports), "used": len(leases),
                         "free": len(ports) - len(leases) - len(blocked),
                         "occupied_by_other": blocked, "quarantined": 0},
                "leases": leases,
            }

    def attach(self, owner, request):
        port = request.get("port")
        force = request.get("force", False)
        expected = field(request, "expected_lease_id")
        resume = field(request, "resume")
        if port is not None and (type(port) is not int or port not in self.ports):
            raise Rejected("请选择列表内的端口", 422)
        if type(force) is not bool or (force and (not expected or not port or resume)):
            raise Rejected("强制转发需指定端口并确认当前占用记录", 422)
        if resume and not port:
            raise Rejected("重连必须指定原端口", 422)

        with self.lock:
            if self.stopping.is_set():
                raise Rejected("服务正在停止", 503)
            if port is None:
                port = next((p for p in self.ports
                             if p in self.listeners and p not in self.owners), None)
                if port is None:
                    raise Rejected("没有空闲端口，请等待或选择具体端口强制转发")
            if port not in self.listeners:
                raise Rejected("端口 %s 被其他程序占用，无法转发或接管" % port)
            old = self.owners.get(port)
            if resume:
                # 断网恢复只续接自己最后一次持有的端口，接管者即使已离开也不能抢回。
                if self.previous.get(port) != (owner.name, resume):
                    raise Rejected("原转发已结束或已被接管，已停止自动重连")
            elif force:
                if not old or old.lease_id != expected:
                    raise Rejected("占用情况已变化，请刷新列表后重新确认")
            elif old:
                raise Rejected("端口 %s 已由 %s 占用，请选择空闲端口" % (port, old.name))
            if any(s.name == owner.name and s is not old for s in self.owners.values()):
                raise Rejected("同名用户已在转发，请换一个可区分的显示名")

            if old:
                self._detach(old, "被接管" if force else "恢复连接", owner.name)
            owner.port = port
            self.owners[port] = owner
            self.previous[port] = (owner.name, owner.resume)
            self.record("强制转发" if force else "连接", owner, owner.hostname)

        if old:
            try:
                old.send({"type": "taken", "username": owner.name, "port": port})
            except OSError:
                pass
            finally:
                close_socket(old.control)

    def _detach(self, owner, reason, detail=""):
        # Caller holds self.lock. Drop active and not-yet-paired streams before publishing a new owner.
        if self.owners.get(owner.port) is not owner:
            return
        del self.owners[owner.port]
        for stream in list(owner.streams):
            self._drop_stream(stream)
        self.record(reason, owner, detail)

    def detach(self, owner, manual=False):
        with self.lock:
            if self.owners.get(owner.port) is owner:
                self._detach(owner, "断开" if manual else "连接中断")
                if manual:
                    self.previous.pop(owner.port, None)

    def heartbeat(self, owner, data):
        serial = field(data, "device_serial", 512)
        with self.lock:
            if self.owners.get(owner.port) is not owner:
                return False
            owner.seen = time.monotonic()
            owner.devices = serial
            return True

    def _drop_stream(self, stream):
        self.waiting.pop(stream.ticket, None)
        stream.owner.streams.discard(stream)
        stream.close()

    def drop(self, stream):
        with self.lock:
            self._drop_stream(stream)

    def accept(self, port, listener):
        with self.lock:
            try:
                frontend, _ = listener.accept()
            except OSError:
                return
            owner = self.owners.get(port)
            if not owner or len(owner.streams) >= MAX_STREAMS:
                background(reject_adb, frontend, "ADB Team: port is idle" if not owner
                           else "ADB Team: too many streams")
                return
            stream = Stream(frontend, owner)
            owner.streams.add(stream)
            self.waiting[stream.ticket] = stream
        background(self.notify, stream)

    def notify(self, stream):
        try:
            stream.owner.send({"type": "open", "ticket": stream.ticket})
        except OSError:
            self.drop(stream)

    def pair(self, ticket, sock):
        with self.lock:
            stream = self.waiting.pop(ticket, None)
            if stream is None:
                raise Rejected("转发请求已过期")
            stream.backend = sock
            return stream

    def sweep(self):
        with self.lock:
            now = time.monotonic()
            for stream in list(self.waiting.values()):
                if now >= stream.deadline:
                    self._drop_stream(stream)
            for owner in list(self.owners.values()):
                if now - owner.seen > self.timeout:
                    self._detach(owner, "心跳超时")
                    close_socket(owner.control)

    def serve(self):
        retry = time.monotonic() + 3
        while not self.stopping.is_set():
            listeners = {sock: p for p, sock in self.listeners.items()}
            if listeners:
                for sock in select.select(list(listeners), [], [], 0.25)[0]:
                    self.accept(listeners[sock], sock)
            else:
                self.stopping.wait(0.25)
            self.sweep()
            if time.monotonic() >= retry:
                self.retry_busy_ports()
                retry = time.monotonic() + 3

    def close(self):
        self.stopping.set()
        if self.thread:
            self.thread.join()
        with self.lock:
            for owner in list(self.owners.values()):
                self._detach(owner, "服务关闭")
                close_socket(owner.control)
            for sock in self.listeners.values():
                sock.close()
            self.listeners.clear()


class TeamHandler(BaseHTTPRequestHandler):
    """短请求读取状态。CONNECT 之后同一个套接字承担控制消息或一条原始 ADB 流。"""
    protocol_version = "HTTP/1.1"
    server_version = "ADBTeam/2"
    timeout = 10

    def log_message(self, fmt, *args):
        pass

    def reply(self, status, data):
        body = encode(data)
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def authenticated(self):
        token = self.headers.get("X-API-Token", "")
        if not secrets.compare_digest(token.encode(), self.server.token.encode()):
            self.reply(401, {"detail": "团队口令错误，请核对服务器上的口令"})
            return False
        return True

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/health":
            self.reply(200, {"ok": True, "service": "adb-team", "protocol": 2})
            return
        if not self.authenticated():
            return
        pool = self.server.pool
        if path == "/status":
            self.reply(200, pool.status())
        elif path == "/events":
            with pool.lock:
                events = list(pool.events)
            self.reply(200, {"ok": True, "events": events})
        elif path.startswith("/lease/"):
            name = unquote(path[len("/lease/"):])
            leases = [item for item in pool.status()["leases"] if item["username"] == name]
            if not leases:
                self.reply(404, {"detail": "未找到该用户的转发"})
            else:
                self.reply(200, {"ok": True, "username": name,
                                 "port": leases[0]["port"], "leases": leases})
        else:
            self.reply(404, {"detail": "未知路径"})

    def do_CONNECT(self):
        self.close_connection = True
        if not self.authenticated():
            return
        self.switched = False
        try:
            data = read_message(self.rfile)
            if self.path == "/v2/control":
                self.control(data)
            elif self.path == "/v2/stream":
                self.stream(data)
            else:
                raise Rejected("未知通道", 404)
        except Rejected as exc:
            if not self.switched:
                self.reply(exc.code, {"detail": str(exc)})
        except (ValueError, UnicodeError):
            if not self.switched:
                self.reply(400, {"detail": "无法读取转发请求"})
        except (OSError, EOFError):
            pass

    def switch(self):
        self.switched = True
        self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")

    def control(self, data):
        pool = self.server.pool
        owner = Session(self.connection, data)
        manual = False
        self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        try:
            # 先确认端口，再允许 'open' 消息写入同一通道。
            with owner.writes:
                pool.attach(owner, data)
                self.switch()
                self.wfile.write(encode({"type": "attached", "port": owner.port,
                                         "lease_id": owner.lease_id, "resume": owner.resume}) + b"\n")
            self.connection.settimeout(pool.timeout + 5)
            while True:
                msg = read_message(self.rfile)
                if msg.get("type") == "release":
                    manual = True
                    break
                if msg.get("type") != "ping" or not pool.heartbeat(owner, msg):
                    break
                owner.send({"type": "pong"})
        finally:
            pool.detach(owner, manual)
            if manual:
                owner.send({"type": "released"})

    def stream(self, data):
        pool = self.server.pool
        stream = pool.pair(field(data, "ticket", required=True), self.connection)
        try:
            self.switch()
            stream.relay()
        finally:
            pool.drop(stream)


class TeamServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    request_queue_size = 128
    allow_reuse_address = os.name != "nt"

    def __init__(self, token, port=DEFAULT_CONTROL, ports=DEFAULT_PORTS, timeout=HEARTBEAT_TIMEOUT):
        if not token or not all(32 < ord(c) < 127 for c in token) or len(token) > 256:
            raise ValueError("团队口令应为 1 到 256 个 ASCII 可见字符，不能包含空格")
        if (not ports or len(ports) != len(set(ports)) or 5037 in ports or port in ports
                or not all(1 <= p <= 65535 for p in ports)):
            raise ValueError("端口列表必须非空，不能重复或使用 5037 和管理端口")
        self.token = token
        self.pool = PortPool(ports, timeout)
        super().__init__((LOOPBACK, port), TeamHandler)
        self.pool.start()

    def server_close(self):
        self.pool.close()
        super().server_close()

    def handle_error(self, request, client_address):
        import sys
        if not isinstance(sys.exc_info()[1], (ConnectionError, socket.timeout)):
            LOG.exception("处理本机通道时出错")


def load_token(path):
    supplied = os.environ.get("ADB_TUNNEL_TOKEN", "").strip()
    if supplied:
        return supplied
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with os.fdopen(os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600),
                       "w", encoding="ascii") as out:
            out.write(secrets.token_urlsafe(24) + "\n")
    except FileExistsError:
        pass
    return path.read_text(encoding="ascii").strip()


def main():
    parser = argparse.ArgumentParser(description="ADB Team 服务端，只绑定 127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.getenv("ADB_TUNNEL_PORT", DEFAULT_CONTROL)),
                        help="内部管理端口，默认 8000")
    parser.add_argument("--ports", default=",".join(str(p) for p in DEFAULT_PORTS),
                        help="ADB 端口列表，以逗号分隔，默认 5030-5040 跳过 5037")
    parser.add_argument("--token-file", type=Path, default=Path.home() / ".adb-team" / "token")
    parser.add_argument("--show-token", action="store_true", help="初始化或显示团队口令后退出")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(message)s")
    try:
        token = load_token(args.token_file)
        if args.show_token:
            print(token)
            return
        ports = tuple(int(p.strip()) for p in args.ports.split(","))
        if not 1 <= args.port <= 65535 or args.port == 5037:
            raise ValueError("管理端口无效")
        server = TeamServer(token, args.port, ports)
    except (OSError, ValueError) as exc:
        parser.error("启动失败，请检查口令文件和端口配置：%s" % exc)

    LOG.info("ADB Team 已启动  127.0.0.1:%s  |  %s", args.port, ports)
    LOG.info("团队口令：%s", token)
    LOG.info("停止服务：Ctrl+C；后台停止：python3 team_service.py stop；状态：python3 team_service.py status")
    LOG.info("后台管理：python3 team_service.py start | status | stop | restart")
    blocked = server.pool.status()["pool"]["occupied_by_other"]
    if blocked:
        LOG.warning("以下端口被外部程序占用，等待释放：%s", blocked)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
