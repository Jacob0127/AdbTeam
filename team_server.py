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
DEFAULT_INITIAL_PORTS = 3
DEFAULT_SCALE_THRESHOLD = 70
DEFAULT_SCALE_STEP = 50
DEFAULT_SCALE_DOWN_AFTER = 300
DEFAULT_SCALE_DOWN_USAGE = 30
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


def wake_pair():
    """Two loopback UDP sockets: selectable wakeup without TCP sockets or a thread."""
    reader = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    reader.bind((LOOPBACK, 0))
    reader.setblocking(False)
    writer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    writer.bind((LOOPBACK, 0))
    writer.setblocking(False)
    return reader, writer, reader.getsockname()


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
    """动态管理候选端口；仅监听当前容量内的端口。"""
    def __init__(self, ports, timeout=HEARTBEAT_TIMEOUT,
                 initial=None, threshold=DEFAULT_SCALE_THRESHOLD,
                 step=DEFAULT_SCALE_STEP, scale_down_after=DEFAULT_SCALE_DOWN_AFTER,
                 scale_down_usage=DEFAULT_SCALE_DOWN_USAGE):
        self.ports = tuple(sorted(ports))
        self.timeout = timeout
        self.minimum = max(1, min(len(self.ports), int(initial or DEFAULT_INITIAL_PORTS)))
        self.capacity = self.minimum
        self.threshold = max(1, min(100, int(threshold)))
        self.step = max(1, min(100, int(step)))
        self.scale_down_after = max(0, int(scale_down_after))
        self.scale_down_usage = max(1, min(99, int(scale_down_usage)))
        self.lock = threading.RLock()
        self.listeners = {}
        self.owners = {}
        self.previous = {}
        self.waiting = {}
        self.events = collections.deque(maxlen=100)
        self.stopping = threading.Event()
        self.thread = None
        self.last_scale_up = None
        self.last_scale_down = None
        self.idle_since = time.monotonic()
        self._wake_reader, self._wake_writer, self._wake_target = wake_pair()

    def _wake(self):
        try:
            self._wake_writer.sendto(b"x", self._wake_target)
        except (BlockingIOError, OSError):
            pass

    def _drain_wake(self):
        while True:
            try:
                if not self._wake_reader.recv(4096):
                    return
            except (BlockingIOError, OSError):
                return

    def _next_deadline_locked(self, retry_at=None):
        """Earliest work deadline, or None when only socket/command I/O can wake us."""
        deadlines = [stream.deadline for stream in self.waiting.values()]
        # sweep uses a strict > timeout check; wake just after the boundary.
        deadlines.extend(owner.seen + self.timeout + 0.000001
                         for owner in self.owners.values())
        if retry_at is not None:
            deadlines.append(retry_at)
        if (self.capacity > self.minimum and self.scale_down_after > 0 and
                self.usage_percent() < self.scale_down_usage):
            deadlines.append(self.idle_since + self.scale_down_after)
        return min(deadlines) if deadlines else None

    def active_ports(self):
        return self.ports[:self.capacity]

    def usage_percent(self):
        if not self.capacity:
            return 0
        active = self.active_ports()
        occupied = sum(1 for port in active if port in self.owners or port not in self.listeners)
        return int(round(occupied * 100.0 / len(active)))

    def capacity_step(self):
        return max(1, int(round(self.capacity * self.step / 100.0)))

    def can_scale_up(self):
        return self.capacity < len(self.ports)

    def scale_up(self):
        with self.lock:
            if not self.can_scale_up():
                return False
            previous = self.capacity
            new_capacity = self.capacity + self.capacity_step()
            self.capacity = min(len(self.ports), max(self.capacity + 1, new_capacity))
            added = self.active_ports()[previous:self.capacity]
            for port in added:
                if port not in self.listeners:
                    try:
                        self.listeners[port] = bind_port(port)
                    except OSError:
                        continue
            self.last_scale_up = time.monotonic()
            self.idle_since = self.last_scale_up
            LOG.info("端口池自动扩容 %s -> %s（新增候选 %s）",
                     previous, self.capacity, ",".join(map(str, added)))
            self._wake()
            return True

    def scale_down(self):
        with self.lock:
            if self.capacity <= self.minimum:
                return False
            active = self.active_ports()
            free_tail = []
            for port in reversed(active[self.minimum:]):
                if port in self.owners:
                    break
                free_tail.append(port)
            if not free_tail:
                return False
            target = max(self.minimum, self.capacity - max(1, len(free_tail) // 2))
            target = max(self.minimum, target)
            removed = active[target:self.capacity]
            if any(port in self.owners for port in removed):
                removable = []
                for port in reversed(removed):
                    if port in self.owners:
                        break
                    removable.append(port)
                if not removable:
                    return False
                target = self.capacity - len(removable)
            for port in active[target:self.capacity]:
                listener = self.listeners.pop(port, None)
                if listener is not None:
                    listener.close()
            self.capacity = target
            self.last_scale_down = time.monotonic()
            self.idle_since = self.last_scale_down
            LOG.info("端口池自动缩容到 %s", self.capacity)
            return True

    def start(self):
        self.retry_busy_ports()
        self.thread = background(self.serve)

    def retry_busy_ports(self):
        with self.lock:
            for port in self.active_ports():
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
            active = self.active_ports()
            ports = []
            leases = []
            blocked = []
            for port in active:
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
                "ok": True, "protocol": 3, "server_time": time.time(),
                "heartbeat_timeout": self.timeout,
                "expected_adb_version": os.getenv("ADB_TUNNEL_ADB_VERSION", ""),
                "pool": {"ports": ports, "start": active[0], "end": active[-1],
                         "total": len(active), "used": len(leases),
                         "free": len(active) - len(leases) - len(blocked),
                         "occupied_by_other": blocked, "quarantined": 0,
                         "capacity": self.capacity, "minimum": self.minimum,
                         "maximum": len(self.ports), "usage_percent": self.usage_percent(),
                         "threshold": self.threshold, "step_percent": self.step,
                         "scale_down_after": self.scale_down_after},
                "leases": leases,
            }

    def attach(self, owner, request):
        port = request.get("port")
        force = request.get("force", False)
        expected = field(request, "expected_lease_id")
        resume = field(request, "resume")
        if port is not None and (type(port) is not int or port not in self.ports):
            raise Rejected("请选择候选端口列表内的端口", 422)

        if port is not None and port not in self.active_ports() and not resume:
            # Switching to a valid-but-not-yet-enabled candidate enables it.
            while port not in self.active_ports() and self.can_scale_up():
                before = self.capacity
                self.scale_up()
                if self.capacity == before:
                    break
        if type(force) is not bool or (force and (not expected or not port or resume)):
            raise Rejected("强制转发需指定端口并确认当前占用记录", 422)
        if resume and not port:
            raise Rejected("重连必须指定原端口", 422)

        with self.lock:
            if self.stopping.is_set():
                raise Rejected("服务正在停止", 503)
            if port is None:
                port = next((p for p in self.active_ports()
                             if p in self.listeners and p not in self.owners), None)
                while port is None and self.can_scale_up():
                    self.scale_up()
                    port = next((p for p in self.active_ports()
                                 if p in self.listeners and p not in self.owners), None)
                if port is None:
                    raise Rejected("没有空闲端口，请等待或选择具体端口强制转发")
            if port not in self.listeners:
                raise Rejected("端口 %s 被其他程序占用，无法转发或接管" % port)
            old = self.owners.get(port)
            if resume:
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
            if self.usage_percent() >= self.threshold:
                self.scale_up()

        if old:
            try:
                old.send({"type": "taken", "username": owner.name, "port": port})
            except OSError:
                pass
            finally:
                close_socket(old.control)
        self._wake()

    def _detach(self, owner, reason, detail=""):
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
                if len(self.owners) * 100 < self.capacity * self.scale_down_usage:
                    self.idle_since = time.monotonic()
                self._wake()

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
            self._wake()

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
            self._wake()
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
            usage = self.usage_percent()
            if self.capacity > self.minimum and usage < self.scale_down_usage:
                if self.scale_down_after and now - self.idle_since >= self.scale_down_after:
                    self.scale_down()
            else:
                self.idle_since = now

    def serve(self):
        retry_at = None
        while not self.stopping.is_set():
            with self.lock:
                listeners = {sock: p for p, sock in self.listeners.items()}
                blocked = any(port not in self.listeners for port in self.active_ports())
                now = time.monotonic()
                if blocked and retry_at is None:
                    retry_at = now + 3
                elif not blocked:
                    retry_at = None
                deadline = self._next_deadline_locked(retry_at)
            timeout = None if deadline is None else max(0.0, deadline - time.monotonic())
            readers = [self._wake_reader] + list(listeners)
            try:
                ready = select.select(readers, [], [], timeout)[0]
            except (OSError, ValueError):
                if self.stopping.is_set():
                    break
                raise
            if self._wake_reader in ready:
                self._drain_wake()
            for sock in ready:
                if sock in listeners:
                    self.accept(listeners[sock], sock)
            self.sweep()
            if retry_at is not None and time.monotonic() >= retry_at:
                self.retry_busy_ports()
                retry_at = time.monotonic() + 3

    def close(self):
        self.stopping.set()
        self._wake()
        if self.thread:
            self.thread.join()
        with self.lock:
            for owner in list(self.owners.values()):
                self._detach(owner, "服务关闭")
                close_socket(owner.control)
            for sock in self.listeners.values():
                sock.close()
            self.listeners.clear()
            for sock in (self._wake_reader, self._wake_writer):
                try:
                    sock.close()
                except OSError:
                    pass


class TeamHandler(BaseHTTPRequestHandler):
    """短请求读取状态。CONNECT 之后同一个套接字承担控制消息或一条原始 ADB 流。"""
    protocol_version = "HTTP/1.1"
    server_version = "ADBTeam/3"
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

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/health":
            self.reply(200, {"ok": True, "service": "adb-team", "protocol": 3})
            return
        pool = self.server.pool
        if path == "/status":
            data = pool.status()
            self.reply(200, data)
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

    def __init__(self, port=DEFAULT_CONTROL, ports=DEFAULT_PORTS, timeout=HEARTBEAT_TIMEOUT,
                 initial_ports=DEFAULT_INITIAL_PORTS, scale_threshold=DEFAULT_SCALE_THRESHOLD,
                 scale_step=DEFAULT_SCALE_STEP, scale_down_after=DEFAULT_SCALE_DOWN_AFTER):
        if (not ports or len(ports) != len(set(ports)) or 5037 in ports or port in ports
                or not all(1 <= p <= 65535 for p in ports)):
            raise ValueError("端口列表必须非空，不能重复或使用 5037 和管理端口")
        self.pool = PortPool(ports, timeout, initial_ports, scale_threshold,
                             scale_step, scale_down_after)
        super().__init__((LOOPBACK, port), TeamHandler)
        self._serve_stop = threading.Event()
        self._serve_done = threading.Event()
        self._serve_wake_reader, self._serve_wake_writer, self._serve_wake_target = wake_pair()
        self.pool.start()

    def _wake_serve(self):
        try:
            self._serve_wake_writer.sendto(b"x", self._serve_wake_target)
        except (BlockingIOError, OSError):
            pass

    def _drain_serve_wake(self):
        while True:
            try:
                if not self._serve_wake_reader.recv(4096):
                    return
            except (BlockingIOError, OSError):
                return

    def serve_forever(self, poll_interval=0.5):
        """Wait for management connections without periodic polling."""
        del poll_interval  # shutdown uses the explicit wake socketpair instead.
        self._serve_done.clear()
        try:
            while not self._serve_stop.is_set():
                try:
                    ready = select.select([self, self._serve_wake_reader], [], [])[0]
                except (OSError, ValueError):
                    if self._serve_stop.is_set():
                        break
                    raise
                if self._serve_wake_reader in ready:
                    self._drain_serve_wake()
                if self in ready and not self._serve_stop.is_set():
                    self._handle_request_noblock()
                self.service_actions()
        finally:
            self._serve_done.set()

    def shutdown(self):
        """Stop serve_forever from another thread and wake its blocking select."""
        self._serve_stop.set()
        self._wake_serve()
        self._serve_done.wait()

    def server_close(self):
        self._serve_stop.set()
        self._wake_serve()
        self.pool.close()
        super().server_close()
        for sock in (self._serve_wake_reader, self._serve_wake_writer):
            try:
                sock.close()
            except OSError:
                pass

    def handle_error(self, request, client_address):
        import sys
        if not isinstance(sys.exc_info()[1], (ConnectionError, socket.timeout)):
            LOG.exception("处理本机通道时出错")


def main():
    parser = argparse.ArgumentParser(description="ADB Team 服务端，只绑定 127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.getenv("ADB_TUNNEL_PORT", DEFAULT_CONTROL)),
                        help="内部管理端口，默认 8000")
    parser.add_argument("--ports", default=",".join(str(p) for p in DEFAULT_PORTS),
                        help="ADB 端口列表，以逗号分隔，默认 5030-5040 跳过 5037")
    parser.add_argument("--initial-capacity", dest="initial_ports", type=int, default=DEFAULT_INITIAL_PORTS,
                        help="启动时监听的端口数量，默认 3")
    parser.add_argument("--scale-threshold", type=int, default=DEFAULT_SCALE_THRESHOLD,
                        help="扩容使用率阈值，默认 70")
    parser.add_argument("--scale-step", type=int, default=DEFAULT_SCALE_STEP,
                        help="扩容增量百分比，默认 50")
    parser.add_argument("--scale-down-after", type=int, default=DEFAULT_SCALE_DOWN_AFTER,
                        help="低使用率持续多少秒后缩容，0 表示关闭，默认 300")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(message)s")
    try:
        try:
            ports = tuple(int(p.strip()) for p in args.ports.split(","))
        except ValueError:
            raise ValueError("ADB 端口列表必须是逗号分隔的整数")
        if not 1 <= args.port <= 65535 or args.port == 5037:
            raise ValueError("管理端口必须是 1 到 65535 之间，且不能使用 5037")
        if not 1 <= args.initial_ports <= len(ports):
            raise ValueError("初始端口数量必须在 1 到候选端口总数之间")
        if not 1 <= args.scale_threshold <= 100:
            raise ValueError("扩容阈值必须在 1 到 100 之间")
        if not 1 <= args.scale_step <= 100:
            raise ValueError("扩容步长必须在 1 到 100 之间")
        if args.scale_down_after < 0:
            raise ValueError("缩容等待时间不能为负数")

        server = TeamServer(args.port, ports, initial_ports=args.initial_ports,
                            scale_threshold=args.scale_threshold,
                            scale_step=args.scale_step,
                            scale_down_after=args.scale_down_after)
    except (OSError, ValueError) as exc:
        parser.error("启动失败，请检查端口配置：%s" % exc)

    LOG.info("ADB Team 已启动  127.0.0.1:%s  | 候选端口 %s", args.port, ports)
    LOG.info("端口池初始 %s/%s，扩容阈值 %s%%，扩容步长 %s%%，缩容等待 %s 秒",
             server.pool.capacity, len(ports), server.pool.threshold,
             server.pool.step, server.pool.scale_down_after)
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
