"""本机回环集成测试，使用临时端口和内存 SSH 主机密钥。"""
import concurrent.futures
import hashlib
import io
import json
import logging
import os
import secrets
import shutil
import socket
import subprocess
import threading
import time
import unittest
import zipfile

import paramiko
from PyQt6.QtTest import QTest

from team_link import (
    HostKeyChanged, Link, login, NewHost, RequestError, exact, copy_bytes, devices,
    remote_directory, resolve_service_directory_connection,
)
from team_server import TeamServer, LOOPBACK, DEFAULT_PORTS, PortPool, background, bind_port


def new_ports(count):
    socks = [bind_port(0) for _ in range(count)]
    ports = [s.getsockname()[1] for s in socks]
    for sock in socks:
        sock.close()
    return ports


def wait_until(check, timeout=6):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        if check():
            return
        time.sleep(.025)
    raise AssertionError("未按时满足测试条件")


class MemoryResponse:
    def __init__(self, body, status=200, content_type="application/octet-stream",
                 declared=None):
        self.body = io.BytesIO(body)
        self.status = status
        self.headers = {"Content-Type": content_type,
                        "Content-Length": str(len(body) if declared is None else declared)}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.body.close()

    def read(self, size=-1):
        return self.body.read(size)


def server_package_bytes(version="2.4.0", server_code="new-good", service=None,
                         extra=None):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("team_server.py", server_code)
        archive.writestr("team_service.py", service or 'RELEASE = "%s"\n' % version)
        archive.writestr("ai_adb.py", "new-good")
        archive.writestr("README.md", "new-good")
        for name, value in (extra or {}).items():
            archive.writestr(name, value)
    return output.getvalue()


def remote_release_opener(gitee=None, github=None):
    """Build a thread-safe fake public release pair for server-status tests."""
    import team_server_update

    records = {}
    payloads = {}
    for source, spec in (("gitee", gitee), ("github", github)):
        if spec is None:
            continue
        version = spec.get("version", "1.1.37")
        package_version = spec.get("package_version", version)
        archive = server_package_bytes(package_version)
        digest = hashlib.sha256(archive).hexdigest()
        records[source] = {
            "version": version, "package_version": package_version,
            "sha256": digest, "size": len(archive), "archive": archive,
        }
        if source == "gitee":
            manifest = {
                "version": version, "assets": {},
                "server_package": {
                    "url": team_server_update.GITEE_SERVER_URL,
                    "sha256": digest, "size": len(archive),
                },
            }
            payloads[team_server_update.GITEE_MANIFEST_URL] = json.dumps(
                manifest).encode("utf8")
            payloads[team_server_update.GITEE_SERVER_URL] = archive
        else:
            asset_url = (
                "https://github.com/%s/releases/download/v%s/%s" %
                (team_server_update.REPOSITORY, version,
                 team_server_update.SERVER_PACKAGE_NAME))
            api = {
                "tag_name": "v" + version,
                "assets": [{
                    "name": team_server_update.SERVER_PACKAGE_NAME,
                    "browser_download_url": asset_url,
                    "size": len(archive), "digest": "sha256:" + digest,
                }],
            }
            manifest = {
                "version": version, "assets": {},
                "server_package": {
                    "url": asset_url, "sha256": digest, "size": len(archive),
                },
            }
            payloads[team_server_update.GITHUB_LATEST_RELEASE_URL] = json.dumps(
                api).encode("utf8")
            payloads[team_server_update.GITHUB_MANIFEST_URL] = json.dumps(
                manifest).encode("utf8")
            payloads[asset_url] = archive

    call_lock = threading.Lock()
    calls = []

    def opener(request, timeout=0):
        url = request.full_url
        with call_lock:
            calls.append((url, timeout))
        gitee_failures = set((gitee or {}).get("fail", ()))
        github_failures = set((github or {}).get("fail", ()))
        if url == team_server_update.GITEE_MANIFEST_URL:
            if gitee is None or "manifest" in gitee_failures:
                raise OSError("gitee manifest unavailable")
            return MemoryResponse(payloads[url], content_type="application/json")
        if url == team_server_update.GITEE_SERVER_URL:
            if gitee is None or "package" in gitee_failures:
                raise OSError("gitee package unavailable")
            return MemoryResponse(payloads[url])
        if url == team_server_update.GITHUB_LATEST_RELEASE_URL:
            if github is None or "api" in github_failures:
                raise OSError("github api unavailable")
            return MemoryResponse(payloads[url], content_type="application/json")
        if url == team_server_update.GITHUB_MANIFEST_URL:
            if github is None or "manifest" in github_failures:
                raise OSError("github manifest unavailable")
            return MemoryResponse(payloads[url], content_type="application/json")
        if url in payloads:
            if github is not None and "package" in github_failures:
                raise OSError("github package unavailable")
            return MemoryResponse(payloads[url])
        raise AssertionError("unexpected request: %s" % url)

    return opener, calls, records


def test_service_source(version="2.4.0", slow=False):
    return '''import pathlib, sys, time
RELEASE = "%s"
state = pathlib.Path("running.flag")
action = sys.argv[1]
if action == "status":
    print("running" if state.exists() else "stopped")
    raise SystemExit(0 if state.exists() else 1)
if action == "start":
    if %s:
        pathlib.Path("start.enter").write_text("1")
        time.sleep(1.2)
    if "broken" in pathlib.Path("team_server.py").read_text():
        print("broken server", file=sys.stderr)
        raise SystemExit(2)
    state.write_text("1")
    print("started")
    raise SystemExit(0)
if action == "stop":
    state.unlink(missing_ok=True)
    print("stopped")
    raise SystemExit(0)
''' % (version, "True" if slow else "False")


class TestSSH(paramiko.ServerInterface):
    def __init__(self, address):
        self.address = address

    def check_auth_password(self, username, password):
        return paramiko.AUTH_SUCCESSFUL if password == "local-test" else paramiko.AUTH_FAILED

    def check_channel_direct_tcpip_request(self, chanid, origin, destination):
        if destination == self.address:
            return paramiko.OPEN_SUCCEEDED
        return paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED


def proxy(channel, address):
    try:
        with socket.create_connection(address) as sock:
            background(copy_bytes, channel, sock)
            copy_bytes(sock, channel)
    finally:
        try:
            channel.close()
        except EOFError:
            pass  # 测试结束时 SSH transport 可能已先关闭。


class SSHFixture:
    def __init__(self, address):
        self.sock = bind_port(0)
        self.sock.settimeout(.2)
        self.port = self.sock.getsockname()[1]
        self.address = address
        self.key = paramiko.RSAKey.generate(2048)
        self.running = True
        self.transports = []
        background(self.serve)

    def serve(self):
        while self.running:
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            background(self.run, conn)

    def run(self, conn):
        tr = paramiko.Transport(conn)
        self.transports.append(tr)
        tr.add_server_key(self.key)
        try:
            tr.start_server(server=TestSSH(self.address))
            while tr.is_active():
                channel = tr.accept(.25)
                if channel is not None:
                    background(proxy, channel, self.address)
        except (OSError, EOFError, paramiko.SSHException):
            pass
        finally:
            tr.close()

    def config(self, username):
        return dict(host=LOOPBACK, ssh_user="test", password="local-test", ssh_port=self.port,
                    api_port=self.address[1], username=username,
                    fingerprint=self.key.fingerprint)

    def close(self):
        self.running = False
        self.sock.close()
        for tr in self.transports:
            tr.close()


class Echo:
    def __init__(self, name):
        self.sock = bind_port(0)
        self.port = self.sock.getsockname()[1]
        self.name = name
        self.sock.settimeout(.2)
        background(self.run)

    def run(self):
        while self.sock.fileno() != -1:
            try:
                sock, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            background(self.echo, sock)

    def echo(self, sock):
        try:
            with sock:
                while True:
                    data = sock.recv(65536)
                    if not data:
                        return
                    sock.sendall(data)
        except OSError:
            pass


class Validation(unittest.TestCase):
    def test_update_manifest_and_download_integrity(self):
        import io
        import team_update

        payload = b"verified executable bytes"
        asset = "AdbForwardTeam.exe"
        admin_asset = "AdbForwardAdmin.exe"
        manifest = {
            "version": "9.8.7",
            "notes": "test notes",
            "assets": {
                asset: {
                    "url": "https://github.com/%s/releases/download/v9.8.7/%s" %
                           (team_update.REPOSITORY, asset),
                    "sha256": __import__("hashlib").sha256(payload).hexdigest(),
                    "size": len(payload),
                },
                admin_asset: {
                    "url": "https://github.com/%s/releases/download/v9.8.7/%s" %
                           (team_update.REPOSITORY, admin_asset),
                    "sha256": __import__("hashlib").sha256(payload).hexdigest(),
                    "size": len(payload),
                },
            },
        }
        manifest_text = json.dumps(manifest).encode()

        class Response:
            def __init__(self, body):
                self.body = io.BytesIO(body)
                self.headers = {"Content-Length": str(len(body))}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.body.close()

            def read(self, size=-1):
                return self.body.read(size)

        def opener(request, timeout=0):
            if request.full_url == team_update.LATEST_RELEASE_URL:
                body = ("<meta data-tag=\"%s/releases/tag/v9.8.7\">" %
                        team_update.REPOSITORY).encode()
            else:
                body = manifest_text if request.full_url.endswith("update.json") else payload
            return Response(body)

        release = team_update.check_for_update("team", "1.0.0", opener)
        self.assertEqual(release["version"], "9.8.7")
        path = team_update.download_update("team", release, opener)
        try:
            from pathlib import Path
            self.assertEqual(Path(path).read_bytes(), payload)
        finally:
            Path(path).unlink(missing_ok=True)

    def test_update_rejects_untrusted_asset(self):
        import team_update
        with self.assertRaises(team_update.UpdateError):
            team_update.normalize_manifest({
                "version": "2.0.0", "assets": {
                    "AdbForwardTeam.exe": {
                        "url": "https://evil.example/update.exe",
                        "sha256": "0" * 64, "size": 1,
                    }
                },
            })

    def test_update_prefers_gitee_and_falls_back_to_github(self):
        import io
        import json
        import team_update

        payload = b"gitee update"
        gitee_manifest = {
            "version": "2.0.0",
            "notes": "gitee",
            "assets": {
                name: {
                    "url": team_update.GITEE_ASSET_BASE + "/" + name,
                    "sha256": __import__("hashlib").sha256(payload).hexdigest(),
                    "size": len(payload),
                } for name in ("AdbForwardTeam.exe", "AdbForwardAdmin.exe")
            },
        }
        github_manifest = dict(gitee_manifest, version="3.0.0", notes="github")
        gitee_manifest_text = json.dumps(gitee_manifest).encode()
        github_manifest_text = json.dumps(github_manifest).encode()

        class Response:
            def __init__(self, body):
                self.body = io.BytesIO(body)
                self.headers = {"Content-Length": str(len(body))}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.body.close()

            def read(self, size=-1):
                return self.body.read(size)

        calls = []
        def gitee_opener(request, timeout=0):
            calls.append(request.full_url)
            if request.full_url == team_update.GITEE_MANIFEST_URL:
                return Response(gitee_manifest_text)
            raise AssertionError("Gitee success should not call GitHub")

        with self.assertLogs("adb-team.client.update", level="INFO") as logs:
            release = team_update.check_for_update("team", "1.0.0", gitee_opener)
        self.assertEqual(release["version"], "2.0.0")
        self.assertEqual(calls, [team_update.GITEE_MANIFEST_URL])
        self.assertIn("Gitee 更新检查完成", "\n".join(logs.output))

        def fallback_opener(request, timeout=0):
            calls.append(request.full_url)
            if request.full_url == team_update.GITEE_MANIFEST_URL:
                raise OSError("gitee unavailable")
            if request.full_url == team_update.LATEST_RELEASE_URL:
                return Response((
                    "<meta data-tag=\"%s/releases/tag/v3.0.0\">" %
                    team_update.REPOSITORY).encode())
            return Response(github_manifest_text)

        calls.clear()
        release = team_update.check_for_update("team", "1.0.0", fallback_opener)
        self.assertEqual(release["version"], "3.0.0")
        self.assertEqual(calls[0], team_update.GITEE_MANIFEST_URL)
        self.assertIn(team_update.LATEST_RELEASE_URL, calls)

    def test_update_downloads_verified_gitee_archive(self):
        import hashlib
        import io
        import zipfile
        from pathlib import Path
        import team_update

        executable = b"executable inside gitee archive"
        archive_bytes = io.BytesIO()
        with zipfile.ZipFile(archive_bytes, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("AdbForwardTeam.exe", executable)
        archive_payload = archive_bytes.getvalue()
        split = max(1, len(archive_payload) // 2)
        part_payloads = [archive_payload[:split], archive_payload[split:]]
        part_urls = [team_update.GITEE_ASSET_BASE + "/AdbForwardTeam.zip.part001",
                     team_update.GITEE_ASSET_BASE + "/AdbForwardTeam.zip.part002"]
        parts = [{"url": url, "sha256": hashlib.sha256(data).hexdigest(),
                  "size": len(data)} for url, data in zip(part_urls, part_payloads)]
        manifest = team_update.normalize_manifest({
            "version": "2.0.0",
            "assets": {
                "AdbForwardTeam.exe": {
                    "sha256": hashlib.sha256(executable).hexdigest(),
                    "size": len(executable),
                    "archive_member": "AdbForwardTeam.exe",
                    "archive_sha256": hashlib.sha256(archive_payload).hexdigest(),
                    "archive_size": len(archive_payload),
                    "parts": parts,
                },
                "AdbForwardAdmin.exe": {
                    "sha256": hashlib.sha256(executable).hexdigest(),
                    "size": len(executable),
                    "archive_member": "AdbForwardAdmin.exe",
                    "archive_sha256": hashlib.sha256(archive_payload).hexdigest(),
                    "archive_size": len(archive_payload),
                    "parts": parts,
                },
            },
        })

        class Response:
            def __init__(self, body):
                self.body = io.BytesIO(body)
                self.headers = {"Content-Length": str(len(body))}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.body.close()

            def read(self, size=-1):
                return self.body.read(size)

        def opener(request, timeout=0):
            index = part_urls.index(request.full_url)
            return Response(part_payloads[index])

        with self.assertLogs("adb-team.client.update", level="INFO") as logs:
            path = team_update.download_update("team", manifest, opener)
        try:
            self.assertEqual(Path(path).read_bytes(), executable)
            output = "\n".join(logs.output)
            self.assertIn("更新分片校验通过", output)
            self.assertIn("更新程序解压并校验通过", output)
        finally:
            Path(path).unlink(missing_ok=True)

    def test_remote_server_package_download_and_update(self):
        import sys
        import tempfile
        from pathlib import Path
        import team_link
        import team_server_update

        archive = server_package_bytes("2.4.0", "remote-new",
                                       test_service_source("2.4.0"))
        digest = hashlib.sha256(archive).hexdigest()
        github_url = ("https://github.com/%s/releases/download/v2.4.0/%s" %
                      (team_server_update.REPOSITORY,
                       team_server_update.SERVER_PACKAGE_NAME))
        manifest = json.dumps({
            "version": "2.4.0", "notes": "remote test", "assets": {},
            "server_package": {"url": team_server_update.GITEE_SERVER_URL,
                               "sha256": digest, "size": len(archive)},
        }).encode("utf8")
        github_api = json.dumps({
            "tag_name": "v2.4.0", "assets": [{
                "name": team_server_update.SERVER_PACKAGE_NAME,
                "browser_download_url": github_url, "size": len(archive),
                "digest": "sha256:" + digest,
            }],
        }).encode("utf8")
        calls = []

        def opener(request, timeout=0):
            calls.append((request.full_url, timeout))
            if request.full_url == team_server_update.GITEE_MANIFEST_URL:
                return MemoryResponse(manifest, content_type="application/json")
            if request.full_url == team_server_update.GITHUB_LATEST_RELEASE_URL:
                return MemoryResponse(github_api, content_type="application/json")
            if request.full_url == team_server_update.GITEE_SERVER_URL:
                return MemoryResponse(archive)
            raise AssertionError("unexpected request: %s" % request.full_url)

        with self.assertLogs("adb-team.server.update", level="INFO") as logs:
            release = team_server_update.resolve_server_release("auto", opener=opener,
                                                                 timeout=7)
            package, info = team_server_update.download_server_release(
                release, opener=opener, timeout=9)
        try:
            self.assertEqual([call[0] for call in calls], [
                team_server_update.GITEE_MANIFEST_URL,
                team_server_update.GITHUB_LATEST_RELEASE_URL,
                team_server_update.GITEE_SERVER_URL])
            self.assertEqual(calls[0][1], 7)
            self.assertEqual(calls[1][1], 7)
            self.assertEqual(calls[2][1], 9)
            self.assertEqual(info["source"], "gitee")
            self.assertEqual(info["version"], "2.4.0")
            self.assertEqual(info["sha256"], digest)
            self.assertEqual(package.name, "adb-team-server.zip")
            self.assertEqual(package.read_bytes(), archive)
            self.assertIn("服务端包下载并校验通过", "\n".join(logs.output))

            with tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                (root / "team_service.py").write_text(
                    test_service_source("1.0.0"), encoding="utf8")
                for name in ("team_server.py", "ai_adb.py", "README.md"):
                    (root / name).write_text("old-good", encoding="utf8")
                (root / "running.flag").write_text("1", encoding="ascii")
                env = dict(os.environ)
                env["ADB_UPDATE_ZIP"] = str(package)
                applied = subprocess.run(
                    [sys.executable, "-c", team_link.REMOTE_UPDATE_PACKAGE],
                    cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True, timeout=20)
                self.assertEqual(applied.returncode, 0, applied.stderr or applied.stdout)
                self.assertEqual((root / "team_server.py").read_text(), "remote-new")
                self.assertIn('RELEASE = "2.4.0"',
                              (root / "team_service.py").read_text())
                self.assertTrue((root / "running.flag").exists())
                self.assertTrue(list(root.glob(".adb-team-backup-*")))
        finally:
            team_server_update.cleanup_server_package(package, info)

    def test_remote_server_package_prefers_gitee_and_falls_back_to_github(self):
        import team_server_update

        archive = server_package_bytes("2.4.1")
        digest = hashlib.sha256(archive).hexdigest()
        github_url = ("https://github.com/%s/releases/download/v2.4.1/%s"
                      % (team_server_update.REPOSITORY,
                         team_server_update.SERVER_PACKAGE_NAME))
        api_body = json.dumps({"tag_name": "v2.4.1", "assets": [{
            "name": team_server_update.SERVER_PACKAGE_NAME,
            "browser_download_url": github_url, "size": len(archive),
            "digest": "sha256:" + digest,
        }]}).encode("utf8")
        calls = []

        def opener(request, timeout=0):
            calls.append((request.full_url, request.get_header("Authorization")))
            if request.full_url == team_server_update.GITEE_MANIFEST_URL:
                raise OSError("gitee unavailable")
            if request.full_url == team_server_update.GITHUB_LATEST_RELEASE_URL:
                return MemoryResponse(api_body, content_type="application/json")
            if request.full_url == github_url:
                return MemoryResponse(archive)
            raise AssertionError("unexpected request: %s" % request.full_url)

        old_token = os.environ.get("GITHUB_TOKEN")
        os.environ["GITHUB_TOKEN"] = "test-secret-token"
        package = None
        info = {}
        try:
            with self.assertLogs("adb-team.server.update", level="INFO") as logs:
                release = team_server_update.resolve_server_release("auto", opener=opener)
                package, info = team_server_update.download_server_release(
                    release, opener=opener)
            self.assertEqual(info["source"], "github")
            self.assertEqual(info["version"], "2.4.1")
            self.assertEqual(calls[0][0], team_server_update.GITEE_MANIFEST_URL)
            self.assertEqual(calls[1][0], team_server_update.GITHUB_LATEST_RELEASE_URL)
            self.assertEqual(calls[1][1], "Bearer test-secret-token")
            self.assertIsNone(calls[2][1])
            self.assertNotIn("test-secret-token", "\n".join(logs.output))
        finally:
            if old_token is None:
                os.environ.pop("GITHUB_TOKEN", None)
            else:
                os.environ["GITHUB_TOKEN"] = old_token
            if package is not None:
                team_server_update.cleanup_server_package(package, info)

        legacy_calls = []

        def legacy_opener(request, timeout=0):
            legacy_calls.append(request.full_url)
            if request.full_url == team_server_update.GITHUB_LATEST_RELEASE_URL:
                raise OSError("rate limited")
            if request.full_url == team_server_update.GITHUB_MANIFEST_URL:
                return MemoryResponse(json.dumps({
                    "version": "1.1.35", "notes": "legacy", "assets": {},
                }).encode("utf8"), content_type="application/json")
            raise AssertionError("unexpected request: %s" % request.full_url)

        legacy = team_server_update.resolve_github_release(opener=legacy_opener)
        pin = team_server_update.LEGACY_SERVER_PACKAGES[("github", "1.1.35")]
        self.assertEqual((legacy.sha256, legacy.size), pin)
        self.assertEqual(legacy.url, github_url.replace("v2.4.1", "v1.1.35"))
        self.assertEqual(legacy_calls[-1], team_server_update.GITHUB_MANIFEST_URL)

    def test_remote_auto_selects_higher_numeric_version_and_tie_uses_gitee(self):
        import team_server_update

        cases = [
            ("1.1.9", "1.1.10", "github", "1.1.10"),
            ("1.1.10", "1.1.9", "gitee", "1.1.10"),
            ("2.0.0", "2.0.0", "gitee", "2.0.0"),
            ("2.0", "2.0.0", "gitee", "2.0"),
        ]
        for gitee_version, github_version, expected_source, expected_version in cases:
            with self.subTest(gitee=gitee_version, github=github_version):
                gitee_archive = server_package_bytes(gitee_version)
                github_archive = server_package_bytes(github_version)
                gitee_digest = hashlib.sha256(gitee_archive).hexdigest()
                github_digest = hashlib.sha256(github_archive).hexdigest()
                gitee_manifest = json.dumps({
                    "version": gitee_version, "assets": {},
                    "server_package": {"url": team_server_update.GITEE_SERVER_URL,
                                       "sha256": gitee_digest,
                                       "size": len(gitee_archive)},
                }).encode("utf8")
                github_url = (
                    "https://github.com/%s/releases/download/v%s/%s" %
                    (team_server_update.REPOSITORY, github_version,
                     team_server_update.SERVER_PACKAGE_NAME))
                github_api = json.dumps({
                    "tag_name": "v" + github_version, "assets": [{
                        "name": team_server_update.SERVER_PACKAGE_NAME,
                        "browser_download_url": github_url,
                        "size": len(github_archive),
                        "digest": "sha256:" + github_digest,
                    }],
                }).encode("utf8")
                calls = []

                def opener(request, timeout=0):
                    calls.append(request.full_url)
                    if request.full_url == team_server_update.GITEE_MANIFEST_URL:
                        return MemoryResponse(gitee_manifest,
                                              content_type="application/json")
                    if request.full_url == team_server_update.GITHUB_LATEST_RELEASE_URL:
                        return MemoryResponse(github_api,
                                              content_type="application/json")
                    raise AssertionError("unexpected request: %s" % request.full_url)

                with self.assertLogs("adb-team.server.update", level="INFO") as logs:
                    release = team_server_update.resolve_server_release(
                        "auto", opener=opener)
                self.assertEqual(release.source, expected_source)
                self.assertEqual(release.version, expected_version)
                self.assertEqual(calls, [team_server_update.GITEE_MANIFEST_URL,
                                        team_server_update.GITHUB_LATEST_RELEASE_URL])
                output = "\n".join(logs.output)
                if expected_source == "github":
                    self.assertIn("选择数值更高的 GitHub", output)
                else:
                    self.assertIn("按确定性优先级选择 Gitee", output)

    def test_remote_auto_uses_only_surviving_source_when_one_fails(self):
        import team_server_update

        archive = server_package_bytes("1.1.10")
        digest = hashlib.sha256(archive).hexdigest()
        gitee_manifest = json.dumps({
            "version": "1.1.10", "assets": {},
            "server_package": {"url": team_server_update.GITEE_SERVER_URL,
                               "sha256": digest, "size": len(archive)},
        }).encode("utf8")
        github_url = ("https://github.com/%s/releases/download/v1.1.10/%s" %
                      (team_server_update.REPOSITORY,
                       team_server_update.SERVER_PACKAGE_NAME))
        github_api = json.dumps({
            "tag_name": "v1.1.10", "assets": [{
                "name": team_server_update.SERVER_PACKAGE_NAME,
                "browser_download_url": github_url, "size": len(archive),
                "digest": "sha256:" + digest,
            }],
        }).encode("utf8")

        for failing in ("gitee", "github"):
            with self.subTest(failing=failing):
                calls = []

                def opener(request, timeout=0):
                    calls.append(request.full_url)
                    url = request.full_url
                    if failing == "gitee" and url == team_server_update.GITEE_MANIFEST_URL:
                        raise OSError("gitee unavailable")
                    if failing == "gitee" and url == team_server_update.GITHUB_LATEST_RELEASE_URL:
                        return MemoryResponse(github_api,
                                              content_type="application/json")
                    if failing == "github" and url in (
                            team_server_update.GITHUB_LATEST_RELEASE_URL,
                            team_server_update.GITHUB_MANIFEST_URL):
                        raise OSError("github unavailable")
                    if failing == "github" and url == team_server_update.GITEE_MANIFEST_URL:
                        return MemoryResponse(gitee_manifest,
                                              content_type="application/json")
                    raise AssertionError("unexpected request: %s" % url)

                with self.assertLogs("adb-team.server.update", level="INFO"):
                    release = team_server_update.resolve_server_release(
                        "auto", opener=opener)
                expected = "github" if failing == "gitee" else "gitee"
                self.assertEqual(release.source, expected)
                self.assertEqual(release.version, "1.1.10")
                self.assertEqual(calls[0], team_server_update.GITEE_MANIFEST_URL)
                self.assertIn(team_server_update.GITHUB_LATEST_RELEASE_URL, calls)

    def test_remote_status_verifies_both_packages_and_selects_latest(self):
        import team_server_update

        cases = [
            ("1.1.36", "1.1.37", "github", "1.1.37"),
            ("1.1.37", "1.1.36", "gitee", "1.1.37"),
            ("1.1.37", "1.1.37", "gitee", "1.1.37"),
            ("1.1.37", "1.1.37.0", "gitee", "1.1.37"),
            ("1.1.9", "1.1.10", "github", "1.1.10"),
        ]
        for gitee_version, github_version, source, version in cases:
            with self.subTest(gitee=gitee_version, github=github_version):
                opener, calls, records = remote_release_opener(
                    {"version": gitee_version}, {"version": github_version})
                status = team_server_update.resolve_server_status(
                    opener=opener, metadata_timeout=3, download_timeout=4)
                self.assertTrue(status.available)
                self.assertEqual((status.source, status.version), (source, version))
                checks = {check.source: check for check in status.sources}
                self.assertTrue(checks["gitee"].available)
                self.assertTrue(checks["github"].available)
                for name in ("gitee", "github"):
                    release = checks[name].release
                    self.assertEqual(release.version, records[name]["package_version"])
                    self.assertEqual(release.sha256, records[name]["sha256"])
                    self.assertEqual(release.size, records[name]["size"])
                urls = {url for url, timeout in calls}
                gitee_urls = {
                    team_server_update.GITEE_MANIFEST_URL,
                    team_server_update.GITEE_SERVER_URL,
                }
                github_urls = {
                    team_server_update.GITHUB_LATEST_RELEASE_URL,
                    "https://github.com/%s/releases/download/v%s/%s" %
                    (team_server_update.REPOSITORY, github_version,
                     team_server_update.SERVER_PACKAGE_NAME),
                }
                self.assertTrue((gitee_urls | github_urls).issubset(urls))
                for url, timeout in calls:
                    if url in (team_server_update.GITEE_MANIFEST_URL,
                               team_server_update.GITHUB_LATEST_RELEASE_URL,
                               team_server_update.GITHUB_MANIFEST_URL):
                        self.assertEqual(timeout, 3)
                    else:
                        self.assertEqual(timeout, 4)

    def test_remote_status_falls_back_and_both_fail_is_unknown_without_local_zip(self):
        import tempfile
        from pathlib import Path
        import team_server_update

        opener, unused, records = remote_release_opener(
            {"version": "1.1.36", "fail": ("manifest",)},
            {"version": "1.1.37"})
        status = team_server_update.resolve_server_status(opener=opener)
        self.assertEqual((status.source, status.version), ("github", "1.1.37"))
        checks = {check.source: check for check in status.sources}
        self.assertFalse(checks["gitee"].available)
        self.assertTrue(checks["gitee"].error)
        self.assertEqual(checks["github"].release.sha256,
                         records["github"]["sha256"])

        opener, unused, records = remote_release_opener(
            {"version": "1.1.37"},
            {"version": "1.1.36", "fail": ("api", "manifest")})
        status = team_server_update.resolve_server_status(opener=opener)
        self.assertEqual((status.source, status.version), ("gitee", "1.1.37"))
        checks = {check.source: check for check in status.sources}
        self.assertFalse(checks["github"].available)
        self.assertEqual(checks["gitee"].release.sha256,
                         records["gitee"]["sha256"])

        original_locator = team_server_update.locate_local_server_package
        local_lookups = []
        try:
            with tempfile.TemporaryDirectory() as folder:
                local_zip = Path(folder) / "adb-team-server.zip"
                local_zip.write_bytes(server_package_bytes("1.1.35"))
                team_server_update.locate_local_server_package = (
                    lambda: local_lookups.append(True) or local_zip)
                opener, calls, unused = remote_release_opener(
                    {"version": "1.1.37", "fail": ("manifest",)},
                    {"version": "1.1.37", "fail": ("api", "manifest")})
                status = team_server_update.resolve_server_status(opener=opener)
                self.assertFalse(status.available)
                self.assertEqual(status.version, "")
                self.assertIsNone(status.release)
                self.assertIn("Gitee", status.error)
                self.assertIn("GitHub", status.error)
                self.assertEqual(local_lookups, [])
                self.assertNotIn(team_server_update.GITEE_SERVER_URL,
                                 {url for url, timeout in calls})
                self.assertTrue(local_zip.is_file())
        finally:
            team_server_update.locate_local_server_package = original_locator

    def test_remote_status_uses_real_package_release_and_github_manifest_fallback(self):
        import team_server_update

        opener, unused, records = remote_release_opener(
            {"version": "1.1.37", "package_version": "1.1.36"},
            {"version": "1.1.37"})
        status = team_server_update.resolve_server_status(opener=opener)
        checks = {check.source: check for check in status.sources}
        self.assertFalse(checks["gitee"].available)
        self.assertIn("不一致", checks["gitee"].error)
        self.assertEqual((status.source, status.version), ("github", "1.1.37"))
        self.assertEqual(checks["github"].release.sha256,
                         records["github"]["sha256"])

        opener, unused, unused_records = remote_release_opener(
            {"version": "1.1.37", "package_version": "1.1.35"},
            {"version": "1.1.37", "package_version": "1.1.36"})
        status = team_server_update.resolve_server_status(opener=opener)
        self.assertFalse(status.available)
        self.assertIsNone(status.release)
        for check in status.sources:
            self.assertFalse(check.available)
            self.assertIn("不一致", check.error)

        opener, calls, records = remote_release_opener(
            {"version": "1.1.37"},
            {"version": "1.1.37", "fail": ("api",)})
        status = team_server_update.resolve_server_status(opener=opener)
        self.assertEqual((status.source, status.version), ("gitee", "1.1.37"))
        checks = {check.source: check for check in status.sources}
        self.assertTrue(checks["github"].available)
        self.assertEqual(checks["github"].release.sha256,
                         records["github"]["sha256"])
        urls = {url for url, timeout in calls}
        self.assertIn(team_server_update.GITHUB_LATEST_RELEASE_URL, urls)
        self.assertIn(team_server_update.GITHUB_MANIFEST_URL, urls)

    def test_server_version_boundaries_and_gui_status_mapping(self):
        import team_admin
        import team_server_update

        compare = team_server_update.compare_versions
        self.assertEqual(compare("1.1.9", "1.1.10"), -1)
        self.assertEqual(compare("1.1.10", "1.1.9"), 1)
        self.assertEqual(compare("1.1.37", "v1.1.37.0"), 0)
        self.assertEqual(compare("2.0", "1.99.99"), 1)
        self.assertIsNone(compare("1.2.3.4", "1.2.3.4.0"))
        self.assertIsNone(compare("dev", "1.1.37"))
        self.assertIsNone(compare("", "1.1.37"))

        def status(version, source="gitee"):
            url = (team_server_update.GITEE_SERVER_URL if source == "gitee" else
                   "https://github.com/Jacob0127/AdbTeam/releases/download/v%s/%s" %
                   (version, team_server_update.SERVER_PACKAGE_NAME))
            release = team_server_update.ServerRelease(
                version, source, url, "a" * 64, 2048)
            other = "github" if source == "gitee" else "gitee"
            return team_server_update.RemoteServerStatus(
                release, (team_server_update.SourceCheck(source, release),
                          team_server_update.SourceCheck(other, error="源失败")))

        for remote_version in ("1.1.36", "1.1.37"):
            state = {"state": "运行中", "release": "1.1.35"}
            value = status(remote_version)
            view = team_admin.service_version_presentation(state, value)
            self.assertEqual(view.text,
                             "v1.1.35 · 可更新至 v%s" % remote_version)
            self.assertEqual(view.kind, "update")
            self.assertTrue(team_admin.service_needs_update(state, value))
            self.assertIn("低于远端", view.tooltip)
            self.assertIn("v%s" % remote_version, view.tooltip)
            self.assertNotIn("最新", view.text)

        equal = {"state": "运行中", "release": "1.1.37"}
        view = team_admin.service_version_presentation(equal, status("1.1.37.0"))
        self.assertEqual((view.text, view.kind), ("v1.1.37 · 最新", "latest"))
        self.assertFalse(team_admin.service_needs_update(equal, status("1.1.37.0")))

        ahead = {"state": "离线", "release": "1.1.38"}
        view = team_admin.service_version_presentation(ahead, status("1.1.37"))
        self.assertEqual(view.text, "v1.1.38 · 高于远端 v1.1.37")
        self.assertEqual(view.kind, "ahead")
        self.assertFalse(team_admin.service_needs_update(ahead, status("1.1.37")))
        self.assertIn("不标记可更新", view.tooltip)

        invalid = {"state": "运行中", "release": "development"}
        view = team_admin.service_version_presentation(invalid, status("1.1.37"))
        self.assertEqual(view.kind, "installed_unknown")
        self.assertIn("无法解析", view.text)
        self.assertNotIn("最新", view.text)
        self.assertFalse(team_admin.service_needs_update(invalid, status("1.1.37")))

        missing = {"state": "运行中", "release": ""}
        view = team_admin.service_version_presentation(missing, status("1.1.37"))
        self.assertEqual(view.text, "已装版本未上报 · 远端 v1.1.37")
        self.assertNotIn("最新", view.text)

        failed = team_server_update.RemoteServerStatus(
            None, (team_server_update.SourceCheck("gitee", error="Gitee 超时"),
                   team_server_update.SourceCheck("github", error="GitHub 403")))
        view = team_admin.service_version_presentation(
            {"state": "运行中", "release": "1.1.35"}, failed)
        self.assertEqual((view.text, view.kind), ("v1.1.35 · 远端未知", "unknown"))
        self.assertIn("不会用本地 zip", view.tooltip)
        self.assertFalse(team_admin.service_needs_update(
            {"state": "运行中", "release": "1.1.35"}, failed))

        pending = team_admin.service_version_presentation(
            {"state": "运行中", "release": "1.1.35"}, None, checking=True)
        self.assertEqual(pending.text, "v1.1.35 · 正在核对远端…")
        self.assertEqual(pending.kind, "pending")
        self.assertNotIn("最新", pending.text)

    def test_remote_status_cache_expires_force_refresh_and_detects_new_release(self):
        import team_server_update

        def status(version):
            archive = server_package_bytes(version)
            release = team_server_update.ServerRelease(
                version, "gitee", team_server_update.GITEE_SERVER_URL,
                hashlib.sha256(archive).hexdigest(), len(archive))
            return team_server_update.RemoteServerStatus(
                release, (team_server_update.SourceCheck("gitee", release),))

        now = [0.0]
        answers = [status("1.1.36"), status("1.1.37"), status("1.1.38")]
        calls = []

        def resolver():
            calls.append(len(now))
            return answers[len(calls) - 1]

        cache = team_server_update.RemoteServerStatusCache(
            resolver=resolver, ttl=300, clock=lambda: now[0])
        self.assertTrue(cache.refresh_async())
        wait_until(lambda: not cache.refreshing)
        self.assertEqual(cache.status().version, "1.1.36")
        self.assertAlmostEqual(cache.expires_in(), 300.0)
        self.assertFalse(cache.refresh_async())
        self.assertEqual(len(calls), 1)

        now[0] = 10.0
        self.assertTrue(cache.refresh_async(force=True))
        wait_until(lambda: not cache.refreshing)
        self.assertEqual(cache.status().version, "1.1.37")
        self.assertEqual(len(calls), 2)

        now[0] = 309.0
        self.assertEqual(cache.status().version, "1.1.37")
        self.assertAlmostEqual(cache.expires_in(), 1.0)
        self.assertFalse(cache.refresh_async())
        now[0] = 311.0
        self.assertIsNone(cache.status())
        self.assertEqual(cache.expires_in(), 0.0)
        self.assertTrue(cache.refresh_async())
        wait_until(lambda: not cache.refreshing)
        self.assertEqual(cache.status().version, "1.1.38")
        self.assertEqual(len(calls), 3)

        entered = threading.Event()
        release = threading.Event()
        slow_calls = []

        def blocking_resolver():
            slow_calls.append(True)
            entered.set()
            release.wait(3)
            return status("1.1.37")

        slow = team_server_update.RemoteServerStatusCache(resolver=blocking_resolver)
        started = time.monotonic()
        self.assertTrue(slow.refresh_async())
        self.assertLess(time.monotonic() - started, .25)
        self.assertTrue(entered.wait(1))
        self.assertTrue(slow.refreshing)
        self.assertIsNone(slow.status())
        self.assertFalse(slow.refresh_async(force=True))
        release.set()
        wait_until(lambda: not slow.refreshing)
        self.assertEqual(slow.status().version, "1.1.37")
        self.assertEqual(len(slow_calls), 2)

    def test_admin_remote_status_refresh_is_background_and_source_config_does_not_pollute(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtCore import QTimer
        from PyQt6.QtWidgets import QApplication
        import team_admin
        import team_server_update

        app = QApplication.instance() or QApplication([])
        entered = threading.Event()
        released = threading.Event()
        resolver_calls = []
        local_lookups = []
        release = team_server_update.ServerRelease(
            "1.1.37", "gitee", team_server_update.GITEE_SERVER_URL,
            "c" * 64, 4096)
        verified = team_server_update.RemoteServerStatus(
            release,
            (team_server_update.SourceCheck("gitee", release),
             team_server_update.SourceCheck("github", error="模拟回退")))

        def blocking_resolver():
            resolver_calls.append(time.monotonic())
            entered.set()
            released.wait(4)
            return verified

        original_resolver = team_admin.resolve_server_status
        original_locator = team_admin.server_package_path
        window = None
        try:
            def forbidden_local_lookup():
                local_lookups.append(True)
                raise AssertionError("远端状态不应查询本地 zip")

            team_admin.resolve_server_status = blocking_resolver
            team_admin.server_package_path = forbidden_local_lookup
            window = team_admin.MainWindow(offline=True)
            window.settings["options"]["server_update_source"] = "local"
            window.cfg["servers"] = [
                {"name": "old-35", "host": "127.0.0.1", "ssh_user": "one",
                 "ssh_port": 22, "api_port": 8000},
                {"name": "old-36", "host": "127.0.0.2", "ssh_user": "two",
                 "ssh_port": 22, "api_port": 8000},
                {"name": "current", "host": "127.0.0.3", "ssh_user": "three",
                 "ssh_port": 22, "api_port": 8000},
            ]
            window.service_states = {
                0: {"state": "运行中", "pid": 11, "ports": 3, "free": 2,
                    "used": 1, "detail": "ok", "release": "1.1.35", "leases": []},
                1: {"state": "运行中", "pid": 12, "ports": 3, "free": 3,
                    "used": 0, "detail": "ok", "release": "1.1.36", "leases": []},
                2: {"state": "运行中", "pid": 13, "ports": 3, "free": 3,
                    "used": 0, "detail": "ok", "release": "1.1.37", "leases": []},
            }
            window.refresh_profiles()
            window.render_service_table()
            window.render_service_metrics()
            self.assertEqual(window.service_table.item(0, 2).text(),
                             "v1.1.35 · 远端未知")
            self.assertNotIn("最新", window.service_table.item(0, 2).text())

            ticks = []
            started_at = time.monotonic()
            self.assertTrue(window.refresh_remote_server_status(force=True))
            self.assertLess(time.monotonic() - started_at, .25)
            self.assertTrue(entered.wait(1))
            QTimer.singleShot(0, lambda: ticks.append(time.monotonic()))
            QTest.qWait(80)
            self.assertEqual(len(ticks), 1)
            self.assertTrue(window.remote_status_cache.refreshing)
            self.assertEqual(local_lookups, [])
            self.assertEqual(window.service_table.item(0, 2).text(),
                             "v1.1.35 · 正在核对远端…")
            self.assertEqual(window.service_table.item(1, 2).text(),
                             "v1.1.36 · 正在核对远端…")
            self.assertEqual(window.service_table.item(2, 2).text(),
                             "v1.1.37 · 正在核对远端…")

            released.set()
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline and (
                    window.remote_server_status is None or
                    window.remote_status_cache.refreshing):
                QTest.qWait(20)
            self.assertEqual(window.remote_server_status.version, "1.1.37")
            self.assertEqual(window.service_table.item(0, 2).text(),
                             "v1.1.35 · 可更新至 v1.1.37")
            self.assertEqual(window.service_table.item(1, 2).text(),
                             "v1.1.36 · 可更新至 v1.1.37")
            self.assertEqual(window.service_table.item(2, 2).text(),
                             "v1.1.37 · 最新")
            self.assertEqual(window.service_metrics["outdated"].text(), "2")
            role = int(team_admin.Qt.ItemDataRole.UserRole) + 1
            self.assertEqual(window.service_table.item(0, 2).data(role), "update")
            self.assertEqual(window.service_table.item(1, 2).data(role), "update")
            self.assertEqual(window.service_table.item(2, 2).data(role), "latest")
            self.assertIn("远端最新 v1.1.37",
                          window.service_table.item(0, 2).toolTip())
            self.assertIn("低于远端",
                          window.service_table.item(0, 2).toolTip())
            self.assertEqual(len(resolver_calls), 1)
            self.assertEqual(local_lookups, [])

            # Source settings control the updater; status remains the verified remote latest.
            for configured_source in ("auto", "gitee", "github", "url", "local"):
                window.settings["options"]["server_update_source"] = configured_source
                window.render_service_table()
                self.assertEqual(window.service_table.item(0, 2).text(),
                                 "v1.1.35 · 可更新至 v1.1.37")
                self.assertNotIn("最新", window.service_table.item(0, 2).text())
            self.assertFalse(window.refresh_remote_server_status(force=False))
            self.assertEqual(len(resolver_calls), 1)

            manual_calls = []
            window.run_service_action = (
                lambda action, indexes, *args, **kwargs:
                manual_calls.append((action, list(indexes))))
            window.refresh_services()
            self.assertEqual(manual_calls, [(None, [0, 1, 2])])
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline and (
                    len(resolver_calls) < 2 or
                    window.remote_status_cache.refreshing):
                QTest.qWait(20)
            self.assertEqual(len(resolver_calls), 2)
            self.assertEqual(window.remote_status_cache.status().version, "1.1.37")
        finally:
            released.set()
            team_admin.resolve_server_status = original_resolver
            team_admin.server_package_path = original_locator
            if window is not None:
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and window.remote_status_cache.refreshing:
                    QTest.qWait(20)
                window.closing = True
                window.hide()
                window.deleteLater()
                app.processEvents()

    def test_admin_service_status_both_sources_fail_is_unknown_with_local_zip(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        import tempfile
        from pathlib import Path
        from PyQt6.QtWidgets import QApplication
        import team_admin
        import team_server_update

        app = QApplication.instance() or QApplication([])
        failed = team_server_update.RemoteServerStatus(
            None,
            (team_server_update.SourceCheck("gitee", error="Gitee 超时"),
             team_server_update.SourceCheck("github", error="GitHub 403")))
        original_resolver = team_admin.resolve_server_status
        original_locator = team_admin.server_package_path
        window = None
        try:
            with tempfile.TemporaryDirectory() as folder:
                old_zip = Path(folder) / "adb-team-server.zip"
                old_zip.write_bytes(server_package_bytes("1.1.35"))
                local_lookups = []
                team_admin.resolve_server_status = lambda: failed
                team_admin.server_package_path = (
                    lambda: local_lookups.append(True) or old_zip)
                window = team_admin.MainWindow(offline=True)
                window.settings["options"]["server_update_source"] = "local"
                window.cfg["servers"] = [{
                    "name": "old-35", "host": "127.0.0.1", "ssh_user": "one",
                    "ssh_port": 22, "api_port": 8000}]
                window.service_states = {
                    0: {"state": "运行中", "pid": 11, "ports": 3, "free": 2,
                        "used": 1, "detail": "ok", "release": "1.1.35",
                        "leases": []},
                }
                window.refresh_profiles()
                window.render_service_table()
                window.render_service_metrics()
                window.refresh_remote_server_status(force=True)
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline and (
                        window.remote_server_status is None or
                        window.remote_status_cache.refreshing):
                    QTest.qWait(20)
                self.assertFalse(window.remote_server_status.available)
                self.assertIsNone(window.remote_status_cache.status().release)
                text = window.service_table.item(0, 2).text()
                self.assertEqual(text, "v1.1.35 · 远端未知")
                self.assertNotIn("最新", text)
                self.assertEqual(window.service_table.item(0, 2).data(
                    int(team_admin.Qt.ItemDataRole.UserRole) + 1), "unknown")
                tooltip = window.service_table.item(0, 2).toolTip()
                self.assertIn("无法获取", tooltip)
                self.assertIn("不会用本地 zip", tooltip)
                self.assertEqual(window.service_metrics["outdated"].text(), "0")
                self.assertEqual(local_lookups, [])
                self.assertTrue(old_zip.is_file())
        finally:
            team_admin.resolve_server_status = original_resolver
            team_admin.server_package_path = original_locator
            if window is not None:
                window.closing = True
                window.hide()
                window.deleteLater()
                app.processEvents()

    def test_remote_checks_expected_version_and_package_release(self):
        import team_server_update

        right_archive = server_package_bytes("2.4.0")
        wrong_archive = server_package_bytes("2.4.1")
        wrong_digest = hashlib.sha256(wrong_archive).hexdigest()
        gitee_manifest = json.dumps({
            "version": "2.4.0", "assets": {},
            "server_package": {"url": team_server_update.GITEE_SERVER_URL,
                               "sha256": wrong_digest, "size": len(wrong_archive)},
        }).encode("utf8")
        github_url = ("https://github.com/%s/releases/download/v2.4.0/%s" %
                      (team_server_update.REPOSITORY,
                       team_server_update.SERVER_PACKAGE_NAME))
        github_api = json.dumps({
            "tag_name": "v2.4.0", "assets": [{
                "name": team_server_update.SERVER_PACKAGE_NAME,
                "browser_download_url": github_url,
                "size": len(right_archive),
                "digest": "sha256:" + hashlib.sha256(right_archive).hexdigest(),
            }],
        }).encode("utf8")

        def opener(request, timeout=0):
            if request.full_url == team_server_update.GITEE_MANIFEST_URL:
                return MemoryResponse(gitee_manifest, content_type="application/json")
            if request.full_url == team_server_update.GITHUB_LATEST_RELEASE_URL:
                return MemoryResponse(github_api, content_type="application/json")
            if request.full_url == team_server_update.GITEE_SERVER_URL:
                return MemoryResponse(wrong_archive)
            raise AssertionError("unexpected request: %s" % request.full_url)

        for source in ("auto", "gitee", "github"):
            with self.subTest(source=source):
                with self.assertRaisesRegex(team_server_update.ServerUpdateError,
                                            "期望版本 2.5.0"):
                    team_server_update.resolve_server_release(
                        source, version="v2.5.0", opener=opener)
        release = team_server_update.resolve_server_release("auto", opener=opener)
        self.assertEqual(release.source, "gitee")
        with self.assertRaisesRegex(team_server_update.ServerUpdateError,
                                    "包版本 2.4.1 与更新源版本 2.4.0 不一致"):
            team_server_update.download_server_release(release, opener=opener)

    def test_explicit_remote_source_modes_and_direct_url_remain_valid(self):
        import team_server_update

        gitee_archive = server_package_bytes("1.2.3")
        gitee_digest = hashlib.sha256(gitee_archive).hexdigest()
        gitee_manifest = json.dumps({
            "version": "1.2.3", "assets": {},
            "server_package": {"url": team_server_update.GITEE_SERVER_URL,
                               "sha256": gitee_digest, "size": len(gitee_archive)},
        }).encode("utf8")
        github_archive = server_package_bytes("4.5.6")
        github_digest = hashlib.sha256(github_archive).hexdigest()
        github_url = ("https://github.com/%s/releases/download/v4.5.6/%s" %
                      (team_server_update.REPOSITORY,
                       team_server_update.SERVER_PACKAGE_NAME))
        github_api = json.dumps({
            "tag_name": "v4.5.6", "assets": [{
                "name": team_server_update.SERVER_PACKAGE_NAME,
                "browser_download_url": github_url, "size": len(github_archive),
                "digest": "sha256:" + github_digest,
            }],
        }).encode("utf8")

        gitee_calls = []

        def gitee_opener(request, timeout=0):
            gitee_calls.append(request.full_url)
            if request.full_url == team_server_update.GITEE_MANIFEST_URL:
                return MemoryResponse(gitee_manifest, content_type="application/json")
            if request.full_url == team_server_update.GITEE_SERVER_URL:
                return MemoryResponse(gitee_archive)
            raise AssertionError("explicit Gitee queried another source")

        gitee = team_server_update.resolve_server_release(
            "gitee", version="1.2.3", opener=gitee_opener)
        self.assertEqual((gitee.source, gitee.version), ("gitee", "1.2.3"))
        self.assertEqual(gitee_calls, [team_server_update.GITEE_MANIFEST_URL])

        github_calls = []

        def github_opener(request, timeout=0):
            github_calls.append(request.full_url)
            if request.full_url == team_server_update.GITHUB_LATEST_RELEASE_URL:
                return MemoryResponse(github_api, content_type="application/json")
            raise AssertionError("explicit GitHub queried another source")

        github = team_server_update.resolve_server_release(
            "github", version="4.5.6", opener=github_opener)
        self.assertEqual((github.source, github.version), ("github", "4.5.6"))
        self.assertEqual(github_calls, [team_server_update.GITHUB_LATEST_RELEASE_URL])

        direct = team_server_update.resolve_server_release(
            "url", direct_url=team_server_update.GITEE_SERVER_URL,
            sha256=gitee_digest, version="v1.2.3")
        self.assertEqual((direct.source, direct.version), ("direct", "1.2.3"))
        package, info = team_server_update.download_server_release(
            direct, opener=gitee_opener)
        try:
            self.assertEqual(info["version"], "1.2.3")
            self.assertEqual(info["source"], "direct")
            self.assertEqual(package.read_bytes(), gitee_archive)
        finally:
            team_server_update.cleanup_server_package(package, info)

    def test_cli_auto_ignores_local_zip_and_explicit_local_is_available(self):
        import contextlib
        import tempfile
        from pathlib import Path
        from unittest import mock
        import team_server_update

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            local_zip = root / "adb-team-server.zip"
            local_zip.write_bytes(server_package_bytes("2.4.0"))
            local_before = local_zip.read_bytes()
            remote_archive = server_package_bytes("9.1.0")
            remote_package = root / "verified-remote.zip"
            remote_package.write_bytes(remote_archive)
            remote_info = {"version": "9.1.0", "size": len(remote_archive),
                           "sha256": hashlib.sha256(remote_archive).hexdigest(),
                           "source_label": "GitHub Release",
                           "source_url": team_server_update.GITHUB_LATEST_RELEASE_URL,
                           "temporary_directory": ""}
            release = team_server_update.ServerRelease(
                "9.1.0", "github", "https://github.com/%s/releases/download/v9.1.0/%s" %
                (team_server_update.REPOSITORY, team_server_update.SERVER_PACKAGE_NAME),
                remote_info["sha256"], len(remote_archive))
            resolver = mock.Mock(return_value=release)
            downloader = mock.Mock(return_value=(remote_package, remote_info))
            local_loader = mock.Mock(side_effect=AssertionError("auto used local zip"))
            original_cwd = Path.cwd()
            os.chdir(root)
            try:
                with mock.patch.object(team_server_update, "resolve_server_release", resolver), \
                        mock.patch.object(team_server_update, "download_server_release", downloader), \
                        mock.patch.object(team_server_update, "prepare_local_server_package", local_loader):
                    stdout, stderr = io.StringIO(), io.StringIO()
                    output = root / "auto-output.zip"
                    with contextlib.redirect_stdout(stdout), \
                            contextlib.redirect_stderr(stderr):
                        code = team_server_update.main([
                            "--source", "auto", "--output", str(output)])
                    self.assertEqual(code, 0, stderr.getvalue())
                    summary = json.loads(stdout.getvalue())
                    self.assertEqual(summary["version"], "9.1.0")
                    self.assertEqual(summary["source"], "GitHub Release")
                    self.assertEqual(output.read_bytes(), remote_archive)
                    self.assertEqual(resolver.call_args.args[0], "auto")
                    self.assertEqual(downloader.call_args.args, (release,))
                    local_loader.assert_not_called()
                    self.assertEqual(local_zip.read_bytes(), local_before)

                    resolver.side_effect = team_server_update.ServerUpdateError(
                        "无法从 Gitee 或 GitHub 获取可校验的服务端更新包")
                    downloader.reset_mock()
                    failed_output = root / "failed-output.zip"
                    stdout, stderr = io.StringIO(), io.StringIO()
                    with contextlib.redirect_stdout(stdout), \
                            contextlib.redirect_stderr(stderr):
                        code = team_server_update.main([
                            "--source", "auto", "--output", str(failed_output)])
                    self.assertEqual(code, 1)
                    self.assertIn("无法从 Gitee 或 GitHub", stderr.getvalue())
                    self.assertFalse(failed_output.exists())
                    downloader.assert_not_called()
                    local_loader.assert_not_called()
                    self.assertEqual(local_zip.read_bytes(), local_before)
                local_output = root / "local-output.zip"
                stdout, stderr = io.StringIO(), io.StringIO()
                with self.assertLogs("adb-team.server.update", level="INFO"), \
                        contextlib.redirect_stdout(stdout), \
                        contextlib.redirect_stderr(stderr):
                    code = team_server_update.main([
                        "--source", "local", "--version", "v2.4.0",
                        "--output", str(local_output)])
                self.assertEqual(code, 0, stderr.getvalue())
                summary = json.loads(stdout.getvalue())
                self.assertEqual(summary["version"], "2.4.0")
                self.assertIn("本地离线包", summary["source"])
                self.assertEqual(local_output.read_bytes(), local_before)
                self.assertEqual(local_zip.read_bytes(), local_before)

                stdout, stderr = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(stdout), \
                        contextlib.redirect_stderr(stderr):
                    code = team_server_update.main([
                        "--source", "local", "--version", "2.5.0"])
                self.assertEqual(code, 1)
                self.assertIn("与期望版本 2.5.0 不一致", stderr.getvalue())
            finally:
                os.chdir(original_cwd)

    def test_admin_auto_with_local_zip_still_downloads_latest_remote(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        import tempfile
        from pathlib import Path
        from PyQt6.QtWidgets import QApplication
        import team_admin
        import team_server_update

        app = QApplication.instance() or QApplication([])
        originals = (team_admin.server_package_path,
                     team_admin.validate_server_package,
                     team_admin.resolve_server_release,
                     team_admin.download_server_release)
        window = None
        try:
            with tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                local_zip = root / "adb-team-server.zip"
                local_zip.write_bytes(server_package_bytes("1.1.0"))
                remote_zip = root / "remote.zip"
                remote_zip.write_bytes(server_package_bytes("9.2.0"))
                local_lookups = []

                def local_lookup():
                    local_lookups.append(True)
                    return local_zip

                def forbidden_local_validation(path):
                    raise AssertionError("auto validated local zip: %s" % path)

                source_calls = []
                release = team_server_update.ServerRelease(
                    "9.2.0", "gitee", team_server_update.GITEE_SERVER_URL,
                    "b" * 64, 2048)

                def resolve(source, **kwargs):
                    source_calls.append((source, kwargs))
                    return release

                remote_info = {
                    "version": "9.2.0", "size": 2048, "sha256": "b" * 64,
                    "source": "gitee", "source_label": "Gitee release-assets",
                    "source_url": team_server_update.GITEE_SERVER_URL,
                    "temporary_directory": "",
                }
                download_calls = []

                def download(value):
                    download_calls.append(value)
                    return remote_zip, dict(remote_info)

                window = team_admin.MainWindow(offline=True)
                team_admin.server_package_path = local_lookup
                team_admin.validate_server_package = forbidden_local_validation
                team_admin.resolve_server_release = resolve
                team_admin.download_server_release = download
                window.settings["options"]["server_update_source"] = "auto"
                window.cfg["servers"] = [{"name": "one", "host": "127.0.0.1",
                                           "ssh_user": "one", "ssh_port": 22,
                                           "api_port": 8000}]
                confirmations = []
                window.confirm = lambda title, text: confirmations.append(text) or True
                calls = []
                window.run_service_action = (
                    lambda action, indexes, confirmed=False, package_path=None:
                    calls.append((action, list(indexes), confirmed, package_path)))
                window.update_server_package(0)
                self.assertEqual(calls[0][:2], ("update", [0]))
                self.assertEqual(calls[0][3], remote_zip)
                self.assertEqual(local_lookups, [])
                self.assertEqual(len(source_calls), 1)
                self.assertEqual(source_calls[0][0], "auto")
                self.assertEqual(download_calls, [release])
                self.assertIn("Gitee release-assets", confirmations[0])
                self.assertNotIn("本地离线包", confirmations[0])
                window.cleanup_prepared_package()
        finally:
            (team_admin.server_package_path, team_admin.validate_server_package,
             team_admin.resolve_server_release, team_admin.download_server_release) = originals
            if window is not None:
                window.closing = True
                window.hide()
                window.deleteLater()
                app.processEvents()

    def test_gitee_legacy_manifest_uses_contents_api_checksum(self):
        import base64
        import team_server_update

        archive = server_package_bytes("2.4.2")
        manifest = json.dumps({"version": "2.4.2", "notes": "legacy",
                               "assets": {}}).encode("utf8")
        api = json.dumps({
            "type": "file", "name": "adb-team-server.zip", "encoding": "base64",
            "size": len(archive), "content": base64.b64encode(archive).decode("ascii"),
            "download_url": team_server_update.GITEE_SERVER_URL,
        }).encode("utf8")
        calls = []

        def opener(request, timeout=0):
            calls.append(request.full_url)
            if request.full_url == team_server_update.GITEE_MANIFEST_URL:
                return MemoryResponse(manifest, content_type="application/json")
            if request.full_url == team_server_update.GITEE_CONTENTS_URL:
                return MemoryResponse(api, content_type="application/json")
            if request.full_url == team_server_update.GITEE_SERVER_URL:
                return MemoryResponse(archive)
            raise AssertionError("unexpected request: %s" % request.full_url)

        release = team_server_update.resolve_gitee_release(opener=opener)
        self.assertEqual(release.sha256, hashlib.sha256(archive).hexdigest())
        self.assertEqual(release.metadata_url, team_server_update.GITEE_CONTENTS_URL)
        package, info = team_server_update.download_server_release(release, opener=opener)
        try:
            self.assertEqual(calls, [team_server_update.GITEE_MANIFEST_URL,
                                    team_server_update.GITEE_CONTENTS_URL,
                                    team_server_update.GITEE_SERVER_URL])
            self.assertEqual(package.read_bytes(), archive)
        finally:
            team_server_update.cleanup_server_package(package, info)

    def test_remote_server_failures_never_replace_running_service(self):
        import tempfile
        from pathlib import Path
        import team_server_update

        archive = server_package_bytes("2.4.3")
        digest = hashlib.sha256(archive).hexdigest()
        direct = "https://gitee.com/team/adb-team-server.zip"
        cases = [
            ("checksum", team_server_update.ServerRelease(
                "2.4.3", "gitee", team_server_update.GITEE_SERVER_URL,
                "0" * 64, len(archive)),
             lambda request, timeout=0: MemoryResponse(archive), "SHA-256"),
            ("truncated", team_server_update.ServerRelease("", "direct", direct,
                                                            digest, None),
             lambda request, timeout=0: MemoryResponse(
                 archive[:-8], declared=len(archive)), "长度校验"),
            ("html", team_server_update.ServerRelease(
                "", "direct", direct, hashlib.sha256(b"<html>login</html>").hexdigest(), None),
             lambda request, timeout=0: MemoryResponse(b"<html>login</html>",
                                                        content_type="text/html"),
             "非压缩包"),
            ("bad_zip", team_server_update.ServerRelease(
                "", "direct", direct, hashlib.sha256(b"not-a-zip").hexdigest(), None),
             lambda request, timeout=0: MemoryResponse(b"not-a-zip"), "格式无效"),
        ]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "team_server.py").write_text("old-good", encoding="utf8")
            for name in ("team_service.py", "ai_adb.py", "README.md"):
                (root / name).write_text("old-good", encoding="utf8")
            (root / "running.flag").write_text("1", encoding="ascii")
            before = {path.name: path.read_bytes() for path in root.iterdir()
                      if path.is_file()}
            temp_before = set(Path(tempfile.gettempdir()).glob("adb-team-server-*"))
            for name, release, opener, message in cases:
                with self.subTest(case=name):
                    with self.assertRaisesRegex(team_server_update.ServerUpdateError,
                                                message):
                        team_server_update.download_server_release(release, opener=opener)
                    after = {path.name: path.read_bytes() for path in root.iterdir()
                             if path.is_file()}
                    self.assertEqual(after, before)
            self.assertEqual(set(Path(tempfile.gettempdir()).glob("adb-team-server-*")),
                             temp_before)

            def offline(request, timeout=0):
                raise OSError("no route to host")
            with self.assertRaises(team_server_update.ServerUpdateError):
                team_server_update.resolve_server_release("auto", opener=offline)
            self.assertEqual({path.name: path.read_bytes() for path in root.iterdir()
                              if path.is_file()}, before)

    def test_server_package_archive_and_redirect_boundaries(self):
        import tempfile
        import urllib.request
        from pathlib import Path
        import team_link
        import team_server_update

        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            for index, unsafe in enumerate(("../escape.txt", "/absolute.txt",
                                            "..\\windows-escape.txt")):
                path = folder / ("unsafe-%s.zip" % index)
                with zipfile.ZipFile(path, "w") as archive:
                    for name in team_link.SERVER_PACKAGE_FILES:
                        archive.writestr(name, "test")
                    archive.writestr(unsafe, "bad")
                with self.subTest(path=unsafe):
                    with self.assertRaisesRegex(ValueError, "不安全路径"):
                        team_link.validate_server_package(path)

            duplicate = folder / "duplicate.zip"
            with self.assertWarns(UserWarning):
                with zipfile.ZipFile(duplicate, "w") as archive:
                    for name in team_link.SERVER_PACKAGE_FILES:
                        archive.writestr(name, "test")
                    archive.writestr("team_server.py", "shadowed")
            with self.assertRaisesRegex(ValueError, "重复文件"):
                team_link.validate_server_package(duplicate)

        handler = team_server_update.SafeRedirectHandler(
            team_server_update._redirect_hosts(team_server_update.GITEE_SERVER_URL))
        request = urllib.request.Request(team_server_update.GITEE_SERVER_URL)
        followed = handler.redirect_request(
            request, None, 302, "Found", {},
            "https://raw.giteeusercontent.com/jacob0127/AdbTeam/raw/release-assets/"
            "adb-team-server.zip?signature=short-lived")
        self.assertIn("raw.giteeusercontent.com", followed.full_url)
        for target in ("http://raw.giteeusercontent.com/file",
                       "https://evil.example/file",
                       "https://raw.giteeusercontent.com@evil.example/file"):
            with self.subTest(target=target):
                with self.assertRaisesRegex(team_server_update.ServerUpdateError,
                                            "不受信任的重定向"):
                    handler.redirect_request(request, None, 302, "Found", {}, target)
        with self.assertRaisesRegex(team_server_update.ServerUpdateError,
                                    "HTTPS|受信任"):
            team_server_update.resolve_server_release(
                "url", direct_url="http://gitee.com/a/adb-team-server.zip",
                sha256="a" * 64)
        with self.assertRaisesRegex(team_server_update.ServerUpdateError, "受信任"):
            team_server_update.resolve_server_release(
                "gitee", opener=lambda request, timeout=0: MemoryResponse(json.dumps({
                    "version": "1.1.35", "assets": {},
                    "server_package": {"sha256": "a" * 64, "size": 1,
                                       "url": "https://evil.example/server.zip"},
                }).encode("utf8"), content_type="application/json"))

    def test_remote_update_rejects_a_concurrent_writer(self):
        import sys
        import tempfile
        from pathlib import Path
        import team_link

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as outer:
            outer = Path(outer)
            root = outer / "server"
            root.mkdir()
            (root / "team_service.py").write_text(test_service_source("1.0.0"),
                                                   encoding="utf8")
            for name in ("team_server.py", "ai_adb.py", "README.md"):
                (root / name).write_text("old-good", encoding="utf8")
            (root / "running.flag").write_text("1", encoding="ascii")
            first_zip = outer / "first.zip"
            second_zip = outer / "second.zip"
            first_zip.write_bytes(server_package_bytes(
                "2.5.0", "first-new", test_service_source("2.5.0", slow=True)))
            second_zip.write_bytes(server_package_bytes(
                "2.5.1", "second-new", test_service_source("2.5.1")))
            env = dict(os.environ)
            env["ADB_UPDATE_ZIP"] = str(first_zip)
            env["PYTHONIOENCODING"] = "utf-8"
            first = subprocess.Popen(
                [sys.executable, "-c", team_link.REMOTE_UPDATE_PACKAGE], cwd=root,
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace")
            try:
                wait_until(lambda: (root / "start.enter").exists(), timeout=6)
                env["ADB_UPDATE_ZIP"] = str(second_zip)
                second = subprocess.run(
                    [sys.executable, "-c", team_link.REMOTE_UPDATE_PACKAGE], cwd=root,
                    env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True, encoding="utf-8", errors="replace", timeout=20)
                self.assertNotEqual(second.returncode, 0)
                self.assertIn("已有另一个服务端更新正在进行", second.stderr)
                stdout, stderr = first.communicate(timeout=20)
                self.assertEqual(first.returncode, 0, stderr or stdout)
                self.assertEqual((root / "team_server.py").read_text(), "first-new")
                self.assertTrue((root / "running.flag").exists())
                self.assertTrue((root / ".adb-team-update.lock").exists())
            finally:
                if first.poll() is None:
                    first.kill()
                    first.wait(timeout=10)

    def test_release_manifest_records_server_package_checksum(self):
        import tempfile
        from pathlib import Path
        import release_manifest

        with tempfile.TemporaryDirectory() as folder:
            dist = Path(folder)
            payloads = {"AdbForwardTeam.exe": b"team",
                        "AdbForwardAdmin.exe": b"admin",
                        "adb-team-server.zip": b"server-zip"}
            for name, payload in payloads.items():
                (dist / name).write_bytes(payload)
            output = release_manifest.build_manifest(
                "owner/repo", "v2.4.0", "2.4.0", dist)
            manifest = json.loads(output.read_text(encoding="utf8"))
            record = manifest["server_package"]
            self.assertEqual(record["size"], len(payloads["adb-team-server.zip"]))
            self.assertEqual(record["sha256"], hashlib.sha256(
                payloads["adb-team-server.zip"]).hexdigest())
            self.assertEqual(record["url"],
                             "https://github.com/owner/repo/releases/download/v2.4.0/"
                             "adb-team-server.zip")
            gitee_dir = Path(folder) / "gitee"
            gitee_dir.mkdir()
            for name, payload in payloads.items():
                (gitee_dir / name).write_bytes(payload)
            gitee_output = release_manifest.build_manifest(
                "owner/repo", "v2.4.0", "2.4.0", gitee_dir,
                asset_base_url="https://gitee.com/jacob0127/AdbTeam/raw/release-assets")
            gitee_record = json.loads(gitee_output.read_text(
                encoding="utf8"))["server_package"]
            self.assertEqual(gitee_record["url"],
                             "https://gitee.com/jacob0127/AdbTeam/raw/release-assets/"
                             "adb-team-server.zip")

    def test_admin_can_update_servers_without_local_server_package(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from pathlib import Path
        from PyQt6.QtWidgets import QApplication
        import team_admin
        import team_server_update

        app = QApplication.instance() or QApplication([])
        originals = (team_admin.server_package_path,
                     team_admin.resolve_server_release,
                     team_admin.download_server_release)
        window = None
        package = Path("D:/ideaCode/adbtool/cache/adb-team-server.zip")
        release = team_server_update.ServerRelease(
            "2.4.4", "gitee", team_server_update.GITEE_SERVER_URL, "a" * 64, 2048)
        info = {"size": 2048, "sha256": "a" * 64, "release": "2.4.4",
                "version": "2.4.4", "source_label": "Gitee release-assets",
                "source_url": team_server_update.GITEE_SERVER_URL,
                "temporary_directory": ""}
        try:
            window = team_admin.MainWindow(offline=True)
            window.cfg["servers"] = [{"name": "one", "host": "127.0.0.1",
                                       "ssh_user": "one", "ssh_port": 22,
                                       "api_port": 8000}]
            team_admin.server_package_path = lambda: None
            team_admin.resolve_server_release = lambda *args, **kwargs: release
            team_admin.download_server_release = lambda value: (package, dict(info))
            confirmations = []
            window.confirm = lambda title, text: confirmations.append(text) or True
            calls = []
            window.run_service_action = (
                lambda action, indexes, confirmed=False, package_path=None:
                calls.append((action, list(indexes), confirmed, package_path)))
            window.update_all_server_packages()
            self.assertEqual(calls, [("update", [0], True, package)])
            self.assertIn("Gitee release-assets", confirmations[0])
            self.assertIn("版本：v2.4.4", confirmations[0])
            self.assertIn("SHA-256：" + "a" * 64, confirmations[0])
            self.assertNotIn("未找到 adb-team-server.zip", confirmations[0])
            window.cleanup_prepared_package()
        finally:
            (team_admin.server_package_path, team_admin.resolve_server_release,
             team_admin.download_server_release) = originals
            if window is not None:
                window.closing = True
                window.hide()
                window.deleteLater()
                app.processEvents()

    def test_admin_login_preferences_use_protected_password(self):
        import tempfile
        from pathlib import Path
        import admin_auth
        import team_config

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "admin-login.json"
            if not team_config.protect_secret("abcdefghijkl"):
                self.skipTest("Windows DPAPI is unavailable in this environment")
            admin_auth.save_login("admin", "abcdefghijkl", True, True, path)
            self.assertNotIn("abcdefghijkl", path.read_text(encoding="utf8"))
            self.assertEqual(admin_auth.load_login(path)["password"],
                             "abcdefghijkl")
            self.assertTrue(admin_auth.load_login(path)["auto_login"])

        import team_update
        with self.assertRaises(team_update.UpdateError):
            team_update.normalize_manifest({
                "version": "2.0.0", "assets": {
                    "AdbForwardTeam.exe": {
                        "url": "https://github.com/%s/releases/download/v2/%s" %
                               (team_update.REPOSITORY, "AdbForwardTeam.exe"),
                        "sha256": "not-a-hash", "size": 1,
                    }
                },
            })

    def test_admin_settings_normalize_close_action(self):
        from team_config import admin_settings

        self.assertEqual(admin_settings({"options": {"close_action": "background"}}),
                         {"options": {"close_action": "background",
                                          "server_update_source": "auto",
                                          "server_update_url": "",
                                          "server_update_sha256": "",
                                          "server_update_version": "",
                                          "update_countdown_seconds": 60}})
        self.assertEqual(admin_settings({"options": {"close_action": "unsafe"}}),
                         {"options": {"close_action": "ask",
                                          "server_update_source": "auto",
                                          "server_update_url": "",
                                          "server_update_sha256": "",
                                          "server_update_version": "",
                                          "update_countdown_seconds": 60}})
        normalized = admin_settings({"options": {
            "server_update_source": "github",
            "server_update_url": "https://github.com/x/adb-team-server.zip",
            "server_update_sha256": "A" * 64,
            "server_update_version": "v2.4.0",
        }})
        self.assertEqual(normalized["options"]["server_update_source"], "github")
        self.assertEqual(normalized["options"]["server_update_sha256"], "a" * 64)
        self.assertEqual(normalized["options"]["server_update_version"], "2.4.0")
        local = admin_settings({"options": {"server_update_source": "local"}})
        self.assertEqual(local["options"]["server_update_source"], "local")
        invalid = admin_settings({"options": {
            "server_update_source": "evil",
            "server_update_url": "bad\nvalue",
            "server_update_sha256": "not-a-hash",
            "server_update_version": "../bad",
        }})
        self.assertEqual(invalid["options"]["server_update_source"], "auto")
        self.assertEqual(invalid["options"]["server_update_url"], "")
        self.assertEqual(invalid["options"]["server_update_sha256"], "")
        self.assertEqual(invalid["options"]["server_update_version"], "")

    def test_admin_window_uses_single_instance_lock(self):
        import inspect
        import team_admin

        source = inspect.getsource(team_admin.main)
        self.assertIn('QLockFile', source)
        self.assertIn('admin.lock', source)
        self.assertIn('lock.unlock()', source)

    def test_admin_uses_dedicated_icon(self):
        import inspect
        from pathlib import Path
        import team_admin

        source = inspect.getsource(team_admin.badge_icon)
        self.assertIn("admin.ico", source)
        icon = Path(team_admin.__file__).with_name("admin.ico")
        self.assertTrue(icon.is_file())
        self.assertEqual(icon.read_bytes()[:6], b"\x00\x00\x01\x00\x07\x00")

    def test_update_launcher_clears_inherited_pyinstaller_environment(self):
        import inspect
        import team_update

        script = team_update.UPDATE_SCRIPT
        self.assertIn("_MEIPASS", script)
        self.assertIn("PYTHONHOME", script)
        self.assertIn("Start-UpdatedApp", script)
        self.assertIn("$LogFile", script)
        source = inspect.getsource(team_update.launch_installer)
        self.assertIn("client-update.log", source)
        self.assertIn("admin-update.log", source)
        self.assertIn("-LogFile", source)

    def test_client_login_failure_keeps_specific_error(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        import team_client

        app = QApplication.instance() or QApplication([])
        original_save = team_client.save_config
        original_checker = team_client.UpdateChecker
        team_client.UpdateChecker = lambda *args, **kwargs: type(
            "SilentUpdater", (), {"signals": type(
                "Signals", (), {"available": type("Signal", (), {"connect": lambda *a: None})(),
                "up_to_date": type("Signal", (), {"connect": lambda *a: None})(),
                "failed": type("Signal", (), {"connect": lambda *a: None})(),
                "progress": type("Signal", (), {"connect": lambda *a: None})(),
                "downloaded": type("Signal", (), {"connect": lambda *a: None})(),
            })()})()
        window = team_client.MainWindow(offline=True)
        try:
            team_client.save_config = lambda *args, **kwargs: None
            window.note("SSH 登录失败，请检查账号、密码或私钥", True)
            window.finished()
            self.assertIn("SSH 登录失败", window.notice.text())
            self.assertIn("已清空", window.notice.text())
        finally:
            team_client.UpdateChecker = original_checker
            team_client.save_config = original_save
            window.closing = True
            window.close()
            window.deleteLater()
            app.processEvents()

    def test_profile_dialog_enter_saves(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication, QDialog, QLineEdit
        import team_client

        app = QApplication.instance() or QApplication([])
        original_exec = QDialog.exec
        original_validate = team_client.validate_profile
        window = None
        try:
            profile = {
                "name": "", "host": "127.0.0.1", "ssh_user": "tester",
                "ssh_port": 22, "api_port": 8000, "password": "secret",
                "adb": "adb", "service_dir": "", "save_credentials": False,
            }
            window = team_client.MainWindow(offline=True)
            team_client.validate_profile = lambda data: dict(data)

            def press_enter_then_reject(dialog):
                host = next(
                    field for field in dialog.findChildren(QLineEdit)
                    if field.text() == profile["host"]
                )
                host.returnPressed.emit()
                if dialog.result() != 1:
                    dialog.reject()
                return dialog.result()

            QDialog.exec = press_enter_then_reject
            data = window.profile_dialog(profile, "新增服务器连接")

            self.assertIsNotNone(data)
            self.assertEqual(data["host"], profile["host"])
        finally:
            QDialog.exec = original_exec
            team_client.validate_profile = original_validate
            if window is not None:
                window.closing = True
                window.close()
                window.deleteLater()
                app.processEvents()
            if window is not None:
                window.closing = True
                window.close()
                window.deleteLater()
                app.processEvents()

    def test_remote_directory_expands_home(self):
        self.assertEqual(remote_directory(None), '"$HOME"/adb-team')
        self.assertEqual(remote_directory("~/adb-team"), '"$HOME"/adb-team')
        self.assertEqual(remote_directory("/opt/adb team"), "'/opt/adb team'")

    def test_service_directory_discovery_errors(self):
        class Stdout:
            def __init__(self, value, code):
                self.value = value
                self.channel = type(
                    "Channel", (), {"recv_exit_status": lambda _: code})()
            def read(self, unused):
                return self.value

        class SSH:
            def __init__(self, value, code=0):
                self.value = value
                self.code = code
                self.channel = type(
                    "Channel", (), {"recv_exit_status": lambda _: code})()
            def exec_command(self, command, timeout):
                return None, self, Stdout(b"", 0)
            def read(self, unused):
                return self.value.encode()

        directory, error = resolve_service_directory_connection(SSH("/opt/app\n"))
        self.assertEqual(directory, "/opt/app")
        self.assertEqual(error, "")
        directory, error = resolve_service_directory_connection(
            SSH("MULTI:/opt/a,/opt/b\n", 1))
        self.assertEqual(directory, "")
        self.assertIn("多个", error)
        directory, error = resolve_service_directory_connection(SSH("NOTFOUND\n", 1))
        self.assertEqual(directory, "")
        self.assertIn("未找到", error)

    def test_profile_boundaries(self):
        from team_config import validate_profile
        base = dict(host="192.168.1.10", ssh_user="android231", password="abc123!", ssh_port=22, api_port=8000)
        self.assertEqual(validate_profile(base)["host"], base["host"])
        self.assertEqual(validate_profile(base)["service_dir"], "")
        for bad in ({"host":""}, {"host":"bad host"}, {"ssh_user":"bad user"}, {"password":"bad password"}, {"ssh_port":0}, {"api_port":65536}):
            value = dict(base)
            value.update(bad)
            with self.assertRaises(ValueError):
                validate_profile(value)

    def test_interval_boundaries(self):
        from team_config import validate_interval
        self.assertEqual(validate_interval("60"), 60)
        for value in ("0", "4", "86401", "abc"):
            with self.assertRaises(ValueError):
                validate_interval(value)

    def test_login_request_scopes_credentials_prompt(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        import team_client

        class DummyWorker:
            def __init__(self, config, signals):
                self.stop = threading.Event()

            def start(self):
                pass

        app = QApplication.instance() or QApplication([])
        original_worker = team_client.Worker
        original_prompt = team_client.MainWindow.ask_save_credentials
        original_save = team_client.save_config
        calls = []
        window = None
        try:
            team_client.Worker = DummyWorker
            team_client.MainWindow.ask_save_credentials = \
                lambda self, profile: calls.append(profile) or False
            team_client.save_config = lambda *args, **kwargs: None
            window = team_client.MainWindow(offline=True)
            window.cfg["servers"] = [{
                "name": "test", "host": "127.0.0.1", "ssh_user": "test",
                "ssh_port": 22, "api_port": 8000,
                "password": "password", "adb": "adb", "save_credentials": False,
            }]
            window.cfg["active"] = 0

            window.toggle()
            self.assertEqual(len(calls), 1)

            window.worker = None
            window.login_request.resume_after_host_confirmation = True
            window.toggle()
            self.assertEqual(len(calls), 1)
        finally:
            if window is not None:
                window.closing = True
                window.close()
                window.deleteLater()
                app.processEvents()
            team_client.Worker = original_worker
            team_client.MainWindow.ask_save_credentials = original_prompt
            team_client.save_config = original_save

    def test_client_saved_credentials_and_auto_connect_after_failure(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QApplication
        import team_client

        class DummyWorker:
            def __init__(self, config, signals):
                self.stop = threading.Event()
                self.cfg = config

            def start(self):
                pass

        app = QApplication.instance() or QApplication([])
        original_worker = team_client.Worker
        original_prompt = team_client.MainWindow.ask_save_credentials
        original_save = team_client.save_config
        original_protect = team_client.protect_secret
        original_unprotect = team_client.unprotect_secret
        prompts = []
        window = None
        try:
            team_client.Worker = DummyWorker
            team_client.save_config = lambda *args, **kwargs: None
            team_client.protect_secret = lambda value: value
            team_client.unprotect_secret = lambda value: value
            team_client.MainWindow.ask_save_credentials = lambda self, profile: (
                prompts.append(profile.get("host")) or False)
            window = team_client.MainWindow(offline=True)
            window.cfg["servers"] = [
                {"name": "saved", "host": "127.0.0.1", "ssh_user": "one",
                 "ssh_port": 22, "api_port": 8000, "password": "p1",
                 "adb": "adb", "save_credentials": True},
                {"name": "other", "host": "127.0.0.2", "ssh_user": "two",
                 "ssh_port": 22, "api_port": 8000, "password": "p2",
                 "adb": "adb", "save_credentials": False},
            ]
            window.cfg["active"] = 0
            window.check_devices = lambda: None
            window.toggle()
            self.assertIsNotNone(window.worker)
            self.assertEqual(prompts, [])
            window.finished()
            self.assertIsNone(window.worker)
            self.assertFalse(window.auto_connect_after_switch)
            self.assertEqual(window.state.text(), "连接失败")
            window.select_profile(1)
            QTest.qWait(60)
            self.assertEqual(window.cfg["active"], 1)
            self.assertEqual(prompts, ["127.0.0.2"])
            self.assertIsNotNone(window.worker)
            self.assertTrue(window.auto_connect_after_switch)
        finally:
            if window is not None:
                window.closing = True
                window.close()
                window.deleteLater()
                app.processEvents()
            team_client.Worker = original_worker
            team_client.MainWindow.ask_save_credentials = original_prompt
            team_client.save_config = original_save
            team_client.protect_secret = original_protect
            team_client.unprotect_secret = original_unprotect

    def test_manage_servers_while_connected(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        import team_client

        app = QApplication.instance() or QApplication([])
        original_dialog = team_client.MainWindow.profile_dialog
        original_confirm = team_client.MainWindow.confirm
        original_info = team_client.QMessageBox.information
        original_save = team_client.save_config
        original_schedule = team_client.MainWindow.schedule_server_rows
        original_check = team_client.MainWindow.check_devices
        window = None
        try:
            team_client.save_config = lambda *args, **kwargs: None
            team_client.MainWindow.schedule_server_rows = lambda self: None
            team_client.MainWindow.check_devices = lambda self: None
            team_client.QMessageBox.information = lambda *args, **kwargs: None
            window = team_client.MainWindow(offline=True)
            window.cfg["servers"] = [
                {"name": "connected", "host": "127.0.0.1", "ssh_user": "one",
                 "ssh_port": 22, "api_port": 8000, "password": "p1",
                 "adb": "adb", "save_credentials": False},
                {"name": "other", "host": "127.0.0.2", "ssh_user": "two",
                 "ssh_port": 22, "api_port": 8000, "password": "p2",
                 "adb": "adb", "save_credentials": False},
            ]
            window.cfg["active"] = 0
            window.worker = type("Worker", (), {"stop": threading.Event()})()
            window.refresh_profiles()
            self.assertTrue(window.profile_in_use(window.cfg["servers"][0]))
            self.assertFalse(window.profile_in_use(window.cfg["servers"][1]))
            gear = window.server_row_widgets[0].findChildren(team_client.QPushButton)[0]
            minus = window.server_row_widgets[0].findChildren(team_client.QPushButton)[1]
            self.assertFalse(gear.isEnabled())
            self.assertFalse(minus.isEnabled())

            edited = dict(window.cfg["servers"][1], name="other-renamed")
            team_client.MainWindow.profile_dialog = lambda self, profile, title: dict(edited)
            window.edit_profile(1)
            self.assertEqual(window.cfg["servers"][1]["name"], "other-renamed")

            active_before_add = window.cfg["active"]
            team_client.MainWindow.profile_dialog = lambda self, profile, title: dict(
                profile, name="added", host="127.0.0.9", ssh_user="new",
                password="new-password")
            window.pending_login = True
            window.new_profile()
            self.assertEqual(window.cfg["active"], active_before_add)
            self.assertEqual(window.cfg["servers"][-1]["name"], "added")
            self.assertTrue(window.pending_login)

            team_client.MainWindow.confirm = lambda self, title, text: True
            added_index = next(i for i, item in enumerate(window.cfg["servers"])
                               if item["name"] == "added")
            window.delete_profile(added_index)
            self.assertEqual([item["name"] for item in window.cfg["servers"]],
                             ["connected", "other-renamed"])
            self.assertEqual(window.connected_index, 0)

            window.cfg["servers"].append({
                "name": "new", "host": "127.0.0.3", "ssh_user": "three",
                "ssh_port": 22, "api_port": 8000, "password": "p3",
                "adb": "adb", "save_credentials": False,
            })
            old_worker = window.worker
            window.select_profile(1, auto_connect=False)
            self.assertEqual(window.cfg["active"], 1)
            self.assertTrue(old_worker.stop.is_set())

            window.cfg["active"] = 0
            window.worker = None
            idle_state = window.active_session()
            idle_state.pending = False
            idle_state.auth = False
            idle_state.port = 0
            window.cfg["servers"].append({
                "name": "third", "host": "127.0.0.4", "ssh_user": "four",
                "ssh_port": 22, "api_port": 8000, "password": "p4",
                "adb": "adb", "save_credentials": False,
            })
            window.cfg["active"] = 2
            window.worker = type("Worker", (), {"stop": threading.Event()})()
            window.delete_profile(0)
            self.assertEqual(window.connected_index, 1)
        finally:
            if window is not None:
                window.closing = True
                window.close()
                window.deleteLater()
                app.processEvents()
            team_client.MainWindow.profile_dialog = original_dialog
            team_client.MainWindow.confirm = original_confirm
            team_client.QMessageBox.information = original_info
            team_client.save_config = original_save
            team_client.MainWindow.schedule_server_rows = original_schedule
            team_client.MainWindow.check_devices = original_check

    def test_service_snapshot_states(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        import team_admin

        class DummySSH:
            def close(self):
                pass

        class DummyLink:
            def __init__(self, ssh, cfg):
                pass

            def status(self):
                raise team_admin.RequestError("management port unavailable")

        app = QApplication.instance() or QApplication([])
        original_login = team_admin.login
        original_link = team_admin.Link
        original_status = team_admin.service_status
        try:
            team_admin.login = lambda cfg: DummySSH()
            team_admin.Link = DummyLink
            team_admin.service_status = lambda cfg: {
                "pid": 123, "version": "3", "log": "failed to bind management port"}
            state = team_admin.service_snapshot({
                "host": "server", "ssh_user": "user", "password": "password",
                "service_dir": "~/adb-team"})
            self.assertEqual(state["state"], "异常")
            self.assertEqual(state["pid"], 123)
        finally:
            team_admin.login = original_login
            team_admin.Link = original_link
            team_admin.service_status = original_status

    def test_admin_select_all_and_new_server_auto_check(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        import team_admin

        class InlineThread:
            def __init__(self, target, daemon=False, **kwargs):
                self.target = target

            def start(self):
                self.target()

        import concurrent.futures

        class InlineExecutor:
            def __init__(self, max_workers):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def submit(self, function, *args):
                future = concurrent.futures.Future()
                try:
                    future.set_result(function(*args))
                except Exception as exc:
                    future.set_exception(exc)
                return future

        app = QApplication.instance() or QApplication([])
        original_dialog = team_admin.MainWindow.profile_dialog
        original_save = team_admin.save_config
        original_snapshot = team_admin.service_snapshot
        original_thread = team_admin.threading.Thread
        original_executor = team_admin.ThreadPoolExecutor
        original_signals = team_admin.Signals
        original_cache = team_admin.RemoteServerStatusCache
        window = None
        try:
            queue_class = original_signals

            class DirectSignals(queue_class):
                service_row = type("Emitter", (), {
                    "connect": lambda self, slot: setattr(self, "slot", slot),
                    "emit": lambda self, index, state: self.slot(index, state),
                })()
                service_done = type("Emitter", (), {
                    "connect": lambda self, slot: setattr(self, "slot", slot),
                    "emit": lambda self, value: self.slot(value),
                })()

            team_admin.save_config = lambda *args, **kwargs: None
            team_admin.threading.Thread = InlineThread
            team_admin.ThreadPoolExecutor = InlineExecutor
            team_admin.Signals = DirectSignals
            import team_server_update
            remote_release = team_server_update.ServerRelease(
                "1.1.28", "gitee", team_server_update.GITEE_SERVER_URL, "a" * 64, 2048)
            static_status = team_server_update.RemoteServerStatus(
                remote_release,
                (team_server_update.SourceCheck("gitee", remote_release),
                 team_server_update.SourceCheck("github", error="测试固定结果")))

            class StaticCache:
                refreshing = False
                def add_listener(self, callback):
                    pass
                def status(self):
                    return static_status
                def expires_in(self):
                    return None
                def refresh_async(self, force=False):
                    return False

            team_admin.RemoteServerStatusCache = lambda **kwargs: StaticCache()
            team_admin.service_snapshot = lambda profile: {
                "state": "运行中", "pid": 99, "ports": 3, "free": 2, "used": 1,
                "detail": "HTTP 管理接口正常", "release": "1.1.28",
                "autostart": False, "leases": [], "log": "", "operation": ""}
            window = team_admin.MainWindow(offline=True)
            window.cfg["servers"] = [
                {"name": "one", "host": "127.0.0.1", "ssh_user": "u1",
                 "ssh_port": 22, "api_port": 8000, "password": "p1"},
                {"name": "two", "host": "127.0.0.2", "ssh_user": "u2",
                 "ssh_port": 22, "api_port": 8000, "password": "p2"},
            ]
            window.service_states = {
                0: {"state": "运行中", "pid": 1, "ports": 3, "free": 2, "used": 1,
                    "detail": "ok", "release": "1.1.27", "leases": []},
                1: {"state": "离线", "pid": 2, "ports": 3, "free": 3, "used": 0,
                    "detail": "stopped", "release": "1.1.28", "leases": []},
            }
            window.refresh_profiles()
            window.render_service_table()
            window.render_service_metrics()
            self.assertEqual(window.select_all_button.text(), "全选")
            window.toggle_select_all_profiles()
            self.assertTrue(all(box.isChecked() for box in window.server_checks))
            self.assertEqual(window.select_all_button.text(), "取消全选")
            window.toggle_select_all_profiles()
            self.assertFalse(any(box.isChecked() for box in window.server_checks))
            self.assertEqual(window.select_all_button.text(), "全选")
            self.assertEqual(window.service_table.item(0, 2).text(),
                             "v1.1.27 · 可更新至 v1.1.28")
            self.assertEqual(window.service_table.item(1, 2).text(), "v1.1.28 · 最新")
            self.assertEqual(window.service_metrics["outdated"].text(), "1")
            old_state = dict(window.service_states[0])
            team_admin.MainWindow.profile_dialog = lambda self, profile, title: {
                "name": "three", "host": "127.0.0.3", "ssh_user": "u3",
                "ssh_port": 22, "api_port": 8000, "password": "p3"}
            window.add_profile()
            self.assertEqual(len(window.cfg["servers"]), 3)
            self.assertEqual(window.service_states[0], old_state)
            self.assertEqual(window.service_states[2]["state"], "运行中")
            self.assertEqual(window.service_states[2]["release"], "1.1.28")
            self.assertEqual(window.service_table.item(2, 2).text(), "v1.1.28 · 最新")
        finally:
            team_admin.MainWindow.profile_dialog = original_dialog
            team_admin.save_config = original_save
            team_admin.service_snapshot = original_snapshot
            team_admin.threading.Thread = original_thread
            team_admin.ThreadPoolExecutor = original_executor
            team_admin.Signals = original_signals
            team_admin.RemoteServerStatusCache = original_cache
            if window is not None:
                window.closing = True
                window.hide()
                window.deleteLater()
                app.processEvents()

    def test_service_snapshot_preserves_lease_details(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        import team_admin

        class DummySSH:
            def close(self):
                pass

        class DummyLink:
            def __init__(self, ssh, cfg):
                pass

            def status(self):
                return {
                    "pool": {"total": 3, "free": 2, "used": 1, "ports": []},
                    "leases": [{"port": 5030, "username": "user",
                                "hostname": "PC", "device_serial": "SERIAL",
                                "state": "active", "online": True}],
                }

        QApplication.instance() or QApplication([])
        original_login = team_admin.login
        original_link = team_admin.Link
        original_status = team_admin.service_status
        try:
            team_admin.login = lambda cfg: DummySSH()
            team_admin.Link = DummyLink
            team_admin.service_status = lambda cfg: {
                "pid": 123, "version": "3", "log": "ready"}
            state = team_admin.service_snapshot({
                "host": "server", "ssh_user": "user", "password": "password",
                "service_dir": "~/adb-team"})
            self.assertEqual(state["used"], 1)
            self.assertEqual(state["leases"][0]["device_serial"], "SERIAL")
        finally:
            team_admin.login = original_login
            team_admin.Link = original_link
            team_admin.service_status = original_status

    def test_admin_service_log_and_active_users_dialog(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication, QTableWidget
        import team_admin

        app = QApplication.instance() or QApplication([])
        window = None
        original_exec = team_admin.QDialog.exec
        captured = []
        try:
            window = team_admin.MainWindow(offline=True)
            window.cfg["servers"] = [{
                "name": "server", "host": "127.0.0.1", "ssh_user": "user",
                "ssh_port": 22, "api_port": 8000,
            }]
            window.service_states[0] = {
                "state": "运行中", "pid": 1, "ports": 3, "free": 2, "used": 1,
                "detail": "ok", "operation": "first\nsecond",
                "log": "line one\nline two",
                "leases": [{"port": 5030, "username": "alice",
                            "hostname": "PC-A", "device_serial": "ABC123",
                            "state": "active", "online": True}],
            }
            window.refresh_profiles()
            window.render_service_table()
            used_cell = window.service_table.cellWidget(0, 6)
            self.assertIsNotNone(used_cell)
            used_button = used_cell.findChild(team_admin.QPushButton)
            self.assertEqual(used_button.text(), "1")
            self.assertEqual(window.service_table.item(0, 6).text(), "")
            self.assertEqual(used_button.objectName(), "usedCount")
            self.assertEqual(used_button.width(), 56)
            self.assertEqual(window.service_table.columnWidth(6), 72)

            def inspect_dialog(dialog):
                if dialog.windowTitle().startswith("服务详情"):
                    text = dialog.findChild(team_admin.QPlainTextEdit)
                    captured.append(("log", text.toPlainText()))
                elif dialog.windowTitle().startswith("端口使用情况"):
                    table = dialog.findChild(QTableWidget)
                    captured.append((
                        "leases",
                        [table.horizontalHeaderItem(i).text() for i in range(6)],
                        [table.item(0, i).text() for i in range(5)]))
                return 0

            team_admin.QDialog.exec = inspect_dialog
            window.show_service_detail(window.service_table.model().index(0, 0))
            window.show_active_leases(0)
            self.assertIn("line one\nline two", captured[0][1])
            self.assertEqual(captured[1][1],
                             ["端口", "状态", "使用人", "计算机", "设备序列号", "操作"])
            self.assertEqual(captured[1][2], ["5030", "使用中", "alice", "PC-A", "ABC123"])
        finally:
            team_admin.QDialog.exec = original_exec
            if window is not None:
                window.closing = True
                window.hide()
                window.deleteLater()
                app.processEvents()

    def test_client_has_no_service_manager(self):
        """The ordinary client must not expose any admin/service management UI."""
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        import team_client

        app = QApplication.instance() or QApplication([])
        window = None
        try:
            window = team_client.MainWindow(offline=True)
            self.assertEqual(window.tabs.count(), 1)
            self.assertEqual(window.tabs.tabText(0), "端口转发")
            self.assertFalse(hasattr(window, "service_table"))
            self.assertFalse(hasattr(team_client, "service_snapshot"))
            self.assertFalse(hasattr(team_client, "run_service_action"))
            self.assertFalse(hasattr(team_client, "service_all"))
        finally:
            if window is not None:
                window.closing = True
                window.close()
                window.deleteLater()
                app.processEvents()

    def test_client_main_uses_single_instance_lock(self):
        import inspect
        import team_client
        source = inspect.getsource(team_client.main)
        self.assertIn("client.lock", source)
        self.assertIn("tryLock", source)

    def test_tray_server_menu_switches_and_auto_connects(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        import team_client

        app = QApplication.instance() or QApplication([])
        original_save = team_client.save_config
        window = None
        try:
            team_client.save_config = lambda *args, **kwargs: None
            window = team_client.MainWindow(offline=True)
            window.cfg["servers"] = [
                {"name": "主服务器", "host": "127.0.0.1", "ssh_user": "one",
                 "ssh_port": 22, "api_port": 8000, "password": "p1"},
                {"name": "测试服务器", "host": "127.0.0.2", "ssh_user": "two",
                 "ssh_port": 22, "api_port": 8000, "password": "p2"},
            ]
            window.cfg["active"] = 0
            window.tray_server_menu = team_client.QMenu(window)
            window.rebuild_tray_server_menu()
            actions = window.tray_server_menu.actions()
            self.assertEqual([action.text() for action in actions],
                             ["主服务器", "测试服务器"])
            self.assertTrue(actions[0].isChecked())
            switched = []
            window.check_devices = lambda: None
            window.start_login_for = lambda endpoint: switched.append(endpoint)
            window.switch_server_from_tray(1)
            QTest.qWait(20)
            self.assertEqual(window.cfg["active"], 1)
            self.assertTrue(window.auto_connect_after_switch)
            self.assertEqual(switched, ["127.0.0.2:22"])
        finally:
            team_client.save_config = original_save
            if window is not None:
                window.closing = True
                window.hide()
                window.deleteLater()
                app.processEvents()

    def test_client_multi_server_setting_defaults_off_and_switch_disconnects(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from types import SimpleNamespace
        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QApplication
        import team_client

        app = QApplication.instance() or QApplication([])
        original_save = team_client.save_config
        window = None
        try:
            team_client.save_config = lambda *args, **kwargs: None
            window = team_client.MainWindow(offline=True)
            self.assertFalse(window.options["multi_server"])
            window.cfg["servers"] = [
                {"name": "one", "host": "127.0.0.1", "ssh_user": "one",
                 "ssh_port": 22, "api_port": 8000, "password": "p1"},
                {"name": "two", "host": "127.0.0.2", "ssh_user": "two",
                 "ssh_port": 22, "api_port": 8000, "password": "p2"},
            ]
            window.cfg["active"] = 0
            window.refresh_profiles()
            window.check_devices = lambda: None
            ep_a = window.profile_endpoint(window.cfg["servers"][0])
            ep_b = window.profile_endpoint(window.cfg["servers"][1])
            state_a = window.get_session(ep_a, create=True)
            state_a.worker = SimpleNamespace(stop=threading.Event())
            state_a.auth = True
            state_a.port = 5030
            switched = []
            window.start_login_for = lambda endpoint: switched.append(endpoint)
            window.select_profile(1)
            self.assertTrue(state_a.worker.stop.is_set())
            self.assertEqual(switched, [])
            window.on_session_done(ep_a)
            QTest.qWait(20)
            self.assertEqual(window.cfg["active"], 1)
            self.assertEqual(switched, [ep_b])
        finally:
            team_client.save_config = original_save
            if window is not None:
                window.closing = True
                window.hide()
                window.deleteLater()
                app.processEvents()

    def test_changed_host_key_requires_confirmation_and_updates_fingerprint(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        import team_client
        from team_link import CheckKey, HostKeyChanged

        class FakeKey:
            def asbytes(self):
                return b"changed-host-key"

            def get_name(self):
                return "ssh-ed25519"

        with self.assertRaises(HostKeyChanged) as caught:
            CheckKey("SHA256:old").missing_host_key(None, "host", FakeKey())
        self.assertEqual(caught.exception.expected, "SHA256:old")
        self.assertTrue(caught.exception.actual.startswith("SHA256:"))

        app = QApplication.instance() or QApplication([])
        original_save = team_client.save_config
        original_confirm = team_client.MainWindow.confirm
        window = None
        try:
            team_client.save_config = lambda *args, **kwargs: None
            team_client.MainWindow.confirm = lambda self, title, text: True
            window = team_client.MainWindow(offline=True)
            window.cfg["servers"] = [{
                "name": "changed", "host": "127.0.0.1", "ssh_user": "one",
                "ssh_port": 22, "api_port": 8000, "password": "p1",
                "save_credentials": True, "fingerprint": "SHA256:old",
            }]
            window.cfg["active"] = 0
            endpoint = window.profile_endpoint(window.cfg["servers"][0])
            window.cfg["keys"][endpoint] = "SHA256:old"
            state = window.get_session(endpoint, create=True)
            state.pending_password = "p1"
            switched = []
            window.start_login_for = lambda ep: switched.append(ep)
            window.on_session_host_changed(endpoint, "SHA256:old", caught.exception.actual)
            window.on_session_done(endpoint)
            self.assertEqual(window.cfg["keys"][endpoint], caught.exception.actual)
            self.assertEqual(window.cfg["servers"][0]["fingerprint"],
                             caught.exception.actual)
            self.assertEqual(switched, [endpoint])
        finally:
            team_client.save_config = original_save
            team_client.MainWindow.confirm = original_confirm
            if window is not None:
                window.closing = True
                window.hide()
                window.deleteLater()
                app.processEvents()

    def test_client_multi_server_sessions_stay_connected(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        import queue
        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QApplication
        import team_client

        workers = {}

        class DummyWorker:
            def __init__(self, config, signals):
                self.cfg = config
                self.endpoint = config["session_endpoint"]
                self.stop = threading.Event()
                self.commands = queue.Queue()
                self.serial = ""
                workers[self.endpoint] = self

            def start(self):
                pass

        app = QApplication.instance() or QApplication([])
        original_worker = team_client.Worker
        original_save = team_client.save_config
        original_protect = team_client.protect_secret
        original_unprotect = team_client.unprotect_secret
        window = None
        try:
            team_client.Worker = DummyWorker
            team_client.save_config = lambda *args, **kwargs: None
            team_client.protect_secret = lambda value: value
            team_client.unprotect_secret = lambda value: value
            window = team_client.MainWindow(offline=True)
            window.options["multi_server"] = True
            window.cfg["servers"] = [
                {"name": "上海", "host": "127.0.0.1", "ssh_user": "one",
                 "ssh_port": 22, "api_port": 8000, "password": "p1",
                 "adb": "adb", "save_credentials": True},
                {"name": "深圳", "host": "127.0.0.2", "ssh_user": "two",
                 "ssh_port": 22, "api_port": 8000, "password": "p2",
                 "adb": "adb", "save_credentials": True},
            ]
            window.cfg["active"] = 0
            window.refresh_profiles()
            window.check_devices = lambda: None
            ep_a = window.profile_endpoint(window.cfg["servers"][0])
            ep_b = window.profile_endpoint(window.cfg["servers"][1])

            state_a = window.get_session(ep_a, create=True)
            state_a.auto_connect_after_switch = True
            window.start_login_for(ep_a)
            worker_a = workers[ep_a]
            data_a = {
                "pool": {"total": 3, "free": 2, "used": 1, "ports": [
                    {"port": 5030, "state": "used"},
                    {"port": 5031, "state": "free"},
                    {"port": 5032, "state": "free"}]},
                "leases": [{"port": 5030, "username": "me", "hostname": "PC",
                            "device_serial": "A"}]}
            window.on_session_status(ep_a, data_a)
            QTest.qWait(20)
            self.assertEqual(worker_a.commands.get_nowait(), ("connect", None, ""))
            window.on_session_lease(ep_a, 5030)
            self.assertEqual(window.active_session().port, 5030)

            window.select_profile(1)
            QTest.qWait(20)
            state_b = window.get_session(ep_b, create=True)
            worker_b = workers[ep_b]
            self.assertFalse(worker_a.stop.is_set())
            self.assertIs(state_a.worker, worker_a)
            self.assertEqual(state_a.port, 5030)
            self.assertTrue(state_a.auth)
            data_b = {
                "pool": {"total": 3, "free": 2, "used": 1, "ports": [
                    {"port": 5030, "state": "free"},
                    {"port": 5031, "state": "used"},
                    {"port": 5032, "state": "free"}]},
                "leases": [{"port": 5031, "username": "me", "hostname": "PC",
                            "device_serial": "A"}]}
            window.on_session_status(ep_b, data_b)
            QTest.qWait(20)
            self.assertEqual(worker_b.commands.get_nowait(), ("connect", None, ""))
            window.on_session_lease(ep_b, 5031)
            self.assertEqual(state_b.port, 5031)
            self.assertTrue(state_b.auth)
            self.assertEqual(state_a.port, 5030)
            self.assertIs(state_a.worker, worker_a)

            tooltip = window.tray_tooltip_text()
            self.assertIn("上海 (127.0.0.1) · 端口 5030", tooltip)
            self.assertIn("深圳 (127.0.0.2) · 端口 5031", tooltip)
            window.tray_server_menu = team_client.QMenu(window)
            window.rebuild_tray_server_menu()
            self.assertEqual(window.tray_server_menu.title(),
                             "切换服务器（已连接 2 个：5030 / 5031）")
            actions = window.tray_server_menu.actions()
            self.assertEqual([action.text() for action in actions],
                             ["上海（端口 5030）", "深圳（端口 5031）"])
            self.assertTrue(actions[1].isChecked())
            self.assertTrue(actions[0].isEnabled())

            window.select_profile(0, auto_connect=True)
            QTest.qWait(20)
            self.assertEqual(window.cfg["active"], 0)
            self.assertIs(state_a.worker, worker_a)
            self.assertIs(state_b.worker, worker_b)
            self.assertFalse(worker_a.stop.is_set())
            self.assertIn("P 5030", window.cmd.text())
            self.assertIn("端口 5030", window.server_row_widgets[0].server_sub.text())
            self.assertIn("端口 5031", window.server_row_widgets[1].server_sub.text())

            window.toggle()
            self.assertTrue(worker_a.stop.is_set())
            window.on_session_done(ep_a)
            self.assertIsNone(state_a.worker)
            self.assertFalse(state_a.auth)
            self.assertEqual(state_a.port, 0)
            self.assertIs(state_b.worker, worker_b)
            self.assertTrue(state_b.auth)
            self.assertEqual(state_b.port, 5031)
            self.assertNotIn("5030", window.tray_tooltip_text())
            self.assertIn("深圳 (127.0.0.2) · 端口 5031", window.tray_tooltip_text())
        finally:
            team_client.Worker = original_worker
            team_client.save_config = original_save
            team_client.protect_secret = original_protect
            team_client.unprotect_secret = original_unprotect
            if window is not None:
                window.closing = True
                window.hide()
                window.deleteLater()
                app.processEvents()

    def test_client_select_all_and_tray_port_status(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from types import SimpleNamespace
        from PyQt6.QtWidgets import QApplication
        import team_client

        app = QApplication.instance() or QApplication([])
        original_save = team_client.save_config
        window = None
        try:
            team_client.save_config = lambda *args, **kwargs: None
            window = team_client.MainWindow(offline=True)
            window.cfg["servers"] = [
                {"name": "上海测试机", "host": "192.168.5.226", "ssh_user": "one",
                 "ssh_port": 22, "api_port": 8000, "password": "p1"},
                {"name": "深圳测试机", "host": "192.168.5.228", "ssh_user": "two",
                 "ssh_port": 22, "api_port": 8000, "password": "p2"},
            ]
            window.cfg["active"] = 0
            window.refresh_profiles()
            self.assertEqual(window.select_all_button.text(), "全选")
            window.toggle_select_all_profiles()
            self.assertTrue(all(box.isChecked() for box in window.server_checks))
            self.assertEqual(window.select_all_button.text(), "取消全选")
            window.toggle_select_all_profiles()
            self.assertFalse(any(box.isChecked() for box in window.server_checks))
            self.assertEqual(window.select_all_button.text(), "全选")

            tips = []
            window.tray = SimpleNamespace(setToolTip=lambda text: tips.append(text))
            window.tray_server_menu = team_client.QMenu(window)
            window.auth = True
            window.worker = SimpleNamespace(stop=threading.Event())
            window.set_port(5030)
            self.assertEqual(tips[-1],
                             "ADB Team\n上海测试机 (192.168.5.226) · 端口 5030")
            window.rebuild_tray_server_menu()
            self.assertEqual(window.tray_server_menu.title(),
                             "切换服务器（当前端口 5030）")
            actions = window.tray_server_menu.actions()
            self.assertEqual([action.text() for action in actions],
                             ["上海测试机（端口 5030）", "深圳测试机"])
            self.assertTrue(actions[0].isChecked())
            self.assertFalse(actions[0].isEnabled())
            self.assertTrue(actions[1].isEnabled())

            window.set_port(0)
            self.assertIn("已登录，等待端口", tips[-1])
            window.auth = False
            window.worker = None
            window.update_tray_tooltip()
            self.assertEqual(tips[-1], "ADB Team\n状态：未连接")
            self.assertEqual(window.tray_server_menu.title(),
                             "切换服务器（自动分配空闲端口）")
        finally:
            team_client.save_config = original_save
            if window is not None:
                window.closing = True
                window.hide()
                window.deleteLater()
                app.processEvents()

    def test_tray_switch_connects_first_free_port(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from types import SimpleNamespace
        from PyQt6.QtWidgets import QApplication
        import team_client

        app = QApplication.instance() or QApplication([])
        original_save = team_client.save_config
        window = None
        try:
            team_client.save_config = lambda *args, **kwargs: None
            window = team_client.MainWindow(offline=True)
            window.cfg["servers"] = [{
                "name": "目标服务器", "host": "127.0.0.1", "ssh_user": "one",
                "ssh_port": 22, "api_port": 8000, "password": "p1",
                "adb": "adb", "save_credentials": False,
            }]
            window.cfg["active"] = 0
            commands = []
            window.worker = SimpleNamespace(
                stop=threading.Event(),
                commands=SimpleNamespace(put=lambda item: commands.append(item)))
            window.auth = False
            window.auto_connect_after_switch = True
            window.show_status({
                "pool": {"total": 1, "free": 1, "used": 0,
                         "ports": [{"port": 5030, "state": "free"}]},
                "leases": [],
            })
            QTest.qWait(20)
            self.assertTrue(window.auth)
            self.assertEqual(commands, [("connect", None, "")])
            self.assertFalse(window.auto_connect_after_switch)
        finally:
            team_client.save_config = original_save
            if window is not None:
                window.closing = True
                window.hide()
                window.deleteLater()
                app.processEvents()

    def test_service_manager_detects_manual_process(self):
        import team_service
        original_read_pid = team_service.read_pid
        original_owned = team_service.owned_processes
        original_matches = team_service.process_matches
        try:
            team_service.read_pid = lambda: None
            team_service.process_matches = lambda pid: True
            team_service.owned_processes = lambda: [
                (4321, ["--port", "8123", "--ports", "5040,5041"])]
            self.assertEqual(team_service.resolved_pid(), 4321)
            state = team_service.state_snapshot()
            self.assertTrue(state["running"])
            self.assertEqual(state["pid"], 4321)
            from version import APP_VERSION
            self.assertEqual(team_service.RELEASE, APP_VERSION)
            self.assertEqual(state["release"], APP_VERSION)
        finally:
            team_service.read_pid = original_read_pid
            team_service.owned_processes = original_owned
            team_service.process_matches = original_matches

    def test_service_removes_obsolete_token_arguments(self):
        import team_service
        self.assertEqual(
            team_service.filter_removed_args(
                ["--port", "8123", "--token-file", "/tmp/token",
                 "--show-token", "--auto-stop-after", "0"]),
            ["--port", "8123"])
        self.assertEqual(
            team_service.filter_removed_args(
                ["--token-file=/tmp/token", "--ports", "5030,5031"]),
            ["--ports", "5030,5031"])
        self.assertEqual(
            team_service.filter_removed_args(
                ["--port", "8123", "--auto-stop-after=1800",
                 "--scale-down-after", "300"]),
            ["--port", "8123", "--scale-down-after", "300"])

    def test_server_package_validation_and_update_script(self):
        import tempfile
        import zipfile
        from pathlib import Path
        import team_link

        compile(team_link.REMOTE_UPDATE_PACKAGE, "<remote-update>", "exec")
        compile(team_link.REMOTE_AUTOSTART, "<remote-autostart>", "exec")
        with tempfile.TemporaryDirectory() as folder:
            package = Path(folder) / "adb-team-server.zip"
            with zipfile.ZipFile(package, "w") as archive:
                for name in team_link.SERVER_PACKAGE_FILES:
                    archive.writestr(name, "test")
            info = team_link.validate_server_package(package)
            self.assertGreater(info["size"], 0)
            self.assertEqual(len(info["sha256"]), 64)
            broken = Path(folder) / "broken.zip"
            with zipfile.ZipFile(broken, "w") as archive:
                archive.writestr("team_server.py", "test")
            with self.assertRaises(ValueError):
                team_link.validate_server_package(broken)
            extra = Path(folder) / "extra.zip"
            with zipfile.ZipFile(extra, "w") as archive:
                for name in team_link.SERVER_PACKAGE_FILES:
                    archive.writestr(name, "test")
                archive.writestr("AdbForwardAdmin.exe", "should not upload")
            with self.assertRaises(ValueError):
                team_link.validate_server_package(extra)

    def test_remote_update_script_rolls_back_broken_package(self):
        import sys
        import tempfile
        import zipfile
        from pathlib import Path
        import team_link

        service = '''import pathlib, sys\nstate = pathlib.Path("running.flag")\naction = sys.argv[1]\nif action == "status":\n    print("running" if state.exists() else "stopped")\n    raise SystemExit(0 if state.exists() else 1)\nif action == "start":\n    if "broken" in pathlib.Path("team_server.py").read_text():\n        print("broken server", file=sys.stderr)\n        raise SystemExit(2)\n    state.write_text("1")\n    print("started")\n    raise SystemExit(0)\nif action == "stop":\n    state.unlink(missing_ok=True)\n    print("stopped")\n    raise SystemExit(0)\n'''
        for payload, expected_code, expected_text in (
                ("new-good", 0, "new-good"),
                ("broken-new", 1, "old-good")):
            with tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                (root / "team_service.py").write_text(service, encoding="utf8")
                for name in ("ai_adb.py", "README.md"):
                    (root / name).write_text("old-good", encoding="utf8")
                (root / "team_server.py").write_text("old-good", encoding="utf8")
                (root / "running.flag").write_text("1", encoding="ascii")
                probe = subprocess.run(
                    [sys.executable, "team_service.py", "status"], cwd=root,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True, timeout=10)
                self.assertEqual(probe.returncode, 0, probe.stderr or probe.stdout)
                package = root.parent / (root.name + ".zip")
                try:
                    with zipfile.ZipFile(package, "w") as archive:
                        archive.writestr("team_server.py", payload)
                        archive.writestr("team_service.py", service)
                        for name in ("ai_adb.py", "README.md"):
                            archive.writestr(name, payload)
                    env = dict(os.environ)
                    env["ADB_UPDATE_ZIP"] = str(package)
                    result = subprocess.run(
                        [sys.executable, "-c", team_link.REMOTE_UPDATE_PACKAGE],
                        cwd=root, env=env, stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE, text=True, timeout=20)
                    self.assertEqual(result.returncode, expected_code,
                                     result.stderr or result.stdout)
                    self.assertEqual((root / "team_server.py").read_text(),
                                     expected_text)
                    self.assertTrue((root / "running.flag").exists())
                    self.assertTrue(list(root.glob(".adb-team-backup-*")))
                finally:
                    package.unlink(missing_ok=True)

        # Fresh deployment to an empty directory must install and start the service.
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            package = root.parent / (root.name + ".zip")
            try:
                with zipfile.ZipFile(package, "w") as archive:
                    archive.writestr("team_server.py", "new-good")
                    archive.writestr("team_service.py", service)
                    archive.writestr("ai_adb.py", "new-good")
                    archive.writestr("README.md", "new-good")
                env = dict(os.environ)
                env["ADB_UPDATE_ZIP"] = str(package)
                env["ADB_FORCE_START"] = "1"
                result = subprocess.run(
                    [sys.executable, "-c", team_link.REMOTE_UPDATE_PACKAGE],
                    cwd=root, env=env, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                self.assertEqual((root / "team_server.py").read_text(), "new-good")
                self.assertTrue((root / "running.flag").exists())
            finally:
                package.unlink(missing_ok=True)

    def test_admin_updates_all_server_packages(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from pathlib import Path
        from PyQt6.QtWidgets import QApplication
        import team_admin

        app = QApplication.instance() or QApplication([])
        original_path = team_admin.server_package_path
        original_validate = team_admin.validate_server_package
        window = None
        try:
            window = team_admin.MainWindow(offline=True)
            window.settings["options"]["server_update_source"] = "local"
            window.cfg["servers"] = [
                {"name": "one", "host": "127.0.0.1", "ssh_user": "one",
                 "ssh_port": 22, "api_port": 8000},
                {"name": "two", "host": "127.0.0.2", "ssh_user": "two",
                 "ssh_port": 22, "api_port": 8000},
            ]
            package = Path("D:/ideaCode/adbtool/dist/adb-team-server.zip")
            team_admin.server_package_path = lambda: package
            team_admin.validate_server_package = lambda path: {
                "size": 2048, "sha256": "a" * 64, "release": "2.4.0"}
            confirmations = []
            window.confirm = lambda title, text: confirmations.append(
                (title, text)) or True
            calls = []
            window.run_service_action = (
                lambda action, indexes, confirmed=False, package_path=None:
                calls.append((action, list(indexes), confirmed, package_path)))
            window.update_all_server_packages()
            self.assertEqual(calls, [
                ("update", [0, 1], True, package)])
            self.assertIn("管理端仍在本机运行", confirmations[0][1])
            self.assertIn("不会上传管理端程序", confirmations[0][1])
        finally:
            team_admin.server_package_path = original_path
            team_admin.validate_server_package = original_validate
            if window is not None:
                window.closing = True
                window.hide()
                window.deleteLater()
                app.processEvents()

    def test_admin_per_server_update_and_deploy_path(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from pathlib import Path
        from PyQt6.QtWidgets import QApplication
        import team_admin

        app = QApplication.instance() or QApplication([])
        original_path = team_admin.server_package_path
        original_validate = team_admin.validate_server_package
        original_directory_dialog = team_admin.RemoteDirectoryDialog
        window = None
        try:
            window = team_admin.MainWindow(offline=True)
            window.settings["options"]["server_update_source"] = "local"
            window.cfg["servers"] = [{"name": "目标服务器", "host": "127.0.0.1",
                                       "ssh_user": "user", "ssh_port": 22,
                                       "api_port": 8000, "service_dir": ""}]
            package = Path("D:/ideaCode/adbtool/dist/adb-team-server.zip")
            team_admin.server_package_path = lambda: package
            team_admin.validate_server_package = lambda path: {
                "size": 2048, "sha256": "a" * 64, "release": "2.4.0"}
            window.confirm = lambda title, text: True
            calls = []
            window.run_service_action = (
                lambda action, indexes, confirmed=False, package_path=None,
                target_directory=None, start_if_stopped=False:
                calls.append((action, list(indexes), package_path,
                              target_directory, start_if_stopped)))
            window.update_server_package(0)
            self.assertEqual(calls[0], ("update", [0], package, None, False))

            class FakeDirectoryDialog:
                def __init__(self, cfg, initial, parent):
                    self.selected_path = "~/chosen-adb-team"
                def exec(self):
                    from PyQt6.QtWidgets import QDialog
                    return QDialog.DialogCode.Accepted
            team_admin.RemoteDirectoryDialog = FakeDirectoryDialog
            window.prompt_deploy_server(0)
            self.assertEqual(window.cfg["servers"][0]["service_dir"],
                             "~/chosen-adb-team")
            self.assertEqual(calls[1], ("update", [0], package,
                                        "~/chosen-adb-team", True))
            prompted = []
            window.prompt_deploy_server = lambda i: prompted.append(i)
            window.service_row_updated(0, {
                "state": "未找到", "detail": "未找到 team_service.py",
                "pid": "", "ports": 0, "free": 0, "used": 0,
                "log": "", "needs_deploy": True,
            })
            QTest.qWait(20)
            self.assertEqual(prompted, [0])
        finally:
            team_admin.server_package_path = original_path
            team_admin.validate_server_package = original_validate
            team_admin.RemoteDirectoryDialog = original_directory_dialog
            if window is not None:
                window.closing = True
                window.hide()
                window.deleteLater()
                app.processEvents()

    def test_remote_directory_dialog_browses_folders(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        import team_admin

        app = QApplication.instance() or QApplication([])
        self.assertEqual(team_admin.resolve_remote_path("~/adb-team", "/home/dev"),
                         "/home/dev/adb-team")
        self.assertEqual(team_admin.resolve_remote_path("projects/app", "/home/dev"),
                         "/home/dev/projects/app")
        calls = []
        def loader(cfg, path):
            calls.append(path)
            if path == "~/adb-team":
                return {"path": "/home/dev/adb-team", "home": "/home/dev",
                        "directories": [], "error": "当前目录不存在"}
            if path == "/home/dev":
                return {"path": "/home/dev", "home": "/home/dev",
                        "directories": ["adb-team", "projects"], "error": ""}
            return {"path": "/home/dev/adb-team", "home": "/home/dev",
                    "directories": [], "error": "当前目录不存在"}

        dialog = team_admin.RemoteDirectoryDialog(
            {}, "~/adb-team", loader=loader, creator=lambda cfg, path: "")
        try:
            QTest.qWait(30)
            self.assertEqual(dialog.path_edit.text(), "/home/dev/adb-team")
            self.assertTrue(dialog.choose_button.isEnabled())
            dialog.home_button.click()
            QTest.qWait(30)
            self.assertEqual(dialog.path_edit.text(), "/home/dev")
            self.assertEqual(dialog.list.count(), 2)
            self.assertEqual(dialog.list.item(0).text(), "adb-team")
            dialog.enter_directory(dialog.list.item(0))
            QTest.qWait(30)
            self.assertEqual(dialog.path_edit.text(), "/home/dev/adb-team")
            dialog.choose_directory()
            self.assertEqual(dialog.selected_path, "/home/dev/adb-team")
        finally:
            dialog.deleteLater()
            app.processEvents()

    def test_admin_autostart_single_and_all_mapping(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        import team_admin

        app = QApplication.instance() or QApplication([])
        original_auto = team_admin.remote_autostart
        original_snapshot = team_admin.service_snapshot
        window = None
        try:
            profile = {"name": "server", "host": "127.0.0.1", "ssh_user": "u",
                       "ssh_port": 22, "api_port": 8000}
            actions = []
            team_admin.remote_autostart = (
                lambda cfg, action: actions.append(action) or {
                    "enabled": action == "enable",
                    "mode": "systemd" if action == "enable" else "disabled"})
            team_admin.service_snapshot = lambda p: {
                "state": "运行中", "detail": "ok", "pid": 1, "ports": 3,
                "free": 3, "used": 0, "log": "", "leases": [],
                "autostart": bool(actions and actions[-1] == "enable"),
                "autostart_mode": "systemd" if actions and actions[-1] == "enable" else "disabled",
                "autostart_detail": ""}
            enabled = team_admin.service_command(profile, "autostart-enable")
            disabled = team_admin.service_command(profile, "autostart-disable")
            self.assertEqual(actions, ["enable", "disable"])
            self.assertTrue(enabled["autostart"])
            self.assertFalse(disabled["autostart"])
            self.assertIn("开机自启动已开启", enabled["operation"])
            self.assertIn("开机自启动已关闭", disabled["operation"])

            window = team_admin.MainWindow(offline=True)
            window.cfg["servers"] = [profile, dict(profile, name="server2")]
            window.confirm = lambda title, text: True
            calls = []
            window.run_service_action = (
                lambda action, indexes, confirmed=False, package_path=None,
                target_directory=None, start_if_stopped=False:
                calls.append((action, list(indexes), confirmed)))
            window.autostart_action(1, True)
            window.autostart_action(0, False)
            window.autostart_all(True)
            window.autostart_all(False)
            self.assertEqual(calls, [
                ("autostart-enable", [1], False),
                ("autostart-disable", [0], False),
                ("autostart-enable", [0, 1], True),
                ("autostart-disable", [0, 1], True),
            ])
        finally:
            team_admin.remote_autostart = original_auto
            team_admin.service_snapshot = original_snapshot
            if window is not None:
                window.closing = True
                window.hide()
                window.deleteLater()
                app.processEvents()

    def test_remote_directory_loader_follows_symlink_dirs_and_falls_back(self):
        import errno
        import stat as stat_module
        from types import SimpleNamespace
        import team_admin

        home = "/home/dev"

        def attr(name, mode):
            return SimpleNamespace(filename=name, st_mode=mode)

        class FakeSftp:
            def normalize(self, path):
                return home
            def listdir_attr(self, path):
                if path == home + "/adb-team":
                    raise OSError(errno.ENOENT, "not found")
                if path == home:
                    return [
                        attr("real-dir", stat_module.S_IFDIR | 0o755),
                        attr("linked-dir", stat_module.S_IFLNK | 0o777),
                        attr(".hidden-dir", stat_module.S_IFDIR | 0o755),
                        attr("readme.txt", stat_module.S_IFREG | 0o644),
                        attr("linked-file", stat_module.S_IFLNK | 0o777),
                    ]
                if path == "/":
                    return [attr("home", stat_module.S_IFDIR | 0o755),
                            attr("opt", stat_module.S_IFDIR | 0o755)]
                raise OSError(errno.ENOENT, "not found")
            def stat(self, path):
                if path.endswith("linked-dir"):
                    return SimpleNamespace(st_mode=stat_module.S_IFDIR | 0o755)
                if path.endswith("linked-file"):
                    return SimpleNamespace(st_mode=stat_module.S_IFREG | 0o644)
                raise OSError(errno.ENOENT, "not found")
            def close(self):
                pass

        class FakeSSH:
            def open_sftp(self):
                return FakeSftp()
            def close(self):
                pass

        original_login = team_admin.login
        try:
            team_admin.login = lambda cfg: FakeSSH()
            result = team_admin.load_remote_directory({}, "~/adb-team")
            root = team_admin.load_remote_directory({}, "/")
        finally:
            team_admin.login = original_login
        self.assertEqual(result["path"], home)
        self.assertEqual(result["directories"], [".hidden-dir", "linked-dir", "real-dir"])
        self.assertEqual(result["files"], ["linked-file", "readme.txt"])
        self.assertIn("已显示上级目录", result["error"])
        self.assertEqual(root["directories"], ["home", "opt"])

    def test_admin_edit_preserves_other_service_states(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        import team_admin

        app = QApplication.instance() or QApplication([])
        original_dialog = team_admin.MainWindow.profile_dialog
        window = None
        try:
            window = team_admin.MainWindow(offline=True)
            window.cfg["servers"] = [
                {"name": "one", "host": "127.0.0.1", "ssh_user": "u1",
                 "ssh_port": 22, "api_port": 8000, "service_dir": "~/adb-team"},
                {"name": "two", "host": "127.0.0.2", "ssh_user": "u2",
                 "ssh_port": 22, "api_port": 8000, "service_dir": "~/adb-team"},
            ]
            window.service_states = {
                0: {"state": "运行中", "pid": 1, "ports": 3, "free": 2,
                    "used": 1, "detail": "ok", "leases": []},
                1: {"state": "运行中", "pid": 2, "ports": 3, "free": 3,
                    "used": 0, "detail": "ok", "leases": []},
            }
            window.refresh_profiles()
            renamed = dict(window.cfg["servers"][0], name="one-renamed")
            team_admin.MainWindow.profile_dialog = (
                lambda self, profile, title: dict(renamed))
            window.edit_profile(0)
            self.assertIn(0, window.service_states)
            self.assertIn(1, window.service_states)

            changed = dict(renamed, host="127.0.0.9")
            team_admin.MainWindow.profile_dialog = (
                lambda self, profile, title: dict(changed))
            window.edit_profile(0)
            self.assertNotIn(0, window.service_states)
            self.assertIn(1, window.service_states)
        finally:
            team_admin.MainWindow.profile_dialog = original_dialog
            if window is not None:
                window.closing = True
                window.hide()
                window.deleteLater()
                app.processEvents()

    def test_service_ui_bulk_completion(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        import team_admin

        app = QApplication.instance() or QApplication([])
        original_snapshot = team_admin.service_snapshot
        original_command = team_admin.service_command
        original_thread = team_admin.threading.Thread
        original_executor = team_admin.ThreadPoolExecutor
        original_confirm = team_admin.MainWindow.confirm
        original_save = team_admin.save_config
        queue_class = team_admin.Signals
        window = None
        try:
            class InlineThread:
                def __init__(self, target, daemon=False, **kwargs):
                    self.target = target

                def start(self):
                    self.target()

            class InlineExecutor:
                def __init__(self, max_workers):
                    pass

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    pass

                def submit(self, function, *args):
                    future = concurrent.futures.Future()
                    try:
                        future.set_result(function(*args))
                    except Exception as exc:
                        future.set_exception(exc)
                    return future

            team_admin.save_config = lambda *args, **kwargs: None
            team_admin.MainWindow.confirm = lambda self, title, text: True
            team_admin.service_snapshot = team_admin.test_service_snapshot
            team_admin.threading.Thread = InlineThread
            team_admin.ThreadPoolExecutor = InlineExecutor
            team_admin.service_command = (
                lambda profile, action: team_admin.test_service_snapshot(profile))
            class DirectSignals(queue_class):
                service_row = type("Emitter", (), {
                    "connect": lambda self, slot: setattr(self, "slot", slot),
                    "emit": lambda self, index, state: self.slot(index, state),
                })()
                service_done = type("Emitter", (), {
                    "connect": lambda self, slot: setattr(self, "slot", slot),
                    "emit": lambda self, value: self.slot(value),
                })()
            team_admin.Signals = DirectSignals
            window = team_admin.MainWindow(offline=True)
            window.cfg["servers"] = [
                {"name": "one", "host": "127.0.0.1", "ssh_user": "one",
                 "ssh_port": 22, "api_port": 8000,
                 "password": "p1", "service_dir": "~/adb-team"},
                {"name": "two", "host": "127.0.0.2", "ssh_user": "two",
                 "ssh_port": 22, "api_port": 8000,
                 "password": "p2", "service_dir": "~/adb-team"},
            ]
            window.refresh_profiles()
            window.service_all(True)
            app.processEvents()
            self.assertEqual(window.service_states[0]["state"], "运行中")
            self.assertEqual(window.service_states[1]["state"], "运行中")
            self.assertFalse(window.service_running)
            self.assertEqual(window.service_metrics["running"].text(), "2")
            auto_cell = window.service_table.cellWidget(0, 8)
            auto_button = auto_cell.findChild(team_admin.QPushButton)
            self.assertEqual(auto_button.text(), "开启自启")
            self.assertEqual(auto_button.width(), 100)
            self.assertTrue(auto_button.isEnabled())
            cell = window.service_table.cellWidget(0, 9)
            buttons = cell.findChildren(team_admin.QPushButton)
            self.assertEqual([item.text() for item in buttons], ["开启", "关闭", "更新"])
            self.assertFalse(buttons[0].isEnabled())
            self.assertTrue(buttons[1].isEnabled())
            self.assertTrue(buttons[2].isEnabled())
            self.assertEqual(window.service_table.toolTip(), "")
            self.assertIn("双击服务器 127.0.0.1 可查看最近服务日志",
                          window.service_table.item(0, 0).toolTip())
            self.assertEqual(buttons[0].width(), 64)
            self.assertEqual(window.service_table.columnWidth(9), 216)
            headers = [window.service_table.horizontalHeaderItem(i).text()
                       for i in range(window.service_table.columnCount())]
            self.assertEqual(headers, ["IP地址", "状态", "服务版本", "PID", "端口",
                                       "空闲", "使用中", "说明", "自启", "操作"])
            table_header = window.service_table.horizontalHeader()
            self.assertTrue(all(table_header.sectionResizeMode(i) ==
                                team_admin.QHeaderView.ResizeMode.Interactive
                                for i in range(window.service_table.columnCount())))
            self.assertIn("border-right:1px solid #e1e9f3", team_admin.STYLE)
            self.assertIn("gridline-color:transparent", team_admin.STYLE)
            self.assertIn("selection-background-color:#e8f2ff", team_admin.STYLE)
            self.assertIsInstance(window.service_table,
                                  team_admin.ServiceTableWidget)
            self.assertIsInstance(window.service_table.itemDelegate(),
                                  team_admin.ServiceItemDelegate)
            self.assertFalse(window.service_table.showGrid())
            self.assertEqual(window.service_table.columnCount(), 10)
            self.assertEqual(window.service_table.item(0, 2).text(),
                             "已装版本未上报 · 远端未知")
            self.assertIn("无法判断是否最新",
                          window.service_table.item(0, 2).toolTip())
            table_header.resizeSection(0, 210)
            self.assertEqual(window.service_table.columnWidth(0), 210)
            header_buttons = (window.service_refresh, window.service_package_update,
                              window.service_stop, window.service_toggle,
                              window.autostart_on, window.autostart_off,
                              window.update_button)
            self.assertTrue(all(button.size().width() == 90 and
                                button.size().height() == 34
                                for button in header_buttons))
        finally:
            if window is not None:
                window.closing = True
                window.hide()
                window.deleteLater()
                app.processEvents()
            team_admin.service_snapshot = original_snapshot
            team_admin.threading.Thread = original_thread
            team_admin.ThreadPoolExecutor = original_executor
            team_admin.service_command = original_command
            team_admin.Signals = queue_class
            team_admin.MainWindow.confirm = original_confirm
            team_admin.save_config = original_save


class Integration(unittest.TestCase):
    def setUp(self):
        self.ports = new_ports(10)
        self.server = TeamServer(0, self.ports)
        self.addCleanup(self.server.server_close)
        background(self.server.serve_forever, .05)
        self.addCleanup(self.server.shutdown)
        self.fixture = SSHFixture(self.server.server_address)
        self.addCleanup(self.fixture.close)

    def link(self, name, echo=True):
        cfg = self.fixture.config(name)
        ssh = login(cfg)
        self.addCleanup(ssh.close)
        link = Link(ssh, cfg)
        if echo:
            local = Echo(name)
            self.addCleanup(local.sock.close)
            link.adb_port = local.port
        return link

    def start(self, link, port=None, **kwargs):
        stop = threading.Event()
        grant = link.attach(link.cfg["username"], port, **kwargs)
        def loop():
            while not stop.wait(.01):
                try:
                    link.tick(link.cfg["username"], lambda _: None)
                except (RequestError, OSError, EOFError):
                    break
        thread = background(loop)
        def end():
            stop.set()
            thread.join(timeout=3)
            link.release()
        self.addCleanup(end)
        return grant

    def test_concurrent_takeover(self):
        self.assertEqual(len(DEFAULT_PORTS), 10)
        self.assertNotIn(5037, DEFAULT_PORTS)
        links = [self.link("同事%s" % i) for i in range(10)]
        with concurrent.futures.ThreadPoolExecutor(10) as executor:
            grants = list(executor.map(self.start, links))
        self.assertEqual({g["port"] for g in grants}, set(self.ports))
        extra = self.link("新同事")
        status = extra.status()
        self.assertEqual(status["pool"]["free"], 0)
        self.assertNotIn(grants[0]["resume"], json.dumps(status))
        with self.assertRaises(RequestError):
            extra.attach("new")
        streams = []
        for grant in grants:
            conn = socket.create_connection((LOOPBACK, grant["port"]), 6)
            self.addCleanup(conn.close)
            streams.append(conn)
        def echo(i):
            message = os.urandom(16384 + i)
            streams[i].sendall(message)
            self.assertEqual(message, exact(streams[i], len(message)))
        with concurrent.futures.ThreadPoolExecutor(10) as executor:
            list(executor.map(echo, range(10)))
        old = grants[0]
        port = old["port"]
        with self.assertRaises(RequestError):
            extra.attach("new", port)
        self.start(extra, port, expected=old["lease_id"])
        wait_until(lambda: not links[0].control)
        try:
            self.assertEqual(streams[0].recv(1), b"")
        except ConnectionResetError:
            pass
        for i in range(1, 10):
            echo(i)
        with socket.create_connection((LOOPBACK, port), 5) as conn:
            conn.sendall(b"new")
            self.assertEqual(exact(conn, 3), b"new")
        with self.assertRaises(RequestError):
            links[0].attach("", port, resume=old["resume"])
        with self.assertRaises(RequestError):
            links[0].attach("", port, expected=old["lease_id"])
        self.assertEqual(len(extra.status()["leases"]), len(self.ports))

    def test_auth_resume_release(self):
        cfg = self.fixture.config("A")
        with self.assertRaises(NewHost):
            login(dict(cfg, fingerprint=""))
        with self.assertRaises(HostKeyChanged):
            login(dict(cfg, fingerprint="wrong"))
        link = self.link("A")
        port = self.ports[0]
        grant = link.attach("dev", port)
        link.clear()
        wait_until(lambda: not self.server.pool.owners)
        link.attach("dev", port, resume=grant["resume"])
        link.release()
        status = link.status()
        self.assertEqual(status["pool"]["free"], status["pool"]["total"])
        with self.assertRaises(RequestError):
            link.attach("dev", port, resume=grant["resume"])

    def test_worker_restore_survives_local_service_restart(self):
        """A real service restart loses the in-memory token but the original port is reusable."""
        import team_client

        cfg = self.fixture.config("恢复测试")
        link = self.link("恢复测试")
        port = self.ports[0]
        grant = link.attach("device-serial", port)
        link.clear()
        old_address = self.server.server_address
        self.server.shutdown()
        self.server.server_close()
        replacement = TeamServer(old_address[1], self.ports)
        self.addCleanup(replacement.server_close)
        background(replacement.serve_forever, .05)
        self.addCleanup(replacement.shutdown)
        self.server = replacement
        new_link = self.link("恢复测试")
        worker = team_client.Worker(
            dict(cfg, session_endpoint="restart:22"), None,
            resume={"port": grant["port"], "resume": grant["resume"],
                    "serial": "device-serial"})
        restored, previous_port = worker._restore(new_link)
        self.assertEqual(previous_port, port)
        self.assertEqual(restored["port"], port)
        self.assertNotEqual(restored["resume"], grant["resume"])
        self.assertEqual(set(replacement.pool.owners), {port})
        self.assertEqual(len(replacement.pool.owners), 1)
        new_link.release()

    def test_external_and_timeout(self):
        external = bind_port(0)
        self.addCleanup(external.close)
        p = external.getsockname()[1]
        server = TeamServer(0, [p])
        self.addCleanup(server.server_close)
        self.assertEqual(server.pool.status()["pool"]["occupied_by_other"], [p])
        external.close()
        server.pool.retry_busy_ports()
        self.assertEqual(server.pool.status()["pool"]["free"], 1)
        link = self.link("A")
        self.server.pool.timeout = .4
        link.attach("test", self.ports[1])
        wait_until(lambda: not self.server.pool.owners)
        status = link.status()
        self.assertEqual(status["pool"]["free"], status["pool"]["total"])

    def test_dynamic_capacity(self):
        first = bind_port(0)
        managed = [first.getsockname()[1]]
        first.close()
        for _ in range(9):
            sock = bind_port(0)
            managed.append(sock.getsockname()[1])
            sock.close()
        pool = PortPool(managed, initial=3, threshold=70, step=50, scale_down_after=0)
        pool.retry_busy_ports()
        self.addCleanup(pool.close)
        self.assertEqual(pool.capacity, 3)
        self.assertEqual(len(pool.status()["pool"]["ports"]), 3)
        pool.scale_up()
        self.assertEqual(pool.capacity, 5)
        pool.scale_up()
        self.assertEqual(pool.capacity, 7)
        pool.scale_up()
        self.assertEqual(pool.capacity, 10)
        self.assertFalse(pool.scale_up())


        class Owner:
            port = managed[0]
            name = "dynamic"
            streams = set()
            control = None
            lease = None
            def view(self):
                return {"port": self.port, "username": self.name}
            def send(self, message):
                pass
        owner = Owner()
        pool.owners[managed[0]] = owner
        pool.scale_down()
        self.assertIn(managed[0], pool.active_ports())
        self.assertGreaterEqual(pool.capacity, 3)

    @unittest.skipUnless(os.getenv("TEAM_TEST_ADB") and shutil.which("adb"), "设置 TEAM_TEST_ADB=1 使用本机 ADB")
    def test_real_adb(self):
        serials, _ = devices()
        link = self.link("real", echo=False)
        grant = self.start(link)
        args = ["adb", "-H", LOOPBACK, "-P", str(grant["port"]), "devices"]
        out = subprocess.check_output(args, timeout=15).decode("utf8")
        self.assertIn("List of devices attached", out)
        for serial in filter(None, serials.split(", ")):
            self.assertIn(serial, out)


from test_features import AutoUpdateTests, ReconnectTests
from test_lightweight import LightweightOptimizationTests, PackagedAssetTests, VerificationSummaryCacheTests
from test_theme import ThemeAccessibilityTests


if __name__ == "__main__":
    logging.getLogger("paramiko").setLevel(logging.CRITICAL)
    unittest.main(verbosity=2)

