"""ADB Team 多人转发客户端。"""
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
from PyQt6.QtCore import Qt, QObject, QLockFile, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QColor, QDesktopServices, QFont, QIcon, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QDialogButtonBox, QFormLayout, QFrame,
    QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMainWindow, QMenu,
    QMessageBox, QPushButton, QScrollArea, QSystemTrayIcon, QTabWidget,
    QTableWidget, QTableWidgetItem, QToolButton, QVBoxLayout, QWidget,
)
from team_link import Link, NewHost, RequestError, TaskError, devices, login
from team_update import UpdateChecker, UpdateDialog, launch_installer
from team_config import (
    DEFAULT_INTERVAL, DEFAULT_SERVICE_DIR, current_username, default_profile, load_config,
    normalize_config, protect_secret, save_config, set_startup, unprotect_secret,
    validate_interval, validate_profile,
)
from version import APP_VERSION


ROOT = Path.home() / ".adb-team"
CONFIG = ROOT / "client.json"
LOG_DIR = ROOT / "logs"
LOG_FILE = LOG_DIR / "client.log"
CRASH_FILE = LOG_DIR / "client-crash.log"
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
    status = pyqtSignal(dict)
    note = pyqtSignal(str, bool)
    lease = pyqtSignal(int)
    host = pyqtSignal(str)
    done = pyqtSignal()
    devices = pyqtSignal(str, str)


class LoginRequest:
    """In-memory login state for one user attempt across an SSH host-key confirmation."""

    def __init__(self):
        self.active = False
        self.endpoint = ""
        self.save_choice = False
        self.prompted = False
        self.resume_after_host_confirmation = False


class Worker(threading.Thread):
    def __init__(self, cfg, signals):
        super().__init__(daemon=True)
        self.cfg = cfg
        self.signals = signals
        self.commands = queue.Queue()
        self.stop = threading.Event()
        self.serial = ""
        self.previous = None

    def error(self, text):
        LOG.warning("后台提示：%s", text)
        self.signals.note.emit(text, True)

    def cycle(self, link):
        next_status = time.monotonic() + 3
        while not self.stop.is_set():
            if time.monotonic() >= next_status:
                self.signals.status.emit(link.status())
                next_status = time.monotonic() + 3
            try:
                link.tick(self.serial, self.error)
                if self.previous:
                    old, self.previous = self.previous, None
                    grant = link.attach(self.serial, port=old["port"], resume=old["resume"])
                    self.signals.lease.emit(grant["port"])
                    self.signals.note.emit("已恢复原端口的转发", False)
                    next_status = 0
                try:
                    command, port, expected = self.commands.get(timeout=0.03)
                except queue.Empty:
                    continue
                next_status = 0
                if command == "release":
                    link.release()
                    self.signals.lease.emit(0)
                    self.signals.note.emit("已断开转发，端口已释放", False)
                elif command == "connect":
                    # 建立转发前检查本机 ADB，尤其不能因本机配置错误中断同事的工作。
                    try:
                        self.serial, warning = devices(self.cfg["adb"])
                    except Exception as exc:
                        raise RequestError("本机 ADB 不可用：%s" % exc)
                    self.signals.devices.emit(self.serial, warning)
                    if self.stop.is_set():
                        return
                    grant = link.attach(self.serial, port, expected)
                    self.signals.lease.emit(grant["port"])
                    self.signals.note.emit("转发已建立。请在服务器上执行下方命令", False)
            except RequestError as exc:
                self.error(str(exc))
                self.signals.lease.emit(link.lease["port"] if link.lease else 0)
                next_status = 0

    def run(self):
        failures = 0
        LOG.info("SSH 工作线程启动 host=%s user=%s", self.cfg.get("host"),
                 self.cfg.get("ssh_user"))
        try:
            while not self.stop.is_set():
                ssh = link = None
                try:
                    ssh = login(self.cfg)
                    link = Link(ssh, self.cfg)
                    self.signals.status.emit(link.status())
                    if not self.previous:
                        self.signals.note.emit("服务器已连接，请选择一个端口", False)
                    self.cycle(link)
                    break
                except NewHost as exc:
                    self.signals.host.emit(str(exc))
                    break
                except paramiko.AuthenticationException:
                    LOG.warning("SSH 认证失败 host=%s user=%s",
                                self.cfg.get("host"), self.cfg.get("ssh_user"))
                    self.error("SSH 登录失败，请检查账号、密码或私钥")
                    break
                except RequestError as exc:
                    LOG.warning("SSH 连接请求失败：%s", exc)
                    self.error(str(exc))
                    break
                except Exception as exc:
                    LOG.exception("SSH 工作线程异常")
                    if link and link.lease:
                        self.previous = link.lease
                        failures = 0
                    if not self.previous or failures >= 4:
                        self.error("连接失败：%s" % exc)
                        break
                    failures += 1
                    self.signals.lease.emit(-1)
                    self.error("网络中断，正在尝试恢复原端口（%s/4）" % failures)
                    if ssh:
                        ssh.close()
                        ssh = link = None
                    if self.stop.wait(2 ** failures):
                        break
                finally:
                    if link and self.stop.is_set():
                        link.release()
                    if ssh:
                        ssh.close()
        finally:
            LOG.info("SSH 工作线程结束 host=%s", self.cfg.get("host"))
            self.signals.done.emit()



STYLE = """
QWidget {
    font:13px 'Microsoft YaHei UI';
    color:#29364d;
}
QMainWindow, QWidget#root {
    background:#eef2f7;
}
QWidget#shell {
    background:#f2f5f9;
}
QFrame#sidebar {
    background:#ffffff;
    border-right:1px solid #dfe5ed;
}
QWidget#content {
    background:#f2f5f9;
}
QFrame#board {
    background:#ffffff;
    border:1px solid #dfe6ef;
    border-radius:12px;
}
QFrame#deviceStrip {
    background:#ffffff;
    border:1px solid #e0e7f0;
    border-radius:10px;
}
QFrame#statusPill {
    background:#ffffff;
    border:1px solid #dfe6ef;
    border-radius:15px;
}
QFrame#commandBar {
    background:#ffffff;
    border:1px solid #dfe6ef;
    border-radius:10px;
}
QLabel#pageTitle {font-size:24px;font-weight:700;color:#1c2d48;}
QLabel#pageSubtitle {font-size:12px;color:#7b899d;}
QLabel#sectionTitle {font-size:13px;font-weight:700;color:#40516b;}
QLabel#boardTitle {font-size:16px;font-weight:700;color:#263958;}
QLabel#boardInfo {font-size:12px;color:#7b899d;}
QLabel#stripTitle {font-size:12px;font-weight:700;color:#4c5e77;}
QLabel#stripText {font-size:12px;color:#718198;}
QLabel#stateText {font-size:12px;color:#53657d;}
QLabel#stateDot, QLabel#deviceDot {color:#2f6fde;font-size:12px;}
QLabel#commandTitle {font-size:13px;font-weight:700;color:#40516b;}
QLabel#commandInfo {font-size:12px;color:#8794a6;}
QLabel#emptyState {font-size:13px;color:#8b98aa;}
QLabel#sidebarHint {font-size:12px;color:#8492a5;}
QLabel#sidebarLabel {font-size:11px;color:#8996a7;}
QPushButton#ghostSmall {background:transparent;border:1px solid transparent;color:#5d6f87;padding:5px 8px;}
QPushButton#ghostSmall:hover {background:#eef4fb;border-color:#dae5f2;}
QPushButton#secondary {background:#eef4ff;border:1px solid #d9e7ff;color:#2865cb;padding:7px 12px;}
QPushButton#sidebarButton {background:#f5f8fc;border:1px solid #e1e8f1;color:#52657f;padding:8px 12px;}
QPushButton#dangerSmall {background:#fff4f0;border:1px solid #ffe2d8;color:#b65339;padding:5px 10px;}
QFrame#card {
    background:#ffffff;
    border:1px solid #dfe6ef;
    border-radius:12px;
}
QFrame#card:hover {
    border-color:#d8e0ec;
}
QLabel {
    background:transparent;
    border:0;
}
QLabel#brand {
    font-size:24px;
    font-weight:700;
    color:#172b4d;
}
QLabel#title {
    font-size:17px;
    font-weight:700;
    color:#263958;
}
QLabel#small {
    color:#687a93;
    font-size:13px;
}
QLabel#mono {
    font:14px Consolas;
    color:#285ecc;
    background:#f3f7ff;
    border:1px solid #e4edff;
    border-radius:8px;
    padding:7px 10px;
}
QLineEdit {
    border:1px solid #d6deea;
    background:#fbfcfe;
    padding:8px 10px;
    border-radius:8px;
    selection-background-color:#2f6fde;
}
QLineEdit:focus {
    border-color:#4a83e8;
    background:#ffffff;
}
QLineEdit:disabled {
    background:#f0f3f7;
    color:#8997aa;
}
QPushButton {
    background:#ffffff;
    border:1px solid #d4deeb;
    border-radius:8px;
    padding:8px 13px;
    color:#344966;
}
QPushButton:hover {
    background:#f5f9ff;
    border-color:#8eb1e8;
    color:#2459b3;
}
QPushButton:pressed {
    background:#eaf2ff;
}
QPushButton#primary {
    background:#2f6fde;
    border-color:#2f6fde;
    color:#ffffff;
    font-weight:600;
    padding:9px 14px;
}
QPushButton#primary:hover {
    background:#255fc4;
    border-color:#255fc4;
}
QPushButton#free {
    color:#2466c4;
    background:#edf4ff;
    border:1px solid #dce9ff;
    padding:2px 8px;
}
QPushButton#free:hover {
    background:#e0ecff;
}
QPushButton#danger {
    color:#b54d35;
    background:#fff3ef;
    border:1px solid #ffe1d8;
    padding:2px 8px;
}
QPushButton#danger:hover {
    background:#ffe8e1;
}
QPushButton#icon {
    border:1px solid #d8e1ed;
    background:#ffffff;
    color:#49607c;
    border-radius:9px;
    padding:2px;
    min-width:26px;
    max-width:30px;
    min-height:26px;
    max-height:30px;
}
QPushButton#icon:hover {
    background:#eef5ff;
    border-color:#9cbbe9;
    color:#2f6fde;
}
QPushButton#text {
    border:none;
    background:transparent;
    color:#2f69d0;
    padding:5px 6px;
}
QPushButton#text:hover {
    background:#edf4ff;
}
QPushButton:disabled, QPushButton#primary:disabled, QPushButton#free:disabled,
QPushButton#danger:disabled, QPushButton#text:disabled {
    background:#f1f4f8;
    color:#9aa8ba;
    border-color:#e7ecf3;
}
QTableWidget {
    border:none;
    background:#ffffff;
    alternate-background-color:#fbfcff;
    outline:none;
    gridline-color:transparent;
    font-size:13px;
}
QTableWidget::item {
    border-bottom:1px solid #eef2f7;
    padding:2px;
}
QHeaderView::section {
    color:#718198;
    background:#f5f8fc;
    font-size:12px;
    font-weight:600;
    border:none;
    border-bottom:1px solid #e8edf4;
    padding:9px 5px;
}
QScrollArea {
    border:none;
    background:transparent;
}
QScrollBar:vertical {
    background:transparent;
    width:8px;
    margin:2px 0;
}
QScrollBar::handle:vertical {
    background:#cbd5e3;
    min-height:32px;
    border-radius:4px;
}
QScrollBar::handle:vertical:hover {
    background:#aab9cd;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height:0;
}
QFrame#userRow {
    background:#f6f8fb;
    border:1px solid #e3e9f1;
    border-radius:8px;
}
QLabel#userName {font-size:12px;font-weight:600;color:#40526c;}
QFrame#dialogCard {
    background:#f7f9fc;
    border:1px solid #e3e9f2;
    border-radius:10px;
}
QLabel#dialogTitle {font-size:20px;font-weight:700;color:#1f304a;}
QLabel#dialogText {font-size:13px;color:#6c7e94;}
QPushButton#choice {text-align:left;padding:12px 14px;font-weight:600;color:#2c4d7b;background:#ffffff;border:1px solid #d8e3f0;}
QPushButton#choice:hover {background:#eef5ff;border-color:#8db2e9;}
QPushButton#choiceDanger {text-align:left;padding:12px 14px;font-weight:600;color:#a84631;background:#fff7f4;border:1px solid #f3d8ce;}
QPushButton#choiceDanger:hover {background:#ffede6;border-color:#ebbfae;}
QToolTip {
    background:#1d2d46;
    color:#ffffff;
    padding:5px;
    border:none;
}
QFrame#serverRow {
    background:#ffffff;
    border:1px solid #e7ebf2;
    border-radius:9px;
}
QFrame#serverRow:hover {
    background:#fafdff;
    border-color:#cbd9ec;
}
QFrame#serverRow[selected="true"] {
    background:#edf4ff;
    border:1px solid #91b5ee;
}
QFrame#serverRow[inUse="true"] {
    background:#edf4ff;
    border:1px solid #91b5ee;
}
QFrame#serverRow[inUse="true"]:hover {
    background:#edf4ff;
    border-color:#91b5ee;
}
QTabWidget#mainTabs::pane {
    border:0;
    background:#f2f5f9;
}
QTabBar::tab {
    background:#e8edf4;
    color:#667890;
    padding:10px 28px;
    border:0;
}
QTabBar::tab:selected {
    background:#f2f5f9;
    color:#235dd9;
    font-weight:700;
}
QTableWidget#serviceTable {
    border:1px solid #dfe6ef;
    border-radius:10px;
    background:#ffffff;
}
QLabel#serviceMetric {
    font-size:18px;
    font-weight:700;
    color:#213a5f;
}
QLabel#serviceMetricLabel {
    font-size:11px;
    color:#7c8ca2;
}
QLabel#serverDot {
    font-size:17px;
    color:#b5c0cf;
}
QLabel#serverDot[selected="true"] {
    color:#2f6fde;
}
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


class MainWindow(QMainWindow):
    def __init__(self, offline=False):
        super().__init__()
        self.setWindowTitle("ADB Team %s  ·  多人设备转发" % APP_VERSION)
        self.setWindowIcon(badge_icon())
        self.resize(1180, 800)
        self.setMinimumSize(970, 650)
        self.setStyleSheet(STYLE)
        self.worker = None
        self.port = 0
        self.pending = False
        self.auth = False
        self.snapshot = {}
        self.new_key = ""
        self.closing = False
        self.fetching = False
        self.login_succeeded = False
        self.bridge = Signals()
        self.bridge.note.connect(self.note)
        self.bridge.lease.connect(self.set_port)
        self.bridge.status.connect(self.show_status)
        self.bridge.devices.connect(self.show_devices)
        self.bridge.host.connect(self.save_prompt)
        self.bridge.done.connect(self.finished)
        self.cfg = load_config(CONFIG) if not offline else normalize_config({})
        self.options = self.cfg["options"]
        self.tray = None
        self.connected_index = None
        self.connected_endpoint = ""
        self.switching_to = None
        self.auto_connect_after_switch = False
        self.pending_login = False
        self.pending_password = ""
        self.login_request = LoginRequest()
        self.pending_update = None
        self.update_prompt_open = False
        self.update_check_manual = False
        self.updater = UpdateChecker("team", APP_VERSION, self)
        self.updater.signals.available.connect(self.update_available)
        self.updater.signals.up_to_date.connect(self.update_up_to_date)
        self.updater.signals.failed.connect(self.update_failed)
        self.server_checks = []
        self.server_row_widgets = []
        self.profile_edits = {}
        self.notified_to_tray = False
        self.device_set = None
        self.build()
        self.set_port(0)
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
            QTimer.singleShot(1800, lambda: self.check_updates(auto=True))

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
        sidebar.setFixedWidth(350)
        side = QVBoxLayout(sidebar)
        side.setContentsMargins(18, 20, 18, 18)
        side.setSpacing(13)
        columns.addWidget(sidebar)

        brand = QHBoxLayout()
        icon = label("")
        icon.setPixmap(self.windowIcon().pixmap(34, 34))
        brand.addWidget(icon)
        brand_text = QVBoxLayout()
        brand_text.setSpacing(0)
        brand_text.addWidget(label("ADB Team", "brand"))
        brand_text.addWidget(label("多人设备转发", "sidebarHint"))
        brand.addLayout(brand_text)
        brand.addStretch()
        side.addLayout(brand)

        section = QHBoxLayout()
        section.addWidget(label("服务器", "sectionTitle"))
        section.addStretch()
        plus = button("+", self.new_profile, "icon")
        plus.setToolTip("新增服务器连接")
        section.addWidget(plus)
        self.batch_delete = button("−", self.delete_selected_profiles, "icon")
        self.batch_delete.setToolTip("删除勾选的服务器")
        section.addWidget(self.batch_delete)
        side.addLayout(section)

        self.server_scroll = QScrollArea()
        self.server_scroll.setObjectName("serverScroll")
        self.server_scroll.setWidgetResizable(True)
        self.server_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.server_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.server_scroll.setMinimumHeight(180)
        self.server_host = QWidget()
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
        user_layout.setContentsMargins(10, 8, 10, 8)
        user_layout.setSpacing(7)
        user_layout.addWidget(label("当前用户", "sidebarLabel"))
        self.username = label(current_username(), "userName")
        self.username.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.username.setToolTip(current_username())
        user_layout.addWidget(self.username, 1)
        side.addWidget(user_row)

        self.enter = button("登录并查看端口", self.toggle, "primary")
        self.enter.setMinimumHeight(40)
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
        body.setContentsMargins(28, 22, 28, 24)
        body.setSpacing(18)
        columns.addWidget(content, 1)

        header = QHBoxLayout()
        heading = QVBoxLayout()
        heading.setSpacing(2)
        heading.addWidget(label("设备端口", "pageTitle"))
        heading.addWidget(label("查看并使用团队成员共享的 Android 设备连接", "pageSubtitle"))
        header.addLayout(heading)
        header.addStretch()
        pill = QFrame()
        pill.setObjectName("statusPill")
        pill_layout = QHBoxLayout(pill)
        pill_layout.setContentsMargins(11, 6, 11, 6)
        pill_layout.setSpacing(6)
        pill_layout.addWidget(label("●", "stateDot"))
        self.state = label("未登录", "stateText")
        pill_layout.addWidget(self.state)
        header.addWidget(pill)
        body.addLayout(header)

        strip = QFrame()
        strip.setObjectName("deviceStrip")
        strip_layout = QHBoxLayout(strip)
        strip_layout.setContentsMargins(14, 10, 12, 10)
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
        board_header.setContentsMargins(18, 15, 18, 12)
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

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["端口", "状态", "使用人", "计算机", "设备序列号", "操作"])
        self.table.verticalHeader().hide()
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table_header = self.table.horizontalHeader()
        table_header.setStretchLastSection(False)
        table_header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        for i, width in [(0, 72), (1, 90), (5, 156), (4, 170)]:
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
        command_layout.setContentsMargins(16, 12, 12, 12)
        command_layout.setSpacing(8)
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
            selected = index == active
            in_use = self.profile_in_use(self.cfg["servers"][index])
            row.setProperty("selected", selected)
            row.setProperty("inUse", in_use)
            row.style().unpolish(row)
            row.style().polish(row)
            dot = getattr(row, "server_dot", None)
            if dot is not None:
                dot.setText("●" if selected else "○")
                dot.setProperty("selected", selected)
                dot.style().unpolish(dot)
                dot.style().polish(dot)
            title = getattr(row, "server_title", None)
            if title is not None:
                title.setStyleSheet(
                    "font-weight:600;font-size:13px;color:%s;" %
                    ("#235dd9" if selected else "#263b59"))

    def profile_endpoint(self, profile):
        return "%s:%s" % (profile.get("host", ""), profile.get("ssh_port", 22))

    def profile_in_use(self, profile):
        return bool(self.connected_endpoint) and self.profile_endpoint(profile) == self.connected_endpoint

    def row_clicked(self, event, index):
        if event.button() == Qt.MouseButton.LeftButton:
            if not self.profile_in_use(self.cfg["servers"][index]):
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
            row.setCursor(Qt.CursorShape.ArrowCursor if in_use else Qt.CursorShape.PointingHandCursor)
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
            name = label(self.profile_text(profile), "small")
            name.setStyleSheet(
                "font-weight:600;font-size:13px;color:%s;" %
                ("#235dd9" if selected else "#263b59"))
            name.setFixedWidth(138)
            row.server_title = name
            text.addWidget(name)
            sub = label(self.profile_subtitle(profile), "small")
            sub.setStyleSheet("color:#8090a6;font-size:11px;")
            sub.setFixedWidth(138)
            text.addWidget(sub)
            layout.addLayout(text, 1)

            check = QCheckBox()
            check.setToolTip("仅勾选，不会切换或连接服务器")
            check.setFixedWidth(16)
            layout.addWidget(check)
            self.server_checks.append(check)

            gear = button("⚙", lambda _, n=index: self.edit_profile(n), "icon")
            gear.setFixedSize(28, 28)
            gear.setEnabled(not in_use)
            gear.setToolTip("当前服务器使用中，退出登录后可编辑" if in_use else "编辑服务器")
            layout.addWidget(gear)

            minus = button("−", lambda _, n=index: self.delete_profile(n), "icon")
            minus.setFixedSize(28, 28)
            minus.setEnabled(not in_use)
            minus.setToolTip("当前服务器使用中，退出登录后可删除" if in_use else "删除服务器")
            layout.addWidget(minus)
            self.server_rows.insertWidget(self.server_rows.count() - 1, row)
            self.server_row_widgets.append(row)
        count = len(self.cfg["servers"])
        self.server_summary.setText(
            "点击服务器行切换；复选框用于批量删除（共 %s 个）" % count
            if count else "暂无服务器，请点击右上角 + 新增连接")
        self.enter.setEnabled(bool(count))

    def profile_dialog(self, profile=None, title="服务器连接"):
        profile = dict(profile or default_profile())
        dialog = QDialog(self)
        dialog.setWindowTitle(title)
        dialog.resize(520, 620)
        dialog.setStyleSheet(STYLE)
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
        for field in inputs.values():
            field.returnPressed.connect(lambda: dialog.done(1))
        footer = QHBoxLayout()
        footer.addStretch()
        footer.addWidget(button("取消", dialog.reject, "ghostSmall"))
        footer.addWidget(button("保存", lambda: dialog.done(1), "primary"))
        outer.addLayout(footer)
        if dialog.exec() != 1:
            return None
        data = {key: edit.text() if key == "password" else edit.text().strip()
                for key, edit in inputs.items()}
        try:
            data = validate_profile(data)
        except ValueError as exc:
            self.confirm("输入内容有误", str(exc))
            return None
        data["name"] = data["name"] or data["host"]
        data["save_credentials"] = save_box.isChecked()
        if save_box.isChecked():
            data["password"] = protect_secret(data["password"])
        else:
            # Keep them in memory for the login that follows the dialog. The
            # save flag ensures save_config strips them from disk.
            data["password"] = str(data.get("password", ""))
        return data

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

    def select_profile(self, index):
        if not 0 <= index < len(self.cfg["servers"]):
            return
        previous = int(self.cfg.get("active", -1))
        if index == previous and not self.worker:
            return
        self.clear_transient_credentials(previous)
        self.cfg["active"] = index
        self.load_profile(self.cfg["servers"][index])
        save_config(self.cfg, CONFIG)
        self.check_devices()
        self.style_server_rows()
        if self.worker:
            self.switching_to = index
            self.note("正在断开当前服务器并切换…")
            self.worker.stop.set()
            self.enter.setEnabled(False)
            self.style_server_rows()

    def new_profile(self):
        had_servers = bool(self.cfg["servers"])
        data = self.profile_dialog(default_profile(), "新增服务器连接")
        if data is None:
            return
        self.cfg["servers"].append(data)
        if not had_servers:
            self.cfg["active"] = 0
        save_config(self.cfg, CONFIG)
        self.schedule_server_rows()
        if not had_servers:
            self.check_devices()
        if not had_servers and self.pending_login:
            self.pending_login = False
            QTimer.singleShot(100, self.toggle)

    def edit_profile(self, index):
        if not 0 <= index < len(self.cfg["servers"]):
            return
        endpoint_keys = ("host", "ssh_user", "ssh_port", "api_port")
        was_active = index == int(self.cfg.get("active", 0))
        original = dict(self.cfg["servers"][index])
        data = self.profile_dialog(original, "编辑服务器连接")
        if data is None:
            return
        if index == self.connected_index and any(
                str(data.get(key)) != str(original.get(key)) for key in endpoint_keys):
            QMessageBox.information(
                self, "正在连接服务器",
                "当前服务器正在使用中。可以修改名称和记住的凭据；"
                "IP、用户名、SSH 端口或 API 端口请在切换或退出登录后修改。")
            return
        self.cfg["servers"][index] = data
        if was_active:
            self.cfg["active"] = index
        save_config(self.cfg, CONFIG)
        self.schedule_server_rows()
        if self.pending_login:
            self.pending_login = False
            QTimer.singleShot(100, self.toggle)

    def delete_profile(self, index):
        if not 0 <= index < len(self.cfg["servers"]):
            return
        if index == self.connected_index:
            QMessageBox.information(
                self, "正在连接服务器",
                "请先切换到其他服务器或退出登录，再删除当前正在使用的服务器。")
            return
        profile = self.cfg["servers"][index]
        if not self.confirm("删除服务器", "确定删除“%s”吗？" % self.profile_text(profile)):
            return
        del self.cfg["servers"][index]
        self.cfg["active"] = min(index, len(self.cfg["servers"]) - 1) if self.cfg["servers"] else -1
        if self.connected_index is not None and index < self.connected_index:
            self.connected_index -= 1
        save_config(self.cfg, CONFIG)
        self.schedule_server_rows()

    def delete_selected_profiles(self):
        indexes = [i for i, check in enumerate(self.server_checks) if check.isChecked()]
        if not indexes:
            QMessageBox.information(self, "删除服务器", "请先勾选要删除的服务器。")
            return
        if self.connected_index in indexes:
            QMessageBox.information(
                self, "正在连接服务器",
                "当前正在使用的服务器不能批量删除。请取消勾选它，或先切换、退出登录。")
            return
        if not self.confirm("批量删除服务器", "确定删除勾选的 %s 个服务器吗？" % len(indexes)):
            return
        for index in reversed(indexes):
            del self.cfg["servers"][index]
        if self.connected_index is not None:
            self.connected_index -= sum(index < self.connected_index for index in indexes)
        self.cfg["active"] = (min(int(self.cfg.get("active", 0)),
                                 len(self.cfg["servers"]) - 1)
                              if self.cfg["servers"] else -1)
        save_config(self.cfg, CONFIG)
        count = len(self.cfg["servers"])
        self.server_summary.setText(
            "点击服务器行切换；复选框用于批量删除（共 %s 个）" % count
            if count else "暂无服务器，请点击右上角 + 新增连接")
        self.enter.setEnabled(bool(count))
        self.schedule_server_rows()

    def setup_tray(self):
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = QSystemTrayIcon(self.windowIcon(), self)
            self.tray.setToolTip("ADB Team")
            menu = QMenu(self)
            menu.addAction("打开主窗口", self.show_window)
            self.tray_server_menu = menu.addMenu("切换服务器（自动分配空闲端口）")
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

    def rebuild_tray_server_menu(self):
        menu = getattr(self, "tray_server_menu", None)
        if menu is None:
            return
        menu.clear()
        servers = self.cfg.get("servers", [])
        if not servers:
            empty = menu.addAction("暂无服务器")
            empty.setEnabled(False)
            return
        active = int(self.cfg.get("active", -1))
        for index, profile in enumerate(servers):
            label = self.profile_text(profile)
            if index == active and self.auth and self.port > 0:
                label += "（正在使用）"
            action = menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(index == active)
            action.setEnabled(not (index == active and self.auth and self.port > 0))
            action.triggered.connect(
                lambda checked=False, i=index: self.switch_server_from_tray(i))

    def switch_server_from_tray(self, index):
        if not 0 <= index < len(self.cfg.get("servers", [])):
            return
        active = int(self.cfg.get("active", -1))
        if self.worker and index == active:
            if self.auth and self.port > 0:
                self.notify("ADB Team", "该服务器已经连接并占用端口 %s。" % self.port)
            elif self.auth and not self.pending:
                self.connect_port(None)
            else:
                self.notify("ADB Team", "正在登录或建立转发，请稍候。")
            return
        LOG.info("托盘切换服务器 index=%s name=%s", index,
                 self.profile_text(self.cfg["servers"][index]))
        self.auto_connect_after_switch = True
        self.notify("正在切换服务器", self.profile_text(self.cfg["servers"][index]))
        self.select_profile(index)
        if not self.worker:
            QTimer.singleShot(0, self.toggle)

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
        worker = self.worker.is_alive() if self.worker else False
        LOG.info(
            "健康检查 auth=%s worker=%s port=%s pending=%s fetching=%s "
            "visible=%s threads=%s", self.auth, worker, self.port,
            self.pending, self.fetching, self.isVisible(),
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
        if self.worker:
            self.worker.stop.set()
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
        dialog.resize(500, 520)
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
        checks = {}
        for key, text in (("start_with_windows", "开机自动启动"), ("auto_connect", "启动时自动连接"), ("device_notifications", "设备插拔通知"), ("stop_when_empty", "无在线设备时停止转发")):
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
        except ValueError:
            self.confirm("设置格式错误", "检查间隔必须是至少 5 秒的整数。")
            return
        for key, box in checks.items():
            self.options[key] = box.isChecked()
        self.options["device_interval"] = new_interval
        if reset_close.isChecked():
            self.options["close_action"] = "ask"
        if not set_startup(bool(self.options["start_with_windows"])):
            self.confirm("设置保存失败", "无法更新 Windows 开机自启设置。")
        save_config(self.cfg, CONFIG)
        self.timer.setInterval(new_interval * 1000)

    def check_updates(self, auto=False):
        self.update_check_manual = not auto
        if self.pending_update:
            self.prompt_update()
            return
        self.update_button.setEnabled(False)
        self.update_button.setText("正在检查…")
        self.updater.check()

    def update_available(self, release):
        self.pending_update = release
        self.update_button.setEnabled(True)
        self.update_button.setText("安装更新 %s" % release["version"])
        if self.isVisible() or self.update_check_manual:
            self.show_window()
            self.prompt_update()
        elif self.tray:
            self.tray.showMessage(
                "ADB Team 有新版本", "点击安装 %s，转发会在替换期间短暂重连。" %
                release["version"], QSystemTrayIcon.MessageIcon.Information, 12000)

    def update_up_to_date(self, version):
        self.update_button.setEnabled(True)
        self.update_button.setText("检查更新")
        if self.update_check_manual:
            QMessageBox.information(self, "检查更新",
                                    "当前已是最新版本（%s）。" % version)

    def update_failed(self, message):
        self.update_button.setEnabled(True)
        self.update_button.setText("检查更新")
        if self.update_check_manual:
            QMessageBox.warning(self, "检查更新", message)

    def prompt_update(self):
        if not self.pending_update or self.update_prompt_open:
            return
        self.update_prompt_open = True
        dialog = UpdateDialog(self.updater, self.pending_update, self)
        try:
            accepted = dialog.exec() == QDialog.DialogCode.Accepted
            path = dialog.downloaded_path
        finally:
            self.update_prompt_open = False
        if not accepted or not path:
            return
        background = ("--background" in sys.argv or
                      self.options.get("start_with_windows", False))
        try:
            launch_installer(path, background=background)
        except Exception as exc:
            QMessageBox.warning(self, "更新失败", str(exc))
            return
        self.closing = True
        if self.worker:
            self.worker.stop.set()
        save_config(self.cfg, CONFIG)
        if self.tray:
            self.tray.hide()
        QApplication.instance().quit()

    def note(self, msg, error=False):
        self.notice.setText(msg)
        self.notice.setToolTip(msg)
        self.notice.setStyleSheet("color:%s" % ("#b5431c" if error else "#426184"))

    def save_prompt(self, value):
        self.new_key = value

    def finished(self):
        LOG.info("客户端连接状态结束")
        self.worker = None
        self.auth = False
        self.snapshot = {}
        self.enter.setText("登录并查看端口")
        self.enter.setEnabled(True)
        self.state.setText("未登录")
        self.summary.setText("登录后自动刷新")
        self.connected_index = None
        self.connected_endpoint = ""
        self.set_port(0)
        if self.switching_to is not None:
            self.switching_to = None
            self.style_server_rows()
            QTimer.singleShot(100, self.toggle)
            return
        if self.closing:
            save_config(self.cfg, CONFIG)
            QApplication.instance().quit()
            return
        if self.new_key:
            key, self.new_key = self.new_key, ""
            msg = ("首次连接 %s，请与管理员核对 SSH 主机指纹。\n\n%s\n\n确认信任并继续登录？"
                   % (self.endpoint, key))
            if self.confirm("确认服务器身份", msg):
                self.cfg["keys"][self.endpoint] = key
                profile = self.current_profile()
                profile["fingerprint"] = key
                profile["password"] = self.pending_password
                self.save_profile(profile)
                self.login_request.resume_after_host_confirmation = True
                self.toggle()
            else:
                self.clear_transient_credentials(int(self.cfg.get("active", -1)))
                save_config(self.cfg, CONFIG)
                self.note("已取消登录，未保存的 SSH 密码已清空")
            return
        # Any failed attempt or manual logout ends the in-memory credential
        # lifetime unless the user chose to save it.
        self.clear_transient_credentials(int(self.cfg.get("active", -1)))
        save_config(self.cfg, CONFIG)
        if self.login_succeeded:
            self.note("已退出登录，未保存的 SSH 密码已清空")
        else:
            message = self.notice.text()
            if not message or message.startswith("正在通过 SSH"):
                message = "登录失败"
            self.note("%s；未保存的 SSH 密码已清空" % message, True)
        self.login_succeeded = False
        self.login_request = LoginRequest()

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
        resuming = self.login_request.resume_after_host_confirmation
        self.login_request.resume_after_host_confirmation = False
        if not resuming and not self.new_key and not self.pending_login:
            self.login_request = LoginRequest()
        if not self.cfg.get("servers"):
            self.note("尚未配置服务器，请点击 + 新增连接", True)
            self.pending_login = True
            self.new_profile()
            return
        if self.worker:
            self.worker.stop.set()
            self.enter.setEnabled(False)
            self.enter.setText("正在退出…")
            self.pending = True
            self.render()
            self.note("已请求退出登录")
            return
        index = int(self.cfg.get("active", -1))
        profile = dict(self.current_profile())
        if not profile or not all(profile.get(key) for key in ("host", "ssh_user")):
            self.note("请补全服务器连接信息，保存后将自动继续登录", True)
            self.pending_login = True
            self.edit_profile(index)
            return
        if not profile.get("password") and not profile.get("key"):
            self.note("请填写 SSH 密码或私钥路径，保存后将自动继续登录", True)
            self.pending_login = True
            self.edit_profile(index)
            return
        endpoint = "%s:%s" % (profile.get("host", ""), profile.get("ssh_port", 22))
        LOG.info("开始登录服务器 endpoint=%s", endpoint)
        if not self.login_request.active or self.login_request.endpoint != endpoint:
            self.login_request = LoginRequest()
            self.login_request.active = True
            self.login_request.endpoint = endpoint
        if not self.login_request.prompted:
            save_choice = self.ask_save_credentials(profile)
            if save_choice is None:
                self.login_request = LoginRequest()
                return
            self.login_request.prompted = True
            self.login_request.save_choice = bool(save_choice)
        save_choice = self.login_request.save_choice
        profile["save_credentials"] = bool(save_choice)
        if save_choice:
            profile["password"] = protect_secret(unprotect_secret(profile.get("password", "")))
        self.cfg["servers"][index] = profile
        save_config(self.cfg, CONFIG)
        cfg = dict(profile)
        cfg["username"] = current_username()
        if cfg.get("password", "").startswith("dpapi:"):
            cfg["password"] = unprotect_secret(cfg["password"])
        self.endpoint = "%s:%s" % (cfg["host"], cfg["ssh_port"])
        self.connected_index = index
        self.connected_endpoint = self.endpoint
        self.style_server_rows()
        self.pending_password = cfg.get("password", "")
        self.login_succeeded = False
        cfg["fingerprint"] = profile.get("fingerprint") or self.cfg["keys"].get(self.endpoint, "")
        self.enter.setText("取消登录")
        self.state.setText("登录中")
        self.note("正在通过 SSH 连接服务器…")
        self.worker = Worker(cfg, self.bridge)
        self.worker.start()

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
            self.bridge.devices.emit(ready, error)
        threading.Thread(target=run, daemon=True).start()

    def show_devices(self, ready, error):
        self.fetching = False
        info = " · ".join(filter(None, (ready, error))) or "未检测到在线设备"
        self.device.setText(info)
        self.device.setToolTip(info)
        if self.worker:
            self.worker.serial = ready

    def show_status(self, data):
        if not self.worker or self.worker.stop.is_set():
            return
        cfg_host = self.current_profile().get("host", "")
        auto_connect = False
        if not self.auth:
            LOG.info("服务器登录成功 host=%s", cfg_host)
            self.auth = True
            self.login_succeeded = True
            self.enter.setText("退出登录")
            try:
                ROOT.mkdir(exist_ok=True, parents=True)
                save_config(self.cfg, CONFIG)
            except OSError:
                self.note("无法保存连接设置", True)
            if self.auto_connect_after_switch:
                self.auto_connect_after_switch = False
                auto_connect = True
        self.snapshot = data
        self.state.setText("已登录 · " + cfg_host)
        pool = data["pool"]
        self.summary.setText("共 %s 个   ·   空闲 %s   ·   使用中 %s" %
                             (pool["total"], pool["free"], pool["used"]))
        self.render()
        if auto_connect:
            if pool.get("free"):
                QTimer.singleShot(0, lambda: self.connect_port(None))
            else:
                self.notify("ADB Team", "服务器已登录，但目前没有空闲端口。")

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
            title, color = {"free": ("空闲", "#19866d"), "used": ("使用中", "#c06a2c"),
                            "mine": ("我的转发", "#2f6fde"), "occupied": ("外部占用", "#7b8799")}[state]
            for j, value in enumerate([str(p), title, owner.get("username"),
                                       owner.get("hostname"), owner.get("device_serial")]):
                item = QTableWidgetItem(value or "—")
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                if value:
                    item.setToolTip(value)
                if j == 0:
                    item.setFont(QFont("Consolas", 11, QFont.Weight.Bold))
                item.setForeground(QColor(color if j == 1 else "#203756" if value else "#b4bfcd"))
                if state == "mine":
                    item.setBackground(QColor("#eef5ff"))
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

    def send(self, command, port=None, expected=""):
        if self.worker and self.auth and not self.pending:
            if command != "refresh":
                self.pending = True
                self.render()
            self.worker.commands.put((command, port, expected))

    def connect_port(self, port, owner=None):
        if owner and not self.confirm("强制转发", "端口 %s 正由 %s（%s）使用。\n\n"
                                      "接管会立即中断对方在该端口上的调试。确认继续？"
                                      % (port, owner["username"], owner["hostname"])):
            return
        if not self.worker or self.pending or not self.auth:
            return
        self.note("正在建立转发…")
        self.send("connect", port, owner["lease_id"] if owner else "")

    def set_port(self, port):
        self.port = port
        self.pending = port < 0
        self.cmd.setText("adb -H 127.0.0.1 -P %s devices" % port if port > 0 else
                         "正在恢复原端口…" if port < 0 else "连接后显示服务器 ADB 命令")
        self.render()

    def copy_cmd(self):
        QApplication.clipboard().setText(self.cmd.text())
        self.note("已复制，请在服务器终端执行")

    def release(self):
        self.note("正在断开转发…")
        self.send("release")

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
    app.setStyle("Fusion")
    app.setQuitOnLastWindowClosed(False)
    if "--self-test" in sys.argv:
        win = MainWindow(offline=True)
        try:
            win.show()
            app.processEvents()
            ready = (win.table.columnCount() == 6 and
                     win.tabs.count() == 1 and
                     not win.auto.isEnabled())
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
