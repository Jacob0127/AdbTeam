"""ADB Team 多人转发客户端。"""
import json
import os
import queue
import sys
import threading
import time
from pathlib import Path

import paramiko
from PyQt6.QtCore import Qt, QObject, QLockFile, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QIcon, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import (
    QApplication, QDialog, QDialogButtonBox, QFormLayout, QFrame, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMainWindow, QMessageBox, QPushButton,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)
from team_link import Link, NewHost, RequestError, devices, login


ROOT = Path.home() / ".adb-team"
CONFIG = ROOT / "client.json"


class Signals(QObject):
    status = pyqtSignal(dict)
    note = pyqtSignal(str, bool)
    lease = pyqtSignal(int)
    host = pyqtSignal(str)
    done = pyqtSignal()
    devices = pyqtSignal(str, str)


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
                    self.error("SSH 登录失败，请检查账号、密码或私钥")
                    break
                except RequestError as exc:
                    self.error(str(exc))
                    break
                except Exception as exc:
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
            self.signals.done.emit()


STYLE = """
QWidget {font:14px 'Microsoft YaHei UI'; color:#1b304c;}
QMainWindow, QWidget#root {background:#f3f6fb;}
QFrame#card {background:white; border:1px solid #dce4ef; border-radius:12px;}
QLabel {background:transparent; border:0;}
QLabel#brand {font-size:23px;font-weight:700;color:#152e55;}
QLabel#title {font-size:18px;font-weight:700;}
QLabel#small {color:#61748e;font-size:13px;}
QLabel#mono {font:15px Consolas; color:#234d90;}
QLineEdit {border:1px solid #cfd9e7;background:#fcfdff;padding:7px 9px;border-radius:6px;}
QLineEdit:focus {border-color:#2265da;background:white;}
QLineEdit:disabled {background:#f2f5f9;color:#61748e;}
QPushButton {background:white;border:1px solid #cdd9e9;border-radius:6px;padding:7px 12px;}
QPushButton:hover {background:#f0f6ff;border-color:#83a9ea;color:#1952b9;}
QPushButton#primary {background:#235dd9;border-color:#235dd9;color:white;font-weight:600;}
QPushButton#primary:hover {background:#184dbf;}
QPushButton#free {color:#1956c8;background:#eaf2ff;border:none;padding:4px 12px;}
QPushButton#free:hover {background:#dce9ff;}
QPushButton#danger {color:#ae4716;background:#fff2e9;border:none;padding:4px 10px;}
QPushButton#danger:hover {background:#ffdfc9;}
QPushButton#text {border:none;color:#275bc5;padding:4px;}
QPushButton:disabled, QPushButton#primary:disabled, QPushButton#free:disabled,
QPushButton#danger:disabled, QPushButton#text:disabled {background:#f1f4f8;color:#92a2b7;border-color:#e3eaf3;}
QTableWidget {border:none;background:white;outline:none;gridline-color:#edf1f7;font-size:13px;}
QTableWidget::item {border-bottom:1px solid #ecf0f6;padding:0px 4px;}
QHeaderView::section {color:#63758b;background:#f2f5fa;font-size:13px;
    font-weight:600;border:none;padding:8px 4px;}
QToolTip { background:#163055;color:white;padding:4px;border:none;}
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
        self.setWindowTitle("ADB Team  ·  多人设备转发")
        self.setWindowIcon(badge_icon())
        self.resize(1150, 784)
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
        self.bridge = Signals()
        self.bridge.note.connect(self.note)
        self.bridge.lease.connect(self.set_port)
        self.bridge.status.connect(self.show_status)
        self.bridge.devices.connect(self.show_devices)
        self.bridge.host.connect(self.save_prompt)
        self.bridge.done.connect(self.finished)
        try:
            self.cfg = json.loads(CONFIG.read_text(encoding="utf8")) if not offline else {}
        except (ValueError, OSError):
            self.cfg = {}
        self.build()
        self.set_port(0)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.check_devices)
        if not offline:
            self.timer.start(8000)
            self.check_devices()

    def build(self):
        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(22, 16, 22, 16)
        outer.setSpacing(12)
        top = QHBoxLayout()
        icon = label("")
        icon.setPixmap(self.windowIcon().pixmap(35, 35))
        top.addWidget(icon)
        top.addSpacing(4)
        top.addWidget(label("ADB Team", "brand"))
        top.addSpacing(8)
        top.addWidget(label("多人设备转发", "small"))
        top.addStretch()
        self.state = label("●   未登录", "small")
        top.addWidget(self.state)
        outer.addLayout(top)
        main = QHBoxLayout()
        main.setSpacing(16)
        outer.addLayout(main, 1)
        left = card(main)
        left.parentWidget().setFixedWidth(284)
        left.addWidget(label("服务器连接", "title"))
        self.edits = {}
        for name, caption, hint, default in (
            ("host", "SSH 服务器", "主机名或 IP 地址", ""),
            ("ssh_user", "SSH 账号", "服务器登录用户名", ""),
            ("password", "SSH 密码", "使用密钥登录时留空", ""),
            ("token", "团队口令", "由服务端管理员提供", ""),
            ("username", "我的显示名", "同事可见的姓名或工号", os.getenv("USERNAME", "")),
        ):
            edit = QLineEdit(self.cfg.get(name, default))
            edit.setPlaceholderText(hint)
            if name in ("password", "token"):
                edit.setEchoMode(QLineEdit.EchoMode.Password)
            self.edits[name] = edit
            left.addWidget(label(caption, "small"))
            left.addWidget(edit)
        self.advanced = button("端口、密钥与 ADB 设置", self.settings, "text")
        left.addWidget(self.advanced)
        self.enter = button("登录并查看端口", self.toggle, "primary")
        left.addWidget(self.enter)
        left.addStretch()
        sub = QHBoxLayout()
        sub.addWidget(label("本机设备", "title"))
        sub.addStretch()
        sub.addWidget(button("刷新", self.check_devices, "text"))
        left.addLayout(sub)
        self.device = label("正在检测…", "small")
        self.device.setMaximumWidth(246)
        self.device.setWordWrap(True)
        self.device.setMaximumHeight(52)
        left.addWidget(self.device)
        left.addWidget(label("转发后可访问本机全部 ADB 设备", "small"))
        right = QVBoxLayout()
        main.addLayout(right, 1)
        right.setSpacing(12)
        board = card(right, 1)
        bar = QHBoxLayout()
        bar.addWidget(label("服务器端口", "title"))
        self.summary = label("登录后自动刷新", "small")
        bar.addSpacing(6)
        bar.addWidget(self.summary)
        bar.addStretch()
        self.refresh = button("刷新", lambda: self.send("refresh"))
        self.auto = button("自动分配空闲端口", lambda: self.connect_port(None), "primary")
        bar.addWidget(self.refresh)
        bar.addWidget(self.auto)
        board.addLayout(bar)
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["端口", "状态", "使用人", "计算机", "设备序列号", "操作"])
        self.table.verticalHeader().hide()
        self.table.setShowGrid(False)
        self.table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        for i, width in [(0, 65), (1, 90), (5, 112)]:
            header.setSectionResizeMode(i, QHeaderView.ResizeMode.Fixed)
            self.table.setColumnWidth(i, width)
        board.addWidget(self.table, 1)
        self.empty = label("登录服务器后，这里会显示端口和使用人", "small")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        box = QVBoxLayout(self.table.viewport())
        box.addWidget(self.empty)
        command = card(right)
        line = QHBoxLayout()
        self.cmd = label("", "mono")
        self.cmd.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        line.addWidget(self.cmd, 1)
        self.copy = button("复制命令", self.copy_cmd)
        self.drop = button("断开转发", self.release)
        line.addWidget(self.copy)
        line.addWidget(self.drop)
        command.addLayout(line)
        self.notice = label("请填写 SSH 登录信息和团队口令。密码与口令仅在本次运行中使用。", "small")
        self.notice.setWordWrap(True)
        self.notice.setMaximumHeight(54)
        command.addWidget(self.notice)

    def settings(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("高级设置")
        form = QFormLayout(dlg)
        inputs = {}
        for key, title, val in (("ssh_port", "SSH 端口", 22), ("api_port", "管理端口", 8000),
                                ("key", "SSH 私钥路径", ""), ("adb", "ADB 路径", "adb")):
            inputs[key] = QLineEdit(str(self.cfg.get(key, val)))
            inputs[key].setMinimumWidth(330)
            form.addRow(title, inputs[key])
        group = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        group.accepted.connect(dlg.accept)
        group.rejected.connect(dlg.reject)
        form.addRow(group)
        if dlg.exec():
            data = {k: v.text().strip() for k, v in inputs.items()}
            try:
                for key in ("ssh_port", "api_port"):
                    data[key] = int(data[key])
                    if not 0 < data[key] < 65536:
                        raise ValueError
            except ValueError:
                self.note("端口必须在 1 到 65535 之间", True)
                return
            self.cfg.update(data)
            self.check_devices()

    def note(self, msg, error=False):
        self.notice.setText(msg)
        self.notice.setToolTip(msg)
        self.notice.setStyleSheet("color:%s" % ("#b5431c" if error else "#426184"))

    def save_prompt(self, value):
        self.new_key = value

    def finished(self):
        self.worker = None
        self.auth = False
        self.snapshot = {}
        self.enter.setText("登录并查看端口")
        self.enter.setEnabled(True)
        self.state.setText("●   未登录")
        self.summary.setText("登录后自动刷新")
        for widget in [*self.edits.values(), self.advanced]:
            widget.setEnabled(True)
        self.set_port(0)
        if self.closing:
            self.close()
        elif self.new_key:
            key, self.new_key = self.new_key, ""
            msg = ("首次连接 %s，请与管理员核对 SSH 主机指纹。\n\n%s\n\n确认信任并继续登录？"
                   % (self.endpoint, key))
            if self.confirm("确认服务器身份", msg):
                self.cfg.setdefault("keys", {})[self.endpoint] = key
                self.toggle()
            else:
                self.note("已取消登录")

    def confirm(self, title, text):
        box = QMessageBox(self)
        box.setWindowTitle(title)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(text)
        box.setIcon(QMessageBox.Icon.Warning)
        accept = box.addButton("确认", QMessageBox.ButtonRole.AcceptRole)
        cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        box.exec()
        return box.clickedButton() is accept

    def toggle(self):
        if self.worker:
            self.worker.stop.set()
            self.enter.setEnabled(False)
            self.enter.setText("正在退出…")
            self.pending = True
            self.render()
            self.note("已请求退出登录")
            return
        cfg = dict(ssh_port=22, api_port=8000, adb="adb")
        cfg.update(self.cfg)
        for name, edit in self.edits.items():
            cfg[name] = edit.text() if name == "password" else edit.text().strip()
        if not all(cfg[k] for k in ["host", "ssh_user", "username", "token"]):
            self.note("请填写服务器、SSH 账号、团队口令和显示名", True)
            return
        self.endpoint = "%s:%s" % (cfg["host"], cfg["ssh_port"])
        cfg["fingerprint"] = cfg.get("keys", {}).get(self.endpoint)
        self.cfg = {k: cfg[k] for k in ("host", "ssh_user", "username", "api_port",
                                        "ssh_port", "key", "keys", "adb") if k in cfg}
        for widget in [*self.edits.values(), self.advanced]:
            widget.setEnabled(False)
        self.enter.setText("取消登录")
        self.state.setText("●   登录中")
        self.note("正在通过 SSH 连接服务器…")
        self.worker = Worker(cfg, self.bridge)
        self.worker.start()

    def check_devices(self):
        if self.fetching:
            return
        self.fetching = True
        path = self.cfg.get("adb", "adb")
        def run():
            try:
                ready, error = devices(path)
            except Exception as exc:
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
        if not self.auth:
            self.auth = True
            self.enter.setText("退出登录")
            try:
                ROOT.mkdir(exist_ok=True, parents=True)
                CONFIG.write_text(json.dumps(self.cfg, ensure_ascii=False, indent=2), encoding="utf8")
            except OSError:
                self.note("无法保存非敏感连接设置", True)
        self.snapshot = data
        self.state.setText("●   已登录   /   " + self.cfg["host"])
        pool = data["pool"]
        self.summary.setText("共 %s 个   ·   空闲 %s   ·   使用中 %s" %
                             (pool["total"], pool["free"], pool["used"]))
        self.render()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "table"):
            QTimer.singleShot(0, self.fit_rows)

    def fit_rows(self):
        self.table.verticalHeader().setDefaultSectionSize(
            min(58, max(39, (self.table.viewport().height() - 2) // 10)))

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
            title, color = {"free": ("空闲", "#06795f"), "used": ("使用中", "#995224"),
                            "mine": ("我的转发", "#235dd9"), "occupied": ("外部占用", "#717e93")}[state]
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
                    item.setBackground(QColor("#edf4ff"))
                self.table.setItem(i, j, item)
            if state == "free":
                action = button("连接", lambda _, n=p: self.connect_port(n), "free")
            elif state == "used":
                action = button("强制转发", lambda _, n=p, o=owner: self.connect_port(n, o), "danger")
            else:
                action = label("转发中" if state == "mine" else "不可用", "small")
                action.setAlignment(Qt.AlignmentFlag.AlignCenter)
            if isinstance(action, QPushButton):
                action.setEnabled(can)
            cell = QWidget()
            row_box = QHBoxLayout(cell)
            row_box.setContentsMargins(7, 4, 7, 4)
            row_box.addWidget(action)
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
        if self.worker:
            self.closing = True
            self.worker.stop.set()
            self.hide()
            event.ignore()
            QTimer.singleShot(3000, QApplication.instance().quit)
        else:
            event.accept()


def main():
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    if "--self-test" in sys.argv:
        win = MainWindow(offline=True)
        win.show()
        app.processEvents()
        return 0 if win.table.columnCount() == 6 and not win.auto.isEnabled() else 1
    ROOT.mkdir(parents=True, exist_ok=True)
    lock = QLockFile(str(ROOT / "client.lock"))
    if not lock.tryLock(150):
        QMessageBox.information(None, "ADB Team", "当前用户已启动客户端。")
        return 1
    win = MainWindow()
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())

