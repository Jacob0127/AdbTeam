"""ADB Team 多人转发客户端。"""
import copy
import faulthandler
import json
import logging
import os
import queue
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

import paramiko
from PyQt6.QtCore import Qt, QObject, QLockFile, QTimer, QRectF, QUrl, pyqtSignal
from PyQt6.QtGui import QColor, QDesktopServices, QFont, QIcon, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QDialogButtonBox, QFormLayout, QFrame,
    QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMainWindow, QMenu,
    QMessageBox, QPushButton, QScrollArea, QSystemTrayIcon, QTabWidget,
    QStyle, QStyledItemDelegate, QStyleOptionViewItem,
    QTableWidget, QTableWidgetItem, QToolButton, QVBoxLayout, QWidget,
)
from team_link import HostKeyChanged, Link, NewHost, RequestError, TaskError, devices, login
from team_reconnect import ReconnectScheduler
from server_profile_dialog import ServerProfileDialog
from team_update import UpdateCoordinator, UpdateChecker, UpdateDialog, launch_installer
from team_config import (
    DEFAULT_INTERVAL, DEFAULT_SERVICE_DIR, current_username, default_profile, load_config,
    normalize_config, protect_secret, save_config, set_startup, unprotect_secret,
    validate_interval, validate_profile, validate_update_countdown,
)
from theme import BRAND_COLORS, TONES, apply_application_theme
from version import APP_VERSION


ROOT = Path.home() / ".adb-team"
CONFIG = ROOT / "client.json"
LOG_DIR = ROOT / "logs"
LOG_FILE = LOG_DIR / "client.log"
CRASH_FILE = LOG_DIR / "client-crash.log"
AUTO_UPDATE_STATE = ROOT / "auto-update-team.json"
LOG = logging.getLogger("adb-team.client")
CRASH_STREAM = None


def setup_logging():
    global CRASH_STREAM
    if getattr(setup_logging, "configured", False):
        return
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            LOG_FILE, maxBytes=2 * 1024 * 1024, backupCount=5, encoding="utf8")
    except OSError:
        return
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s [%(threadName)s] %(message)s"))
    LOG.setLevel(logging.INFO)
    LOG.propagate = False
    LOG.addHandler(handler)
    try:
        CRASH_STREAM = CRASH_FILE.open("a", encoding="utf8")
        faulthandler.enable(CRASH_STREAM, all_threads=True)
    except OSError:
        CRASH_STREAM = None

    def exception_hook(exc_type, exc_value, traceback):
        LOG.critical("未捕获异常", exc_info=(exc_type, exc_value, traceback))
        sys.__excepthook__(exc_type, exc_value, traceback)

    def thread_exception_hook(args):
        LOG.critical(
            "线程 %s 未捕获异常", getattr(args.thread, "name", "unknown"),
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    sys.excepthook = exception_hook
    if hasattr(threading, "excepthook"):
        threading.excepthook = thread_exception_hook
    setup_logging.configured = True
    LOG.info("客户端日志已启动 version=%s pid=%s frozen=%s", APP_VERSION,
             os.getpid(), bool(getattr(sys, "frozen", False)))


class Signals(QObject):
    status = pyqtSignal(str, dict)
    note = pyqtSignal(str, str, bool)
    lease = pyqtSignal(str, int)
    host = pyqtSignal(str, str)
    host_changed = pyqtSignal(str, str, str)
    done = pyqtSignal(str, int)
    devices = pyqtSignal(str, str, str)
    interrupted = pyqtSignal(str, int, object)
    reconnect_failed = pyqtSignal(str, int, object)
    restored = pyqtSignal(str, int, int)
    terminal = pyqtSignal(str, int, str)


class LoginRequest:
    """In-memory login state for one user attempt across an SSH host-key confirmation."""

    def __init__(self):
        self.active = False
        self.endpoint = ""
        self.save_choice = False
        self.prompted = False
        self.resume_after_host_confirmation = False


class SessionState:
    """Runtime state for one independent server connection."""

    def __init__(self, endpoint):
        self.endpoint = endpoint
        self.worker = None
        self.port = 0
        self.pending = False
        self.auth = False
        self.snapshot = {}
        self.new_key = ""
        self.changed_key = ""
        self.expected_key = ""
        self.last_error = False
        self.login_succeeded = False
        self.pending_password = ""
        self.auto_connect_after_switch = False
        self.login_request = LoginRequest()
        self.note_text = ""
        self.note_error = False
        self.worker_generation = 0
        self.reconnect_active = False
        self.reconnect_exhausted = False
        self.reconnect_attempt = 0
        self.reconnect_max = 0
        self.reconnect_cancelled = False
        self.reconnect_in_flight = False


class Worker(threading.Thread):
    """Perform one login/forward attempt, then exit or stay as the active session."""

    # With no live control channel there is no framed message to poll. Wait on
    # the command queue instead, bounding cancellation latency without turning
    # an idle thread into a polling loop. A live control channel keeps the
    # short non-blocking recv_ready cadence because queue.Queue cannot wait on
    # a socket and commands at the same time without another resident thread.
    ACTIVE_CONTROL_POLL_SECONDS = 0.25
    _STOP_WAKE = object()

    def __init__(self, cfg, signals, generation=0, resume=None):
        super().__init__(daemon=True)
        self.cfg = cfg
        self.signals = signals
        self.generation = int(generation)
        self.endpoint = str(cfg.get("session_endpoint") or
                            "%s:%s" % (cfg.get("host", ""), cfg.get("ssh_port", 22)))
        self.commands = queue.Queue()
        self.stop = self._cancellable_event()
        self.resume = dict(resume) if isinstance(resume, dict) else None
        self.serial = str(self.resume.get("serial") or "") if self.resume else ""
        self.restored = False

    def _cancellable_event(self):
        """Event that queues a wake token so a blocked cycle observes stop at once."""
        event = threading.Event()
        original_set = event.set

        def set_and_wake():
            was_set = event.is_set()
            original_set()
            if not was_set:
                self.commands.put((self._STOP_WAKE, None, ""))

        event.set = set_and_wake
        return event

    def error(self, text):
        LOG.warning("后台提示：%s", text)
        self.signals.note.emit(self.endpoint, text, True)

    def _recovery_failed(self, reason, retryable=True):
        self.signals.reconnect_failed.emit(
            self.endpoint, self.generation,
            {"reason": str(reason or "自动重连失败"), "retryable": bool(retryable)})

    def _restore(self, link):
        old = self.resume or {}
        port = int(old.get("port") or 0)
        token = str(old.get("resume") or "")
        try:
            return link.attach(self.serial, port=port, resume=token), port
        except RequestError as exc:
            # The server keeps resumable tokens only in memory. After a service
            # restart the token is gone, but the original port may be free again.
            if "原转发已结束或已被接管" not in str(exc):
                raise
            LOG.info("原恢复凭据已失效，尝试保留端口 endpoint=%s port=%s", self.endpoint, port)
        try:
            # Normal (non-forced) attachment is safe: an occupied port is rejected.
            return link.attach(self.serial, port=port), port
        except RequestError as exc:
            message = str(exc)
            if not any(part in message for part in ("已由", "被其他程序占用")):
                raise
            LOG.info("原端口已被占用，改由原协议自动分配 endpoint=%s", self.endpoint)
            return link.attach(self.serial, port=None), port

    def cycle(self, link):
        next_status = time.monotonic() + 3
        while not self.stop.is_set():
            now = time.monotonic()
            if now >= next_status:
                # A status request is also the service-liveness check. Its error
                # escapes cycle so an originally leased session enters recovery.
                self.signals.status.emit(self.endpoint, link.status())
                next_status = time.monotonic() + 3
            control_active = getattr(link, "control", None) is not None
            if control_active:
                link.tick(self.serial, self.error)
            wait_seconds = max(0.01, next_status - time.monotonic())
            if control_active:
                wait_seconds = min(self.ACTIVE_CONTROL_POLL_SECONDS, wait_seconds)
            try:
                command, port, expected = self.commands.get(timeout=wait_seconds)
            except queue.Empty:
                continue
            if command is self._STOP_WAKE:
                continue
            next_status = 0
            if command == "release":
                link.release()
                self.signals.lease.emit(self.endpoint, 0)
                self.signals.note.emit(self.endpoint, "已断开转发，端口已释放", False)
            elif command == "connect":
                # 建立转发前检查本机 ADB，尤其不能因本机配置错误中断同事的工作。
                try:
                    self.serial, warning = devices(self.cfg["adb"])
                    self.signals.devices.emit(self.endpoint, self.serial, warning)
                    if self.stop.is_set():
                        return
                    grant = link.attach(self.serial, port, expected)
                    self.signals.lease.emit(self.endpoint, grant["port"])
                    self.signals.note.emit(
                        self.endpoint, "转发已建立。请在服务器上执行下方命令", False)
                except Exception as exc:
                    self.error(str(exc) if isinstance(exc, RequestError) else
                               "建立转发失败：%s" % exc)
                    self.signals.lease.emit(self.endpoint,
                                            link.lease["port"] if link.lease else 0)

    def run(self):
        LOG.info("SSH 工作线程启动 host=%s user=%s generation=%s recovery=%s",
                 self.cfg.get("host"), self.cfg.get("ssh_user"), self.generation,
                 bool(self.resume))
        ssh = link = None
        try:
            ssh = login(self.cfg)
            if self.stop.is_set():
                return
            link = Link(ssh, self.cfg)
            status = link.status()
            if self.stop.is_set():
                return
            self.signals.status.emit(self.endpoint, status)
            if self.resume:
                grant, previous_port = self._restore(link)
                if self.stop.is_set():
                    return
                self.restored = True
                self.signals.lease.emit(self.endpoint, grant["port"])
                if grant["port"] == previous_port:
                    message = "已自动重连，继续使用端口 %s" % grant["port"]
                else:
                    message = "已自动重连，原端口不可用，现使用端口 %s" % grant["port"]
                self.signals.note.emit(self.endpoint, message, False)
                self.signals.restored.emit(
                    self.endpoint, self.generation, grant["port"])
            else:
                self.signals.note.emit(
                    self.endpoint, "服务器已连接，请选择一个端口", False)
            self.cycle(link)
        except NewHost as exc:
            if self.resume:
                self._recovery_failed("服务器 SSH 主机指纹需要人工确认", retryable=False)
            else:
                self.signals.host.emit(self.endpoint, str(exc))
                # The host-key confirmation prompt is driven by done.
        except HostKeyChanged as exc:
            if self.resume:
                self._recovery_failed("服务器 SSH 主机指纹发生变化，需要人工确认", retryable=False)
            else:
                LOG.warning("SSH 主机指纹变化 host=%s expected=%s actual=%s",
                            self.cfg.get("host"), exc.expected, exc.actual)
                self.signals.host_changed.emit(self.endpoint, exc.expected, exc.actual)
        except paramiko.AuthenticationException:
            if self.resume:
                self._recovery_failed("自动重连时 SSH 认证失败", retryable=False)
            else:
                LOG.warning("SSH 认证失败 host=%s user=%s",
                            self.cfg.get("host"), self.cfg.get("ssh_user"))
                self.error("SSH 登录失败，请检查账号、密码或私钥")
        except RequestError as exc:
            if "已由" in str(exc) and ("接管" in str(exc) or "停止转发" in str(exc)):
                LOG.info("转发被接管，停止自动重连 endpoint=%s reason=%s",
                         self.endpoint, exc)
                self.signals.terminal.emit(self.endpoint, self.generation, str(exc))
                return
            if link and link.lease and not self.stop.is_set():
                self.signals.interrupted.emit(
                    self.endpoint, self.generation,
                    dict(link.lease, serial=self.serial, reason=str(exc)))
            elif self.resume:
                LOG.info("自动重连尝试未恢复 endpoint=%s reason=%s", self.endpoint, exc)
                self._recovery_failed(str(exc))
            else:
                LOG.warning("SSH 连接请求失败：%s", exc)
                self.error(str(exc))
        except TaskError as exc:
            # TaskError derives from RequestError but is normally handled by the
            # server-management paths; keep the recovery distinction explicit.
            if self.resume:
                self._recovery_failed(str(exc))
            else:
                self.error(str(exc))
        except Exception as exc:
            terminal_takeover = (type(exc).__name__ == "LeaseTaken" or
                                 "已由" in str(exc) and "接管" in str(exc))
            if terminal_takeover:
                LOG.info("转发被接管，停止自动重连 endpoint=%s reason=%s", self.endpoint, exc)
                self.signals.terminal.emit(self.endpoint, self.generation, str(exc))
            elif link and link.lease and not self.stop.is_set():
                LOG.info("连接意外中断，交由事件循环恢复 endpoint=%s reason=%s",
                         self.endpoint, exc)
                self.signals.interrupted.emit(
                    self.endpoint, self.generation,
                    dict(link.lease, serial=self.serial, reason=str(exc)))
            elif self.resume:
                LOG.info("自动重连尝试异常 endpoint=%s reason=%s", self.endpoint, exc)
                self._recovery_failed("自动重连失败：%s" % exc)
            elif not self.stop.is_set():
                LOG.exception("SSH 工作线程异常")
                self.error("连接失败：%s" % exc)
        finally:
            if link and self.stop.is_set():
                link.release()
            if ssh:
                ssh.close()
            LOG.info("SSH 工作线程结束 host=%s generation=%s",
                     self.cfg.get("host"), self.generation)
            self.signals.done.emit(self.endpoint, self.generation)



STYLE = """
QWidget { font:13px 'Microsoft YaHei UI'; color:#243449; }
QMainWindow, QWidget#root, QWidget#shell { background:#edf2f8; }
QTabWidget#mainTabs::pane { border:0; background:#f2f5fa; }
QTabBar { background:#e7eef7; }
QTabBar::tab {
    background:transparent; color:#64748b; padding:10px 28px;
    border:none; border-bottom:3px solid transparent; font-weight:600;
}
QTabBar::tab:hover { background:#eff5fc; color:#1d55bd; }
QTabBar::tab:selected {
    background:#f2f5fa; color:#1d55bd; border-bottom:3px solid #2563eb;
    font-weight:700;
}
QFrame#sidebar { background:#10233b; border:none; }
QWidget#content { background:#f2f5fa; }
QFrame#board { background:#ffffff; border:1px solid #dfe7f1; border-radius:14px; }
QFrame#deviceStrip { background:#ffffff; border:1px solid #dfe7f1; border-radius:13px; }
QFrame#statusPill { background:#ffffff; border:1px solid #dfe7f1; border-radius:16px; }
QFrame#statusPill[tone="busy"] { background:#eef5ff; border-color:#c9defc; }
QFrame#statusPill[tone="online"] { background:#e7f7ef; border-color:#b8e4d1; }
QFrame#statusPill[tone="error"] { background:#fdeeee; border-color:#f4c9c9; }
QFrame#statusPill[tone="busy"] QLabel#stateText { color:#1d55bd; }
QFrame#statusPill[tone="online"] QLabel#stateText { color:#0b7a57; }
QFrame#statusPill[tone="error"] QLabel#stateText { color:#b42318; }
QFrame#statusPill[tone="busy"] QLabel#stateDot { color:#3b82f6; }
QFrame#statusPill[tone="online"] QLabel#stateDot { color:#0b7a57; }
QFrame#statusPill[tone="error"] QLabel#stateDot { color:#ef4444; }
QFrame#commandBar { background:#ffffff; border:1px solid #dfe7f1; border-radius:13px; }
QLabel { background:transparent; border:0; }
QLabel#brand { font-size:21px; font-weight:700; color:#ffffff; }
QLabel#pageTitle { font-size:26px; font-weight:700; color:#12233b; }
QLabel#pageSubtitle { font-size:12px; color:#5f7189; }
QLabel#sectionTitle { font-size:12px; font-weight:700; color:#d7e5f5; }
QLabel#boardTitle { font-size:16px; font-weight:700; color:#1c2f4a; }
QLabel#boardInfo { font-size:12px; color:#5f7189; }
QLabel#stripTitle { font-size:12px; font-weight:700; color:#31445f; }
QLabel#stripText { font-size:12px; color:#5f7189; }
QLabel#stateText { font-size:12px; font-weight:600; color:#64748b; }
QLabel#stateDot { color:#5f7189; font-size:12px; }
QLabel#deviceDot { color:#0ea5a4; font-size:12px; }
QLabel#commandTitle { font-size:13px; font-weight:700; color:#31445f; }
QLabel#commandInfo { font-size:12px; color:#5f7189; }
QLabel#emptyState { font-size:13px; color:#5f7189; }
QLabel#sidebarHint { font-size:12px; color:#8ba3bd; }
QLabel#sidebarLabel { font-size:11px; color:#8ba3bd; }
QLabel#serverName { font-weight:600; font-size:13px; color:#e2edf8; }
QLabel#serverName[selected="true"] { color:#ffffff; }
QLabel#serverHost { font-size:11px; color:#90a9c4; }
QLabel#serverDot { font-size:12px; color:#6a8db2; }
QLabel#serverDot[selected="true"] { color:#60a5fa; }
QLabel#serverDot[online="true"] { color:#34d399; }
QLabel#userName { font-size:12px; font-weight:600; color:#eaf3ff; }
QLabel#title { font-size:17px; font-weight:700; color:#1c2f4a; }
QLabel#small { color:#5f7189; font-size:13px; }
QLabel#mono {
    font:14px Consolas; color:#dbe7f5; background:#0f1e33;
    border:1px solid #223b5a; border-radius:10px; padding:10px 12px;
}
QLabel#command {
    font:14px Consolas; color:#dbe7f5; background:#0f1e33;
    border:1px solid #223b5a; border-radius:10px; padding:12px 14px;
}
QLabel#dialogTitle { font-size:20px; font-weight:700; color:#152740; }
QLabel#dialogText { font-size:13px; color:#5f7189; }
QLabel#dialogError { font-size:13px; color:#b42318; background:#fff1f0;
                     border:1px solid #f5b5ad; border-radius:8px; padding:8px 10px; }
QLabel#serviceMetric { font-size:18px; font-weight:700; color:#1c2f4a; }
QLabel#serviceMetricLabel { font-size:11px; color:#5f7189; }
QLineEdit {
    border:1px solid #d5dfec; background:#f8fafd; padding:9px 11px; border-radius:9px;
    color:#243449;
    selection-background-color:#2563eb; selection-color:#ffffff;
}
QLineEdit:focus { border-color:#4c84e8; background:#ffffff; }
QLineEdit:disabled { background:#eef2f7; color:#53657e; }
QCheckBox { color:#344966; spacing:7px; }
QPushButton {
    background:#ffffff; border:1px solid #d7e1ee; border-radius:9px;
    padding:8px 14px; color:#33465f; font-weight:600;
}
QPushButton:hover { background:#f5f9ff; border-color:#aac5ee; color:#1f5fd1; }
QPushButton:pressed { background:#eaf2ff; }
QPushButton#primary {
    background:#2563eb; border-color:#2563eb; color:#ffffff;
    font-weight:700; padding:9px 15px;
}
QPushButton#primary:hover { background:#1d4ed8; border-color:#1d4ed8; }
QPushButton#secondary {
    background:#eef5ff; border:1px solid #d4e4ff; color:#1e5cc9; padding:7px 12px;
}
QPushButton#secondary:hover { background:#e2efff; border-color:#adc9fa; color:#1849a9; }
QPushButton#free {
    color:#0d7a58; background:#ecf9f3; border:1px solid #c4ebda; padding:2px 8px;
}
QPushButton#free:hover { background:#e0f6ec; border-color:#98dcc1; color:#0a684a; }
QPushButton#danger {
    color:#b9382a; background:#fff2f0; border:1px solid #ffd9d4; padding:2px 8px;
}
QPushButton#danger:hover { background:#ffe7e2; border-color:#ffc1b8; color:#9f2b1f; }
QPushButton#dangerSmall {
    background:#fff3f1; border:1px solid #ffdad5; color:#b83a2c; padding:5px 10px;
}
QPushButton#dangerSmall:hover { background:#ffe9e4; border-color:#ffc4bb; color:#9e2d20; }
QPushButton#ghostSmall {
    background:transparent; border:1px solid transparent; color:#5a6d85;
    padding:5px 9px; font-weight:500;
}
QPushButton#ghostSmall:hover { background:#edf4fc; border-color:#d9e4f2; color:#2a5cb0; }
QPushButton#icon {
    border:1px solid #d7e1ee; background:#ffffff; color:#445a75;
    border-radius:9px; padding:0;
}
QPushButton#icon:hover { background:#eef5ff; border-color:#9cbbe9; color:#2563eb; }
QPushButton#text { border:none; background:transparent; color:#1e5cc9; padding:5px 6px; }
QPushButton#text:hover { background:#edf4ff; }
QPushButton:disabled, QPushButton#primary:disabled, QPushButton#secondary:disabled,
QPushButton#free:disabled, QPushButton#danger:disabled, QPushButton#dangerSmall:disabled,
QPushButton#text:disabled {
    background:#eef2f7; color:#53657e; border-color:#cbd5e1;
}
QPushButton#choice {
    text-align:left; padding:12px 14px; font-weight:600; color:#1e5cc9;
    background:#f5f9ff; border:1px solid #cadcf8;
}
QPushButton#choice:hover { background:#eaf3ff; border-color:#9bbcf2; }
QPushButton#choiceDanger {
    text-align:left; padding:12px 14px; font-weight:600; color:#b83a2c;
    background:#fff7f5; border:1px solid #f3d8d2;
}
QPushButton#choiceDanger:hover { background:#ffede8; border-color:#eabfb5; }
QTableWidget {
    border:none; background:#ffffff; alternate-background-color:#fafcff; outline:none;
    gridline-color:transparent; font-size:13px;
    selection-background-color:#e8f2ff; selection-color:#17396b;
}
QTableWidget::item { border-bottom:1px solid #eef2f8; padding:0 8px; }
QHeaderView { background:transparent; }
QHeaderView::section {
    color:#5b6d86; background:#f7f9fc; font-size:12px; font-weight:600;
    border:none; border-right:1px solid #e1e9f3; border-bottom:1px solid #dfe7f1;
    padding:10px 6px;
}
QHeaderView::section:last { border-right:none; }
QHeaderView::section:hover { background:#edf4ff; color:#1d55bd; }
QTableCornerButton::section { background:#f7f9fc; border:none; }
QScrollArea { border:none; background:transparent; }
QScrollBar:vertical { background:transparent; width:9px; margin:2px; }
QScrollBar::handle:vertical { background:#c8d3e2; min-height:36px; border-radius:4px; }
QScrollBar::handle:vertical:hover { background:#a9bacf; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height:0; }
QScrollBar:horizontal { background:transparent; height:9px; margin:2px; }
QScrollBar::handle:horizontal { background:#c8d3e2; min-width:36px; border-radius:4px; }
QScrollBar::handle:horizontal:hover { background:#a9bacf; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width:0; }
QFrame#userRow { background:#142a44; border:1px solid #254465; border-radius:10px; }
QFrame#dialogCard { background:#ffffff; border:1px solid #dfe7f1; border-radius:14px; }
QFrame#serverRow { background:#17304d; border:1px solid #244565; border-radius:11px; }
QFrame#serverRow:hover { background:#1c3859; border-color:#3b6694; }
QFrame#serverRow[selected="true"] { background:#1d456d; border:1px solid #4d8ad0; }
QFrame#serverRow[connected="true"][selected="false"] { background:#173b5d; border-color:#3b7dc4; }
QFrame#serverRow[connected="true"][selected="false"]:hover { background:#1c446c; border-color:#5b9ada; }
QFrame#serverRow[inUse="true"] { background:#1b446b; border:1px solid #60a5fa; }
QFrame#serverRow[inUse="true"]:hover { background:#1d4a74; border-color:#7ab7ff; }
QScrollArea#serverScroll, QScrollArea#serverScroll > QWidget, QWidget#serverHost {
    background:transparent; border:none;
}
QFrame#sidebar QPushButton#primary:disabled {
    background:#1b344f; color:#93aecb; border-color:#294766;
}
QFrame#sidebar QPushButton#icon {
    background:#17304d; border:1px solid #2a4a6c; border-radius:8px;
    color:#d6e6f7; padding:0;
}
QFrame#sidebar QPushButton#icon:hover {
    background:#23486f; border-color:#4d7ba8; color:#ffffff;
}
QFrame#sidebar QPushButton#icon:pressed { background:#1b3b5d; }
QFrame#sidebar QPushButton#selectAll {
    background:#17304d; border:1px solid #2a4a6c; border-radius:8px;
    color:#d6e6f7; padding:0; font-size:12px; font-weight:600;
}
QFrame#sidebar QPushButton#selectAll:hover {
    background:#23486f; border-color:#4d7ba8; color:#ffffff;
}
QFrame#sidebar QPushButton#selectAll[checkedAll="true"] {
    background:#1f4e7f; border-color:#4d82b8; color:#ffffff;
}
QFrame#sidebar QPushButton#icon:disabled {
    background:#142a44; border-color:#213c58; color:#7d97b5;
}
QFrame#sidebar QPushButton#sidebarButton {
    background:#17304d; border:1px solid #294b6c; color:#dce9f7;
    font-weight:600; border-radius:9px; padding:9px 12px;
}
QFrame#sidebar QPushButton#sidebarButton:hover {
    background:#21486f; border-color:#4c7aa8; color:#ffffff;
}
QFrame#sidebar QPushButton#sidebarButton:pressed { background:#1b3b5d; }
QFrame#sidebar QScrollBar::handle:vertical { background:#335573; }
QFrame#sidebar QScrollBar::handle:vertical:hover { background:#4a749b; }
QFrame#sidebar QCheckBox { color:#a9bfd6; }
QToolTip { background:#11243c; color:#f2f7ff; padding:6px 8px; border:1px solid #2a4668; }
QMenu { background:#ffffff; border:1px solid #dbe4f0; padding:6px; }
QMenu::item { padding:7px 18px; border-radius:6px; }
QMenu::item:selected { background:#eaf3ff; color:#1e5bc6; }
"""


def badge_icon():
    pix = QPixmap(96, 96)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#235dd9"))
    p.drawRoundedRect(0, 0, 96, 96, 23, 23)
    p.setPen(QPen(QColor("white"), 7, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    p.drawLine(21, 32, 73, 32)
    p.drawLine(60, 19, 73, 32)
    p.drawLine(60, 45, 73, 32)
    p.setPen(QPen(QColor("#91f4dc"), 7, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    p.drawLine(23, 64, 75, 64)
    p.drawLine(23, 64, 36, 51)
    p.drawLine(23, 64, 36, 77)
    p.end()
    return QIcon(pix)


def label(text, kind=""):
    obj = QLabel(text)
    obj.setTextFormat(Qt.TextFormat.PlainText)
    obj.setObjectName(kind)
    return obj


def button(text, slot, kind=""):
    btn = QPushButton(text)
    btn.setObjectName(kind)
    btn.clicked.connect(slot)
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    return btn


def card(parent, stretch=0):
    widget = QFrame()
    widget.setObjectName("card")
    parent.addWidget(widget, stretch)
    layout = QVBoxLayout(widget)
    layout.setContentsMargins(18, 16, 18, 16)
    layout.setSpacing(10)
    return layout


class PortTableWidget(QTableWidget):
    """端口表：用细列线标记列边界，保持与管理端一致的清爽风格。"""

    def paintEvent(self, event):
        super().paintEvent(event)
        viewport = self.viewport()
        painter = QPainter(viewport)
        painter.setPen(QPen(QColor("#e1e9f3"), 1))
        height = viewport.height()
        width = viewport.width()
        for column in range(self.model().columnCount() - 1):
            x = self.columnViewportPosition(column) + self.columnWidth(column) - 1
            if 0 <= x < width:
                painter.drawLine(x, 0, x, height)
        painter.end()


class PortItemDelegate(QStyledItemDelegate):
    """把端口状态绘制成带圆点的彩色胶囊标签。"""

    STATUS_STYLES = {
        "空闲": TONES["success"],
        "使用中": TONES["warning"],
        "我的转发": TONES["blue"],
        "外部占用": TONES["neutral"],
    }

    def paint(self, painter, option, index):
        if index.column() != 1:
            super().paint(painter, option, index)
            return
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        text = str(opt.text or "—")
        opt.text = ""
        widget = opt.widget
        style = widget.style() if widget is not None else QApplication.style()
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, widget)
        tone = self.STATUS_STYLES.get(text, TONES["neutral"])
        background, border, foreground = tone.background, tone.border, tone.foreground
        font = QFont(opt.font)
        font.setPixelSize(12)
        font.setWeight(QFont.Weight.DemiBold)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setFont(font)
        metrics = painter.fontMetrics()
        text_width = metrics.horizontalAdvance(text)
        dot = 6.0
        gap = 5.0
        available = max(44.0, option.rect.width() - 8.0)
        pill_width = min(max(52.0, dot + gap + text_width + 18.0), available)
        pill_height = 24.0
        rect = QRectF(
            option.rect.center().x() - pill_width / 2.0 + 0.5,
            option.rect.center().y() - pill_height / 2.0 + 0.5,
            pill_width, pill_height)
        painter.setPen(QPen(QColor(border), 1))
        painter.setBrush(QColor(background))
        painter.drawRoundedRect(rect, 12, 12)
        content_width = dot + gap + text_width
        left = rect.center().x() - content_width / 2.0
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(foreground))
        painter.drawEllipse(QRectF(left, rect.center().y() - dot / 2.0, dot, dot))
        text_rect = QRectF(left + dot + gap, rect.top(),
                           text_width + 2.0, rect.height())
        painter.setPen(QColor(foreground))
        painter.drawText(text_rect,
                         int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
                         text)
        painter.restore()


class MainWindow(QMainWindow):
    def __init__(self, offline=False):
        super().__init__()
        apply_application_theme(QApplication.instance())
        self.setWindowTitle("ADB Team %s  ·  多人设备转发" % APP_VERSION)
        self.setWindowIcon(badge_icon())
        self.resize(1380, 840)
        self.setMinimumSize(1080, 700)
        self.setStyleSheet(STYLE)
        self.closing = False
        self.fetching = False
        self.cfg = load_config(CONFIG) if not offline else normalize_config({})
        self.options = self.cfg["options"]
        self.tray = None
        self.sessions = {}
        self.bridge = Signals()
        self.bridge.note.connect(self.on_session_note)
        self.bridge.lease.connect(self.on_session_lease)
        self.bridge.status.connect(self.on_session_status)
        self.bridge.devices.connect(self.on_session_devices)
        self.bridge.host.connect(self.on_session_host)
        self.bridge.host_changed.connect(self.on_session_host_changed)
        self.bridge.done.connect(self.on_session_done)
        self.bridge.interrupted.connect(self.on_session_interrupted)
        self.bridge.reconnect_failed.connect(self.on_reconnect_failed)
        self.bridge.restored.connect(self.on_reconnect_restored)
        self.bridge.terminal.connect(self.on_session_terminal)
        self.pending_login = False
        self.pending_connect_endpoint = ""
        self.pending_update = None
        self.reconnect = ReconnectScheduler(self)
        self.reconnect.retry_due.connect(self.on_reconnect_due)
        self.reconnect.waiting.connect(self.on_reconnect_waiting)
        self.reconnect.exhausted.connect(self.on_reconnect_exhausted)
        self.update_coordinator = UpdateCoordinator(
            "team", APP_VERSION, AUTO_UPDATE_STATE, parent=self,
            countdown=self.options["update_countdown_seconds"], offline=offline,
            background_provider=self.update_background_allowed)
        self.updater = self.update_coordinator.checker
        self.update_coordinator.checkingChanged.connect(self.on_update_checking)
        self.update_coordinator.stateChanged.connect(self.on_update_state)
        self.update_coordinator.updateAvailable.connect(self.on_update_available)
        self.update_coordinator.manualMessage.connect(self.on_update_message)
        self.update_coordinator.promptOpened.connect(self.on_update_prompt)
        self.update_coordinator.installerStarted.connect(self.on_update_installing)
        self.server_checks = []
        self.server_row_widgets = []
        self.profile_edits = {}
        self.notified_to_tray = False
        self.device_set = None
        self.build()
        self.apply_active_session()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.check_devices)
        self.health_timer = QTimer(self)
        self.health_timer.timeout.connect(self.log_health)
        self.refresh_profiles()
        self.load_profile(self.current_profile())
        if not offline:
            self.timer.start(int(self.options["device_interval"]) * 1000)
            self.health_timer.start(60 * 1000)
            self.setup_tray()
            self.check_devices()
            self.update_coordinator.start()

    # ------------------------------------------------------- 多服务器会话状态

    def current_endpoint(self):
        profile = self.current_profile()
        return self.profile_endpoint(profile) if profile else ""

    def get_session(self, endpoint, create=False):
        endpoint = str(endpoint or "")
        state = self.sessions.get(endpoint)
        if state is None and create and endpoint:
            state = SessionState(endpoint)
            self.sessions[endpoint] = state
        return state

    def active_session(self, create=False):
        return self.get_session(self.current_endpoint(), create=create)

    def profile_index_by_endpoint(self, endpoint):
        for index, profile in enumerate(self.cfg.get("servers", [])):
            if self.profile_endpoint(profile) == endpoint:
                return index
        return -1

    def profile_for_endpoint(self, endpoint):
        index = self.profile_index_by_endpoint(endpoint)
        return self.cfg["servers"][index] if index >= 0 else {}

    def session_in_use(self, state):
        return bool(state and (state.worker is not None or state.auth or
                               state.port or state.pending or
                               state.reconnect_active or state.reconnect_exhausted))

    @property
    def worker(self):
        state = self.active_session()
        return state.worker if state else None

    @worker.setter
    def worker(self, value):
        state = self.active_session(create=True)
        if state is not None:
            state.worker = value

    @property
    def port(self):
        state = self.active_session()
        return state.port if state else 0

    @port.setter
    def port(self, value):
        state = self.active_session(create=True)
        if state is not None:
            state.port = int(value)

    @property
    def pending(self):
        state = self.active_session()
        return state.pending if state else False

    @pending.setter
    def pending(self, value):
        state = self.active_session(create=True)
        if state is not None:
            state.pending = bool(value)

    @property
    def auth(self):
        state = self.active_session()
        return state.auth if state else False

    @auth.setter
    def auth(self, value):
        state = self.active_session(create=True)
        if state is not None:
            state.auth = bool(value)

    @property
    def snapshot(self):
        state = self.active_session()
        return state.snapshot if state else {}

    @snapshot.setter
    def snapshot(self, value):
        state = self.active_session(create=True)
        if state is not None:
            state.snapshot = value

    @property
    def new_key(self):
        state = self.active_session()
        return state.new_key if state else ""

    @new_key.setter
    def new_key(self, value):
        state = self.active_session(create=True)
        if state is not None:
            state.new_key = str(value or "")

    @property
    def last_error(self):
        state = self.active_session()
        return state.last_error if state else False

    @last_error.setter
    def last_error(self, value):
        state = self.active_session(create=True)
        if state is not None:
            state.last_error = bool(value)

    @property
    def login_succeeded(self):
        state = self.active_session()
        return state.login_succeeded if state else False

    @login_succeeded.setter
    def login_succeeded(self, value):
        state = self.active_session(create=True)
        if state is not None:
            state.login_succeeded = bool(value)

    @property
    def pending_password(self):
        state = self.active_session()
        return state.pending_password if state else ""

    @pending_password.setter
    def pending_password(self, value):
        state = self.active_session(create=True)
        if state is not None:
            state.pending_password = str(value or "")

    @property
    def auto_connect_after_switch(self):
        state = self.active_session()
        return state.auto_connect_after_switch if state else False

    @auto_connect_after_switch.setter
    def auto_connect_after_switch(self, value):
        state = self.active_session(create=True)
        if state is not None:
            state.auto_connect_after_switch = bool(value)

    @property
    def login_request(self):
        state = self.active_session()
        return state.login_request if state else LoginRequest()

    @login_request.setter
    def login_request(self, value):
        state = self.active_session(create=True)
        if state is not None:
            state.login_request = value

    @property
    def connected_endpoint(self):
        state = self.active_session()
        return state.endpoint if self.session_in_use(state) else ""

    @property
    def connected_index(self):
        state = self.active_session()
        if not self.session_in_use(state):
            return None
        index = int(self.cfg.get("active", -1))
        return index if index >= 0 else None

    def multi_server_enabled(self):
        return bool(self.options.get("multi_server", False))

    def schedule_single_connect(self, endpoint):
        self.pending_connect_endpoint = endpoint
        QTimer.singleShot(0, self.start_pending_single_connect)

    def start_pending_single_connect(self):
        target = self.pending_connect_endpoint
        if not target:
            return
        if self.multi_server_enabled():
            self.pending_connect_endpoint = ""
            self.start_login_for(target)
            return
        blockers = [state for state in self.sessions.values()
                    if state.endpoint != target and self.session_in_use(state)]
        if blockers:
            return
        self.pending_connect_endpoint = ""
        self.start_login_for(target)

    def enforce_single_server_mode(self):
        active = self.current_endpoint()
        for endpoint, state in list(self.sessions.items()):
            if endpoint == active:
                continue
            if state.reconnect_active or state.reconnect_exhausted:
                self.cancel_reconnect(endpoint, "切换服务器，已取消原会话自动重连")
            if state.worker is not None:
                state.worker.stop.set()
                state.pending = True
            elif state.auth or state.port or state.pending:
                state.auth = False
                state.port = 0
                state.pending = False
                state.snapshot = {}
        self.style_server_rows()
        self.update_tray_tooltip()

    def build(self):
        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        shell = QWidget()
        shell.setObjectName("shell")
        columns = QHBoxLayout(shell)
        columns.setContentsMargins(0, 0, 0, 0)
        columns.setSpacing(0)
        self.tabs = QTabWidget()
        self.tabs.setObjectName("mainTabs")
        self.tabs.addTab(shell, "端口转发")
        outer.addWidget(self.tabs)

        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(328)
        side = QVBoxLayout(sidebar)
        side.setContentsMargins(20, 22, 20, 20)
        side.setSpacing(14)
        columns.addWidget(sidebar)

        brand = QHBoxLayout()
        icon = label("")
        icon.setPixmap(self.windowIcon().pixmap(36, 36))
        brand.addWidget(icon)
        brand_text = QVBoxLayout()
        brand_text.setSpacing(1)
        brand_text.addWidget(label("ADB Team", "brand"))
        brand_text.addWidget(label("多人设备转发", "sidebarHint"))
        brand.addLayout(brand_text)
        brand.addStretch()
        side.addLayout(brand)

        section = QHBoxLayout()
        section.addWidget(label("服务器", "sectionTitle"))
        section.addStretch()
        self.select_all_button = button("全选", self.toggle_select_all_profiles,
                                       "selectAll")
        self.select_all_button.setFixedSize(64, 28)
        self.select_all_button.setToolTip("一键勾选全部服务器；再次点击取消全部勾选")
        section.addWidget(self.select_all_button)
        plus = button("+", self.new_profile, "icon")
        plus.setFixedSize(28, 28)
        plus.setToolTip("新增服务器连接")
        section.addWidget(plus)
        self.batch_delete = button("−", self.delete_selected_profiles, "icon")
        self.batch_delete.setFixedSize(28, 28)
        self.batch_delete.setToolTip("删除勾选的服务器")
        section.addWidget(self.batch_delete)
        side.addLayout(section)

        self.server_scroll = QScrollArea()
        self.server_scroll.setObjectName("serverScroll")
        self.server_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.server_scroll.setAutoFillBackground(False)
        self.server_scroll.viewport().setAutoFillBackground(False)
        self.server_scroll.setWidgetResizable(True)
        self.server_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.server_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.server_scroll.setMinimumHeight(180)
        self.server_host = QWidget()
        self.server_host.setObjectName("serverHost")
        self.server_host.setAutoFillBackground(False)
        self.server_rows = QVBoxLayout(self.server_host)
        self.server_rows.setContentsMargins(0, 0, 0, 0)
        self.server_rows.setSpacing(8)
        self.server_rows.addStretch()
        self.server_scroll.setWidget(self.server_host)
        side.addWidget(self.server_scroll, 1)
        self.server_summary = label("", "sidebarHint")
        self.server_summary.setWordWrap(True)
        side.addWidget(self.server_summary)

        user_row = QFrame()
        user_row.setObjectName("userRow")
        user_layout = QHBoxLayout(user_row)
        user_layout.setContentsMargins(11, 8, 11, 8)
        user_layout.setSpacing(7)
        user_layout.addWidget(label("当前用户", "sidebarLabel"))
        self.username = label(current_username(), "userName")
        self.username.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.username.setToolTip(current_username())
        user_layout.addWidget(self.username, 1)
        side.addWidget(user_row)

        self.enter = button("登录并查看端口", self.toggle, "primary")
        self.enter.setMinimumHeight(42)
        side.addWidget(self.enter)
        self.advanced = button("设置", self.settings, "sidebarButton")
        side.addWidget(self.advanced)
        self.update_button = button("检查更新",
                                    lambda: self.check_updates(auto=False),
                                    "sidebarButton")
        side.addWidget(self.update_button)

        content = QWidget()
        content.setObjectName("content")
        body = QVBoxLayout(content)
        body.setContentsMargins(26, 24, 26, 24)
        body.setSpacing(14)
        columns.addWidget(content, 1)

        header = QHBoxLayout()
        header.setSpacing(10)
        heading = QVBoxLayout()
        heading.setSpacing(1)
        heading.addWidget(label("设备端口", "pageTitle"))
        heading.addWidget(label("查看并使用团队成员共享的 Android 设备连接", "pageSubtitle"))
        header.addLayout(heading)
        header.addStretch()
        pill = QFrame()
        pill.setObjectName("statusPill")
        pill.setProperty("tone", "idle")
        self.status_pill = pill
        pill_layout = QHBoxLayout(pill)
        pill_layout.setContentsMargins(12, 6, 12, 6)
        pill_layout.setSpacing(6)
        pill_layout.addWidget(label("●", "stateDot"))
        self.state = label("未登录", "stateText")
        pill_layout.addWidget(self.state)
        header.addWidget(pill)
        body.addLayout(header)

        strip = QFrame()
        strip.setObjectName("deviceStrip")
        strip_layout = QHBoxLayout(strip)
        strip_layout.setContentsMargins(15, 10, 12, 10)
        strip_layout.setSpacing(9)
        strip_layout.addWidget(label("●", "deviceDot"))
        strip_copy = QVBoxLayout()
        strip_copy.setSpacing(1)
        strip_copy.addWidget(label("本机设备", "stripTitle"))
        self.device = label("正在检测…", "stripText")
        self.device.setWordWrap(True)
        strip_copy.addWidget(self.device)
        strip_layout.addLayout(strip_copy, 1)
        strip_layout.addWidget(button("刷新", self.check_devices, "ghostSmall"))
        body.addWidget(strip)

        board = QFrame()
        board.setObjectName("board")
        board_layout = QVBoxLayout(board)
        board_layout.setContentsMargins(0, 0, 0, 0)
        board_layout.setSpacing(0)
        board_header = QHBoxLayout()
        board_header.setContentsMargins(18, 16, 18, 12)
        board_header.setSpacing(8)
        board_header.addWidget(label("可用连接", "boardTitle"))
        board_header.addSpacing(10)
        self.summary = label("登录后自动刷新", "boardInfo")
        board_header.addWidget(self.summary)
        board_header.addStretch()
        self.refresh = button("刷新", lambda: self.send("refresh"), "ghostSmall")
        self.auto = button("自动分配", lambda: self.connect_port(None), "secondary")
        board_header.addWidget(self.refresh)
        board_header.addWidget(self.auto)
        board_layout.addLayout(board_header)

        self.table = PortTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["端口", "状态", "使用人", "计算机", "设备序列号", "操作"])
        self.table.verticalHeader().hide()
        self.table.setMouseTracking(True)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setItemDelegate(PortItemDelegate(self.table))
        table_header = self.table.horizontalHeader()
        table_header.setStretchLastSection(False)
        table_header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        for i, width in [(0, 72), (1, 92), (5, 156), (4, 180)]:
            table_header.setSectionResizeMode(i, QHeaderView.ResizeMode.Fixed)
            self.table.setColumnWidth(i, width)
        board_layout.addWidget(self.table, 1)
        self.empty = label("登录服务器后，这里会显示可用端口和使用人", "emptyState")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_box = QVBoxLayout(self.table.viewport())
        empty_box.addWidget(self.empty)
        body.addWidget(board, 1)

        command = QFrame()
        command.setObjectName("commandBar")
        command_layout = QVBoxLayout(command)
        command_layout.setContentsMargins(16, 13, 16, 13)
        command_layout.setSpacing(9)
        command_top = QHBoxLayout()
        command_top.addWidget(label("服务器命令", "commandTitle"))
        command_top.addStretch()
        self.copy = button("复制命令", self.copy_cmd, "ghostSmall")
        self.drop = button("断开转发", self.release, "dangerSmall")
        command_top.addWidget(self.copy)
        command_top.addWidget(self.drop)
        command_layout.addLayout(command_top)
        self.cmd = label("", "command")
        self.cmd.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        command_layout.addWidget(self.cmd)
        self.notice = label("关闭窗口后可选择在后台继续运行。", "commandInfo")
        self.notice.setWordWrap(True)
        command_layout.addWidget(self.notice)
        body.addWidget(command)

    def current_profile(self):
        servers = self.cfg.get("servers", [])
        index = int(self.cfg.get("active", -1))
        return servers[index] if 0 <= index < len(servers) else {}

    def profile_text(self, profile):
        return profile.get("name") or profile.get("host") or "新服务器"

    def profile_subtitle(self, profile):
        host = profile.get("host") or "未填写地址"
        user = profile.get("ssh_user") or "未填写账号"
        return "%s  ·  %s" % (host, user)

    def clear_server_rows(self):
        for widget in getattr(self, "server_row_widgets", []):
            widget.setParent(None)
            widget.deleteLater()
        self.server_row_widgets = []
        self.server_checks = []

    def style_server_rows(self):
        active = int(self.cfg.get("active", 0))
        for index, row in enumerate(self.server_row_widgets):
            if index >= len(self.cfg["servers"]):
                continue
            selected = index == active
            profile = self.cfg["servers"][index]
            endpoint = self.profile_endpoint(profile)
            state = self.sessions.get(endpoint)
            in_use = self.session_in_use(state)
            row.setProperty("selected", selected)
            row.setProperty("connected", in_use)
            row.setProperty("inUse", in_use and selected)
            row.style().unpolish(row)
            row.style().polish(row)
            dot = getattr(row, "server_dot", None)
            if dot is not None:
                dot.setText("●" if selected else "○")
                dot.setProperty("selected", selected or in_use)
                dot.setProperty("online", bool(state and state.port > 0))
                dot.style().unpolish(dot)
                dot.style().polish(dot)
            title = getattr(row, "server_title", None)
            if title is not None:
                title.setProperty("selected", selected)
                title.style().unpolish(title)
                title.style().polish(title)
            sub = getattr(row, "server_sub", None)
            if sub is not None:
                status = self.session_status_text(endpoint)
                host = profile.get("host") or "未填写地址"
                base = self.profile_subtitle(profile)
                sub.setText("%s · %s" % (host, status) if status else base)
                sub.setToolTip("%s · %s" % (base, status) if status else base)
            gear = getattr(row, "server_gear", None)
            if gear is not None:
                gear.setEnabled(not in_use)
                gear.setToolTip("当前服务器使用中，退出登录后可编辑" if in_use else "编辑服务器")
            minus = getattr(row, "server_minus", None)
            if minus is not None:
                minus.setEnabled(not in_use)
                minus.setToolTip("当前服务器使用中，退出登录后可删除" if in_use else "删除服务器")
        count = len(self.cfg.get("servers", []))
        connected = sum(1 for profile in self.cfg.get("servers", [])
                        if self.session_in_use(self.sessions.get(self.profile_endpoint(profile))))
        if count:
            self.server_summary.setText(
                "已连接 %s 个服务器；点击行可切换或连接（共 %s 个）" % (connected, count))

    def session_status_text(self, endpoint):
        state = self.sessions.get(endpoint)
        if state is None:
            return ""
        if state.reconnect_active:
            if state.reconnect_in_flight:
                return "正在自动重连 · 第 %s/%s 次" % (
                    state.reconnect_attempt, state.reconnect_max)
            return "正在等待重连 · 第 %s/%s 次" % (
                max(1, state.reconnect_attempt), max(1, state.reconnect_max))
        if state.reconnect_exhausted:
            return "自动重连已停止，可手动重连"
        if state.port > 0:
            return "端口 %s" % state.port
        if state.port < 0:
            return "恢复端口…"
        if state.auth:
            return "已登录 · 分配端口…" if state.pending else "已登录"
        if state.changed_key or state.new_key:
            return "指纹待确认"
        if state.worker is not None:
            return "正在连接…"
        if state.last_error:
            return "连接失败"
        return ""

    def profile_endpoint(self, profile):
        return "%s:%s" % (profile.get("host", ""), profile.get("ssh_port", 22))

    def profile_in_use(self, profile):
        return self.session_in_use(self.sessions.get(self.profile_endpoint(profile)))

    def profile_recovering_only(self, profile):
        state = self.sessions.get(self.profile_endpoint(profile))
        return bool(state and (state.reconnect_active or state.reconnect_exhausted) and
                    not (state.worker is not None and not state.reconnect_active))

    def row_clicked(self, event, index):
        if event.button() == Qt.MouseButton.LeftButton:
            self.select_profile(index)
        event.accept()

    def schedule_server_rows(self):
        QTimer.singleShot(0, self.refresh_profiles)

    def refresh_profiles(self):
        self.clear_server_rows()
        active = int(self.cfg.get("active", -1))
        for index, profile in enumerate(self.cfg["servers"]):
            selected = index == active
            in_use = self.profile_in_use(profile)
            row = QFrame()
            row.setObjectName("serverRow")
            row.setProperty("selected", selected)
            row.setProperty("inUse", in_use)
            row.setProperty("connected", in_use)
            row.setCursor(Qt.CursorShape.PointingHandCursor)
            row.mousePressEvent = lambda event, n=index: self.row_clicked(event, n)
            layout = QHBoxLayout(row)
            row.setMinimumHeight(64)
            row.setMaximumHeight(64)
            layout.setContentsMargins(10, 8, 10, 8)
            layout.setSpacing(6)

            dot = label("●" if selected else "○", "serverDot")
            dot.setProperty("selected", selected)
            dot.setFixedWidth(17)
            row.server_dot = dot
            layout.addWidget(dot)

            text = QVBoxLayout()
            text.setSpacing(0)
            name = label(self.profile_text(profile), "serverName")
            name.setProperty("selected", selected)
            name.setFixedWidth(138)
            row.server_title = name
            text.addWidget(name)
            sub = label(self.profile_subtitle(profile), "serverHost")
            sub.setFixedWidth(138)
            row.server_sub = sub
            text.addWidget(sub)
            layout.addLayout(text, 1)

            check = QCheckBox()
            check.setToolTip("仅勾选，不会切换或连接服务器")
            check.setFixedWidth(16)
            check.stateChanged.connect(lambda *_: self.update_select_all_button())
            layout.addWidget(check)
            self.server_checks.append(check)

            gear = button("⚙", lambda _, n=index: self.edit_profile(n), "icon")
            gear.setFixedSize(28, 28)
            gear.setEnabled(not in_use)
            gear.setToolTip("当前服务器使用中，退出登录后可编辑" if in_use else "编辑服务器")
            row.server_gear = gear
            layout.addWidget(gear)

            minus = button("−", lambda _, n=index: self.delete_profile(n), "icon")
            minus.setFixedSize(28, 28)
            minus.setEnabled(not in_use)
            minus.setToolTip("当前服务器使用中，退出登录后可删除" if in_use else "删除服务器")
            row.server_minus = minus
            layout.addWidget(minus)
            self.server_rows.insertWidget(self.server_rows.count() - 1, row)
            self.server_row_widgets.append(row)
        count = len(self.cfg["servers"])
        self.server_summary.setText(
            "点击服务器行切换；复选框用于批量删除（共 %s 个）" % count
            if count else "暂无服务器，请点击右上角 + 新增连接")
        self.enter.setEnabled(bool(count))
        self.update_select_all_button()
        self.style_server_rows()

    def update_select_all_button(self):
        button = getattr(self, "select_all_button", None)
        if button is None:
            return
        checks = getattr(self, "server_checks", [])
        all_checked = bool(checks) and all(box.isChecked() for box in checks)
        button.setEnabled(bool(checks))
        button.setText("取消全选" if all_checked else "全选")
        if bool(button.property("checkedAll")) != all_checked:
            button.setProperty("checkedAll", all_checked)
            button.style().unpolish(button)
            button.style().polish(button)

    def toggle_select_all_profiles(self):
        checks = list(getattr(self, "server_checks", []))
        if not checks:
            return
        target = not all(box.isChecked() for box in checks)
        for box in checks:
            box.setChecked(target)
        self.update_select_all_button()

    def profile_dialog(self, profile=None, title="服务器连接", handler=None):
        if handler is None:
            raise TypeError("服务器配置对话框必须提供保存处理函数")
        profile = dict(profile or default_profile())
        hidden = copy.deepcopy(profile)

        def validated_and_protected(values, save_credentials):
            candidate = dict(hidden)
            candidate.update(values)
            data = validate_profile(candidate)
            data["name"] = data["name"] or data["host"]
            data["save_credentials"] = bool(save_credentials)
            if save_credentials:
                data["password"] = protect_secret(data["password"])
            else:
                # Keep transient credentials in memory for the login that
                # follows. save_config strips them from the disk copy.
                data["password"] = str(data.get("password", ""))
            return handler(data)

        dialog = ServerProfileDialog(self, title, STYLE, validated_and_protected)
        dialog.resize(520, 620)
        outer = QVBoxLayout(dialog)
        outer.setContentsMargins(26, 22, 26, 20)
        outer.setSpacing(14)
        heading = label(title, "dialogTitle")
        outer.addWidget(heading)
        subtitle = label("填写服务器连接信息。配置名称留空时会自动使用服务器 IP。", "dialogText")
        subtitle.setWordWrap(True)
        outer.addWidget(subtitle)
        card = QFrame()
        card.setObjectName("dialogCard")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(18, 16, 18, 16)
        card_layout.setSpacing(11)
        form = QFormLayout()
        form.setVerticalSpacing(10)
        form.setHorizontalSpacing(14)
        inputs = {}
        fields = (
            ("host", "服务器 IP", profile.get("host") or ""),
            ("name", "配置名称", profile.get("name") or ""),
            ("ssh_user", "用户名", profile.get("ssh_user") or ""),
            ("password", "密码", unprotect_secret(profile.get("password"))),
            ("ssh_port", "SSH 端口", profile.get("ssh_port", 22)),
            ("api_port", "管理端口", profile.get("api_port", 8000)),
            ("key", "SSH 私钥路径", profile.get("key") or ""),
            ("adb", "ADB 路径", profile.get("adb") or "adb"),
        )
        for key, caption, value in fields:
            edit = QLineEdit(str(value))
            edit.setMinimumWidth(300)
            if key == "name":
                edit.setPlaceholderText("默认使用服务器 IP")
            if key == "password":
                edit.setEchoMode(QLineEdit.EchoMode.Password)
            inputs[key] = edit
            form.addRow(caption, edit)
        card_layout.addLayout(form)
        save_box = QCheckBox("保存 SSH 密码")
        save_box.setChecked(bool(profile.get("save_credentials", False)))
        card_layout.addWidget(save_box)
        hint = label("SSH 密码只在勾选保存时写入本机配置。", "dialogText")
        card_layout.addWidget(hint)
        outer.addWidget(card)
        auto_host = {"value": ""}
        def host_changed(text):
            value = text.strip()
            current = inputs["name"].text().strip()
            if not current or current == auto_host["value"]:
                inputs["name"].setText(value)
                auto_host["value"] = value
        inputs["host"].textEdited.connect(host_changed)
        outer.addWidget(dialog.error_label)
        footer = QHBoxLayout()
        footer.addStretch()
        cancel = button("取消", dialog.reject, "ghostSmall")
        save = button("保存", dialog.submit, "primary")
        footer.addWidget(cancel)
        footer.addWidget(save)
        outer.addLayout(footer)
        dialog.bind(inputs, save_box, save, cancel)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        return dialog.saved_data

    def load_profile(self, profile):
        self.username.setText(current_username())

    def form_profile(self):
        return dict(self.current_profile())

    def save_profile(self, profile):
        self.cfg["servers"][int(self.cfg["active"])] = profile
        save_config(self.cfg, CONFIG)
        self.refresh_profiles()

    def clear_transient_credentials(self, index):
        if not 0 <= index < len(self.cfg["servers"]):
            return
        profile = self.cfg["servers"][index]
        if profile.get("save_credentials"):
            return
        profile.pop("password", None)

    def select_profile(self, index, auto_connect=True):
        if not 0 <= index < len(self.cfg["servers"]):
            return
        previous = int(self.cfg.get("active", -1))
        profile = self.cfg["servers"][index]
        endpoint = self.profile_endpoint(profile)
        state = self.get_session(endpoint)
        if index == previous:
            if auto_connect and (state is None or not self.session_in_use(state)):
                state = self.get_session(endpoint, create=True)
                state.auto_connect_after_switch = True
                if self.multi_server_enabled():
                    QTimer.singleShot(0, lambda ep=endpoint: self.start_login_for(ep))
                else:
                    self.schedule_single_connect(endpoint)
            return
        previous_profile = self.current_profile()
        previous_endpoint = (self.profile_endpoint(previous_profile)
                             if previous_profile else "")
        if previous_endpoint and previous_endpoint != endpoint:
            previous_state = self.sessions.get(previous_endpoint)
            if previous_state is not None and previous_state.reconnect_active:
                self.cancel_reconnect(previous_endpoint,
                                      "切换服务器，已取消原会话自动重连")
        self.cfg["active"] = index
        self.load_profile(profile)
        save_config(self.cfg, CONFIG)
        self.check_devices()
        self.apply_active_session()
        if not self.multi_server_enabled():
            self.enforce_single_server_mode()
        if auto_connect and (state is None or not self.session_in_use(state)):
            state = self.get_session(endpoint, create=True)
            state.auto_connect_after_switch = True
            if self.multi_server_enabled():
                QTimer.singleShot(0, lambda ep=endpoint: self.start_login_for(ep))
            else:
                self.schedule_single_connect(endpoint)

    def new_profile(self):
        had_servers = bool(self.cfg["servers"])

        def persist(data):
            updated = copy.deepcopy(self.cfg)
            updated["servers"].append(data)
            if not had_servers:
                updated["active"] = len(updated["servers"]) - 1
            # Publish the new configuration to the in-memory model only after
            # the disk write has completed successfully.
            save_config(updated, CONFIG)
            self.cfg = updated
            self.schedule_server_rows()
            if not had_servers:
                self.check_devices()
            if not had_servers and self.pending_login:
                self.pending_login = False
                QTimer.singleShot(100, self.toggle)
            return data

        self.profile_dialog(default_profile(), "新增服务器连接", persist)

    def edit_profile(self, index):
        if not 0 <= index < len(self.cfg["servers"]):
            return
        endpoint_keys = ("host", "ssh_user", "ssh_port", "api_port")
        was_active = index == int(self.cfg.get("active", 0))
        original = dict(self.cfg["servers"][index])

        def persist(data):
            original_endpoint = self.profile_endpoint(original)
            endpoint_changed = any(
                str(data.get(key)) != str(original.get(key)) for key in endpoint_keys)
            old_state = self.sessions.get(original_endpoint)
            recovering = bool(old_state and old_state.reconnect_active)
            new_secret = (unprotect_secret(data.get("password"))
                          if data.get("save_credentials")
                          else str(data.get("password") or ""))
            credentials_changed = (
                str(new_secret) != unprotect_secret(original.get("password")) or
                str(data.get("key") or "") != str(original.get("key") or "") or
                bool(data.get("save_credentials")) != bool(original.get("save_credentials"))
            )
            if self.profile_in_use(original) and not recovering:
                raise ValueError(
                    "当前服务器正在使用中，请先切换服务器或退出登录后再修改连接配置。")
            if (str(data.get("host")) != str(original.get("host")) or
                    str(data.get("ssh_port")) != str(original.get("ssh_port"))):
                data["fingerprint"] = ""
            updated = copy.deepcopy(self.cfg)
            updated["servers"][index] = data
            if was_active:
                updated["active"] = index
            save_config(updated, CONFIG)
            self.cfg = updated
            if recovering and (endpoint_changed or credentials_changed):
                self.cancel_reconnect(original_endpoint,
                                      "服务器连接信息已修改，已取消自动重连")
            new_endpoint = self.profile_endpoint(data)
            if original_endpoint != new_endpoint:
                if old_state is not None and (not self.session_in_use(old_state) or recovering):
                    self.sessions.pop(original_endpoint, None)
            self.schedule_server_rows()
            self.apply_active_session()
            if self.pending_login:
                self.pending_login = False
                QTimer.singleShot(100, self.toggle)
            return data

        self.profile_dialog(original, "编辑服务器连接", persist)

    def delete_profile(self, index):
        if not 0 <= index < len(self.cfg["servers"]):
            return
        profile = self.cfg["servers"][index]
        recovering = self.profile_recovering_only(profile)
        if self.profile_in_use(profile) and not recovering:
            QMessageBox.information(
                self, "正在连接服务器",
                "请先切换到其他服务器或退出登录，再删除当前正在使用的服务器。")
            return
        if not self.confirm("删除服务器", "确定删除“%s”吗？" % self.profile_text(profile)):
            return
        endpoint = self.profile_endpoint(profile)
        if recovering:
            self.cancel_reconnect(endpoint, "已删除服务器配置，自动重连已取消")
        self.sessions.pop(endpoint, None)
        del self.cfg["servers"][index]
        active = int(self.cfg.get("active", 0))
        if index < active:
            active -= 1
        self.cfg["active"] = (min(active, len(self.cfg["servers"]) - 1)
                              if self.cfg["servers"] else -1)
        save_config(self.cfg, CONFIG)
        self.schedule_server_rows()
        self.apply_active_session()

    def delete_selected_profiles(self):
        indexes = [i for i, check in enumerate(self.server_checks) if check.isChecked()]
        if not indexes:
            QMessageBox.information(self, "删除服务器", "请先勾选要删除的服务器。")
            return
        if any(self.profile_in_use(self.cfg["servers"][index]) and
               not self.profile_recovering_only(self.cfg["servers"][index])
               for index in indexes):
            QMessageBox.information(
                self, "正在连接服务器",
                "当前正在使用的服务器不能批量删除。请取消勾选它，或先切换、退出登录。")
            return
        if not self.confirm("批量删除服务器", "确定删除勾选的 %s 个服务器吗？" % len(indexes)):
            return
        for index in reversed(indexes):
            profile = self.cfg["servers"][index]
            endpoint = self.profile_endpoint(profile)
            if self.profile_recovering_only(profile):
                self.cancel_reconnect(endpoint, "已删除服务器配置，自动重连已取消")
            self.sessions.pop(endpoint, None)
            del self.cfg["servers"][index]
        removed_before_active = sum(index < int(self.cfg.get("active", 0))
                                    for index in indexes)
        active = max(0, int(self.cfg.get("active", 0)) - removed_before_active)
        self.cfg["active"] = (min(active, len(self.cfg["servers"]) - 1)
                              if self.cfg["servers"] else -1)
        save_config(self.cfg, CONFIG)
        count = len(self.cfg["servers"])
        self.server_summary.setText(
            "点击服务器行切换；复选框用于批量删除（共 %s 个）" % count
            if count else "暂无服务器，请点击右上角 + 新增连接")
        self.enter.setEnabled(bool(count))
        self.schedule_server_rows()
        self.apply_active_session()

    def tray_server_menu_title(self):
        ports = [state.port for state in self.sessions.values() if state.port > 0]
        if len(ports) == 1:
            return "切换服务器（当前端口 %s）" % ports[0]
        if len(ports) > 1:
            return "切换服务器（已连接 %s 个：%s）" % (
                len(ports), " / ".join(str(port) for port in ports))
        return "切换服务器（自动分配空闲端口）"

    def tray_server_display(self, profile=None):
        profile = profile if profile is not None else self.current_profile()
        if not profile:
            return ""
        host = str(profile.get("host") or "")
        name = str(profile.get("name") or "")
        if name and host and name != host:
            return "%s (%s)" % (name, host)
        return host or name or "当前服务器"

    def tray_tooltip_text(self):
        lines = ["ADB Team"]
        for profile in self.cfg.get("servers", []):
            state = self.sessions.get(self.profile_endpoint(profile))
            if state is None or not self.session_in_use(state):
                continue
            display = self.tray_server_display(profile)
            if display and len(display) > 46:
                display = display[:43] + "..."
            if state.port > 0:
                lines.append("%s · 端口 %s" % (display, state.port))
            elif state.reconnect_active:
                phase = "正在自动重连" if state.reconnect_in_flight else "正在等待重连"
                lines.append("%s · %s · 第 %s/%s 次" % (
                    display, phase, max(1, state.reconnect_attempt),
                    max(1, state.reconnect_max)))
            elif state.reconnect_exhausted:
                lines.append("%s · 自动重连已停止，可手动重连" % display)
            elif state.port < 0:
                lines.append("%s · 正在恢复端口…" % display)
            elif state.auth:
                lines.append("%s · %s" % (
                    display, "正在分配端口…" if state.pending else "已登录，等待端口"))
            elif state.worker is not None:
                lines.append("%s · 正在连接…" % display)
        if len(lines) == 1:
            lines.append("状态：未连接")
        elif len(lines) > 8:
            hidden = len(lines) - 7
            lines = lines[:7] + ["…还有 %s 个服务器" % hidden]
        return "\n".join(lines)

    def update_tray_tooltip(self):
        tray = getattr(self, "tray", None)
        if tray is not None:
            try:
                tray.setToolTip(self.tray_tooltip_text())
            except RuntimeError:
                pass
        menu = getattr(self, "tray_server_menu", None)
        if menu is not None:
            try:
                menu.setTitle(self.tray_server_menu_title())
            except RuntimeError:
                pass

    def setup_tray(self):
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = QSystemTrayIcon(self.windowIcon(), self)
            menu = QMenu(self)
            menu.addAction("打开主窗口", self.show_window)
            self.tray_server_menu = menu.addMenu(self.tray_server_menu_title())
            self.tray_server_menu.aboutToShow.connect(self.rebuild_tray_server_menu)
            menu.addAction("设置", self.settings)
            menu.addAction("检查更新", lambda: self.check_updates(auto=False))
            menu.addAction("打开日志目录", self.open_log_directory)
            menu.addSeparator()
            menu.addAction("退出 ADB Team", self.quit_app)
            self.tray.setContextMenu(menu)
            self.tray.activated.connect(self.tray_activated)
            self.tray.messageClicked.connect(self.tray_message_clicked)
            self.tray.show()
            self.update_tray_tooltip()

    def rebuild_tray_server_menu(self):
        menu = getattr(self, "tray_server_menu", None)
        if menu is None:
            return
        menu.clear()
        menu.setTitle(self.tray_server_menu_title())
        servers = self.cfg.get("servers", [])
        if not servers:
            empty = menu.addAction("暂无服务器")
            empty.setEnabled(False)
            return
        active = int(self.cfg.get("active", -1))
        for index, profile in enumerate(servers):
            label = self.profile_text(profile)
            state = self.sessions.get(self.profile_endpoint(profile))
            if state is not None and self.session_in_use(state):
                if state.port > 0:
                    label += "（端口 %s）" % state.port
                elif state.reconnect_active:
                    phase = "自动重连中" if state.reconnect_in_flight else "等待重连"
                    label += "（%s，第 %s/%s 次）" % (
                        phase, max(1, state.reconnect_attempt), max(1, state.reconnect_max))
                elif state.reconnect_exhausted:
                    label += "（自动重连已停止）"
                elif state.port < 0:
                    label += "（恢复端口…）"
                elif state.auth:
                    label += "（已登录，未分配端口）"
                elif state.worker is not None:
                    label += "（正在连接…）"
            action = menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(index == active)
            action.setEnabled(not (index == active and state is not None and
                                   state.auth and state.port > 0))
            action.triggered.connect(
                lambda checked=False, i=index: self.switch_server_from_tray(i))

    def switch_server_from_tray(self, index):
        if not 0 <= index < len(self.cfg.get("servers", [])):
            return
        active = int(self.cfg.get("active", -1))
        endpoint = self.profile_endpoint(self.cfg["servers"][index])
        state = self.sessions.get(endpoint)
        if index == active and state is not None and state.reconnect_active:
            self.toggle()
            return
        if index == active and state is not None and state.reconnect_exhausted:
            self.toggle()
            return
        if index == active and state is not None and state.worker is not None:
            if state.auth and state.port > 0:
                self.notify("ADB Team", "该服务器已经连接并占用端口 %s。" % state.port)
            elif state.auth and not state.pending:
                self.connect_port_for(endpoint, None)
            else:
                self.notify("ADB Team", "正在登录或建立转发，请稍候。")
            return
        LOG.info("托盘切换服务器 index=%s name=%s", index,
                 self.profile_text(self.cfg["servers"][index]))
        self.notify("正在切换服务器", self.profile_text(self.cfg["servers"][index]))
        self.select_profile(index)

    def tray_activated(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self.show_window()

    def tray_message_clicked(self):
        self.show_window()
        if self.pending_update:
            QTimer.singleShot(0, self.prompt_update)

    def show_window(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def log_health(self):
        active = [(state.endpoint, state.port,
                   state.worker.is_alive() if state.worker else False,
                   state.auth, state.pending)
                  for state in self.sessions.values()
                  if self.session_in_use(state)]
        LOG.info(
            "健康检查 sessions=%s fetching=%s visible=%s threads=%s",
            active, self.fetching, self.isVisible(),
            threading.active_count())

    def open_log_directory(self):
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            QMessageBox.warning(self, "打开日志目录", "无法创建日志目录：%s" % exc)
            return
        LOG.info("用户打开日志目录")
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(LOG_DIR))):
            QMessageBox.warning(self, "打开日志目录", str(LOG_DIR))

    def notify(self, title, text):
        if self.tray and self.options.get("device_notifications"):
            self.tray.showMessage(title, text, QSystemTrayIcon.MessageIcon.Information, 4000)

    def close_to_background(self):
        LOG.info("窗口转入系统托盘")
        save_config(self.cfg, CONFIG)
        self.hide()
        if self.tray and not self.notified_to_tray:
            self.tray.showMessage(
                "ADB Team 已留在后台",
                "转发会继续运行。右键托盘图标可打开设置或退出。",
                QSystemTrayIcon.MessageIcon.Information, 4000)
            self.notified_to_tray = True

    def quit_app(self):
        LOG.info("用户退出客户端")
        self.closing = True
        self.reconnect.cancel_all()
        self.update_coordinator.close()
        for state in self.sessions.values():
            if state.worker is not None:
                state.worker.stop.set()
        save_config(self.cfg, CONFIG)
        if self.tray:
            self.tray.hide()
        QApplication.instance().quit()

    def remember_close_action(self, action, remember):
        if remember:
            self.options["close_action"] = action
            save_config(self.cfg, CONFIG)

    def ask_close_action(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("关闭 ADB Team")
        dialog.resize(460, 300)
        dialog.setStyleSheet(STYLE)
        outer = QVBoxLayout(dialog)
        outer.setContentsMargins(24, 22, 24, 18)
        outer.setSpacing(14)
        title = label("关闭 ADB Team", "dialogTitle")
        outer.addWidget(title)
        description = label("当前 ADB 转发仍在运行。请选择关闭后的处理方式。", "dialogText")
        description.setWordWrap(True)
        outer.addWidget(description)
        choices = QFrame()
        choices.setObjectName("dialogCard")
        choices_layout = QVBoxLayout(choices)
        choices_layout.setContentsMargins(14, 12, 14, 12)
        choices_layout.setSpacing(8)
        background = button("后台运行（保留当前转发）", lambda: dialog.done(1), "choice")
        exit_button = button("退出客户端（结束当前转发）", lambda: dialog.done(2), "choiceDanger")
        choices_layout.addWidget(background)
        choices_layout.addWidget(exit_button)
        outer.addWidget(choices)
        remember = QCheckBox("以后不再询问，按本次选择处理")
        remember.setStyleSheet("QCheckBox{color:#52647d;font-size:12px;}")
        outer.addWidget(remember)
        footer = QHBoxLayout()
        footer.addStretch()
        footer.addWidget(button("取消", dialog.reject, "ghostSmall"))
        outer.addLayout(footer)
        result = dialog.exec()
        if result in (1, 2):
            action = "background" if result == 1 else "exit"
            self.remember_close_action(action, remember.isChecked())
            return action
        return "cancel"

    def settings(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("ADB Team 设置")
        dialog.resize(520, 540)
        dialog.setStyleSheet(STYLE)
        outer = QVBoxLayout(dialog)
        outer.setContentsMargins(26, 22, 26, 20)
        outer.setSpacing(14)
        outer.addWidget(label("ADB Team 设置", "dialogTitle"))
        description = label("管理后台运行、设备检测和关闭行为。", "dialogText")
        outer.addWidget(description)
        card = QFrame()
        card.setObjectName("dialogCard")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(18, 16, 18, 16)
        card_layout.setSpacing(10)
        interval_row = QHBoxLayout()
        interval_row.addWidget(label("无设备检查间隔", "stripTitle"))
        interval = QLineEdit(str(self.options["device_interval"]))
        interval.setFixedWidth(100)
        interval_row.addWidget(interval)
        interval_row.addWidget(label("秒", "dialogText"))
        interval_row.addStretch()
        card_layout.addLayout(interval_row)
        countdown_row = QHBoxLayout()
        countdown_row.addWidget(label("自动更新倒计时", "stripTitle"))
        countdown = QLineEdit(str(self.options["update_countdown_seconds"]))
        countdown.setFixedWidth(100)
        countdown_row.addWidget(countdown)
        countdown_row.addWidget(label("秒（15–300）", "dialogText"))
        countdown_row.addStretch()
        card_layout.addLayout(countdown_row)
        checks = {}
        for key, text in (("start_with_windows", "开机自动启动"),
                          ("auto_connect", "启动时自动连接"),
                          ("multi_server", "允许多个服务器同时连接（关闭时切换会断开当前服务器）"),
                          ("device_notifications", "设备插拔通知"),
                          ("stop_when_empty", "无在线设备时停止转发")):
            box = QCheckBox(text)
            box.setChecked(bool(self.options.get(key)))
            checks[key] = box
            card_layout.addWidget(box)
        reset_close = QCheckBox("关闭窗口时重新询问")
        reset_close.setChecked(self.options.get("close_action", "ask") == "ask")
        card_layout.addWidget(reset_close)
        log_row = QHBoxLayout()
        log_hint = label("运行日志：%s" % LOG_FILE, "dialogText")
        log_hint.setWordWrap(True)
        log_row.addWidget(log_hint, 1)
        log_row.addWidget(button("打开日志目录", self.open_log_directory,
                                 "secondary"))
        card_layout.addLayout(log_row)
        outer.addWidget(card)
        outer.addStretch()
        footer = QHBoxLayout()
        footer.addStretch()
        footer.addWidget(button("取消", dialog.reject, "ghostSmall"))
        footer.addWidget(button("保存设置", lambda: dialog.done(1), "primary"))
        outer.addLayout(footer)
        if dialog.exec() != 1:
            return
        try:
            new_interval = validate_interval(interval.text())
            new_countdown = validate_update_countdown(countdown.text())
        except ValueError:
            self.confirm("设置格式错误",
                         "检查间隔必须至少为 5 秒；自动更新倒计时必须在 15 到 300 秒之间。")
            return
        was_multi = self.multi_server_enabled()
        for key, box in checks.items():
            self.options[key] = box.isChecked()
        self.options["device_interval"] = new_interval
        self.options["update_countdown_seconds"] = new_countdown
        self.update_coordinator.countdown = new_countdown
        if reset_close.isChecked():
            self.options["close_action"] = "ask"
        if not set_startup(bool(self.options["start_with_windows"])):
            self.confirm("设置保存失败", "无法更新 Windows 开机自启设置。")
        save_config(self.cfg, CONFIG)
        self.timer.setInterval(new_interval * 1000)
        if was_multi and not self.multi_server_enabled():
            self.pending_connect_endpoint = ""
            self.enforce_single_server_mode()
            self.note("已关闭多服务器同时连接，其他服务器正在断开")

    def check_updates(self, auto=False):
        if auto:
            self.update_coordinator.automatic_check()
        else:
            self.update_coordinator.manual_check()

    def update_background_allowed(self):
        # Only an explicit background launch stays out of the foreground. A user
        # who manually opened the app gets the normal updated window back.
        return "--background" in sys.argv

    def refresh_update_button(self, checking=False):
        phase = self.update_coordinator.phase
        release = self.update_coordinator.pending_release
        if checking:
            self.update_button.setEnabled(False)
            self.update_button.setText("正在检查…")
        elif phase == "downloading" or phase == "installing":
            self.update_button.setEnabled(False)
            self.update_button.setText("正在更新…")
        elif release is not None and phase == "prompt":
            self.update_button.setEnabled(True)
            self.update_button.setText("安装更新 %s" % release["version"])
        else:
            self.update_button.setEnabled(True)
            self.update_button.setText("检查更新")

    def on_update_checking(self, active, manual):
        self.refresh_update_button(checking=active)

    def on_update_state(self, phase):
        if phase in ("idle", "installed", "closed"):
            self.pending_update = None
        self.refresh_update_button()

    def on_update_available(self, release, manual):
        self.pending_update = dict(release)
        if manual or release.get("version"):
            LOG.info("发现客户端新版本 version=%s manual=%s", release.get("version"), manual)
        self.refresh_update_button()
        self.note("发现客户端新版本 %s，请在提示中选择立即更新或明天再提醒。" %
                  release["version"])

    def on_update_message(self, title, message, error):
        if error or title.startswith("自动"):
            self.show_window()
        if error:
            QMessageBox.warning(self, title, message)
        else:
            QMessageBox.information(self, title, message)

    def on_update_prompt(self, release):
        self.pending_update = dict(release)
        self.show_window()
        self.refresh_update_button()

    def on_update_installing(self, path):
        LOG.info("更新文件校验完成，停止转发并重启应用 path=%s", path)
        self.closing = True
        self.reconnect.cancel_all()
        self.update_coordinator.close()
        for state in self.sessions.values():
            if state.worker is not None:
                state.worker.stop.set()
        save_config(self.cfg, CONFIG)
        if self.tray:
            self.tray.hide()
        QApplication.instance().quit()

    def prompt_update(self):
        self.update_coordinator.show_prompt(reset_countdown=False)

    def set_status_tone(self, tone):
        pill = getattr(self, "status_pill", None)
        if pill is None:
            return
        pill.setProperty("tone", tone)
        pill.style().unpolish(pill)
        pill.style().polish(pill)

    def show_notice_ui(self, msg, error=False):
        self.notice.setText(msg)
        self.notice.setToolTip(msg)
        self.notice.setStyleSheet("color:%s" % ("#b5431c" if error else "#426184"))

    def apply_active_session(self):
        self.style_server_rows()
        endpoint = self.current_endpoint()
        state = self.active_session()
        profile = self.current_profile()
        host = str(profile.get("host") or "") if profile else ""
        if state is None:
            self.enter.setText("登录并查看端口")
            self.enter.setEnabled(bool(self.cfg.get("servers")))
            self.state.setText("未登录")
            self.set_status_tone("idle")
            self.summary.setText("登录后自动刷新")
            self.cmd.setText("连接后显示服务器 ADB 命令")
            self.render()
            self.show_notice_ui("关闭窗口后可选择在后台继续运行。")
            self.update_tray_tooltip()
            return
        if state.reconnect_active or state.reconnect_exhausted:
            if state.reconnect_active:
                self.enter.setText("取消自动重连")
                phase = "正在自动重连" if state.reconnect_in_flight else "正在等待重连"
                self.state.setText("%s · 第 %s/%s 次" % (
                    phase, max(1, state.reconnect_attempt), max(1, state.reconnect_max)))
                self.set_status_tone("busy")
                command_text = "自动重连尚未恢复，请稍候"
            else:
                self.enter.setText("手动重连")
                self.state.setText("自动重连已停止")
                self.set_status_tone("error")
                command_text = "自动重连已停止，请点击“手动重连”"
            self.enter.setEnabled(state.reconnect_active or state.worker is None)
            self.summary.setText("正在恢复原有转发会话")
            self.cmd.setText(command_text)
            self.render()
            self.show_notice_ui(state.note_text or command_text, state.note_error)
            self.update_tray_tooltip()
            return
        if state.worker is not None:
            stopping = state.worker.stop.is_set()
            if stopping:
                self.enter.setText("正在退出…")
                self.enter.setEnabled(False)
            elif state.auth:
                self.enter.setText("退出登录")
                self.enter.setEnabled(True)
            else:
                self.enter.setText("取消登录")
                self.enter.setEnabled(True)
        else:
            self.enter.setText("登录并查看端口")
            self.enter.setEnabled(bool(self.cfg.get("servers")))
        if state.auth:
            self.state.setText("已登录 · " + host)
            self.set_status_tone("online")
        elif state.worker is not None:
            self.state.setText("登录中")
            self.set_status_tone("busy")
        elif state.last_error:
            self.state.setText("连接失败")
            self.set_status_tone("error")
        else:
            self.state.setText("未登录")
            self.set_status_tone("idle")
        pool = (state.snapshot or {}).get("pool") or {}
        if pool:
            self.summary.setText("共 %s 个   ·   空闲 %s   ·   使用中 %s" %
                                 (pool["total"], pool["free"], pool["used"]))
        else:
            self.summary.setText("登录后自动刷新")
        port = state.port
        self.cmd.setText(
            "adb -H 127.0.0.1 -P %s devices" % port if port > 0 else
            "正在恢复原端口…" if port < 0 else "连接后显示服务器 ADB 命令")
        self.render()
        if state.note_text:
            self.show_notice_ui(state.note_text, state.note_error)
        else:
            self.show_notice_ui("关闭窗口后可选择在后台继续运行。")
        self.update_tray_tooltip()

    def note(self, msg, error=False):
        state = self.active_session(create=True)
        if state is not None:
            state.note_text = msg
            state.note_error = bool(error)
            state.last_error = bool(error)
        self.show_notice_ui(msg, error)
        if error:
            self.set_status_tone("error")
        elif state is not None and state.auth:
            self.set_status_tone("online")
        elif state is not None and state.worker is not None:
            self.set_status_tone("busy")
        self.style_server_rows()
        self.update_tray_tooltip()

    def save_prompt(self, value):
        state = self.active_session(create=True)
        if state is not None:
            state.new_key = str(value or "")

    def on_session_host(self, endpoint, value):
        state = self.get_session(endpoint, create=True)
        state.new_key = str(value or "")

    def on_session_host_changed(self, endpoint, expected, actual):
        state = self.get_session(endpoint, create=True)
        state.expected_key = str(expected or "")
        state.changed_key = str(actual or "")

    def on_session_note(self, endpoint, msg, error=False):
        state = self.get_session(endpoint, create=True)
        state.note_text = msg
        state.note_error = bool(error)
        state.last_error = bool(error)
        if endpoint == self.current_endpoint():
            self.show_notice_ui(msg, error)
            if error:
                self.set_status_tone("error")
            elif state.auth:
                self.set_status_tone("online")
            elif state.worker is not None:
                self.set_status_tone("busy")
        self.style_server_rows()
        self.update_tray_tooltip()

    def on_session_terminal(self, endpoint, generation, reason):
        state = self.sessions.get(endpoint)
        if (state is None or state.worker is None or state.worker.generation != generation or
                state.worker.stop.is_set()):
            return
        self.reconnect.cancel(endpoint)
        state.reconnect_active = False
        state.reconnect_exhausted = True
        state.reconnect_cancelled = False
        state.note_text = "自动重连已停止（%s）。请点击“手动重连”。" % reason
        state.note_error = True
        state.last_error = True
        LOG.warning("自动重连终止 endpoint=%s reason=%s", endpoint, reason)
        if endpoint == self.current_endpoint():
            self.apply_active_session()
        else:
            self.style_server_rows()
            self.update_tray_tooltip()

    def on_session_interrupted(self, endpoint, generation, info):
        state = self.sessions.get(endpoint)
        if state is None or state.worker is None or state.worker.generation != generation:
            return
        state.reconnect_active = True
        state.reconnect_exhausted = False
        state.reconnect_cancelled = False
        state.reconnect_attempt = 1
        state.reconnect_max = self.reconnect.policy.max_attempts
        state.reconnect_in_flight = False
        LOG.info("转发意外中断 endpoint=%s reason=%s", endpoint, info.get("reason"))
        if not self.reconnect.begin(endpoint, dict(info)):
            if self.reconnect.status(endpoint) is None:
                state.reconnect_active = False
                state.note_text = "连接已中断，无法恢复原会话，请手动重连"
                state.note_error = True
                state.last_error = True
                if endpoint == self.current_endpoint():
                    self.apply_active_session()
                return

    def on_reconnect_waiting(self, endpoint, lease, attempt, delay, maximum):
        state = self.sessions.get(endpoint)
        if state is None or not state.reconnect_active:
            return
        state.reconnect_attempt = attempt
        state.reconnect_max = maximum
        state.reconnect_in_flight = False
        state.note_text = "正在等待重连（第 %s/%s 次，约 %s 秒后）" % (
            attempt, maximum, max(1, int(round(delay))))
        state.note_error = False
        state.last_error = False
        if endpoint == self.current_endpoint():
            self.apply_active_session()
        else:
            self.style_server_rows()
            self.update_tray_tooltip()

    def on_reconnect_due(self, endpoint, lease, attempt):
        state = self.sessions.get(endpoint)
        if state is None or not state.reconnect_active:
            return
        if state.worker is not None and not getattr(state.worker.stop, "is_set", lambda: False)():
            # A timer event firing early or twice must never overlap two attempts.
            return
        index = self.profile_index_by_endpoint(endpoint)
        if index < 0:
            self.cancel_reconnect(endpoint, "服务器配置已移除，自动重连已取消")
            return
        profile = dict(self.cfg["servers"][index])
        if not profile.get("password") and not profile.get("key"):
            self.reconnect.attempt_failed(endpoint, "没有可用于自动重连的凭据", retryable=False)
            return
        state.worker_generation += 1
        generation = state.worker_generation
        cfg = dict(profile)
        cfg["username"] = current_username()
        cfg["endpoint"] = endpoint
        cfg["session_endpoint"] = endpoint
        if str(cfg.get("password", "")).startswith("dpapi:"):
            cfg["password"] = unprotect_secret(cfg["password"])
        cfg["fingerprint"] = profile.get("fingerprint") or self.cfg["keys"].get(endpoint, "")
        state.worker = Worker(cfg, self.bridge, generation=generation, resume=lease)
        state.reconnect_attempt = attempt
        state.reconnect_max = self.reconnect.policy.max_attempts
        state.reconnect_in_flight = True
        state.note_text = "正在自动重连（第 %s/%s 次）…" % (
            state.reconnect_attempt, state.reconnect_max)
        state.note_error = False
        LOG.info("启动自动重连尝试 endpoint=%s attempt=%s/%s",
                 endpoint, attempt, state.reconnect_max)
        state.worker.start()
        if endpoint == self.current_endpoint():
            self.apply_active_session()
        else:
            self.style_server_rows()
            self.update_tray_tooltip()

    def on_reconnect_failed(self, endpoint, generation, info):
        state = self.sessions.get(endpoint)
        if state is None or state.worker is None or state.worker.generation != generation:
            return
        if not state.reconnect_active or self.reconnect.status(endpoint) is None:
            return
        reason = str((info or {}).get("reason") or "自动重连失败")
        retryable = bool((info or {}).get("retryable", True))
        self.reconnect.attempt_failed(endpoint, reason, retryable=retryable)

    def on_reconnect_restored(self, endpoint, generation, port):
        state = self.sessions.get(endpoint)
        if (state is None or state.worker is None or state.worker.generation != generation or
                state.worker.stop.is_set() or state.reconnect_cancelled):
            return
        self.reconnect.restored(endpoint)
        state.reconnect_active = False
        state.reconnect_exhausted = False
        state.reconnect_cancelled = False
        state.reconnect_attempt = 0
        state.reconnect_max = 0
        state.reconnect_in_flight = False
        state.note_text = "已自动重连，当前端口 %s" % port
        state.note_error = False
        state.last_error = False
        LOG.info("已自动重连 endpoint=%s port=%s", endpoint, port)
        if endpoint == self.current_endpoint():
            self.apply_active_session()
        else:
            self.style_server_rows()
            self.update_tray_tooltip()

    def on_reconnect_exhausted(self, endpoint, reason, attempts):
        state = self.sessions.get(endpoint)
        if state is None:
            return
        state.reconnect_active = False
        state.reconnect_exhausted = True
        state.reconnect_cancelled = False
        state.reconnect_attempt = int(attempts)
        state.reconnect_max = self.reconnect.policy.max_attempts
        state.reconnect_in_flight = False
        state.note_text = ("自动重连连续失败 %s 次，已停止重试（%s）。请点击“手动重连”。" %
                           (attempts, reason))
        state.note_error = True
        state.last_error = True
        LOG.warning("自动重连达到上限 endpoint=%s attempts=%s reason=%s",
                    endpoint, attempts, reason)
        if endpoint == self.current_endpoint():
            self.apply_active_session()
        else:
            self.style_server_rows()
            self.update_tray_tooltip()

    def cancel_reconnect(self, endpoint, reason="已取消自动重连"):
        state = self.sessions.get(endpoint)
        if state is None or not (state.reconnect_active or state.reconnect_exhausted):
            return False
        self.reconnect.cancel(endpoint)
        state.reconnect_active = False
        state.reconnect_exhausted = False
        state.note_text = str(reason or "已取消自动重连")
        state.note_error = False
        state.last_error = False
        state.reconnect_attempt = 0
        state.reconnect_max = 0
        state.reconnect_in_flight = False
        if state.worker is not None:
            state.reconnect_cancelled = True
            state.worker.stop.set()
        else:
            state.auth = False
            state.port = 0
            state.pending = False
            state.snapshot = {}
            state.login_succeeded = False
            state.login_request = LoginRequest()
            state.auto_connect_after_switch = False
            index = self.profile_index_by_endpoint(endpoint)
            if index >= 0:
                self.clear_transient_credentials(index)
                save_config(self.cfg, CONFIG)
        if endpoint == self.current_endpoint():
            self.apply_active_session()
        else:
            self.style_server_rows()
            self.update_tray_tooltip()
        return True

    def manual_reconnect_for(self, endpoint):
        self.reconnect.cancel(endpoint)
        state = self.get_session(endpoint, create=True)
        state.reconnect_active = False
        state.reconnect_exhausted = False
        state.reconnect_cancelled = False
        state.reconnect_attempt = 0
        state.reconnect_max = 0
        state.reconnect_in_flight = False
        state.last_error = False
        state.auto_connect_after_switch = True
        if state.worker is not None:
            state.worker.stop.set()
        else:
            self.start_login_for(endpoint)

    def on_session_done(self, endpoint, generation=0):
        LOG.info("客户端连接状态结束 host=%s", endpoint)
        state = self.sessions.get(endpoint)
        if state is None:
            return
        if (generation and state.worker is not None and
                getattr(state.worker, "generation", 0) != generation):
            LOG.debug("忽略旧工作线程结束信号 endpoint=%s", endpoint)
            return
        if generation and state.worker is None and generation != state.worker_generation:
            return
        state.worker = None
        if state.reconnect_active:
            state.auth = True
            state.port = -1
            state.pending = True
            state.snapshot = {}
            state.login_succeeded = False
            if endpoint == self.current_endpoint():
                self.apply_active_session()
            else:
                self.style_server_rows()
                self.update_tray_tooltip()
            return
        if state.reconnect_exhausted:
            state.auth = False
            state.port = 0
            state.pending = False
            state.snapshot = {}
            state.login_succeeded = False
            state.login_request = LoginRequest()
            state.auto_connect_after_switch = False
            if endpoint == self.current_endpoint():
                self.apply_active_session()
            else:
                self.style_server_rows()
                self.update_tray_tooltip()
            return
        if state.reconnect_cancelled:
            state.reconnect_cancelled = False
            state.auth = False
            state.port = 0
            state.pending = False
            state.snapshot = {}
            state.login_succeeded = False
            state.login_request = LoginRequest()
            state.auto_connect_after_switch = False
            state.last_error = False
            index = self.profile_index_by_endpoint(endpoint)
            if index >= 0:
                self.clear_transient_credentials(index)
            self.style_server_rows()
            if endpoint == self.current_endpoint():
                self.apply_active_session()
            else:
                self.update_tray_tooltip()
            return
        state.auth = False
        state.snapshot = {}
        state.port = 0
        state.pending = False
        index = self.profile_index_by_endpoint(endpoint)
        profile = self.cfg["servers"][index] if index >= 0 else {}
        active = endpoint == self.current_endpoint()
        if self.closing:
            if active:
                self.apply_active_session()
            return
        if state.new_key:
            key, state.new_key = state.new_key, ""
            display = self.tray_server_display(profile) if profile else endpoint
            msg = ("首次连接 %s，请与管理员核对 SSH 主机指纹。\n\n%s\n\n确认信任并继续登录？"
                   % (endpoint, key))
            if self.confirm("确认服务器身份", msg):
                self.cfg.setdefault("keys", {})[endpoint] = key
                if index >= 0:
                    self.cfg["servers"][index]["fingerprint"] = key
                    self.cfg["servers"][index]["password"] = state.pending_password
                save_config(self.cfg, CONFIG)
                state.login_request.resume_after_host_confirmation = True
                self.start_login_for(endpoint)
            else:
                if index >= 0:
                    self.clear_transient_credentials(index)
                save_config(self.cfg, CONFIG)
                state.note_text = "已取消登录，未保存的 SSH 密码已清空"
                state.note_error = False
                state.login_request = LoginRequest()
                state.auto_connect_after_switch = False
                if active:
                    self.apply_active_session()
            self.style_server_rows()
            self.update_tray_tooltip()
            return
        if state.changed_key:
            actual, expected = state.changed_key, state.expected_key
            state.changed_key = ""
            state.expected_key = ""
            display = self.tray_server_display(profile) if profile else endpoint
            msg = (
                "服务器 %s 的 SSH 主机指纹与本机保存值不一致。\n\n"
                "保存的指纹：%s\n当前指纹：%s\n\n"
                "服务器重装、SSH 密钥重新生成或 IP 被更换时会出现此提示。"
                "请向管理员核对当前指纹。确认更新指纹并继续登录？"
                % (display or endpoint, expected or "未保存", actual))
            if self.confirm("确认服务器身份变化", msg):
                LOG.warning("用户确认更新 SSH 主机指纹 host=%s old=%s new=%s",
                            endpoint, expected, actual)
                self.cfg.setdefault("keys", {})[endpoint] = actual
                if index >= 0:
                    self.cfg["servers"][index]["fingerprint"] = actual
                    self.cfg["servers"][index]["password"] = state.pending_password
                save_config(self.cfg, CONFIG)
                state.login_request.resume_after_host_confirmation = True
                state.note_text = "SSH 主机指纹已更新，正在重新连接…"
                state.note_error = False
                state.last_error = False
                self.start_login_for(endpoint)
            else:
                LOG.warning("用户取消更新 SSH 主机指纹 host=%s old=%s new=%s",
                            endpoint, expected, actual)
                if index >= 0:
                    self.clear_transient_credentials(index)
                save_config(self.cfg, CONFIG)
                state.note_text = "服务器指纹变化未确认，已取消登录"
                state.note_error = True
                state.last_error = True
                state.login_request = LoginRequest()
                state.auto_connect_after_switch = False
                if active:
                    self.apply_active_session()
            self.style_server_rows()
            self.update_tray_tooltip()
            return
        if index >= 0:
            self.clear_transient_credentials(index)
        save_config(self.cfg, CONFIG)
        if state.login_succeeded:
            state.note_text = "已退出登录，未保存的 SSH 密码已清空"
            state.note_error = False
        else:
            message = state.note_text
            if not message or message.startswith("正在通过 SSH"):
                message = "登录失败"
            state.note_text = "%s；未保存的 SSH 密码已清空" % message
            state.note_error = True
            state.last_error = True
        state.login_succeeded = False
        state.login_request = LoginRequest()
        state.auto_connect_after_switch = False
        if active:
            self.apply_active_session()
        self.style_server_rows()
        self.update_tray_tooltip()
        if self.pending_connect_endpoint:
            QTimer.singleShot(0, self.start_pending_single_connect)

    def confirm(self, title, text):
        dialog = QDialog(self)
        dialog.setWindowTitle(title)
        dialog.resize(430, 270)
        dialog.setStyleSheet(STYLE)
        outer = QVBoxLayout(dialog)
        outer.setContentsMargins(24, 22, 24, 18)
        outer.setSpacing(12)
        outer.addWidget(label(title, "dialogTitle"))
        message = label(text, "dialogText")
        message.setWordWrap(True)
        outer.addWidget(message)
        outer.addStretch()
        footer = QHBoxLayout()
        footer.addStretch()
        cancel = button("取消", dialog.reject, "ghostSmall")
        accept = button("确认", lambda: dialog.done(1), "dangerSmall")
        footer.addWidget(cancel)
        footer.addWidget(accept)
        outer.addLayout(footer)
        return dialog.exec() == 1

    def ask_save_credentials(self, profile):
        dialog = QDialog(self)
        dialog.setWindowTitle("保存登录凭据")
        dialog.resize(450, 290)
        dialog.setStyleSheet(STYLE)
        outer = QVBoxLayout(dialog)
        outer.setContentsMargins(24, 22, 24, 18)
        outer.setSpacing(12)
        outer.addWidget(label("保存登录凭据", "dialogTitle"))
        host = profile.get("host") or "当前服务器"
        text = label("是否在这台电脑上保存服务器“%s”的 SSH 密码？" % host, "dialogText")
        text.setWordWrap(True)
        outer.addWidget(text)
        card = QFrame()
        card.setObjectName("dialogCard")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(14, 12, 14, 12)
        save_box = QCheckBox("保存 SSH 密码")
        save_box.setChecked(bool(profile.get("save_credentials", False)))
        card_layout.addWidget(save_box)
        hint = label("不保存时，本次登录仍可正常进行，但下次需要重新输入。", "dialogText")
        hint.setWordWrap(True)
        card_layout.addWidget(hint)
        outer.addWidget(card)
        outer.addStretch()
        footer = QHBoxLayout()
        footer.addStretch()
        footer.addWidget(button("取消登录", dialog.reject, "ghostSmall"))
        footer.addWidget(button("继续登录", lambda: dialog.done(1), "primary"))
        outer.addLayout(footer)
        if dialog.exec() != 1:
            return None
        return save_box.isChecked()

    def toggle(self):
        if not self.cfg.get("servers"):
            self.note("尚未配置服务器，请点击 + 新增连接", True)
            self.pending_login = True
            self.new_profile()
            return
        endpoint = self.current_endpoint()
        state = self.get_session(endpoint)
        if state is not None and state.reconnect_active:
            self.cancel_reconnect(endpoint, "用户已取消自动重连")
            return
        if state is not None and state.reconnect_exhausted:
            self.manual_reconnect_for(endpoint)
            return
        if state is not None and state.worker is not None:
            state.worker.stop.set()
            state.pending = True
            state.note_text = "已请求退出登录"
            state.note_error = False
            if endpoint == self.current_endpoint():
                self.apply_active_session()
            else:
                self.style_server_rows()
                self.update_tray_tooltip()
            return
        self.start_login_for(endpoint)

    def start_login_for(self, endpoint):
        index = self.profile_index_by_endpoint(endpoint)
        if index < 0:
            return
        state = self.get_session(endpoint, create=True)
        if state.worker is not None:
            return
        self.reconnect.cancel(endpoint)
        state.reconnect_active = False
        state.reconnect_exhausted = False
        state.reconnect_cancelled = False
        state.reconnect_attempt = 0
        state.reconnect_max = 0
        resuming = state.login_request.resume_after_host_confirmation
        state.login_request.resume_after_host_confirmation = False
        if not resuming and not state.new_key and not self.pending_login:
            state.login_request = LoginRequest()
        profile = dict(self.cfg["servers"][index])
        if not profile or not all(profile.get(key) for key in ("host", "ssh_user")):
            self.pending_login = True
            if endpoint == self.current_endpoint():
                self.note("请补全服务器连接信息，保存后将自动继续登录", True)
            self.edit_profile(index)
            return
        if not profile.get("password") and not profile.get("key"):
            self.pending_login = True
            if endpoint == self.current_endpoint():
                self.note("请填写 SSH 密码或私钥路径，保存后将自动继续登录", True)
            self.edit_profile(index)
            return
        endpoint = self.profile_endpoint(profile)
        LOG.info("开始登录服务器 endpoint=%s", endpoint)
        request = state.login_request
        if not request.active or request.endpoint != endpoint:
            request = LoginRequest()
            request.active = True
            request.endpoint = endpoint
            state.login_request = request
        if not request.prompted:
            already_saved = (bool(profile.get("save_credentials"))
                             and bool(profile.get("password") or profile.get("key")))
            if already_saved:
                request.prompted = True
                request.save_choice = True
            else:
                save_choice = self.ask_save_credentials(profile)
                if save_choice is None:
                    state.login_request = LoginRequest()
                    return
                request.prompted = True
                request.save_choice = bool(save_choice)
        save_choice = request.save_choice
        profile["save_credentials"] = bool(save_choice)
        if save_choice:
            profile["password"] = protect_secret(unprotect_secret(profile.get("password", "")))
        self.cfg["servers"][index] = profile
        save_config(self.cfg, CONFIG)
        cfg = dict(profile)
        cfg["username"] = current_username()
        cfg["session_endpoint"] = endpoint
        if cfg.get("password", "").startswith("dpapi:"):
            cfg["password"] = unprotect_secret(cfg["password"])
        state.pending_password = cfg.get("password", "")
        state.login_succeeded = False
        state.last_error = False
        state.pending = False
        state.note_text = "正在通过 SSH 连接服务器…"
        state.note_error = False
        cfg["fingerprint"] = profile.get("fingerprint") or self.cfg["keys"].get(endpoint, "")
        state.worker_generation += 1
        # Keep the two-argument construction patchable by existing integrations.
        worker = Worker(cfg, self.bridge)
        worker.generation = state.worker_generation
        state.worker = worker
        state.worker.start()
        if endpoint == self.current_endpoint():
            self.apply_active_session()
        else:
            self.style_server_rows()
            self.update_tray_tooltip()

    def check_devices(self):
        if self.fetching:
            LOG.warning("上一轮 ADB 设备检查尚未结束，跳过本轮")
            return
        self.fetching = True
        path = self.current_profile().get("adb", "adb")
        def run():
            try:
                ready, error = devices(path)
            except Exception as exc:
                LOG.warning("ADB 设备检查失败 adb=%s", path, exc_info=True)
                ready, error = "", str(exc)
            self.bridge.devices.emit("", ready, error)
        threading.Thread(target=run, daemon=True).start()

    def on_session_devices(self, endpoint, ready, error):
        self.fetching = False
        info = " · ".join(filter(None, (ready, error))) or "未检测到在线设备"
        self.device.setText(info)
        self.device.setToolTip(info)
        state = self.sessions.get(endpoint) if endpoint else self.active_session()
        if state is not None and state.worker is not None:
            state.worker.serial = ready

    def show_devices(self, ready, error):
        self.on_session_devices(self.current_endpoint(), ready, error)

    def on_session_lease(self, endpoint, port):
        state = self.get_session(endpoint, create=True)
        state.port = int(port)
        state.pending = int(port) < 0
        if endpoint == self.current_endpoint():
            self.apply_active_session()
        else:
            self.style_server_rows()
            self.update_tray_tooltip()

    def on_session_status(self, endpoint, data):
        state = self.sessions.get(endpoint)
        if state is None or state.worker is None or state.worker.stop.is_set():
            return
        profile = self.profile_for_endpoint(endpoint)
        cfg_host = profile.get("host", "")
        auto_connect = False
        if not state.auth:
            LOG.info("服务器登录成功 host=%s", cfg_host)
            state.auth = True
            state.login_succeeded = True
            state.last_error = False
            try:
                ROOT.mkdir(exist_ok=True, parents=True)
                save_config(self.cfg, CONFIG)
            except OSError:
                state.note_text = "无法保存连接设置"
                state.note_error = True
            if state.auto_connect_after_switch:
                state.auto_connect_after_switch = False
                auto_connect = True
        state.snapshot = data
        if endpoint == self.current_endpoint():
            self.apply_active_session()
        else:
            self.style_server_rows()
            self.update_tray_tooltip()
        if auto_connect:
            pool = data["pool"]
            if pool.get("free"):
                QTimer.singleShot(0, lambda ep=endpoint: self.connect_port_for(ep, None))
            else:
                self.notify("ADB Team", "%s 已登录，但目前没有空闲端口。" % cfg_host)

    def show_status(self, data):
        self.on_session_status(self.current_endpoint(), data)

    def finished(self):
        self.on_session_done(self.current_endpoint())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "table"):
            QTimer.singleShot(0, self.fit_rows)

    def fit_rows(self):
        self.table.verticalHeader().setDefaultSectionSize(44)

    def render(self):
        pool = self.snapshot.get("pool", {})
        rows = pool.get("ports", [])
        leases = {x["port"]: x for x in self.snapshot.get("leases", [])}
        can = self.auth and not self.port and not self.pending
        self.auto.setEnabled(bool(can and pool.get("free")))
        self.refresh.setEnabled(self.auth and not self.pending)
        self.drop.setEnabled(self.port > 0 and not self.pending)
        self.copy.setEnabled(self.port > 0 and not self.pending)
        self.empty.setVisible(not rows)
        self.table.setRowCount(len(rows))
        for i, row in enumerate(rows):
            p = row["port"]
            owner = leases.get(p, {})
            state = "mine" if p == self.port and owner else row["state"]
            title = {"free": "空闲", "used": "使用中",
                     "mine": "我的转发", "occupied": "外部占用"}[state]
            for j, value in enumerate([str(p), title, owner.get("username"),
                                       owner.get("hostname"), owner.get("device_serial")]):
                item = QTableWidgetItem(value or "—")
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                if value:
                    item.setToolTip(value)
                if j == 0:
                    item.setFont(QFont("Consolas", 11, QFont.Weight.Bold))
                if j != 1:
                    item.setForeground(QColor("#1e3a8a" if j == 0 else
                                              "#203756" if value else BRAND_COLORS["secondary"]))
                if state == "mine":
                    item.setBackground(QColor("#e8f2ff"))
                self.table.setItem(i, j, item)
            if state == "free":
                action = button("连接", lambda _, n=p: self.connect_port(n), "free")
                action.setFixedSize(86, 24)
            elif state == "used":
                action = button("强制转发", lambda _, n=p, o=owner: self.connect_port(n, o), "danger")
                action.setFixedSize(102, 24)
            else:
                action = label("转发中" if state == "mine" else "不可用", "small")
                action.setAlignment(Qt.AlignmentFlag.AlignCenter)
            if isinstance(action, QPushButton):
                action.setEnabled(can)
            cell = QWidget()
            row_box = QHBoxLayout(cell)
            row_box.setContentsMargins(8, 0, 8, 0)
            row_box.setSpacing(0)
            row_box.addWidget(action, 1, Qt.AlignmentFlag.AlignCenter)
            self.table.setCellWidget(i, 5, cell)
        self.fit_rows()

    def send_for(self, endpoint, command, port=None, expected=""):
        state = self.sessions.get(endpoint)
        if state and state.worker and state.auth and not state.pending:
            if command != "refresh":
                state.pending = True
                if endpoint == self.current_endpoint():
                    self.apply_active_session()
                else:
                    self.style_server_rows()
                    self.update_tray_tooltip()
            state.worker.commands.put((command, port, expected))

    def send(self, command, port=None, expected=""):
        self.send_for(self.current_endpoint(), command, port, expected)

    def connect_port_for(self, endpoint, port, owner=None):
        if owner and not self.confirm("强制转发", "端口 %s 正由 %s（%s）使用。\n\n"
                                      "接管会立即中断对方在该端口上的调试。确认继续？"
                                      % (port, owner["username"], owner["hostname"])):
            return
        state = self.sessions.get(endpoint)
        if not state or not state.worker or state.pending or not state.auth:
            return
        state.note_text = "正在建立转发…"
        state.note_error = False
        if endpoint == self.current_endpoint():
            self.show_notice_ui(state.note_text, False)
        self.send_for(endpoint, "connect", port, owner["lease_id"] if owner else "")

    def connect_port(self, port, owner=None):
        self.connect_port_for(self.current_endpoint(), port, owner)

    def set_port(self, port):
        state = self.active_session(create=True)
        if state is not None:
            state.port = int(port)
            state.pending = int(port) < 0
        self.apply_active_session()

    def copy_cmd(self):
        QApplication.clipboard().setText(self.cmd.text())
        self.note("已复制，请在服务器终端执行")

    def release(self):
        endpoint = self.current_endpoint()
        state = self.get_session(endpoint)
        if state is not None and (state.reconnect_active or state.reconnect_exhausted):
            self.cancel_reconnect(endpoint, "用户已断开转发，自动重连已取消")
            return
        if state is not None:
            state.note_text = "正在断开转发…"
            state.note_error = False
            self.show_notice_ui(state.note_text, False)
        self.send_for(endpoint, "release")

    def closeEvent(self, event):
        if getattr(self, "closing", False):
            event.accept()
            return
        action = self.options.get("close_action", "ask")
        if action == "ask":
            action = self.ask_close_action()
        if action == "background":
            event.ignore()
            self.close_to_background()
        elif action == "exit":
            event.ignore()
            self.quit_app()
        else:
            event.ignore()


def main():
    setup_logging()
    app = QApplication(sys.argv)
    apply_application_theme(app)
    app.setQuitOnLastWindowClosed(False)
    if "--self-test" in sys.argv:
        win = MainWindow(offline=True)
        try:
            win.show()
            app.processEvents()
            ready = (win.table.columnCount() == 6 and
                     win.tabs.count() == 1 and
                     not win.auto.isEnabled() and
                     hasattr(win, "update_coordinator") and
                     win.update_button.text() == "检查更新")
            return 0 if ready else 1
        finally:
            win.closing = True
            win.close()
    ROOT.mkdir(parents=True, exist_ok=True)
    lock = QLockFile(str(ROOT / "client.lock"))
    if not lock.tryLock(150):
        notice = QMessageBox()
        notice.setWindowTitle("ADB Team 已在运行")
        notice.setText("当前用户已启动客户端，请从系统托盘打开。")
        notice.setInformativeText("下次双击图标也会继续使用这一个实例。")
        notice.setStandardButtons(QMessageBox.StandardButton.Ok)
        QTimer.singleShot(2500, notice.accept)
        notice.exec()
        return 1
    win = MainWindow()
    if "--background" not in sys.argv:
        win.show()
    if win.options.get("start_with_windows"):
        set_startup(True)
    if win.options.get("auto_connect"):
        QTimer.singleShot(600, win.toggle)
    return app.exec()

if __name__ == "__main__":
    sys.exit(main())
