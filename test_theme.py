"""Automated contrast and palette regression tests for the two Qt GUIs."""

import time
import unittest
from types import SimpleNamespace

from PyQt6.QtCore import QPoint, QRect, Qt
from PyQt6.QtGui import QColor, QPalette
from PyQt6.QtWidgets import (
    QApplication, QInputDialog, QMenu, QMessageBox, QPushButton,
)

import admin_auth
import team_admin
import team_client
import team_update
import theme


def dark_host_palette():
    palette = QPalette()
    pairs = {
        QPalette.ColorRole.Window: "#1e1e1e",
        QPalette.ColorRole.WindowText: "#ffffff",
        QPalette.ColorRole.Base: "#2d2d2d",
        QPalette.ColorRole.AlternateBase: "#323232",
        QPalette.ColorRole.Text: "#ffffff",
        QPalette.ColorRole.Button: "#2d2d2d",
        QPalette.ColorRole.ButtonText: "#ffffff",
        QPalette.ColorRole.ToolTipBase: "#2d2d2d",
        QPalette.ColorRole.ToolTipText: "#ffffff",
        QPalette.ColorRole.PlaceholderText: "#b8b8b8",
        QPalette.ColorRole.Highlight: "#2a82da",
        QPalette.ColorRole.HighlightedText: "#ffffff",
    }
    for role, value in pairs.items():
        palette.setColor(QPalette.ColorGroup.Active, role, QColor(value))
        palette.setColor(QPalette.ColorGroup.Inactive, role, QColor(value))
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor("#7f7f7f"))
    return palette


def dark_pixels(image, rect):
    crop = image.copy(rect)
    count = 0
    for y in range(crop.height()):
        for x in range(crop.width()):
            value = crop.pixel(x, y)
            if ((value >> 16) & 255) < 160 and ((value >> 8) & 255) < 160 and (value & 255) < 160:
                count += 1
    return count


class ThemeAccessibilityTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.app.setStyleSheet("")

    def tearDown(self):
        self.app.setStyle("Fusion")
        self.app.setPalette(self.app.style().standardPalette())

    def inject_host_palette(self, scheme):
        self.app.setStyle("Fusion")
        if scheme == "dark":
            self.app.setPalette(dark_host_palette())
        else:
            self.app.setPalette(self.app.style().standardPalette())

    def test_wcag_numeric_contracts_cover_normal_disabled_and_states(self):
        text_contracts = dict(theme.TEXT_CONTRAST_CONTRACTS)
        for name, (foreground, background, minimum) in text_contracts.items():
            ratio = theme.contrast_ratio(foreground, background)
            self.assertGreaterEqual(ratio, minimum, name)
        graphic_contracts = dict(theme.GRAPHIC_CONTRAST_CONTRACTS)
        for name, (foreground, background, minimum) in graphic_contracts.items():
            self.assertGreaterEqual(theme.contrast_ratio(foreground, background), minimum, name)
        for name, tone in theme.TONES.items():
            self.assertGreaterEqual(theme.contrast_ratio(tone.foreground, tone.background), 4.5, name)
        self.assertEqual(round(theme.contrast_ratio("#000000", "#ffffff"), 1), 21.0)
        self.assertEqual(theme.contrast_ratio("#777777", "#777777"), 1.0)
        # This is the measured failure which the application palette removes.
        self.assertLess(theme.contrast_ratio("#243449", "#1e1e1e"), 2.0)
        self.assertLess(theme.contrast_ratio("#ffffff", "#ffffff"), 1.1)

    def test_brand_roles_survive_light_and_dark_host_palettes(self):
        for scheme in ("light", "dark"):
            with self.subTest(scheme=scheme):
                self.inject_host_palette(scheme)
                guard = theme.apply_application_theme(self.app)
                self.assertIs(guard, theme.apply_application_theme(self.app))
                self.assertEqual(self.app.style().objectName(), "fusion")
                for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive):
                    palette = self.app.palette()
                    self.assertEqual(palette.color(group, QPalette.ColorRole.Window).name(), "#edf2f8")
                    self.assertEqual(palette.color(group, QPalette.ColorRole.WindowText).name(), "#243449")
                    self.assertEqual(palette.color(group, QPalette.ColorRole.Base).name(), "#f8fafd")
                    self.assertEqual(palette.color(group, QPalette.ColorRole.Text).name(), "#243449")
                    self.assertEqual(palette.color(group, QPalette.ColorRole.Button).name(), "#ffffff")
                    self.assertEqual(palette.color(group, QPalette.ColorRole.ButtonText).name(), "#33465f")
                    self.assertEqual(palette.color(group, QPalette.ColorRole.Highlight).name(), "#2563eb")
                    self.assertEqual(palette.color(group, QPalette.ColorRole.HighlightedText).name(), "#ffffff")
                    self.assertEqual(palette.color(group, QPalette.ColorRole.ToolTipBase).name(), "#11243c")
                    self.assertEqual(palette.color(group, QPalette.ColorRole.ToolTipText).name(), "#f2f7ff")
                disabled = self.app.palette()
                self.assertEqual(disabled.color(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text).name(), "#53657e")
                self.assertEqual(disabled.color(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText).name(), "#53657e")
                self.assertEqual(disabled.color(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Button).name(), "#eef2f7")

    def test_palette_restore_after_runtime_host_change(self):
        theme.apply_application_theme(self.app)
        self.app.setPalette(dark_host_palette())
        guard = theme.apply_application_theme(self.app)
        guard.restore()
        self.assertEqual(self.app.palette().color(QPalette.ColorRole.Text).name(), "#243449")
        # Exercise the same signal edge on platforms which expose the Qt signal.
        self.app.setPalette(dark_host_palette())
        signal = self.app.styleHints().colorSchemeChanged
        signal.emit(Qt.ColorScheme.Dark)
        self.assertEqual(self.app.palette().color(QPalette.ColorRole.Text).name(), "#243449")

    def test_update_dialog_controls_have_glyphs_under_both_hosts(self):
        for scheme in ("light", "dark"):
            with self.subTest(scheme=scheme):
                self.inject_host_palette(scheme)
                signals = team_update.UpdateSignals()
                checker = SimpleNamespace(version="1.1.38", signals=signals,
                                          download=lambda release: None)
                dialog = team_update.UpdateDialog(
                    checker, {"version": "1.1.39", "notes": "深色主题回归测试"},
                    countdown=60, clock=lambda: time.monotonic())
                self.addCleanup(dialog.deleteLater)
                self.addCleanup(dialog.abort)
                dialog.show()
                dialog.progress.show()
                dialog.progress.setValue(42)
                self.app.processEvents()
                self.assertEqual(dialog.later.palette().color(QPalette.ColorRole.ButtonText).name(), "#33465f")
                self.assertEqual(dialog.progress.palette().color(QPalette.ColorRole.Text).name(), "#33465f")
                self.assertFalse(dialog.progress.isTextVisible())
                image = dialog.grab().toImage()
                rect = QRect(dialog.later.mapTo(dialog, QPoint(0, 0)), dialog.later.size())
                self.assertGreater(dark_pixels(image, rect), 20)
                self.assertIn("#33465f", dialog.styleSheet())
                self.assertIn("background:#5d7294", dialog.styleSheet())
                dialog.abort()

    def test_admin_login_fields_have_readable_text_under_dark_host(self):
        self.inject_host_palette("dark")
        dialog = admin_auth.LoginDialog("admin")
        self.addCleanup(dialog.deleteLater)
        dialog.username.setText("admin")
        dialog.password.setText("example-password")
        dialog.show()
        dialog.username.deselect()
        dialog.username.clearFocus()
        self.app.processEvents()
        self.assertEqual(dialog.username.palette().color(QPalette.ColorRole.Text).name(), "#243449")
        image = dialog.grab().toImage()
        rect = QRect(dialog.username.mapTo(dialog, QPoint(0, 0)), dialog.username.size())
        self.assertGreater(dark_pixels(image, rect), 20)
        dialog.close()

    def test_both_gui_roots_native_dialogs_and_disabled_buttons(self):
        for module in (team_client, team_admin):
            with self.subTest(module=module.__name__):
                self.inject_host_palette("dark")
                window = module.MainWindow(offline=True)
                self.addCleanup(window.deleteLater)
                window.show()
                self.app.processEvents()
                self.assertEqual(window.palette().color(QPalette.ColorRole.WindowText).name(), "#243449")
                box = QMessageBox(window)
                box.setText("重要提示")
                box.setInformativeText("端口转发状态需要确认。")
                box.setStandardButtons(QMessageBox.StandardButton.Ok)
                box.show()
                self.app.processEvents()
                self.assertEqual(box.palette().color(QPalette.ColorRole.Window).name(), "#edf2f8")
                self.assertEqual(box.palette().color(QPalette.ColorRole.WindowText).name(), "#243449")
                box.close()
                box.deleteLater()
                prompt = QInputDialog(window)
                prompt.setLabelText("目录名称")
                prompt.setTextValue("new-directory")
                prompt.show()
                self.app.processEvents()
                self.assertEqual(prompt.palette().color(QPalette.ColorRole.Window).name(), "#edf2f8")
                self.assertEqual(prompt.palette().color(QPalette.ColorRole.WindowText).name(), "#243449")
                prompt.close()
                prompt.deleteLater()
                menu = QMenu(window)
                menu.addAction("打开主窗口")
                menu.show()
                self.app.processEvents()
                self.assertEqual(menu.palette().color(QPalette.ColorRole.Window).name(), "#ffffff")
                self.assertEqual(menu.palette().color(QPalette.ColorRole.WindowText).name(), "#243449")
                menu.close()
                menu.deleteLater()
                disabled = window.enter if module is team_client else window.service_toggle
                disabled.setEnabled(False)
                self.assertFalse(disabled.isEnabled())
                color = disabled.palette().color(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText).name()
                if module is team_client:
                    self.assertEqual(color, "#93aecb")
                else:
                    self.assertEqual(color, "#53657e")
                if hasattr(window, "update_coordinator"):
                    window.update_coordinator.close()
                if module is team_client:
                    window.closing = True
                else:
                    window.closing = True
                    window.shutting_down = True
                window.close()
                self.app.processEvents()


if __name__ == "__main__":
    unittest.main(verbosity=2)
