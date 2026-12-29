"""Regression coverage for the evidence-backed v1.1.38 resource optimizations."""
from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path
import queue
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock


ROOT = Path(__file__).resolve().parent


def _free_ports(count):
    sockets = []
    ports = []
    try:
        for _ in range(count):
            sock = socket.socket()
            sock.bind(("127.0.0.1", 0))
            ports.append(sock.getsockname()[1])
            sockets.append(sock)
    finally:
        for sock in sockets:
            sock.close()
    return ports


class _Signals:
    def __init__(self):
        self.statuses = []
        self.notes = []
        self.status = SimpleNamespace(emit=lambda endpoint, data: self.statuses.append(data))
        self.note = SimpleNamespace(emit=lambda endpoint, text, error: self.notes.append((text, error)))
        self.lease = SimpleNamespace(emit=lambda *unused: None)
        self.devices = SimpleNamespace(emit=lambda *unused: None)


class _Link:
    def __init__(self, control=None):
        if control is not None:
            self.control = control
        self.ticks = 0
        self.statuses = 0
        self.releases = 0

    def status(self):
        self.statuses += 1
        return {"protocol": 3}

    def tick(self, serial, report):
        self.ticks += 1

    def release(self):
        self.releases += 1


class _ScriptedQueue:
    def __init__(self, clock, worker, stop_after):
        self.clock = clock
        self.worker = worker
        self.stop_after = stop_after
        self.timeouts = []
        self.values = queue.Queue()

    def put(self, item):
        self.values.put(item)

    def get(self, timeout=None):
        self.timeouts.append(timeout)
        self.clock[0] += timeout
        if len(self.timeouts) >= self.stop_after:
            self.worker.stop.set()
            return self.values.get_nowait()
        raise queue.Empty


class LightweightOptimizationTests(unittest.TestCase):
    def _simulated_cycle(self, link, polls):
        import team_client as tc

        clock = [100.0]
        signals = _Signals()
        worker = tc.Worker({"session_endpoint": "simulated:22"}, signals)
        commands = _ScriptedQueue(clock, worker, polls)
        worker.commands = commands
        with mock.patch.object(tc.time, "monotonic", lambda: clock[0]):
            worker.cycle(link)
        return worker, signals, commands, clock[0]

    def test_worker_without_control_blocks_until_status_or_command(self):
        link = _Link()
        worker, signals, commands, finished = self._simulated_cycle(link, 4)
        self.assertEqual(commands.timeouts, [3.0, 3.0, 3.0, 3.0])
        self.assertEqual(finished, 112.0)
        self.assertEqual(link.ticks, 0)
        self.assertEqual(link.statuses, 3)
        self.assertEqual(len(signals.statuses), 3)

    def test_worker_with_live_control_keeps_nonblocking_tick_cadence(self):
        link = _Link(object())
        worker, signals, commands, finished = self._simulated_cycle(link, 13)
        self.assertEqual(commands.timeouts, [0.25] * 13)
        self.assertEqual(finished, 103.25)
        self.assertEqual(link.ticks, 13)
        self.assertEqual(link.statuses, 1)
        self.assertEqual(len(signals.statuses), 1)

    def test_worker_command_and_cancel_wake_blocked_queue_immediately(self):
        import team_client as tc

        signals = _Signals()
        worker = tc.Worker({"session_endpoint": "simulated:22"}, signals)

        def note(endpoint, text, error):
            signals.notes.append((text, error))
            if "已断开转发" in text:
                worker.stop.set()

        signals.note = SimpleNamespace(emit=note)
        link = _Link()
        thread = threading.Thread(target=worker.cycle, args=(link,))
        thread.start()
        time.sleep(0.08)
        started = time.monotonic()
        worker.commands.put(("release", None, ""))
        thread.join(1)
        self.assertFalse(thread.is_alive())
        self.assertLess(time.monotonic() - started, 0.4)
        self.assertEqual(link.releases, 1)
        self.assertTrue(any("已断开转发" in text for text, unused in signals.notes))

        signals = _Signals()
        worker = tc.Worker({"session_endpoint": "simulated:22"}, signals)
        link = _Link()
        thread = threading.Thread(target=worker.cycle, args=(link,))
        thread.start()
        time.sleep(0.08)
        started = time.monotonic()
        worker.stop.set()
        thread.join(1)
        self.assertFalse(thread.is_alive())
        self.assertLess(time.monotonic() - started, 0.4)
        self.assertEqual(link.ticks, 0)

    def test_port_pool_idle_has_no_timed_sweeps_and_wakes_on_scale_and_close(self):
        import team_server

        ports = _free_ports(3)
        pool = team_server.PortPool(ports, initial=3, scale_down_after=300)
        swaths = []

        def counted_sweep():
            swaths.append(time.monotonic())
            return original_sweep()

        original_sweep = pool.sweep
        pool.sweep = counted_sweep
        pool.start()
        try:
            time.sleep(0.65)
            self.assertEqual(len(swaths), 0)
            started = time.monotonic()
            pool.close()
            self.assertLess(time.monotonic() - started, 0.5)
            self.assertEqual(len(swaths), 1)  # only the final sweep after wake-on-stop
            self.assertTrue(pool.thread is not None and not pool.thread.is_alive())
        finally:
            if pool.thread is not None and pool.thread.is_alive():
                pool.close()

    def test_port_pool_deadlines_match_waiting_owner_and_scale_down_boundaries(self):
        import team_server

        ports = _free_ports(5)
        pool = team_server.PortPool(ports, initial=3, timeout=25, scale_down_after=300)
        self.addCleanup(pool.close)
        class Owner:
            port = None
            name = "timed"
            hostname = "h"
            lease_id = "l"
            resume = "r"
            seen = 100.0
            streams = set()
            control = None

            def send(self, unused):
                pass

        owner = Owner()
        pool.owners[ports[0]] = owner
        owner.port = ports[0]
        with mock.patch.object(team_server.time, "monotonic", lambda: 124.9):
            self.assertIn(owner, pool.owners.values())
            self.assertGreater(pool._next_deadline_locked(), 124.9)
            pool.sweep()
            self.assertIn(owner, pool.owners.values())
        with mock.patch.object(team_server.time, "monotonic", lambda: 125.1):
            pool.sweep()
            self.assertNotIn(owner, pool.owners.values())

        closed = []

        class Stream:
            ticket = "one"
            deadline = 112.0
            owner = None

            def close(self):
                closed.append(True)

        stream = Stream()
        stream.owner = owner
        owner.streams.add(stream)
        pool.waiting[stream.ticket] = stream
        with mock.patch.object(team_server.time, "monotonic", lambda: 111.999):
            pool.sweep()
            self.assertIn("one", pool.waiting)
        with mock.patch.object(team_server.time, "monotonic", lambda: 112.0):
            pool.sweep()
            self.assertNotIn("one", pool.waiting)
            self.assertNotIn(stream, owner.streams)
            self.assertEqual(closed, [True])

        class FakeListener:
            def close(self):
                pass

        # Avoid coupling this pure clock-boundary check to host port availability.
        pool.capacity = 5
        pool.listeners = {port: FakeListener() for port in pool.ports}
        pool.idle_since = 100.0
        with mock.patch.object(team_server.time, "monotonic", lambda: 399.9):
            self.assertEqual(pool._next_deadline_locked(), 400.0)
            pool.sweep()
            self.assertEqual(pool.capacity, 5)
        with mock.patch.object(team_server.time, "monotonic", lambda: 400.1):
            pool.sweep()
            self.assertLess(pool.capacity, 5)
            self.assertGreaterEqual(pool.capacity, pool.minimum)

    def test_port_pool_scale_up_wakes_sleeping_server_without_polling(self):
        import team_server

        class FakeListener:
            def __init__(self, port):
                self.port = port
                self.socket = socket.socket()
                self.closed = False

            def fileno(self):
                return self.socket.fileno()

            def close(self):
                self.socket.close()
                self.closed = True

        # This test owns the wake/scale contract, not the host ephemeral port
        # lifecycle. A deterministic bind double prevents unrelated processes
        # from turning an expected occupied slot into a flaky failure.
        pool = team_server.PortPool([51001, 51002, 51003, 51004, 51005],
                                    initial=2, scale_down_after=0)
        swept = threading.Event()
        original = pool.sweep

        def notify():
            result = original()
            swept.set()
            return result

        pool.sweep = notify
        with mock.patch.object(team_server, "bind_port",
                               side_effect=lambda port: FakeListener(port)):
            pool.start()
            try:
                self.assertFalse(swept.wait(0.25))
                self.assertTrue(pool.scale_up())
                self.assertTrue(swept.wait(0.5))
                self.assertEqual(pool.capacity, 3)
                self.assertEqual(set(pool.listeners), set(pool.active_ports()))
                self.assertTrue(all(listener.closed is False
                                    for listener in pool.listeners.values()))
            finally:
                pool.close()

    def test_port_pool_marks_busy_scale_up_slot_occupied_and_retries_it(self):
        import team_server

        class FakeListener:
            def __init__(self, port):
                self.port = port
                self.socket = socket.socket()

            def fileno(self):
                return self.socket.fileno()

            def close(self):
                self.socket.close()

        ports = [52001, 52002, 52003, 52004, 52005]
        busy = {ports[2]}
        attempts = []

        def bind(port):
            attempts.append(port)
            if port in busy:
                raise OSError("address already in use")
            return FakeListener(port)

        pool = team_server.PortPool(ports, initial=2, scale_down_after=0)
        with mock.patch.object(team_server, "bind_port", side_effect=bind):
            try:
                pool.start()
                self.assertEqual(set(pool.listeners), set(ports[:2]))
                self.assertTrue(pool.scale_up())
                self.assertEqual(pool.capacity, 3)
                self.assertEqual(set(pool.listeners), set(ports[:2]))
                status = pool.status()["pool"]
                self.assertEqual(status["occupied_by_other"], [ports[2]])
                self.assertEqual(status["free"], 2)
                busy.clear()
                pool.retry_busy_ports()
                self.assertEqual(set(pool.listeners), set(ports[:3]))
                self.assertEqual(pool.status()["pool"]["occupied_by_other"], [])
            finally:
                pool.close()


class VerificationSummaryCacheTests(unittest.TestCase):
    def _fixture(self, gitee=None, github=None):
        import test_team
        import team_server_update as tsu

        payloads = {}
        records = {}
        for source, spec in (("gitee", gitee), ("github", github)):
            if spec is None:
                continue
            archive = test_team.server_package_bytes(
                spec.get("package_version", spec.get("version", "1.1.38")),
                server_code=spec.get("server_code", "verified-good"))
            digest = hashlib.sha256(archive).hexdigest()
            records[source] = {"archive": archive, "digest": digest, "size": len(archive)}
            if source == "gitee":
                manifest = {"version": spec.get("version", "1.1.38"), "assets": {},
                            "server_package": {"url": tsu.GITEE_SERVER_URL,
                                                "sha256": digest, "size": len(archive)}}
                payloads[tsu.GITEE_MANIFEST_URL] = json.dumps(manifest).encode("utf-8")
                payloads[tsu.GITEE_SERVER_URL] = archive
            else:
                version = spec.get("version", "1.1.38")
                asset_url = ("https://github.com/%s/releases/download/v%s/%s" %
                             (tsu.REPOSITORY, version, tsu.SERVER_PACKAGE_NAME))
                api = {"tag_name": "v" + version, "assets": [{
                    "name": tsu.SERVER_PACKAGE_NAME, "browser_download_url": asset_url,
                    "size": len(archive), "digest": "sha256:" + digest}]}
                payloads[tsu.GITHUB_LATEST_RELEASE_URL] = json.dumps(api).encode("utf-8")
                payloads[asset_url] = archive
        calls = []
        lock = threading.Lock()

        def opener(request, timeout=0):
            url = request.full_url
            with lock:
                calls.append((url, dict(request.header_items())))
            failures = set((gitee or {}).get("fail", ())) if url == tsu.GITEE_MANIFEST_URL else set()
            if url == tsu.GITEE_MANIFEST_URL and (gitee is None or "manifest" in failures):
                raise OSError("gitee manifest unavailable")
            if url == tsu.GITHUB_LATEST_RELEASE_URL and github is None:
                raise OSError("github unavailable")
            if url == tsu.GITHUB_MANIFEST_URL and github is None:
                raise OSError("github manifest unavailable")
            return test_team.MemoryResponse(payloads[url])

        return opener, calls, records

    @staticmethod
    def _packages(calls, tsu):
        return [url for url, unused in calls if url == tsu.GITEE_SERVER_URL or
                (url.startswith("https://github.com/%s/releases/download/" % tsu.REPOSITORY)
                 and url.endswith("/" + tsu.SERVER_PACKAGE_NAME))]

    def test_verified_summaries_are_reused_forced_and_invalidated_by_changes(self):
        import team_server_update as tsu

        cache = tsu.VerifiedPackageCache(max_entries=8)
        opener, calls, records = self._fixture({"version": "1.1.38"}, {"version": "1.1.38"})
        first = tsu.resolve_server_status(opener=opener, verification_cache=cache)
        self.assertEqual((first.version, first.source), ("1.1.38", "gitee"))
        self.assertEqual(len(self._packages(calls, tsu)), 2)

        before = len(calls)
        second = tsu.resolve_server_status(opener=opener, verification_cache=cache)
        self.assertEqual(second.version, "1.1.38")
        self.assertEqual(len(self._packages(calls[before:], tsu)), 0)
        self.assertEqual([url for url, unused in calls[before:]],
                         [tsu.GITEE_MANIFEST_URL, tsu.GITHUB_LATEST_RELEASE_URL])

        before = len(calls)
        forced = tsu.resolve_server_status(opener=opener, verification_cache=cache,
                                            force_verification=True)
        self.assertEqual(forced.version, "1.1.38")
        self.assertEqual(len(self._packages(calls[before:], tsu)), 2)

        # Same version, different bytes/digest must never reuse the old summary.
        changed, calls_changed, changed_records = self._fixture(
            {"version": "1.1.38", "server_code": "changed-good"}, {"version": "1.1.38"})
        self.assertNotEqual(changed_records["gitee"]["digest"], records["gitee"]["digest"])
        result = tsu.resolve_server_status(opener=changed, verification_cache=cache)
        self.assertEqual(result.version, "1.1.38")
        self.assertEqual(self._packages(calls_changed, tsu), [tsu.GITEE_SERVER_URL])

        # A new version requires fresh verification even if another source was already known.
        newer, calls_newer, unused = self._fixture(
            {"version": "1.1.39"}, {"version": "1.1.39"})
        result = tsu.resolve_server_status(opener=newer, verification_cache=cache)
        self.assertEqual((result.version, result.source), ("1.1.39", "gitee"))
        self.assertEqual(len(self._packages(calls_newer, tsu)), 2)

        # Source is part of the key: an identical Gitee verification cannot stand in for GitHub.
        source_cache = tsu.VerifiedPackageCache()
        only_gitee, unused_calls, unused_records = self._fixture({"version": "1.1.38"}, None)
        tsu.resolve_server_status(opener=only_gitee, verification_cache=source_cache)
        both, calls_both, unused_records = self._fixture(
            {"version": "1.1.38"}, {"version": "1.1.38", "server_code": "verified-good"})
        tsu.resolve_server_status(opener=both, verification_cache=source_cache)
        self.assertEqual(len(self._packages(calls_both, tsu)), 1)
        self.assertTrue(self._packages(calls_both, tsu)[0].startswith("https://github.com/"))

    def test_metadata_failure_never_serves_cached_latest_and_tokens_are_not_cached(self):
        import team_server_update as tsu

        cache = tsu.VerifiedPackageCache()
        fixture, calls, unused = self._fixture({"version": "1.1.38"}, {"version": "1.1.38"})
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "do-not-store-this-secret"}, clear=False):
            first = tsu.resolve_server_status(opener=fixture, verification_cache=cache)
        self.assertEqual(first.version, "1.1.38")
        self.assertNotIn("do-not-store-this-secret", repr(cache))
        api_headers = [headers for url, headers in calls if url == tsu.GITHUB_LATEST_RELEASE_URL]
        self.assertTrue(api_headers and any("do-not-store-this-secret" in value
                                            for value in api_headers[0].values()))
        before = len(calls)
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "rotated-secret-value"}, clear=False):
            second = tsu.resolve_server_status(opener=fixture, verification_cache=cache)
        self.assertEqual(second.version, "1.1.38")
        self.assertEqual(len(self._packages(calls[before:], tsu)), 0)
        rotated = [headers for url, headers in calls[before:]
                   if url == tsu.GITHUB_LATEST_RELEASE_URL]
        self.assertTrue(any("rotated-secret-value" in value for value in rotated[0].values()))
        self.assertNotIn("rotated-secret-value", repr(cache))

        # Both metadata sources fail: a previously verified summary must not keep 'latest' visible.
        failed, unused_calls, unused_records = self._fixture(
            {"version": "1.1.38", "fail": ("manifest",)}, None)
        result = tsu.resolve_server_status(opener=failed, verification_cache=cache)
        self.assertFalse(result.available)
        self.assertEqual(result.version, "")
        self.assertIn("Gitee", result.error)

    def test_remote_status_cache_forwards_force_to_package_verification(self):
        import team_server_update as tsu

        opener, calls, unused = self._fixture({"version": "1.1.38"}, {"version": "1.1.38"})
        now = [0.0]
        manager = tsu.RemoteServerStatusCache(opener=opener, ttl=300, clock=lambda: now[0])
        self.assertTrue(manager.refresh_async())
        from test_team import wait_until
        wait_until(lambda: not manager.refreshing)
        self.assertEqual(len(self._packages(calls, tsu)), 2)
        now[0] = 301.0
        self.assertTrue(manager.refresh_async())
        wait_until(lambda: not manager.refreshing)
        self.assertEqual(len(self._packages(calls, tsu)), 2)  # summary hit
        self.assertTrue(manager.refresh_async(force=True))
        wait_until(lambda: not manager.refreshing)
        self.assertEqual(len(self._packages(calls, tsu)), 4)  # force re-downloads and verifies
        for unused_url in self._packages(calls, tsu):
            self.assertNotIn("token", unused_url.lower())

    def test_verified_summary_cache_is_bounded_and_immutable(self):
        import team_server_update as tsu

        cache = tsu.VerifiedPackageCache(max_entries=2)
        releases = [tsu.ServerRelease("1.1.%s" % version, "gitee", tsu.GITEE_SERVER_URL,
                                      hashlib.sha256(str(version).encode()).hexdigest(), 100)
                    for version in (38, 39, 40)]
        for release in releases:
            cache.store(release)
        self.assertEqual(len(cache), 2)
        self.assertIsNone(cache.lookup(releases[0]))
        summary = cache.lookup(releases[1])
        self.assertEqual((summary.version, summary.sha256, summary.size),
                         ("1.1.39", releases[1].sha256, 100))
        with self.assertRaises(Exception):
            summary.version = "tampered"


class PackagedAssetTests(unittest.TestCase):
    def test_independent_specs_exclude_only_unused_pdf_bindings_and_keep_opengl(self):
        for name in ("AdbForwardTeam.spec", "AdbForwardAdmin.spec"):
            text = (ROOT / name).read_text(encoding="utf-8")
            self.assertIn("excludes=['PyQt6.QtPdf', 'PyQt6.QtPdfWidgets']", text)
            self.assertNotIn("opengl32sw", text)
            self.assertNotIn("excludes=['QtGui'", text)
        for name in ("team_client.py", "team_admin.py", "team_update.py"):
            tree = ast.parse((ROOT / name).read_text(encoding="utf-8"))
            imports = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imports.extend(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom):
                    imports.extend(alias.name for alias in node.names)
            self.assertFalse(any(item.startswith("QtPdf") for item in imports))

    def _assert_trimmed(self, exe):
        from PyInstaller.archive.readers import CArchiveReader

        reader = CArchiveReader(str(exe))
        normalized = {name.replace("\\", "/").lower() for name in reader.toc}
        self.assertFalse(any("qt6pdf" in name or "pyqt6.qpdf" in name for name in normalized))
        self.assertFalse(any(name.endswith("/qpdf.dll") for name in normalized))
        self.assertFalse(any(name.endswith("/pyqt6.qpdf.pyc") for name in normalized))
        for required in ("qt6core.dll", "qt6gui.dll", "qt6widgets.dll", "opengl32sw.dll"):
            self.assertTrue(any(name.endswith(required) for name in normalized), required)
        pyz_name = next(name for name, record in reader.toc.items() if record[4] == "z")
        modules = {name.lower() for name in reader.open_embedded_archive(pyz_name).toc}
        self.assertNotIn("pyqt6.qpdf", modules)
        self.assertNotIn("pyqt6.qpdfwidgets", modules)

    def test_built_executables_prune_pdf_and_survive_clean_environment_self_test(self):
        for stem in ("AdbForwardTeam", "AdbForwardAdmin"):
            exe = ROOT / "dist" / (stem + ".exe")
            if not exe.is_file():
                self.skipTest("dist executables have not been built yet")
        for stem in ("AdbForwardTeam", "AdbForwardAdmin"):
            exe = ROOT / "dist" / (stem + ".exe")
            with self.subTest(exe=stem):
                self._assert_trimmed(exe)
                with tempfile.TemporaryDirectory(prefix="adbtool-clean-") as folder:
                    home = Path(folder) / "home"
                    temp = Path(folder) / "temp"
                    for directory in (home, temp, home / "AppData" / "Local",
                                      home / "AppData" / "Roaming", home / ".adb-team"):
                        directory.mkdir(parents=True, exist_ok=True)
                    env = os.environ.copy()
                    env.update({"USERPROFILE": str(home), "HOME": str(home), "TMP": str(temp),
                                "TEMP": str(temp), "APPDATA": str(home / "AppData" / "Roaming"),
                                "LOCALAPPDATA": str(home / "AppData" / "Local"),
                                "QT_QPA_PLATFORM": "offscreen", "PYTHONNOUSERSITE": "1",
                                "_MEIPASS": "C:\\nonexistent-old-runtime",
                                "PYTHONHOME": "C:\\nonexistent-old-runtime",
                                "PYTHONPATH": "C:\\nonexistent-old-runtime"})
                    completed = subprocess.run([str(exe), "--self-test"], cwd=folder,
                                               env=env, capture_output=True, timeout=60)
                    self.assertEqual(completed.returncode, 0,
                                     completed.stdout[-1000:] + completed.stderr[-1000:])
                    leftovers = [item.name for item in temp.iterdir()]
                    self.assertEqual(leftovers, [])
