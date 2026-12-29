"""Offscreen Qt regressions for Enter-to-save in both server configuration dialogs."""
import copy
import json
import os
import subprocess
import sys
import tempfile
import traceback
import unittest
from pathlib import Path

from PyQt6.QtCore import QCoreApplication, QEvent, QTimer, Qt
from PyQt6.QtGui import QKeyEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QDialog

import team_admin
import team_client
import team_config
from server_profile_dialog import ServerProfileDialog
from unittest import mock


CLIENT_VALUES = {
    "host": "client.example.test",
    "name": "Client Lab",
    "ssh_user": "alice",
    "password": "client-secret",
    "ssh_port": "2222",
    "api_port": "8100",
    "key": "/keys/lab",
    "adb": "/opt/adb/platform-tools/adb",
}
ADMIN_VALUES = {
    "host": "admin.example.test",
    "name": "Admin Lab",
    "ssh_user": "operator",
    "password": "admin-secret",
    "ssh_port": "2223",
    "api_port": "8200",
    "service_dir": "/srv/adb-team",
    "key": "/keys/admin",
}


class ServerConfigurationQtTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory(prefix="adbtool-profile-qt-")
        self.addCleanup(self._temporary.cleanup)
        self.folder = Path(self._temporary.name)

    def _client_window(self, path):
        original_path = team_client.CONFIG
        team_client.CONFIG = path
        self.addCleanup(setattr, team_client, "CONFIG", original_path)
        window = team_client.MainWindow(offline=True)
        self.addCleanup(self._close_window, window)
        window.check_devices = lambda: None
        window.cfg = team_client.normalize_config({
            "servers": [], "active": -1, "keys": {}, "options": window.cfg["options"]})
        window.options = window.cfg["options"]
        window.refresh_profiles()
        return window

    def _admin_window(self, path, config=None):
        original_path = team_admin.ADMIN_CONFIG
        team_admin.ADMIN_CONFIG = path
        self.addCleanup(setattr, team_admin, "ADMIN_CONFIG", original_path)
        window = team_admin.MainWindow(offline=True)
        self.addCleanup(self._close_window, window)
        window.offline = False
        window.queue_service_check = lambda indexes: None
        window.cfg = (copy.deepcopy(config) if config is not None else
                      team_admin.normalize_config({
                          "servers": [], "active": -1, "keys": {},
                          "options": window.cfg["options"]}))
        window.settings = team_admin.admin_settings({})
        window.refresh_profiles()
        return window

    def _close_window(self, window):
        window.closing = True
        if hasattr(window, "shutting_down"):
            window.shutting_down = True
        window.update_coordinator.close()
        window.hide()
        window.close()
        window.deleteLater()
        self.app.processEvents()

    def _fill(self, dialog, values, save_credentials):
        for key, value in values.items():
            dialog.fields[key].setText(value)
        dialog.save_box.setChecked(save_credentials)

    def _run_modal(self, operation, interaction):
        failures = []
        observed = {}

        def drive():
            dialog = QApplication.activeModalWidget()
            try:
                if not isinstance(dialog, ServerProfileDialog):
                    raise AssertionError("模态窗口不是服务器配置对话框")
                observed["dialog"] = dialog
                interaction(dialog, observed)
            except Exception:
                failures.append(traceback.format_exc())
                if dialog is not None and dialog.isVisible():
                    dialog.reject()

        QTimer.singleShot(0, drive)
        operation()
        self.app.processEvents()
        self.assertFalse(failures, "\n".join(failures))
        return observed

    def _stored(self, module, path):
        return module.load_config(path)

    def test_client_add_enter_saves_complete_profile_and_reload_reads_it(self):
        path = self.folder / "client.json"
        window = self._client_window(path)

        def enter(dialog, observed):
            self._fill(dialog, CLIENT_VALUES, True)
            QTest.keyClick(dialog.fields["adb"], Qt.Key.Key_Return)
            observed["closed"] = not dialog.isVisible()
            observed["result"] = dialog.result()

        observed = self._run_modal(window.new_profile, enter)
        self.assertTrue(observed["closed"])
        self.assertEqual(observed["result"], QDialog.DialogCode.Accepted)
        stored = self._stored(team_client, path)["servers"][0]
        for key in ("host", "name", "ssh_user", "ssh_port", "api_port", "key", "adb"):
            expected = CLIENT_VALUES[key]
            if key in ("ssh_port", "api_port"):
                expected = int(expected)
            self.assertEqual(stored[key], expected)
        self.assertTrue(stored["save_credentials"])
        self.assertTrue(stored["password"].startswith("dpapi:"))
        self.assertEqual(team_client.unprotect_secret(stored["password"]),
                         CLIENT_VALUES["password"])
        self.assertEqual(window.cfg["servers"][0]["host"], CLIENT_VALUES["host"])
        self.assertEqual(window.cfg["active"], 0)

    def test_admin_add_enter_saves_complete_profile_and_reload_reads_it(self):
        path = self.folder / "admin.json"
        window = self._admin_window(path)

        def enter(dialog, observed):
            self._fill(dialog, ADMIN_VALUES, True)
            QTest.keyClick(dialog.fields["key"], Qt.Key.Key_Enter)
            observed["closed"] = not dialog.isVisible()

        observed = self._run_modal(window.add_profile, enter)
        self.assertTrue(observed["closed"])
        stored = self._stored(team_admin, path)["servers"][0]
        for key in ("host", "name", "ssh_user", "ssh_port", "api_port",
                    "service_dir", "key"):
            expected = ADMIN_VALUES[key]
            if key in ("ssh_port", "api_port"):
                expected = int(expected)
            self.assertEqual(stored[key], expected)
        self.assertTrue(stored["save_credentials"])
        self.assertTrue(stored["password"].startswith("dpapi:"))
        self.assertEqual(team_admin.unprotect_secret(stored["password"]),
                         ADMIN_VALUES["password"])
        self.assertEqual(window.cfg["servers"][0]["service_dir"],
                         ADMIN_VALUES["service_dir"])

    def _assert_invalid_keeps_form(self, module, path, admin,
                                   overrides=None, expected_message=None):
        overrides = overrides or {"api_port": "not-a-number"}
        expected_message = expected_message or "api_port 必须是整数"
        window = (self._admin_window(path) if admin else self._client_window(path))
        open_operation = window.add_profile if admin else window.new_profile
        values = dict(ADMIN_VALUES if admin else CLIENT_VALUES, **overrides)
        self._remove_password_for_admin(values, admin)

        def invalid_enter(dialog, observed):
            self._fill(dialog, values, True)
            before = dialog.raw_profile()
            QTest.keyClick(dialog.fields["host"], Qt.Key.Key_Return)
            observed["still_visible"] = dialog.isVisible()
            observed["accepted"] = dialog.saved
            observed["input_before"] = before
            observed["input_after"] = dialog.raw_profile()
            observed["error_visible"] = dialog.error_label.isVisible()
            observed["error_text"] = dialog.error_label.text()
            dialog.cancel_button.click()

        observed = self._run_modal(open_operation, invalid_enter)
        self.assertTrue(observed["still_visible"])
        self.assertFalse(observed["accepted"])
        self.assertEqual(observed["input_after"], observed["input_before"])
        self.assertTrue(observed["error_visible"])
        self.assertIn(expected_message, observed["error_text"])
        self.assertFalse(path.exists())
        if admin:
            self.assertEqual(window.cfg["servers"], [])

    @staticmethod
    def _remove_password_for_admin(values, admin):
        if admin:
            values.pop("password", None)

    def test_client_invalid_enter_keeps_dialog_input_and_specific_error(self):
        self._assert_invalid_keeps_form(
            team_client, self.folder / "client-invalid.json", False)

    def test_admin_invalid_enter_keeps_dialog_input_and_specific_error(self):
        self._assert_invalid_keeps_form(
            team_admin, self.folder / "admin-invalid.json", True)

    def test_client_empty_host_and_illegal_ports_stay_inline_and_do_not_save(self):
        cases = (
            ({"host": ""}, "服务器 IP 或主机名不能为空"),
            ({"api_port": "70000"}, "api_port 必须在 1 到 65535 之间"),
            ({"ssh_port": "0"}, "ssh_port 必须在 1 到 65535 之间"),
        )
        for index, (overrides, message) in enumerate(cases):
            with self.subTest(overrides=overrides):
                self._assert_invalid_keeps_form(
                    team_client, self.folder / ("client-invalid-%s.json" % index),
                    False, overrides, message)

    def test_admin_empty_host_and_illegal_ports_stay_inline_and_do_not_save(self):
        cases = (
            ({"host": ""}, "服务器 IP 或主机名不能为空"),
            ({"api_port": "70000"}, "api_port 必须在 1 到 65535 之间"),
            ({"ssh_port": "0"}, "ssh_port 必须在 1 到 65535 之间"),
        )
        for index, (overrides, message) in enumerate(cases):
            with self.subTest(overrides=overrides):
                self._assert_invalid_keeps_form(
                    team_admin, self.folder / ("admin-invalid-%s.json" % index),
                    True, overrides, message)

    def _assert_cancel_method(self, module, path, admin, method):
        window = (self._admin_window(path) if admin else self._client_window(path))
        operation = window.add_profile if admin else window.new_profile
        values = ADMIN_VALUES if admin else CLIENT_VALUES

        def cancel(dialog, observed):
            self._fill(dialog, values, True)
            if method == "escape":
                QTest.keyClick(dialog.fields["name"], Qt.Key.Key_Escape)
            else:
                QTest.mouseClick(dialog.cancel_button, Qt.MouseButton.LeftButton)
            observed["closed"] = not dialog.isVisible()
            observed["saved"] = dialog.saved

        observed = self._run_modal(operation, cancel)
        self.assertTrue(observed["closed"])
        self.assertFalse(observed["saved"])
        self.assertFalse(path.exists())

    def test_client_escape_and_cancel_do_not_save(self):
        for method in ("escape", "cancel"):
            with self.subTest(method=method):
                path = self.folder / ("client-%s.json" % method)
                self._assert_cancel_method(team_client, path, False, method)

    def test_admin_escape_and_cancel_do_not_save(self):
        for method in ("escape", "cancel"):
            with self.subTest(method=method):
                path = self.folder / ("admin-%s.json" % method)
                self._assert_cancel_method(team_admin, path, True, method)

    def _seed(self, module, path, profile, admin):
        module.save_config({"servers": [profile], "active": 0, "keys": {},
                            "options": {}}, path)

    def _assert_edit(self, module, path, admin):
        original = {
            "host": "old.example.test", "name": "Old Name", "ssh_user": "old-user",
            "password": module.protect_secret("old-secret"), "ssh_port": 22,
            "api_port": 8000, "service_dir": "/hidden/preserved", "key": "/keys/old",
            "adb": "/hidden/adb", "fingerprint": "SHA256:old", "save_credentials": True,
        }
        self._seed(module, path, original, admin)
        loaded = module.load_config(path)
        window = (self._admin_window(path, loaded) if admin
                  else self._client_window(path))
        if not admin:
            window.cfg = loaded
            window.options = window.cfg["options"]
            window.refresh_profiles()
        values = dict(ADMIN_VALUES if admin else CLIENT_VALUES)
        if not admin:
            values["host"] = "new-client.example.test"
            values["ssh_port"] = "2224"
            values["api_port"] = "8101"
            values["password"] = "new-client-secret"
        else:
            values["host"] = "new-admin.example.test"
            values["ssh_port"] = "2225"
            values["api_port"] = "8201"
            values["password"] = "new-admin-secret"

        def edit_enter(dialog, observed):
            self._fill(dialog, values, True)
            QTest.keyClick(dialog.fields["name"], Qt.Key.Key_Return)
            observed["closed"] = not dialog.isVisible()

        operation = (lambda: window.edit_profile(0))
        observed = self._run_modal(operation, edit_enter)
        self.assertTrue(observed["closed"])
        stored = module.load_config(path)
        profile = stored["servers"][0]
        for key in values:
            expected = values[key]
            if key in ("ssh_port", "api_port"):
                expected = int(expected)
            if key == "password":
                self.assertEqual(module.unprotect_secret(profile[key]), expected)
            else:
                self.assertEqual(profile[key], expected)
        self.assertEqual(profile["fingerprint"], "")
        self.assertEqual(profile["service_dir"],
                         values.get("service_dir", "/hidden/preserved"))
        self.assertEqual(profile["adb"], values.get("adb", "/hidden/adb"))
        self.assertEqual(window.cfg["servers"][0], profile)
        self.assertEqual(module.load_config(path), stored)

    def test_client_edit_enter_updates_disk_and_reload_reads_new_profile(self):
        self._assert_edit(team_client, self.folder / "client-edit.json", False)

    def test_admin_edit_enter_updates_disk_and_reload_reads_new_profile(self):
        self._assert_edit(team_admin, self.folder / "admin-edit.json", True)

    def _fresh_process_profile(self, module, path):
        code = (
            "import json, %s; "
            "profile = %s.load_config(%r)['servers'][0]; "
            "print(json.dumps(profile, ensure_ascii=False))"
            % (module.__name__, module.__name__, str(path)))
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        completed = subprocess.run(
            [sys.executable, "-c", code],
            cwd=Path(__file__).resolve().parent, env=env, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=30)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return json.loads(completed.stdout)

    def _assert_every_field_enters_primary_save(self, module, admin):
        path = self.folder / (("%s-all-fields.json" % ("admin" if admin else "client")))
        if admin:
            window = self._admin_window(path)
        else:
            window = self._client_window(path)
        window.show()
        self.app.processEvents()
        values = ADMIN_VALUES if admin else CLIENT_VALUES
        calls = []
        original_save = module.save_config

        def counted_save(config, destination):
            calls.append(destination)
            return original_save(config, destination)

        module.save_config = counted_save
        try:
            for index, focus in enumerate(values):
                with self.subTest(focus=focus):
                    calls.clear()
                    path.unlink(missing_ok=True)
                    window.cfg = module.normalize_config({
                        "servers": [], "active": -1, "keys": {},
                        "options": window.cfg["options"]})
                    if not admin:
                        window.options = window.cfg["options"]
                    window.refresh_profiles()
                    operation = window.add_profile if admin else window.new_profile

                    def enter(dialog, observed):
                        self._fill(dialog, values, True)
                        key = Qt.Key.Key_Return if index % 2 == 0 else Qt.Key.Key_Enter
                        QTest.keyClick(dialog.fields[focus], key)
                        observed["closed"] = not dialog.isVisible()
                        observed["accepted"] = dialog.result() == 1

                    observed = self._run_modal(operation, enter)
                    self.assertTrue(observed["closed"])
                    self.assertTrue(observed["accepted"])
                    self.assertEqual(len(calls), 1)
                    self.assertTrue(window.isVisible())
                    profile = self._fresh_process_profile(module, path)
                    for key, value in values.items():
                        expected = value
                        if key in ("ssh_port", "api_port"):
                            expected = int(value)
                        if key == "password":
                            self.assertEqual(
                                module.unprotect_secret(profile[key]), expected)
                        else:
                            self.assertEqual(profile[key], expected)
        finally:
            module.save_config = original_save

    def test_client_every_field_enter_saves_once_reloads_fresh_and_keeps_main_open(self):
        self._assert_every_field_enters_primary_save(team_client, False)

    def test_admin_every_field_enter_saves_once_reloads_fresh_and_keeps_main_open(self):
        self._assert_every_field_enters_primary_save(team_admin, True)

    def _assert_single_save(self, module, path, admin):
        window = (self._admin_window(path) if admin else self._client_window(path))
        operation = window.add_profile if admin else window.new_profile
        calls = []
        original_save = module.save_config
        wrapper_observed = {}

        def counted_save(config, destination):
            calls.append(destination)
            dialog = QApplication.activeModalWidget()
            if len(calls) == 1:
                wrapper_observed["reentrant_submit"] = dialog.submit()
                wrapper_observed["reentrant_default_click"] = dialog.save_button.click()
            return original_save(config, destination)

        module.save_config = counted_save
        self.addCleanup(setattr, module, "save_config", original_save)
        values = ADMIN_VALUES if admin else CLIENT_VALUES

        def repeated_then_enter(dialog, state):
            self._fill(dialog, values, True)
            self.assertTrue(dialog.save_button.isDefault())
            self.assertTrue(dialog.save_button.autoDefault())
            self.assertFalse(dialog.cancel_button.isDefault())
            self.assertFalse(dialog.cancel_button.autoDefault())
            repeated_press = QKeyEvent(
                QEvent.Type.KeyPress, Qt.Key.Key_Return,
                Qt.KeyboardModifier.NoModifier, "\r", True, 1)
            QCoreApplication.sendEvent(dialog.fields["host"], repeated_press)
            repeated_release = QKeyEvent(
                QEvent.Type.KeyRelease, Qt.Key.Key_Return,
                Qt.KeyboardModifier.NoModifier, "\r", True, 1)
            QCoreApplication.sendEvent(dialog.fields["host"], repeated_release)
            state["after_repeat_visible"] = dialog.isVisible()
            state["after_repeat_calls"] = len(calls)
            QTest.keyClick(dialog.fields["host"], Qt.Key.Key_Return)
            state["closed"] = not dialog.isVisible()

        observed = self._run_modal(operation, repeated_then_enter)
        observed.update(wrapper_observed)
        dialog = observed["dialog"]
        self.assertTrue(observed["after_repeat_visible"])
        self.assertEqual(observed["after_repeat_calls"], 0)
        self.assertTrue(observed["closed"])
        self.assertEqual(len(calls), 1)
        self.assertFalse(observed["reentrant_submit"])
        self.assertFalse(observed["reentrant_default_click"])
        self.assertFalse(dialog.submit())
        self.assertFalse(dialog.save_button.click())
        self.assertEqual(len(calls), 1)
        stored = module.load_config(path)["servers"]
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["host"], values["host"])

    def test_client_enter_writes_once_and_ignores_repeat_default_and_reentry(self):
        self._assert_single_save(
            team_client, self.folder / "client-once.json", False)

    def test_admin_enter_writes_once_and_ignores_repeat_default_and_reentry(self):
        self._assert_single_save(
            team_admin, self.folder / "admin-once.json", True)

    def _assert_failed_write_stays_open(self, module, path, admin):
        window = (self._admin_window(path) if admin else self._client_window(path))
        operation = window.add_profile if admin else window.new_profile
        values = ADMIN_VALUES if admin else CLIENT_VALUES
        calls = []

        def failing_save(config, destination):
            calls.append(destination)
            raise OSError("simulated disk full")

        original_save = module.save_config
        module.save_config = failing_save
        self.addCleanup(setattr, module, "save_config", original_save)

        def fail_then_cancel(dialog, observed):
            self._fill(dialog, values, True)
            before = dialog.raw_profile()
            QTest.keyClick(dialog.fields["host"], Qt.Key.Key_Return)
            observed["still_visible"] = dialog.isVisible()
            observed["saved"] = dialog.saved
            observed["input_unchanged"] = dialog.raw_profile() == before
            observed["error"] = dialog.error_label.text()
            dialog.cancel_button.click()

        observed = self._run_modal(operation, fail_then_cancel)
        self.assertTrue(observed["still_visible"])
        self.assertFalse(observed["saved"])
        self.assertTrue(observed["input_unchanged"])
        self.assertIn("保存服务器配置失败", observed["error"])
        self.assertIn("simulated disk full", observed["error"])
        self.assertEqual(len(calls), 1)
        self.assertFalse(path.exists())

    def test_client_failed_write_keeps_dialog_and_input_open(self):
        self._assert_failed_write_stays_open(
            team_client, self.folder / "client-failure.json", False)

    def test_admin_failed_write_keeps_dialog_and_input_open(self):
        self._assert_failed_write_stays_open(
            team_admin, self.folder / "admin-failure.json", True)

    def _assert_real_atomic_failure(self, module, path, admin, phase):
        original_profile = {
            "host": "old-atomic.example.test", "name": "Original Atomic Config",
            "ssh_user": "original-user", "password": module.protect_secret("old-secret"),
            "ssh_port": 22, "api_port": 8000,
            "service_dir": "/a/long/original/service/directory/for/byte-preservation",
            "key": "/keys/original/private-key-path/for/byte-preservation",
            "adb": "/original/adb/path/for/preservation",
            "fingerprint": "SHA256:original-fingerprint-for-byte-preservation",
            "save_credentials": True,
        }
        module.save_config({"servers": [original_profile], "active": 0, "keys": {},
                            "options": {}, "padding": ["preserve-this-configuration"] * 6},
                           path)
        original_bytes = path.read_bytes()
        self.assertGreater(len(original_bytes), 800)
        loaded = module.load_config(path)
        window = (self._admin_window(path, loaded) if admin
                  else self._client_window(path))
        if not admin:
            window.cfg = loaded
            window.options = window.cfg["options"]
            window.refresh_profiles()
        values = dict(ADMIN_VALUES if admin else CLIENT_VALUES)
        values["host"] = "new-atomic.example.test"
        calls = []
        original_save = module.save_config

        def counted_save(config, destination):
            calls.append(destination)
            return original_save(config, destination)

        module.save_config = counted_save
        message = "simulated I/O interruption during %s" % phase
        fault = (mock.patch.object(team_config.os, "fsync",
                                   side_effect=OSError(message)) if phase == "fsync"
                 else mock.patch.object(team_config.os, "replace",
                                        side_effect=OSError(message)))
        try:
            def enter_and_fail(dialog, observed):
                self._fill(dialog, values, True)
                before = dialog.raw_profile()
                with fault:
                    QTest.keyClick(dialog.fields["host"], Qt.Key.Key_Return)
                observed["still_visible"] = dialog.isVisible()
                observed["saved"] = dialog.saved
                observed["input_unchanged"] = dialog.raw_profile() == before
                observed["error"] = dialog.error_label.text()
                observed["disk_bytes"] = path.read_bytes()
                observed["temporary"] = [
                    item.name for item in path.parent.iterdir()
                    if item.name.startswith(".%s." % path.name)
                ]
                dialog.cancel_button.click()

            operation = lambda: window.edit_profile(0)
            observed = self._run_modal(operation, enter_and_fail)
        finally:
            module.save_config = original_save
        self.assertTrue(observed["still_visible"])
        self.assertFalse(observed["saved"])
        self.assertTrue(observed["input_unchanged"])
        self.assertIn("保存服务器配置失败", observed["error"])
        self.assertIn(message, observed["error"])
        self.assertEqual(observed["disk_bytes"], original_bytes)
        self.assertEqual(observed["temporary"], [])
        self.assertEqual(path.read_bytes(), original_bytes)
        self.assertEqual(module.load_config(path)["servers"][0],
                         team_config.normalize_config(loaded)["servers"][0])
        self.assertEqual(window.cfg["servers"][0], loaded["servers"][0])
        self.assertEqual(len(calls), 1)

    def test_client_real_midwrite_fsync_and_replace_failures_preserve_config(self):
        for phase in ("fsync", "replace"):
            with self.subTest(phase=phase):
                self._assert_real_atomic_failure(
                    team_client, self.folder / ("client-atomic-%s.json" % phase),
                    False, phase)

    def test_admin_real_midwrite_fsync_and_replace_failures_preserve_config(self):
        for phase in ("fsync", "replace"):
            with self.subTest(phase=phase):
                self._assert_real_atomic_failure(
                    team_admin, self.folder / ("admin-atomic-%s.json" % phase),
                    True, phase)

    def test_atomic_writer_preserves_old_bytes_for_write_flush_fsync_and_replace(self):
        path = self.folder / "atomic-writer.json"
        old = {"servers": [{"host": "old.example.test", "name": "old",
                            "ssh_user": "old", "password": "discard",
                            "save_credentials": True}],
               "active": 0, "keys": {}, "options": {},
               "padding": ["old-byte-preservation"] * 30}
        new = {"servers": [{"host": "new.example.test", "name": "new",
                            "ssh_user": "new", "password": "discard",
                            "save_credentials": True}],
               "active": 0, "keys": {}, "options": {}}
        team_config.save_config(old, path)
        old_bytes = path.read_bytes()
        real_fdopen = os.fdopen

        class InterruptingStream:
            def __init__(self, stream, phase):
                self.stream = stream
                self.phase = phase

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return self.stream.__exit__(*args)

            def write(self, payload):
                if self.phase == "write":
                    self.stream.write(payload[:37])
                    self.stream.flush()
                    raise OSError("interrupted after 37 bytes")
                return self.stream.write(payload)

            def flush(self):
                if self.phase == "flush":
                    raise OSError("interrupted during flush")
                return self.stream.flush()

            def fileno(self):
                return self.stream.fileno()

        for phase in ("write", "flush", "fsync", "replace"):
            with self.subTest(phase=phase):
                if phase in ("write", "flush"):
                    def interrupted_fdopen(descriptor, *args, **kwargs):
                        return InterruptingStream(real_fdopen(descriptor, *args, **kwargs), phase)
                    context = mock.patch.object(team_config.os, "fdopen", interrupted_fdopen)
                elif phase == "fsync":
                    context = mock.patch.object(team_config.os, "fsync",
                                                side_effect=OSError("interrupted during fsync"))
                else:
                    context = mock.patch.object(team_config.os, "replace",
                                                side_effect=OSError("interrupted during replace"))
                with context:
                    with self.assertRaises(OSError):
                        team_config.save_config(new, path)
                self.assertEqual(path.read_bytes(), old_bytes)
                self.assertEqual(sorted(item.name for item in self.folder.iterdir()),
                                 ["atomic-writer.json"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
