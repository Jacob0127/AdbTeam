#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AI 调用端：自动找到"当前登录人"的隧道端口，然后安全地执行 adb 命令。

运行环境：Linux 服务器（Python 3.6 即可，纯标准库，无需 pip install）。

用法
----
    python3 ai_adb.py --user NAME devices
    python3 ai_adb.py --user NAME -s <serial> shell getprop ro.build.version.release
    python3 ai_adb.py --list                      # 看看当前谁占了端口
    python3 ai_adb.py --user NAME --probe-only                # 只检查隧道通不通
    python3 ai_adb.py --user NAME --dry-run devices           # 只打印将要执行的命令
    python3 ai_adb.py --port 5039 devices         # 显式指定端口
    python3 ai_adb.py --user NAME -- devices                  # adb 参数里含本脚本的开关时用 -- 分隔

多人使用时请指定 --user 显示名和 --port 端口，或设置 ADB_TUNNEL_USER。
本脚本会在执行前核对在线租约和 ADB 协议，避免误连其他设备。
"""

from __future__ import print_function

import argparse
import json
import os
import shlex
import socket
import subprocess
import sys

try:
    from urllib.request import Request, urlopen
    from urllib.error import HTTPError, URLError
except ImportError:  # pragma: no cover - Python 2 兼容，仅作保险
    from urllib2 import Request, urlopen, HTTPError, URLError


class TunnelError(Exception):
    """给用户看的错误，不打印堆栈。"""
    pass


def recv_exact(sock, count):
    """精确读取 count 字节，读不满返回 None。"""
    buf = b""
    while len(buf) < count:
        try:
            chunk = sock.recv(count - len(buf))
        except socket.timeout:
            return None
        if not chunk:
            return None
        buf += chunk
    return buf


def probe_adb_server(port, timeout):
    """用 ADB 协议探测端口后面是不是 adb server。返回 (是否可连, 协议版本, 说明)。"""
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    except (socket.error, OSError) as exc:
        return False, None, "端口 %s 不可连（%s）" % (port, exc)

    sock.settimeout(timeout)
    try:
        # adb 线协议：请求 = 4 位十六进制长度 + payload
        # 响应 = 4 字节状态(OKAY/FAIL) + 4 位十六进制长度 + body
        # 真实 server 对 host:version 的响应是 b'OKAY00040029'（41 为协议版本号）
        payload = b"host:version"
        sock.sendall(("%04x" % len(payload)).encode("ascii") + payload)

        status = recv_exact(sock, 4)
        if status is None:
            return True, None, "端口 %s 可连，但不是 adb server（无响应头）" % port
        if status not in (b"OKAY", b"FAIL"):
            return True, None, "端口 %s 返回的不是合法 adb 协议头（%r）" % (port, status)

        length_head = recv_exact(sock, 4)
        if length_head is None:
            return True, None, "端口 %s 的 adb 响应不完整" % port
        try:
            length = int(length_head.decode("ascii"), 16)
        except ValueError:
            return True, None, "端口 %s 返回的不是合法 adb 长度头（%r）" % (port, length_head)
        if length <= 0 or length > 1024:
            return True, None, "端口 %s 返回的 adb 响应长度异常（%s）" % (port, length)

        body = recv_exact(sock, length)
        if body is None:
            return True, None, "端口 %s 的 adb 响应不完整" % port

        if status == b"FAIL":
            detail = body.decode("utf-8", "replace").strip()
            return True, None, "端口 %s 上的 adb server 拒绝请求：%s" % (port, detail)

        version_text = body.decode("ascii", "replace").strip()
        try:
            version = int(version_text, 16)
        except ValueError:
            return True, None, (
                "端口 %s 上的 adb server 回到的版本号无法解析（%r，应为 4 位十六进制）"
                % (port, version_text[:32])
            )
        return True, version, "OK"
    except (socket.error, OSError) as exc:
        return True, None, "端口 %s 探测失败：%s" % (port, exc)
    finally:
        try:
            sock.close()
        except Exception:
            pass


def fetch_status(server, token, timeout):
    url = server.rstrip("/") + "/status"
    req = Request(url)
    if token:
        req.add_header("X-API-Token", token)
    try:
        response = urlopen(req, timeout=timeout)
        raw = response.read().decode("utf-8")
    except HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        raise TunnelError("服务端返回 HTTP %s：%s" % (exc.code, body))
    except URLError as exc:
        raise TunnelError("连不上服务端 %s：%s" % (server, exc.reason))
    except OSError as exc:
        raise TunnelError("读取服务器状态失败：%s" % exc)
    try:
        return json.loads(raw)
    except ValueError:
        raise TunnelError("服务端 /status 返回的不是合法 JSON")


def ssh_source_ip():
    """SSH_CLIENT = '源IP 源端口 服务端端口'；SSH_CONNECTION 同理。"""
    for name in ("SSH_CLIENT", "SSH_CONNECTION"):
        value = os.getenv(name, "").strip()
        if value:
            parts = value.split()
            if parts and ":" not in parts[0]:  # IPv4
                return parts[0]
    return ""


def resolve_identity(args):
    """只认 显式指定 和 SSH 源 IP。

    不再回退到 USER：服务器上多人共用一个账号，USER 去匹配一定落空，
    还会挡住“唯一租约自动选用”的兜底逻辑。
    """
    if args.user:
        return "user", args.user.strip()
    env_user = os.getenv("ADB_TUNNEL_USER", "").strip()
    if env_user:
        return "user", env_user
    source_ip = ssh_source_ip()
    if source_ip:
        return "ip", source_ip
    return "", ""


def pick_lease(status, args):
    mode, identity = resolve_identity(args)
    leases = status.get("leases", [])

    if status.get("protocol") == 2:
        # 多人版的 SSH 转发均来自回环地址，不能通过 IP 猜测身份。
        if mode != "user" and args.port is None:
            raise TunnelError("多人版请显式指定 --user 显示名 或 --port 端口")
        matches = [item for item in leases if
                   (mode != "user" or item["username"] == identity) and
                   (args.port is None or item["port"] == args.port)]
        if len(matches) != 1 or not matches[0].get("online"):
            raise TunnelError("没有匹配的在线转发，请核对显示名与端口，或检查端口是否已被接管")
        return matches[0]

    if args.port is not None:
        for lease in leases:
            if lease["port"] == args.port:
                return lease
        # 允许显式端口即使租约列表里没有（比如刚申请还没同步），仍会做协议探测
        return {"port": args.port, "username": "-", "device_serial": "", "state": "unknown"}

    if not identity:
        # AI 进程常常不是从 SSH 会话里启动的，此时 SSH_CLIENT 为空。
        # 有且只有一个租约时自动选用并明确告警；多人场景仍要求显式 --user/--port。
        if len(leases) == 1:
            lease = leases[0]
            print(
                "[ai_adb] 警告：未检测到 SSH_CLIENT 且未指定 --user，"
                "自动选用唯一租约（端口 %s，用户 %s）。多人场景请显式 --user 或 --port。"
                % (lease["port"], lease["username"]),
                file=sys.stderr,
            )
            return lease
        if len(leases) > 1:
            ports = ", ".join("%s(%s)" % (l["port"], l["username"]) for l in leases)
            raise TunnelError(
                "当前有 %s 个租约（%s），且未检测到 SSH_CLIENT。"
                "请用 --user <用户名> 或 --port <端口> 明确指定，或设置 ADB_TUNNEL_USER。"
                % (len(leases), ports)
            )
        raise TunnelError(
            "当前没有任何隧道租约。请确认 Windows 客户端已建立隧道，"
            "或检查服务端地址 %s 是否正确。" % args.server
        )

    if mode == "ip":
        candidates = [l for l in leases if l.get("client_ip") == identity]
        label = "来源 IP %s" % identity
    else:
        candidates = [l for l in leases if l.get("username") == identity]
        label = "用户 %s" % identity

    if not candidates:
        raise TunnelError(
            "没有找到 %s 对应的隧道租约。\n"
            "  1) 确认 Windows 客户端已点“连接”；\n"
            "  2) 多人共用账号时用 --user <你的用户名> 或 --port <端口>；\n"
            "  3) 用 --list 查看当前占用情况。" % label
        )
    if len(candidates) > 1:
        ports = ", ".join(str(l["port"]) for l in candidates)
        raise TunnelError(
            "%s 对应多个端口（%s），请用 --port 明确指定要用的那个。" % (label, ports)
        )
    return candidates[0]


def local_adb_version(adb):
    try:
        proc = subprocess.Popen(
            [adb, "version"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        )
        out, _ = proc.communicate()
        text = out.decode("utf-8", "replace")
    except (OSError, IOError) as exc:
        raise TunnelError("找不到 adb 可执行文件 %s：%s" % (adb, exc))

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    # adb 输出形如：
    #   Android Debug Bridge version 1.0.41
    #   Version 37.0.3-16887417
    for line in reversed(lines):
        if line.lower().startswith("version "):
            return line[len("version "):].strip()
    return lines[0] if lines else ""


def check_version(status, args):
    expected = (status.get("expected_adb_version") or "").strip()
    if not expected or args.ignore_version:
        return
    actual = local_adb_version(args.adb)
    if actual != expected:
        raise TunnelError(
            "adb 版本不一致：本机 %s，服务端要求 %s。\n"
            "  adb client 与 server 版本不符时会发 host:kill 把对方 server 杀掉，\n"
            "  对端就是同事 Windows 上的 adb server，一杀他所有设备都会断。\n"
            "  请统一 platform-tools 版本后重试；确认无风险可加 --ignore-version。" % (actual, expected)
        )


def print_leases(status):
    leases = sorted(status.get("leases", []), key=lambda x: x["port"])
    pool = status.get("pool", {})
    print("端口池 %s-%s：总数 %s，占用 %s，可用 %s，隔离 %s" % (
        pool.get("start"), pool.get("end"), pool.get("total"),
        pool.get("used"), pool.get("free"), pool.get("quarantined"),
    ))
    if not leases:
        print("当前没有任何租约")
        return
    print("%-8s %-14s %-22s %-16s %s" % ("PORT", "USER", "DEVICE", "SOURCE IP", "STATE"))
    for l in leases:
        print("%-8s %-14s %-22s %-16s %s" % (
            l["port"], l["username"], l["device_serial"] or "-",
            l.get("client_ip") or "-", l["state"],
        ))


def build_parser():
    parser = argparse.ArgumentParser(allow_abbrev=False,
        description="安全地把 adb 命令打到当前用户的隧道端口上",
        epilog="adb 自己的参数直接跟在后面即可，例如：ai_adb.py devices",
    )
    parser.add_argument("--server", default=os.getenv("ADB_TUNNEL_SERVER", "http://127.0.0.1:8000"),
                        help="服务端地址，默认 http://127.0.0.1:8000")
    parser.add_argument("--token", default=os.getenv("ADB_TUNNEL_TOKEN", ""),
                        help="服务端 API Token")
    parser.add_argument("--user", default="", help="用户标识（多人共用账号时必填）")
    parser.add_argument("--port", type=int, default=None, help="显式指定端口，跳过身份匹配")
    parser.add_argument("--adb", default="adb", help="adb 可执行文件路径，默认 adb")
    parser.add_argument("--timeout", type=float, default=3.0, help="探测超时秒数，默认 3")
    parser.add_argument("--list", action="store_true", help="列出端口池占用后退出")
    parser.add_argument("--probe-only", action="store_true", help="只检查隧道是否可用，不执行 adb")
    parser.add_argument("--dry-run", action="store_true", help="只打印将要执行的命令")
    parser.add_argument("--ignore-version", action="store_true", help="跳过 adb 版本核对（有风险）")
    return parser


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]

    # 支持 `--` 显式分隔本脚本参数和 adb 参数
    if "--" in argv:
        index = argv.index("--")
        own_argv, adb_argv = argv[:index], argv[index + 1:]
    else:
        own_argv, adb_argv = argv, []

    parser = build_parser()
    args, extra = parser.parse_known_args(own_argv)
    adb_argv = adb_argv + extra

    try:
        status = fetch_status(args.server, args.token, args.timeout)

        if args.list:
            print_leases(status)
            return 0

        lease = pick_lease(status, args)
        port = lease["port"]

        # 第一道闸：TCP + ADB 协议探测。绝不让 adb 自己去连一个不通的端口。
        reachable, protocol_version, message = probe_adb_server(port, args.timeout)
        if not reachable:
            raise TunnelError(
                "隧道未建立：%s\n"
                "  不要直接运行 adb -P %s —— adb 会在该端口自己起 server，\n"
                "  可能导致转发服务无法监听该端口。\n"
                "  请让同事在客户端点“断开连接”后重新连接，或检查 sshd/防火墙。" % (message, port)
            )
        if protocol_version is None:
            raise TunnelError(
                "端口 %s 上不是可用的 adb server：%s\n"
                "  这通常意味着有别的进程占了端口，或远端 adb server 已经崩了。"
                " 请勿直接执行 adb -P。" % (port, message)
            )

        # 第二道闸：版本核对，避免把同事 Windows 上的 server 杀掉
        check_version(status, args)

        cmd = [args.adb, "-H", "127.0.0.1", "-P", str(port)] + adb_argv
        if status.get("protocol") == 2:
            current = pick_lease(fetch_status(args.server, args.token, args.timeout), args)
            if current.get("lease_id") != lease.get("lease_id"):
                raise TunnelError("检查期间端口已发生切换，已取消执行")
        print("[ai_adb] 隧道 %s -> %s（adb 协议版本 %s，用户 %s，设备 %s）" % (
            port, args.server, protocol_version, lease["username"],
            lease["device_serial"] or "-",
        ), file=sys.stderr)

        if args.probe_only:
            print("[ai_adb] 隧道可用（仅探测，未执行 adb）", file=sys.stderr)
            return 0
        if args.dry_run:
            print(" ".join(shlex.quote(x) for x in cmd))
            return 0
        if not adb_argv:
            raise TunnelError("没有给出 adb 命令，例如：ai_adb.py devices")

        try:
            return subprocess.call(cmd)
        except (OSError, IOError) as exc:
            raise TunnelError("执行 %s 失败：%s" % (" ".join(cmd), exc))

    except TunnelError as exc:
        print("[ai_adb] 错误：%s" % exc, file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
