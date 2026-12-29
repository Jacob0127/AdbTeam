"""Deterministic tests for daily updates and the single-QTimer reconnect scheduler."""
import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtWidgets import QApplication

from team_auto_update import (
    AutoUpdateStateStore, DailyUpdateScheduler, DailyUpdateState, automatic_check_due,
    next_automatic_wake, normalize_countdown, wake_delay_milliseconds,
)
from team_config import admin_settings, normalize_config, validate_update_countdown
from team_link import RequestError
from team_reconnect import ReconnectPolicy, ReconnectScheduler
from team_update import UpdateCoordinator, UpdateDialog


CHINA = timezone(timedelta(hours=8))


class FakeSignal:
    def __init__(self):
        self.callbacks = []

    def connect(self, callback):
        self.callbacks.append(callback)

    def emit(self, *args):
        for callback in list(self.callbacks):
            callback(*args)


class FakeTimer:
    def __init__(self, parent=None):
        self.parent = parent
        self.timeout = FakeSignal()
        self.active = False
        self.single_shot = False
        self.interval = 0
        self.starts = []
        self.stops = 0

    def setSingleShot(self, value):
        self.single_shot = bool(value)

    def start(self, milliseconds):
        self.active = True
        self.interval = int(milliseconds)
        self.starts.append(self.interval)

    def stop(self):
        self.active = False
        self.stops += 1

    def isActive(self):
        return self.active

    def fire(self):
        if self.active:
            self.active = False
            self.timeout.emit()


class ManualClock:
    def __init__(self, value=0.0):
        self.value = value

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


class UpdateSignals(QObject):
    available = pyqtSignal(dict)
    up_to_date = pyqtSignal(str)
    failed = pyqtSignal(str)
    progress = pyqtSignal(int)
    downloaded = pyqtSignal(str)


class FakeChecker(QObject):
    def __init__(self, app, version, parent=None):
        super().__init__(parent)
        self.app = app
        self.version = version
        self.signals = UpdateSignals(self)
        self.checks = 0
        self.downloads = []

    def check(self):
        self.checks += 1

    def download(self, release):
        self.downloads.append(release)


class FakeDialog(QObject):
    installRequested = pyqtSignal(str)
    deferRequested = pyqtSignal(dict)
    downloadFailed = pyqtSignal(str)
    downloadStarted = pyqtSignal()

    def __init__(self, checker, release, parent=None, countdown=None):
        super().__init__(parent)
        self.release = release
        self.countdown = countdown
        self.downloading = False
        self.shows = 0
        self.restarts = []
        self.aborts = 0

    def show(self):
        self.shows += 1

    def raise_(self):
        pass

    def activateWindow(self):
        pass

    def hide(self):
        pass

    def abort(self):
        self.aborts += 1

    def deleteLater(self):
        pass

    def restart_countdown(self, countdown):
        self.restarts.append(countdown)

    def start_download(self):
        self.downloading = True
        self.downloadStarted.emit()

    def fail_download(self, message):
        self.downloading = False
        self.downloadFailed.emit(message)

    def install(self, path):
        self.installRequested.emit(path)

    def defer(self):
        self.deferRequested.emit(dict(self.release))


class AutoUpdateTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "state.json"
        self.monotonic = ManualClock(1000.0)

    def local(self, day=1, hour=0, minute=0, second=0):
        return datetime(2026, 1, day, hour, minute, second, tzinfo=CHINA)

    def scheduler(self, clock):
        timer = FakeTimer()
        scheduler = DailyUpdateScheduler(
            self.app, self.path, clock=lambda: clock.value,
            timer_factory=lambda parent: timer)
        return scheduler, timer

    def coordinator(self, clock, installer=None, background=None):
        holders = {}
        def make_dialog(checker, release, parent=None, countdown=None):
            dialog = FakeDialog(checker, release, parent, countdown)
            holders["dialog"] = dialog
            return dialog
        coordinator = UpdateCoordinator(
            "team", "1.1.37", self.path, parent=self.app,
            countdown=60, offline=False, checker_factory=FakeChecker,
            dialog_factory=make_dialog, installer=installer or (lambda *a: None),
            background_provider=background or (lambda: False),
            scheduler_kwargs={"clock": lambda: clock.value,
                              "timer_factory": lambda parent: FakeTimer()})
        return coordinator, holders

    def test_window_boundaries_and_single_daily_wake(self):
        empty = AutoUpdateStateStore(self.path).state
        self.assertFalse(automatic_check_due(self.local(hour=1, minute=59, second=59), empty))
        self.assertTrue(automatic_check_due(self.local(hour=2), empty))
        self.assertTrue(automatic_check_due(self.local(hour=3, minute=59, second=59), empty))
        self.assertFalse(automatic_check_due(self.local(hour=4), empty))
        self.assertEqual(next_automatic_wake(self.local(hour=1, minute=59, second=59), empty),
                         self.local(hour=2))
        self.assertEqual(next_automatic_wake(self.local(hour=4), empty),
                         self.local(day=2, hour=2))
        corrupt_dates = DailyUpdateState("2100-01-01", "2100-01-01", "checking")
        self.assertTrue(automatic_check_due(self.local(hour=2), corrupt_dates))
        self.assertEqual(next_automatic_wake(self.local(hour=2), corrupt_dates),
                         self.local(hour=2))

    def test_startup_catchup_is_one_check_and_next_wake_is_next_day(self):
        clock = ManualClock(self.local(hour=2, minute=30))
        scheduler, timer = self.scheduler(clock)
        due = []
        scheduler.due.connect(lambda: due.append(clock.value))
        scheduler.start()
        scheduler.handle_timer()  # Same timestamp: must not poll or check again.
        self.assertEqual(len(due), 1)
        self.assertEqual(scheduler.store.state.checked_date, "2026-01-01")
        self.assertEqual(timer.interval, int((self.local(day=2, hour=2) - clock.value).total_seconds() * 1000))
        self.assertEqual(len(timer.starts), 2)  # initial wake + next scheduled wake
        clock.value = self.local(day=1, hour=4)
        scheduler.handle_timer()
        self.assertEqual(len(due), 1)
        self.assertEqual(timer.interval, int((self.local(day=2, hour=2) - clock.value).total_seconds() * 1000))

    def test_missed_window_not_caught_but_sleep_resume_inside_window_is(self):
        clock = ManualClock(self.local(day=1, hour=1))
        scheduler, timer = self.scheduler(clock)
        due = []
        scheduler.due.connect(lambda: due.append(True))
        scheduler.start()
        # Sleep crosses 02:00 and resumes at 02:20: the overdue timer event checks once.
        clock.value = self.local(day=1, hour=2, minute=20)
        scheduler.handle_timer()
        self.assertEqual(len(due), 1)
        # A different process missed the entire window and resumes at 05:00.
        missed_path = Path(self.temp.name) / "missed.json"
        missed_timer = FakeTimer()
        missed = DailyUpdateScheduler(self.app, missed_path, clock=lambda: clock.value,
                                      timer_factory=lambda parent: missed_timer)
        missed_due = []
        missed.due.connect(lambda: missed_due.append(True))
        clock.value = self.local(day=1, hour=5)
        missed.start()
        self.assertEqual(missed_due, [])
        self.assertEqual(missed_timer.interval,
                         int((self.local(day=2, hour=2) - clock.value).total_seconds() * 1000))

    def test_defer_until_tomorrow_checks_at_next_day_window_only(self):
        clock = ManualClock(self.local(hour=2, minute=30))
        scheduler, timer = self.scheduler(clock)
        scheduler.start()
        scheduler.defer_until_tomorrow("deferred", "1.2.0")
        self.assertEqual(scheduler.store.state.defer_until, "2026-01-02")
        due = []
        scheduler.due.connect(lambda: due.append(True))
        clock.value = self.local(day=2, hour=1, minute=59, second=59)
        scheduler.handle_timer()
        self.assertEqual(due, [])
        clock.value = self.local(day=2, hour=2)
        scheduler.handle_timer()
        self.assertEqual(len(due), 1)

    def test_state_store_is_minimal_and_survives_bad_or_old_json(self):
        self.path.write_text("{broken", encoding="utf-8")
        self.assertEqual(AutoUpdateStateStore(self.path).state.last_result, "")
        self.path.write_text(json.dumps({"schema": 0, "checked_date": "2026-01-01"}),
                             encoding="utf-8")
        self.assertEqual(AutoUpdateStateStore(self.path).state.checked_date, "")
        fresh = Path(self.temp.name) / "fresh.json"
        store = AutoUpdateStateStore(fresh)
        store.replace(store.state)
        self.assertFalse(fresh.exists())  # Equal default state is never written.
        state = store.state.__class__(checked_date="2026-01-01", last_result="up_to_date",
                                      last_version="1.1.37")
        store.replace(state)
        raw = json.loads(fresh.read_text(encoding="utf-8"))
        self.assertEqual(set(raw), {"schema", "checked_date", "defer_until",
                                    "last_result", "last_version"})
        self.assertEqual(raw["last_result"], "up_to_date")
        before = fresh.stat().st_mtime_ns
        store.replace(state)
        self.assertEqual(fresh.stat().st_mtime_ns, before)

    def test_countdown_bounds_and_both_application_settings(self):
        self.assertEqual(normalize_countdown(None), 60)
        self.assertEqual(normalize_countdown(1), 15)
        self.assertEqual(normalize_countdown(9999), 300)
        self.assertEqual(validate_update_countdown("60"), 60)
        with self.assertRaises(ValueError):
            validate_update_countdown("60.5")
        self.assertEqual(normalize_config({})["options"]["update_countdown_seconds"], 60)
        self.assertEqual(normalize_config({"options": {"update_countdown_seconds": 999}})["options"]
                         ["update_countdown_seconds"], 300)
        self.assertEqual(admin_settings({"options": {"update_countdown_seconds": "bad"}})
                         ["options"]["update_countdown_seconds"], 60)

    def test_auto_up_to_date_does_not_popup_or_retry_inside_window(self):
        clock = ManualClock(self.local(hour=2))
        coordinator, holders = self.coordinator(clock)
        messages = []
        coordinator.manualMessage.connect(lambda *args: messages.append(args))
        coordinator.start()
        self.assertEqual(coordinator.checker.checks, 1)
        coordinator.checker.signals.up_to_date.emit("1.1.37")
        self.assertEqual(messages, [])
        self.assertEqual(holders, {})
        coordinator.scheduler.handle_timer()
        self.assertEqual(coordinator.checker.checks, 1)
        self.assertEqual(coordinator.scheduler.store.state.last_result, "up_to_date")

    def test_check_errors_show_once_and_manual_check_consumes_same_day_wake(self):
        clock = ManualClock(self.local(hour=1, minute=59, second=30))
        coordinator, holders = self.coordinator(clock)
        messages = []
        coordinator.manualMessage.connect(lambda *args: messages.append(args))
        coordinator.start()
        self.assertEqual(coordinator.checker.checks, 0)
        coordinator.manual_check()
        coordinator.checker.signals.failed.emit("网络不可达")
        clock.value = self.local(hour=2)
        coordinator.scheduler.handle_timer()
        self.assertEqual(coordinator.checker.checks, 1)
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0][:2], ("检查更新", "网络不可达"))
        self.assertEqual(coordinator.scheduler.store.state.last_result, "check_failed")
        self.assertEqual(holders, {})

    def test_auto_update_prompt_is_unique_and_manual_check_restarts_same_dialog(self):
        clock = ManualClock(self.local(hour=2, minute=10))
        coordinator, holders = self.coordinator(clock)
        found = []
        coordinator.updateAvailable.connect(lambda release, manual: found.append(manual))
        coordinator.start()
        release = {"version": "1.2.0", "notes": "fix", "assets": {}}
        coordinator.checker.signals.available.emit(release)
        coordinator.checker.signals.available.emit(release)  # Duplicate completion signal.
        coordinator.automatic_check()                   # Same-day repeated wake.
        self.assertEqual(found, [False])
        self.assertEqual(coordinator.checker.checks, 1)
        self.assertEqual(holders["dialog"].shows, 1)
        coordinator.manual_check()
        self.assertEqual(holders["dialog"].restarts, [60])
        self.assertEqual(coordinator.checker.checks, 1)
        self.assertEqual(holders["dialog"].shows, 2)

    def test_auto_defer_and_update_failure_are_persisted_until_next_day(self):
        clock = ManualClock(self.local(hour=2))
        coordinator, holders = self.coordinator(clock)
        messages = []
        coordinator.manualMessage.connect(lambda *args: messages.append(args))
        coordinator.start()
        coordinator.checker.signals.available.emit({"version": "1.2.0", "assets": {}})
        holders["dialog"].defer()
        self.assertEqual(coordinator.scheduler.store.state.defer_until, "2026-01-02")
        self.assertEqual(coordinator.scheduler.store.state.last_result, "deferred")
        self.assertTrue(coordinator.scheduler.timer.active)
        self.assertEqual(messages, [])
        coordinator.manual_check()
        coordinator.checker.signals.available.emit({"version": "1.2.0", "assets": {}})
        holders["dialog"].start_download()
        self.assertEqual(coordinator.phase, "downloading")
        holders["dialog"].fail_download("SHA-256 校验失败")
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0][0], "更新失败")
        self.assertEqual(coordinator.scheduler.store.state.last_result, "update_failed")
        self.assertEqual(coordinator.scheduler.store.state.defer_until, "2026-01-02")
        due = []
        coordinator.scheduler.handle_timer()
        self.assertEqual(due, [])
        self.assertEqual(coordinator.checker.checks, 2)
        clock.value = self.local(day=2, hour=2)
        coordinator.scheduler.handle_timer()
        self.assertEqual(coordinator.checker.checks, 3)

    def test_automatic_check_error_is_one_message_and_deferred(self):
        clock = ManualClock(self.local(hour=2))
        coordinator, holders = self.coordinator(clock)
        messages = []
        coordinator.manualMessage.connect(lambda *args: messages.append(args))
        coordinator.start()
        coordinator.checker.signals.failed.emit("网络不可达")
        self.assertEqual(coordinator.checker.checks, 1)
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0][0], "自动检查更新失败")
        self.assertEqual(coordinator.scheduler.store.state.last_result, "check_failed")
        self.assertEqual(coordinator.scheduler.store.state.defer_until, "2026-01-02")
        coordinator.scheduler.handle_timer()
        self.assertEqual(coordinator.checker.checks, 1)

    def test_immediate_update_uses_installer_once_and_installed_state(self):
        clock = ManualClock(self.local(hour=2))
        installed = []
        coordinator, holders = self.coordinator(
            clock, installer=lambda path, background: installed.append((path, background)))
        coordinator.start()
        coordinator.checker.signals.available.emit({"version": "1.2.0", "assets": {}})
        holders["dialog"].install("/verified/team.exe")
        holders["dialog"].install("/verified/team.exe")
        self.assertEqual(installed, [("/verified/team.exe", False)])
        self.assertEqual(coordinator.phase, "installed")
        self.assertEqual(coordinator.scheduler.store.state.last_result, "installed")
        self.assertEqual(coordinator.scheduler.store.state.last_version, "1.2.0")

    def test_close_cancels_scheduler_and_prompt_timers(self):
        clock = ManualClock(self.local(hour=10))
        coordinator, holders = self.coordinator(clock)
        coordinator.start()
        coordinator.manual_check()
        coordinator.checker.signals.available.emit({"version": "1.2.0", "assets": {}})
        coordinator.close()
        self.assertEqual(holders["dialog"].aborts, 1)
        self.assertFalse(coordinator.scheduler.timer.active)
        self.assertEqual(coordinator.phase, "closed")

    def test_real_prompt_buttons_countdown_close_and_zero_install(self):
        checker = FakeChecker("team", "1.1.37")
        clock = ManualClock(50.0)
        dialog = UpdateDialog(checker, {"version": "1.2.0", "notes": "说明"},
                              countdown=60, clock=clock)
        self.addCleanup(dialog.deleteLater)
        received = []
        dialog.installRequested.connect(received.append)
        self.assertFalse(dialog.later.autoDefault())
        self.assertFalse(dialog.download.autoDefault())
        self.assertEqual(dialog.later.text(), "明天再提醒")
        self.assertEqual(dialog.download.text(), "立即更新")
        dialog.show()
        self.app.processEvents()
        self.assertTrue(dialog.tick_timer.isActive())
        self.assertTrue(dialog.deadline_timer.isActive())
        dialog.close()
        self.app.processEvents()
        self.assertFalse(dialog.isVisible())
        self.assertFalse(dialog.tick_timer.isActive())
        self.assertTrue(dialog.deadline_timer.isActive())
        clock.advance(60)
        dialog.update_countdown()
        self.assertEqual(len(checker.downloads), 1)
        self.assertTrue(dialog.downloading)
        self.assertFalse(dialog.deadline_timer.isActive())
        dialog.downloaded("/verified/team.exe")
        self.assertEqual(received, ["/verified/team.exe"])

    def test_prompt_immediate_defer_hide_does_not_install_or_cancel(self):
        checker = FakeChecker("team", "1.1.37")
        dialog = UpdateDialog(checker, {"version": "1.2.0", "notes": "更新说明"},
                              countdown=60, clock=ManualClock())
        self.addCleanup(dialog.deleteLater)
        deferred = []
        dialog.deferRequested.connect(lambda release: deferred.append(release))
        dialog.show()
        self.app.processEvents()
        dialog.hide()
        self.assertFalse(dialog.tick_timer.isActive())
        self.assertTrue(dialog.deadline_timer.isActive())
        self.assertEqual(checker.downloads, [])
        dialog.show()
        dialog.download.click()
        self.assertEqual(len(checker.downloads), 1)
        self.assertEqual(deferred, [])
        self.addCleanup(lambda: dialog.abort())
        other = UpdateDialog(checker, {"version": "1.2.0", "notes": "更新说明"},
                             countdown=60, clock=ManualClock())
        self.addCleanup(other.deleteLater)
        other.deferRequested.connect(lambda release: deferred.append(release))
        other.later.click()
        self.assertEqual(len(deferred), 1)
        self.assertFalse(other.deadline_timer.isActive())


class ReconnectTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])

    def test_exponential_cap_jitter_and_no_busy_wait(self):
        policy = ReconnectPolicy(base_seconds=3, max_seconds=30, max_attempts=6,
                                 jitter=.15, random_value=lambda: .5)
        self.assertEqual([policy.delay(n) for n in range(1, 7)],
                         [3, 6, 12, 24, 30, 30])
        low = ReconnectPolicy(jitter=.15, random_value=lambda: 0).delay(1)
        high = ReconnectPolicy(jitter=.15, random_value=lambda: .999).delay(1)
        self.assertAlmostEqual(low, 2.55)
        self.assertLessEqual(high, 3.45)
        self.assertLessEqual(ReconnectPolicy(random_value=lambda: .999).delay(5), 30)

    def test_single_timer_dedup_and_restore_cancel_another_session(self):
        clock = ManualClock(0)
        timers = []
        def factory(parent):
            timer = FakeTimer(parent)
            timers.append(timer)
            return timer
        scheduler = ReconnectScheduler(
            policy=ReconnectPolicy(jitter=0, random_value=lambda: .5),
            clock=clock, timer_factory=factory)
        calls = []
        scheduler.retry_due.connect(lambda endpoint, lease, attempt: calls.append((endpoint, attempt)))
        lease = {"port": 5030, "resume": "secret"}
        self.assertTrue(scheduler.begin("a", lease))
        self.assertFalse(scheduler.begin("a", lease))
        self.assertEqual(len(timers), 1)
        self.assertTrue(timers[0].active)
        self.assertEqual(timers[0].interval, 3000)
        clock.advance(3)
        scheduler.handle_timer()
        scheduler.handle_timer()
        self.assertEqual(calls, [("a", 1)])
        scheduler.begin("b", lease)
        self.assertTrue(scheduler.restored("a"))
        self.assertEqual(timers[0].interval, 3000)
        self.assertTrue(scheduler.cancel("b"))
        self.assertFalse(timers[0].active)
        self.assertFalse(scheduler.restored("a"))

    def test_retry_failures_backoff_then_exhaust_without_polling(self):
        clock = ManualClock(0)
        timer = FakeTimer()
        scheduler = ReconnectScheduler(
            policy=ReconnectPolicy(jitter=0, random_value=lambda: .5),
            clock=clock, timer_factory=lambda parent: timer)
        calls = []
        exhausted = []
        scheduler.retry_due.connect(lambda endpoint, lease, attempt: calls.append(attempt))
        scheduler.exhausted.connect(lambda endpoint, reason, attempts: exhausted.append(attempts))
        scheduler.begin("a", {"port": 5031, "resume": "token"})
        for expected_delay in (3000, 6000, 12000, 24000, 30000):
            self.assertTrue(timer.active)
            self.assertEqual(timer.interval, expected_delay)
            clock.advance(expected_delay / 1000)
            scheduler.handle_timer()
            self.assertFalse(timer.active)  # In flight: no wake until failure is reported.
            starts = len(timer.starts)
            scheduler.handle_timer()
            self.assertEqual(len(timer.starts), starts)
            self.assertTrue(scheduler.attempt_failed("a", "HTTP unavailable"))
        self.assertTrue(timer.active)
        self.assertEqual(timer.interval, 30000)
        clock.advance(30)
        scheduler.handle_timer()
        self.assertEqual(calls, [1, 2, 3, 4, 5, 6])
        self.assertFalse(scheduler.attempt_failed("a", "HTTP unavailable"))
        self.assertEqual(exhausted, [6])
        self.assertFalse(timer.active)
        self.assertEqual(scheduler.entries, {})

    def test_cancel_and_nonretryable_terminal_failure(self):
        clock = ManualClock(0)
        timer = FakeTimer()
        scheduler = ReconnectScheduler(clock=clock, timer_factory=lambda parent: timer,
                                       policy=ReconnectPolicy(jitter=0, random_value=lambda: .5))
        scheduler.begin("a", {"port": 5030, "resume": "token"})
        self.assertTrue(scheduler.cancel("a"))
        self.assertFalse(timer.active)
        scheduler.begin("a", {"port": 5030, "resume": "token"})
        clock.advance(3)
        scheduler.handle_timer()
        self.assertFalse(scheduler.attempt_failed("a", "指纹变化", retryable=False))
        self.assertFalse(timer.active)
        self.assertEqual(scheduler.entries, {})

    def test_restore_uses_resume_then_safe_same_port_or_fresh_allocation(self):
        import team_client

        class ScriptedLink:
            def __init__(self, answers):
                self.answers = list(answers)
                self.calls = []
            def attach(self, serial, port=None, expected="", resume=""):
                self.calls.append((port, resume, expected))
                answer = self.answers.pop(0)
                if isinstance(answer, Exception):
                    raise answer
                return answer

        worker = team_client.Worker({"session_endpoint": "host:22"}, None,
                                    resume={"port": 5030, "resume": "token", "serial": "dev"})
        link = ScriptedLink([RequestError("原转发已结束或已被接管，已停止自动重连"),
                             {"port": 5030, "resume": "new"}])
        grant, old = worker._restore(link)
        self.assertEqual((grant["port"], old), (5030, 5030))
        self.assertEqual(link.calls, [(5030, "token", ""), (5030, "", "")])
        link = ScriptedLink([RequestError("原转发已结束或已被接管，已停止自动重连"),
                             RequestError("端口 5030 已由 alice 占用"),
                             {"port": 5034, "resume": "fresh"}])
        grant, old = worker._restore(link)
        self.assertEqual(grant["port"], 5034)
        link = ScriptedLink([RequestError("无法通过 SSH 连接服务")])
        with self.assertRaises(RequestError):
            worker._restore(link)
        self.assertEqual(link.calls, [(5030, "token", "")])

    def test_window_cancel_paths_never_revive_and_do_not_duplicate_timers(self):
        import team_client

        original_worker = team_client.Worker
        original_save = team_client.save_config
        window = None
        try:
            team_client.save_config = lambda *args, **kwargs: None
            window = team_client.MainWindow(offline=True)
            window.check_devices = lambda: None
            launched = []
            class DummyRecoveryWorker:
                def __init__(self, cfg, signals, generation=0, resume=None):
                    self.cfg = cfg
                    self.generation = generation
                    self.resume = resume
                    self.stop = threading.Event()
                    launched.append(self)

                def start(self):
                    pass

            team_client.Worker = DummyRecoveryWorker
            profiles = [
                {"name": "A", "host": "127.0.0.1", "ssh_user": "u", "ssh_port": 22,
                 "api_port": 8000, "password": "p"},
                {"name": "B", "host": "127.0.0.2", "ssh_user": "u", "ssh_port": 22,
                 "api_port": 8000, "password": "p"},
            ]
            window.cfg["servers"] = profiles
            window.cfg["active"] = 0
            window.options["multi_server"] = True
            endpoint = window.profile_endpoint(profiles[0])
            state = window.get_session(endpoint, create=True)
            state.worker = SimpleNamespace(stop=threading.Event(), generation=1)
            state.auth = True
            state.port = 5030
            info = {"port": 5030, "resume": "token", "reason": "服务更新",
                    "serial": "device"}
            window.on_session_interrupted(endpoint, 1, info)
            self.assertTrue(state.reconnect_active)
            self.assertTrue(window.reconnect.timer.isActive())
            self.assertIn("正在等待重连", state.note_text)
            first_interval = window.reconnect.timer.interval()
            window.on_session_interrupted(endpoint, 1, info)
            self.assertEqual(len(window.reconnect.entries), 1)
            self.assertEqual(window.reconnect.timer.interval(), first_interval)
            window.on_session_done(endpoint, 1)
            self.assertIsNone(state.worker)
            self.assertTrue(state.reconnect_active)
            window.on_reconnect_due(endpoint,
                                    {"port": 5030, "resume": "token"}, 1)
            window.on_reconnect_due(endpoint,
                                    {"port": 5030, "resume": "token"}, 1)
            self.assertEqual(len(launched), 1)
            self.assertEqual(state.reconnect_attempt, 1)
            # Switching while multi-server mode keeps other healthy sessions protected,
            # but explicitly cancels the interrupted server's pending recovery.
            window.select_profile(1, auto_connect=False)
            self.assertFalse(state.reconnect_active)
            self.assertFalse(window.reconnect.timer.isActive())
            self.assertIn("取消", state.note_text)
        finally:
            team_client.Worker = original_worker
            team_client.save_config = original_save
            if window is not None:
                window.closing = True
                window.update_coordinator.close()
                window.hide()
                window.deleteLater()
                self.app.processEvents()

    def test_manual_disconnect_delete_credentials_and_manual_restart(self):
        import team_client

        original_save = team_client.save_config
        original_confirm = team_client.MainWindow.confirm
        original_dialog = team_client.MainWindow.profile_dialog
        window = None
        try:
            team_client.save_config = lambda *args, **kwargs: None
            team_client.MainWindow.confirm = lambda self, title, text: True
            window = team_client.MainWindow(offline=True)
            window.check_devices = lambda: None
            window.cfg["servers"] = [
                {"name": "A", "host": "127.0.0.1", "ssh_user": "u", "ssh_port": 22,
                 "api_port": 8000, "password": "old", "key": "", "adb": "adb",
                 "save_credentials": True},
            ]
            window.cfg["active"] = 0
            endpoint = window.profile_endpoint(window.cfg["servers"][0])
            state = window.get_session(endpoint, create=True)
            def interrupt():
                state.worker = SimpleNamespace(stop=threading.Event(), generation=1)
                state.auth = True
                window.on_session_interrupted(endpoint, 1, {"port": 5030, "resume": "t"})
                window.on_session_done(endpoint, 1)

            interrupt()
            window.release()
            self.assertFalse(state.reconnect_active)
            self.assertFalse(window.reconnect.timer.isActive())

            interrupt()
            changed = dict(window.cfg["servers"][0], password="new")
            team_client.MainWindow.profile_dialog = (
                lambda self, profile, title, handler=None: handler(changed))
            window.edit_profile(0)
            self.assertFalse(state.reconnect_active)
            self.assertIn("连接信息已修改", state.note_text)

            interrupt()
            window.delete_profile(0)
            self.assertNotIn(endpoint, window.sessions)
            self.assertFalse(window.reconnect.timer.isActive())

            window.cfg["servers"] = [
                {"name": "A", "host": "127.0.0.1", "ssh_user": "u", "ssh_port": 22,
                 "api_port": 8000, "password": "p", "save_credentials": True}]
            window.cfg["active"] = 0
            endpoint = window.profile_endpoint(window.cfg["servers"][0])
            state = window.get_session(endpoint, create=True)
            window.on_reconnect_exhausted(endpoint, "服务不可用", 6)
            switched = []
            window.start_login_for = lambda ep: switched.append(ep)
            window.toggle()
            self.assertEqual(switched, [endpoint])
            self.assertFalse(state.reconnect_exhausted)
        finally:
            team_client.save_config = original_save
            team_client.MainWindow.confirm = original_confirm
            team_client.MainWindow.profile_dialog = original_dialog
            if window is not None:
                window.closing = True
                window.update_coordinator.close()
                window.hide()
                window.deleteLater()
                self.app.processEvents()

    def test_successful_manual_takeover_stops_retry_and_needs_user_action(self):
        import team_client

        original_save = team_client.save_config
        window = None
        try:
            team_client.save_config = lambda *args, **kwargs: None
            window = team_client.MainWindow(offline=True)
            window.check_devices = lambda: None
            window.cfg["servers"] = [
                {"name": "A", "host": "127.0.0.1", "ssh_user": "u", "ssh_port": 22,
                 "api_port": 8000, "password": "p", "save_credentials": True},
            ]
            window.cfg["active"] = 0
            endpoint = window.profile_endpoint(window.cfg["servers"][0])
            state = window.get_session(endpoint, create=True)
            state.worker = SimpleNamespace(stop=threading.Event(), generation=1)
            state.auth = True
            state.port = 5030
            state.reconnect_active = True
            state.reconnect_in_flight = True
            window.reconnect.begin(endpoint, {"port": 5030, "resume": "token"})
            window.on_session_terminal(endpoint, 1, "端口 5030 已由同事接管，已停止转发")
            window.on_session_done(endpoint, 1)
            self.assertFalse(state.reconnect_active)
            self.assertTrue(state.reconnect_exhausted)
            self.assertFalse(window.reconnect.timer.isActive())
            self.assertIn("手动重连", state.note_text)
            self.assertEqual(window.enter.text(), "手动重连")
        finally:
            team_client.save_config = original_save
            if window is not None:
                window.closing = True
                window.update_coordinator.close()
                window.hide()
                window.deleteLater()
                self.app.processEvents()
