"""ADB Team 管理员专用工具：批量服务管理控制台。

本工具与普通的 AdbForwardTeam.exe 完全分离，只分发给管理员：
- 使用独立的服务器清单 ~/.adb-team/admin.json，不改动普通客户端配置；
- 自行确认并保存 SSH 主机指纹；
- 并行检查、开启、关闭所有服务器上的 ADB Team 服务。
"""
import dataclasses
import copy
import sys
import threading
import time
import posixpath
import stat
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from PyQt6.QtCore import Qt, QObject, QLockFile, QTimer, QRectF, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QIcon, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QFormLayout, QFrame, QHBoxLayout,
    QHeaderView, QInputDialog, QLabel, QLineEdit, QMainWindow, QMenu, QMessageBox, QPushButton,
    QPlainTextEdit, QListWidget, QListWidgetItem, QScrollArea, QTableWidget,
    QTableWidgetItem, QStyle, QStyledItemDelegate, QStyleOptionViewItem, QVBoxLayout, QWidget,
    QSystemTrayIcon,
)

from admin_auth import require_admin_login
from team_link import (
    HostKeyChanged, Link, NewHost, RequestError, ServiceNotFound, TaskError, login, remote_service,
    remote_autostart, service_status, update_server_package, validate_server_package,
)
from team_update import UpdateCoordinator, UpdateChecker, UpdateDialog, launch_installer
from server_profile_dialog import ServerProfileDialog
from team_server_update import (
    DEFAULT_STATUS_CACHE_TTL, SOURCE_LABELS, RemoteServerStatus,
    RemoteServerStatusCache, ServerUpdateError, cleanup_server_package,
    compare_versions, download_server_release, normalize_version,
    resolve_server_release, resolve_server_status, verify_release_version,
)
from team_config import (
    DEFAULT_SERVICE_DIR, current_username, default_profile, load_config,
    admin_settings, normalize_admin_settings, normalize_config, protect_secret,
    save_config, unprotect_secret, validate_profile,
)
from theme import BRAND_COLORS, TONES, apply_application_theme
from version import APP_VERSION

ROOT = Path.home() / ".adb-team"
ADMIN_CONFIG = ROOT / "admin.json"
CLIENT_CONFIG = ROOT / "client.json"
ADMIN_SETTINGS = ROOT / "admin-settings.json"
AUTO_UPDATE_STATE = ROOT / "auto-update-admin.json"


def server_package_path():
    candidates = [
        Path(sys.executable).resolve().parent / "adb-team-server.zip",
        Path(__file__).resolve().parent / "dist" / "adb-team-server.zip",
        Path.cwd() / "dist" / "adb-team-server.zip",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def normalize_release(value):
    return str(value or "").strip().lstrip("vV")


@dataclasses.dataclass(frozen=True)
class ServiceVersionPresentation:
    """Pure GUI mapping from an SSH snapshot and a verified remote result."""
    text: str
    kind: str
    tooltip: str


def _normalized_version(value):
    if not str(value or "").strip():
        return ""
    try:
        return normalize_version(value)
    except ServerUpdateError:
        return ""


def _remote_version(remote):
    if isinstance(remote, RemoteServerStatus):
        return _normalized_version(remote.version)
    if remote is None:
        return ""
    return _normalized_version(normalize_release(remote))


def remote_source_summary(remote):
    """Return checked source versions/failures for tooltips and logs."""
    if isinstance(remote, RemoteServerStatus):
        parts = []
        for check in remote.sources:
            label = SOURCE_LABELS.get(check.source, check.source)
            if check.release is not None:
                parts.append("%s v%s" % (label, check.release.version))
            else:
                parts.append("%s 失败" % label)
        return "；".join(parts)
    version = _remote_version(remote)
    return "远端 v%s" % version if version else "远端未知"


def _remote_tooltip_detail(remote, checking):
    if checking:
        return "正在后台核对 Gitee 与 GitHub 最新可校验服务端发布包"
    if isinstance(remote, RemoteServerStatus):
        if remote.release is not None:
            label = SOURCE_LABELS.get(remote.source, remote.source)
            return "远端最新 v%s（采用 %s；核对结果：%s）" % (
                remote.release.version, label, remote_source_summary(remote))
        detail = remote.error or "两个来源均未返回可校验结果"
        return ("远端最新未知/无法获取（%s）。不会用本地 zip、管理端版本或旧缓存代替"
                % detail)
    version = _remote_version(remote)
    if version:
        return "远端最新 v%s" % version
    return "尚未取得远端最新版本；点击“刷新状态”可在后台重新核对"


def service_version_presentation(state, remote=None, checking=False):
    """Map installed service version against verified remote latest only."""
    if not isinstance(state, dict) or not state:
        return ServiceVersionPresentation(
            "—", "empty", _remote_tooltip_detail(remote, checking))
    active = state.get("state") in ("运行中", "离线", "需更新", "异常")
    if not active:
        return ServiceVersionPresentation(
            "—", "empty", "检查后显示 SSH 上报的已安装版本与远端最新版本")
    raw_installed = normalize_release(state.get("release"))
    installed = _normalized_version(raw_installed)
    remote_version = _remote_version(remote)
    remote_detail = _remote_tooltip_detail(remote, checking)
    if installed:
        if not remote_version:
            if checking:
                text = "v%s · 正在核对远端…" % installed
                kind = "pending"
                tooltip = ("当前已安装 v%s；%s…。核对完成前不显示“最新”。"
                           % (installed, remote_detail))
            else:
                text = "v%s · 远端未知" % installed
                kind = "unknown"
                tooltip = ("当前已安装 v%s；%s。无法确认是否最新，也不会用本地 zip、"
                           "管理端版本或旧缓存代替。点击“刷新状态”重试。"
                           % (installed, remote_detail))
            return ServiceVersionPresentation(text, kind, tooltip)
        comparison = compare_versions(installed, remote_version)
        if comparison == 0:
            text = "v%s · 最新" % installed
            kind = "latest"
            tooltip = ("当前已安装 v%s；%s。已安装版本等于远端最新，才标记为“最新”。"
                       % (installed, remote_detail))
        elif comparison is not None and comparison < 0:
            text = "v%s · 可更新至 v%s" % (installed, remote_version)
            kind = "update"
            tooltip = ("当前已安装 v%s；%s。已安装版本低于远端，可更新到 v%s；"
                       "实际更新来源由 server_update_source 配置决定。"
                       % (installed, remote_detail, remote_version))
        elif comparison is not None:
            text = "v%s · 高于远端 v%s" % (installed, remote_version)
            kind = "ahead"
            tooltip = ("当前已安装 v%s；%s。已安装版本高于当前远端最新，"
                       "不标记可更新，也不会建议降级。" % (installed, remote_detail))
        else:
            text = "v%s · 版本无法比较" % installed
            kind = "unknown"
            tooltip = ("当前已安装 v%s；%s。版本号无法比较，不标记“最新”。"
                       % (installed, remote_detail))
        return ServiceVersionPresentation(text, kind, tooltip)

    if raw_installed:
        installed_text = "已装版本无法解析（%s）" % raw_installed[:40]
    else:
        installed_text = "已装版本未上报"
    if checking:
        text = "%s · 正在核对远端…" % installed_text
        kind = "pending"
    elif remote_version:
        text = "%s · 远端 v%s" % (installed_text, remote_version)
        kind = "installed_unknown"
    else:
        text = "%s · 远端未知" % installed_text
        kind = "unknown"
    tooltip = ("SSH 未提供可解析的已安装服务版本，无法判断是否最新；%s。"
               "不会把未知版本标记为“最新”。" % remote_detail)
    return ServiceVersionPresentation(text, kind, tooltip)


def service_needs_update(state, remote=None):
    """True only when both versions are valid and installed < verified remote."""
    if not isinstance(state, dict):
        return False
    installed = _normalized_version(state.get("release"))
    remote_version = _remote_version(remote)
    return bool(installed and remote_version and
                compare_versions(installed, remote_version) == -1)


def service_version_label(state, remote=None, checking=False):
    return service_version_presentation(state, remote, checking).text


class HostKeyConfirmation(Exception):
    """First contact with a server whose SSH host key has not been trusted yet."""

    def __init__(self, fingerprint):
        super().__init__(fingerprint)
        self.fingerprint = str(fingerprint)


class Signals(QObject):
    service_row = pyqtSignal(int, dict)
    service_done = pyqtSignal(int)
    remote_status = pyqtSignal(object)


def load_admin_settings(path=ADMIN_SETTINGS):
    try:
        import json
        raw = json.loads(Path(path).read_text(encoding="utf8"))
    except (OSError, ValueError, TypeError):
        raw = {}
    return normalize_admin_settings(raw)


def save_admin_settings(settings, path=ADMIN_SETTINGS):
    import json
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(normalize_admin_settings(settings),
                               ensure_ascii=False, indent=2), encoding="utf8")


def resolve_remote_path(value, home):
    home = posixpath.normpath(str(home or "/"))
    value = str(value or "").strip()
    if not value or value == "~":
        return home
    if value.startswith("~/"):
        return posixpath.normpath(posixpath.join(home, value[2:]))
    if value.startswith("/"):
        return posixpath.normpath(value)
    return posixpath.normpath(posixpath.join(home, value))


def _remote_entry_is_directory(sftp, parent, entry):
    mode = int(entry.st_mode or 0)
    kind = stat.S_IFMT(mode)
    if kind == stat.S_IFDIR:
        return True
    if kind not in (0, stat.S_IFLNK):
        return False
    try:
        target = sftp.stat(posixpath.join(parent, entry.filename))
        return stat.S_ISDIR(target.st_mode or 0)
    except OSError:
        return False


def load_remote_directory(cfg, requested="~/adb-team"):
    result = {"path": "", "home": "/", "directories": [], "files": [],
              "error": ""}
    ssh = None
    try:
        ssh = login(cfg)
        sftp = ssh.open_sftp()
        try:
            home = sftp.normalize(".")
            requested_path = resolve_remote_path(requested, home)
            path = requested_path
            fallback = []
            while True:
                try:
                    entries = sftp.listdir_attr(path)
                    break
                except OSError as exc:
                    parent = posixpath.dirname(path) or "/"
                    if path == "/" or parent == path:
                        result.update(path=path, home=home,
                                      error="无法打开目录 %s：%s" % (path, exc))
                        return result
                    fallback.append(posixpath.basename(path) or path)
                    path = parent
            result.update(path=path, home=home)
            directories = []
            files = []
            for entry in entries:
                name = entry.filename
                if name in (".", ".."):
                    continue
                if _remote_entry_is_directory(sftp, path, entry):
                    directories.append(name)
                else:
                    files.append(name)
            result["directories"] = sorted(directories, key=str.casefold)
            result["files"] = sorted(files, key=str.casefold)
            if fallback:
                result["error"] = (
                    "目录 %s 不存在或无法打开，已显示上级目录 %s；"
                    "可进入其他文件夹或点击“新建文件夹”。" %
                    (requested_path, path))
            return result
        finally:
            sftp.close()
    except Exception as exc:
        result["error"] = "无法读取服务器目录：%s" % exc
        return result
    finally:
        if ssh is not None:
            ssh.close()


def make_remote_directory(cfg, path):
    ssh = None
    try:
        ssh = login(cfg)
        sftp = ssh.open_sftp()
        try:
            sftp.mkdir(str(path))
        finally:
            sftp.close()
        return ""
    except Exception as exc:
        return "新建文件夹失败：%s" % exc
    finally:
        if ssh is not None:
            ssh.close()


def service_config(profile):
    cfg = dict(profile)
    cfg["username"] = current_username()
    if cfg.get("password", "").startswith("dpapi:"):
        cfg["password"] = unprotect_secret(cfg["password"])
    return cfg


def service_snapshot(profile):
    """Read one server's HTTP health status and process state over SSH."""
    cfg = service_config(profile)
    result = {"state": "离线", "detail": "服务未运行", "pid": "", "ports": 0,
              "free": 0, "used": 0, "log": "", "leases": [], "release": "",
              "autostart": False, "autostart_mode": "disabled",
              "autostart_detail": ""}
    try:
        ssh = login(cfg)
    except NewHost as exc:
        raise HostKeyConfirmation(str(exc))
    except HostKeyChanged as exc:
        raise HostKeyConfirmation(exc.actual)
    try:
        remote = service_status(cfg)
        if remote.get("version") != "3":
            return {"state": "需更新",
                    "detail": "服务端 team_service.py 不是当前版本",
                    "pid": remote.get("pid", ""), "ports": 0, "free": 0,
                    "used": 0, "log": remote.get("log", ""),
                    "release": remote.get("release", "")}
        link = Link(ssh, cfg)
        try:
            data = link.status()
        except RequestError as exc:
            data = None
            http_error = str(exc)
        else:
            http_error = ""
        process = remote
    finally:
        ssh.close()
    result.update(process)
    if data is not None:
        pool = data["pool"]
        result.update(state="运行中", detail="HTTP 管理接口正常",
                      ports=pool["total"], free=pool["free"], used=pool["used"],
                      leases=data.get("leases", []), pool=pool)
    elif process.get("pid"):
        result.update(state="异常", detail=http_error or "进程存在，但管理接口不可达")
    try:
        autostart = remote_autostart(cfg, "status")
        result.update(autostart=bool(autostart.get("enabled")),
                      autostart_mode=autostart.get("mode") or "disabled")
    except Exception as exc:
        result["autostart_detail"] = str(exc)
    return result


def service_command(profile, action, package_path=None, target_directory=None,
                    start_if_stopped=False):
    """Apply one lifecycle action and return the refreshed snapshot."""
    cfg = service_config(profile)
    try:
        if action == "update":
            result = update_server_package(
                cfg, package_path, target_directory=target_directory,
                start_if_stopped=start_if_stopped)
        elif action in ("autostart-enable", "autostart-disable"):
            result = remote_autostart(
                cfg, "enable" if action == "autostart-enable" else "disable")
        else:
            result = remote_service(cfg, action)
    except NewHost as exc:
        raise HostKeyConfirmation(str(exc))
    except HostKeyChanged as exc:
        raise HostKeyConfirmation(exc.actual)
    if action in ("start", "restart") and not result["running"]:
        raise RequestError((result.get("error") or result.get("output")
                            or "启动命令未成功").splitlines()[-1])
    snapshot = service_snapshot(profile)
    if action == "update":
        release = normalize_release(result.get("release")) or Path(package_path).name
        source = result.get("source_label", "")
        snapshot["operation"] = (
            "服务端已更新至 %s%s；备份目录：%s" %
            ("v%s" % release if normalize_release(result.get("release")) else release,
             "（%s）" % source if source else "", result.get("backup", "")))
    elif action == "autostart-enable":
        snapshot["operation"] = "开机自启动已开启（%s）" % result.get("mode", "")
    elif action == "autostart-disable":
        snapshot["operation"] = "开机自启动已关闭"
    else:
        snapshot["operation"] = result.get("output") or "操作完成"
    return snapshot


STYLE = """
QWidget { font:13px 'Microsoft YaHei UI'; color:#243449; }
QMainWindow, QWidget#root, QWidget#shell { background:#edf2f8; }
QFrame#sidebar { background:#10233b; border:none; }
QWidget#content { background:#f2f5fa; }
QFrame#card, QFrame#dialogCard {
    background:#ffffff; border:1px solid #dfe7f1; border-radius:14px;
}
QFrame#actionBar {
    background:#ffffff; border:1px solid #dfe7f1; border-radius:13px;
}
QFrame#toolbarDivider { background:#e2e9f3; border:none; }
QFrame#serverRow { background:#17304d; border:1px solid #244565; border-radius:11px; }
QFrame#serverRow:hover { background:#1c3859; border-color:#3b6694; }
QLabel { background:transparent; border:0; }
QLabel#brand { font-size:21px; font-weight:700; color:#ffffff; }
QLabel#adminTag { font-size:11px; font-weight:600; color:#7fb5f5; }
QLabel#pageTitle { font-size:26px; font-weight:700; color:#12233b; }
QLabel#pageSubtitle { font-size:12px; color:#5f7189; }
QLabel#sectionTitle { font-size:13px; font-weight:700; color:#31445f; }
QLabel#sidebarHint { font-size:12px; color:#5f7189; }
QLabel#small { color:#5f7189; font-size:13px; }
QLabel#serverName { font-weight:600; font-size:13px; color:#f2f7fc; }
QLabel#serverHost { font-size:11px; color:#90a9c4; }
QLabel#dialogTitle { font-size:20px; font-weight:700; color:#152740; }
QLabel#dialogText { font-size:13px; color:#5f7189; }
QLabel#dialogError { font-size:13px; color:#b42318; background:#fff1f0;
                     border:1px solid #f5b5ad; border-radius:8px; padding:8px 10px; }
QLabel#serviceMetric { font-size:22px; font-weight:700; color:#1c2f4a; }
QLabel#serviceMetric[tone="running"] { color:#047857; }
QLabel#serviceMetric[tone="stopped"] { color:#475569; }
QLabel#serviceMetric[tone="error"] { color:#b91c1c; }
QLabel#serviceMetric[tone="pending"] { color:#b45309; }
QLabel#serviceMetric[tone="outdated"] { color:#c2410c; }
QLabel#serviceMetric[tone="busy"] { color:#4338ca; }
QLabel#serviceMetricLabel { font-size:11px; color:#5f7189; }
QLabel#serverDot { font-size:12px; color:#6a8db2; }
QLabel#serverDot[selected="true"] { color:#60a5fa; }
QScrollArea { border:none; background:transparent; }
QScrollBar:vertical { background:transparent; width:9px; margin:2px; }
QScrollBar::handle:vertical { background:#c8d3e2; min-height:36px; border-radius:4px; }
QScrollBar::handle:vertical:hover { background:#a9bacf; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height:0; }
QScrollBar:horizontal { background:transparent; height:9px; margin:2px; }
QScrollBar::handle:horizontal { background:#c8d3e2; min-width:36px; border-radius:4px; }
QScrollBar::handle:horizontal:hover { background:#a9bacf; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width:0; }
QLineEdit {
    border:1px solid #d5dfec; background:#f8fafd; padding:9px 11px; border-radius:9px;
    color:#243449;
    selection-background-color:#2563eb; selection-color:#ffffff;
}
QLineEdit:focus { border-color:#4c84e8; background:#ffffff; }
QLineEdit:disabled { background:#eef2f7; color:#53657e; }
QPlainTextEdit {
    background:#0f1e33; color:#dbe7f5; border:1px solid #223b5a;
    border-radius:12px; padding:12px; selection-background-color:#2d5f9e;
}
QCheckBox { color:#344966; spacing:7px; }
QPushButton {
    background:#ffffff; border:1px solid #d7e1ee; border-radius:9px;
    padding:8px 14px; color:#33465f; font-weight:600;
}
QPushButton:hover { background:#f5f9ff; border-color:#aac5ee; color:#1f5fd1; }
QPushButton:pressed { background:#eaf2ff; }
QPushButton#primary {
    background:#2563eb; border:1px solid #2563eb; color:#ffffff;
    font-weight:700; padding:9px 15px;
}
QPushButton#primary:hover { background:#1d4ed8; border-color:#1d4ed8; }
QPushButton#secondary {
    background:#eef5ff; border:1px solid #d4e4ff; color:#1e5cc9; padding:7px 12px;
}
QPushButton#secondary:hover { background:#e2efff; border-color:#adc9fa; color:#1849a9; }
QPushButton#danger {
    background:#fff2f0; border:1px solid #ffd9d4; color:#b9382a; padding:2px 8px;
}
QPushButton#danger:hover { background:#ffe7e2; border-color:#ffc1b8; color:#9f2b1f; }
QPushButton#dangerSmall {
    background:#fff3f1; border:1px solid #ffdad5; color:#b83a2c; padding:7px 12px;
}
QPushButton#dangerSmall:hover { background:#ffe9e4; border-color:#ffc4bb; color:#9e2d20; }
QPushButton#successSmall {
    background:#ecf9f3; border:1px solid #c4ebda; color:#0d7a58; padding:7px 12px;
}
QPushButton#successSmall:hover { background:#e0f6ec; border-color:#98dcc1; color:#0a684a; }
QPushButton#neutralSmall {
    background:#f5f8fc; border:1px solid #dce5f0; color:#4c607a; padding:7px 12px;
}
QPushButton#neutralSmall:hover { background:#ecf2f9; border-color:#c2d2e5; color:#2d4666; }
QPushButton#icon {
    border:1px solid #d7e1ee; background:#ffffff; color:#445a75; border-radius:9px;
    padding:0;
}
QPushButton#icon:hover { background:#eef5ff; border-color:#9cbbe9; color:#2563eb; }
QPushButton#ghostSmall {
    background:transparent; border:1px solid transparent; color:#5a6d85;
    padding:6px 10px; font-weight:500;
}
QPushButton#ghostSmall:hover { background:#edf4fc; border-color:#d9e4f2; color:#2a5cb0; }
QPushButton#usedCount {
    background:#eaf3ff; border:1px solid #c9defc; color:#1b5bc7;
    border-radius:9px; padding:0; font-weight:700; font-size:12px;
}
QPushButton#usedCount:hover { background:#dbeaff; border-color:#9ebff2; color:#1549a5; }
QPushButton#headerAction, QPushButton#headerPrimary {
    border-radius:9px; padding:0 6px; font-weight:600; min-height:32px; max-height:32px;
}
QPushButton#headerAction { background:#ffffff; border:1px solid #d8e2ef; color:#3b4f69; }
QPushButton#headerAction:hover { background:#f7faff; border-color:#9dbded; color:#1d55bd; }
QPushButton#headerAction[tone="danger"] { color:#b53a2d; border-color:#f0d2cd; background:#fff9f8; }
QPushButton#headerAction[tone="danger"]:hover { background:#fff2ef; border-color:#e6aaa1; color:#9f2b1f; }
QPushButton#headerAction[tone="accent"] { color:#1e5bc6; border-color:#cadcf8; background:#f5f9ff; }
QPushButton#headerAction[tone="accent"]:hover { background:#eaf3ff; border-color:#9bbcf2; }
QPushButton#headerPrimary { background:#2563eb; border:1px solid #2563eb; color:#ffffff; font-weight:700; }
QPushButton#headerPrimary:hover { background:#1d4ed8; border-color:#1d4ed8; }
QPushButton#headerAction:disabled, QPushButton#headerPrimary:disabled {
    background:#eef2f7; color:#53657e; border-color:#cbd5e1;
}
QPushButton:disabled, QPushButton#primary:disabled, QPushButton#secondary:disabled,
QPushButton#danger:disabled, QPushButton#dangerSmall:disabled, QPushButton#successSmall:disabled,
QPushButton#neutralSmall:disabled, QPushButton#icon:disabled {
    background:#eef2f7; color:#53657e; border-color:#cbd5e1;
}
QTableWidget {
    border:none; background:#ffffff; alternate-background-color:#fafcff; outline:none;
    gridline-color:transparent; font-size:13px;
    selection-background-color:#e8f2ff; selection-color:#17396b;
}
QTableWidget::item { border-bottom:1px solid #eef2f8; padding:0 8px; }
QTableWidget#serviceTable {
    border:1px solid #dde6f1; border-radius:13px; background:#ffffff;
}
QTableWidget#serviceTable::item { border-bottom:1px solid #eef2f8; padding:0 8px; }
QTableWidget#serviceTable::item:selected { background:#e8f2ff; color:#17396b; }
QTableWidget#serviceTable::item:hover { background:#f7fbff; }
QTableWidget#serviceTable::item:selected:hover { background:#e2eeff; }
QHeaderView { background:transparent; }
QHeaderView::section {
    color:#5b6d86; background:#f7f9fc; font-size:12px; font-weight:600;
    border:none; border-right:1px solid #e1e9f3; border-bottom:1px solid #dfe7f1;
    padding:10px 6px;
}
QHeaderView::section:last { border-right:none; }
QHeaderView::section:hover { background:#edf4ff; color:#1d55bd; }
QHeaderView::section:pressed { background:#e3eeff; }
QTableCornerButton::section { background:#f7f9fc; border:none; }
QFrame#metricBox { background:#ffffff; border:1px solid #e1e9f2; border-radius:13px; }
QFrame#metricAccent { border:none; border-radius:2px; background:#64748b; }
QFrame#metricAccent[tone="total"] { background:#64748b; }
QFrame#metricAccent[tone="running"] { background:#047857; }
QFrame#metricAccent[tone="stopped"] { background:#64748b; }
QFrame#metricAccent[tone="error"] { background:#b91c1c; }
QFrame#metricAccent[tone="pending"] { background:#b45309; }
QFrame#metricAccent[tone="outdated"] { background:#c2410c; }
QFrame#metricAccent[tone="busy"] { background:#4338ca; }
QFrame#noteBar { background:#eef4ff; border:1px solid #dbe6fa; border-radius:11px; }
QToolTip {
    background:#11243c; color:#f2f7ff; padding:6px 8px;
    border:1px solid #2a4668;
}
QMenu { background:#ffffff; border:1px solid #dbe4f0; padding:6px; }
QMenu::item { padding:7px 18px; border-radius:6px; }
QMenu::item:selected { background:#eaf3ff; color:#1e5bc6; }
QFrame#sidebar QLabel#sectionTitle { color:#d7e5f5; font-size:12px; }
QFrame#sidebar QLabel#sidebarHint { color:#8ba3bd; }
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
QFrame#sidebar QPushButton#secondary {
    background:#1b3b5e; border:1px solid #315b88; color:#e5f1ff;
    font-weight:600; border-radius:9px; padding:9px 12px;
}
QFrame#sidebar QPushButton#secondary:hover {
    background:#244d79; border-color:#4d82b8; color:#ffffff;
}
QFrame#sidebar QScrollBar::handle:vertical { background:#335573; }
QFrame#sidebar QScrollBar::handle:vertical:hover { background:#4a749b; }
QFrame#sidebar QCheckBox { color:#a9bfd6; }
QScrollArea#serverScroll, QScrollArea#serverScroll > QWidget,
QWidget#serverHost { background:transparent; border:none; }
"""


def badge_icon():
    path = Path(__file__).with_name("admin.ico")
    if path.exists():
        return QIcon(str(path))
    # Development fallback when the packaged .ico is unavailable.
    pix = QPixmap(96, 96)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#142a4b"))
    p.drawRoundedRect(0, 0, 96, 96, 22, 22)
    p.setBrush(QColor("#dceaff"))
    p.drawRoundedRect(18, 26, 60, 44, 8, 8)
    p.setBrush(QColor("#55c9a4"))
    p.drawEllipse(26, 36, 10, 10)
    p.drawEllipse(26, 52, 10, 10)
    p.setBrush(QColor("#5479ab"))
    p.drawRoundedRect(43, 38, 27, 6, 3, 3)
    p.drawRoundedRect(43, 54, 27, 6, 3, 3)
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


class DirectorySignals(QObject):
    loaded = pyqtSignal(dict)
    created = pyqtSignal(str, str)


class ServiceTableWidget(QTableWidget):
    """服务状态表：绘制与表头对齐的细列分隔线，让表格保持清爽。"""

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


class ServiceItemDelegate(QStyledItemDelegate):
    """把服务状态与服务版本绘制成带圆点的彩色胶囊标签。"""

    STATUS_STYLES = {
        "运行中": TONES["success"],
        "离线": TONES["neutral"],
        "未检查": TONES["neutral"],
        "异常": TONES["danger"],
        "待确认": TONES["warning"],
        "未找到": TONES["warning"],
    }
    VERSION_STYLES = {
        "latest": TONES["success"],
        "update": TONES["warning"],
        "ahead": TONES["info"],
        "pending": TONES["pending"],
        "installed_unknown": TONES["info"],
        "unknown": TONES["unknown"],
        "empty": TONES["neutral"],
    }

    def paint(self, painter, option, index):
        column = index.column()
        if column not in (1, 2):
            super().paint(painter, option, index)
            return
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        text = str(opt.text or "—")
        opt.text = ""
        widget = opt.widget
        style = widget.style() if widget is not None else QApplication.style()
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, widget)
        if column == 1:
            tone = self.STATUS_STYLES.get(text, TONES["neutral"])
        else:
            kind = str(index.data(int(Qt.ItemDataRole.UserRole) + 1) or "empty")
            tone = self.VERSION_STYLES.get(kind, self.VERSION_STYLES["empty"])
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


class RemoteDirectoryDialog(QDialog):
    """SFTP folder chooser for selecting a directory on the remote server."""
    def __init__(self, cfg, initial="~/adb-team", parent=None,
                 loader=None, creator=None):
        super().__init__(parent)
        self.cfg = cfg
        self.loader = loader or load_remote_directory
        self.creator = creator or make_remote_directory
        self.current_path = ""
        self.home = "/"
        self.loading = False
        self.selected_path = ""
        self.signals = DirectorySignals(self)
        self.signals.loaded.connect(self.show_directory)
        self.signals.created.connect(self.folder_created)
        self.setWindowTitle("选择服务器部署目录")
        self.resize(720, 500)
        self.setStyleSheet(STYLE)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 22, 24, 18)
        outer.setSpacing(12)
        outer.addWidget(label("选择服务器目录", "dialogTitle"))
        hint = label(
            "管理端会通过 SSH 浏览该服务器上的文件夹。双击进入，选择完成后自动部署到当前目录。",
            "dialogText")
        hint.setWordWrap(True)
        outer.addWidget(hint)
        self.path_edit = QLineEdit()
        self.path_edit.setReadOnly(True)
        self.path_edit.setFont(QFont("Consolas", 10))
        outer.addWidget(self.path_edit)
        self.list = QListWidget()
        self.list.setObjectName("serviceTable")
        self.list.setStyleSheet(
            "QListWidget{border:1px solid #dde6f1;border-radius:12px;"
            "background:#ffffff;padding:6px;outline:none;}"
            "QListWidget::item{padding:8px 8px;border-radius:7px;}"
            "QListWidget::item:hover{background:#f5f9ff;}"
            "QListWidget::item:selected{background:#e8f2ff;color:#17396b;}")
        self.list.itemDoubleClicked.connect(self.enter_directory)
        outer.addWidget(self.list, 1)
        self.status = label("", "dialogText")
        self.status.setWordWrap(True)
        outer.addWidget(self.status)
        footer = QHBoxLayout()
        self.up_button = button("上一级", self.go_up, "ghostSmall")
        self.home_button = button("主目录", self.go_home, "ghostSmall")
        self.root_button = button("根目录", self.go_root, "ghostSmall")
        self.refresh_button = button("刷新", self.refresh_current, "ghostSmall")
        self.new_button = button("新建文件夹", self.new_folder, "secondary")
        footer.addWidget(self.up_button)
        footer.addWidget(self.home_button)
        footer.addWidget(self.root_button)
        footer.addWidget(self.refresh_button)
        footer.addWidget(self.new_button)
        footer.addStretch()
        footer.addWidget(button("取消", self.reject, "ghostSmall"))
        self.choose_button = button("选择当前目录", self.choose_directory, "primary")
        footer.addWidget(self.choose_button)
        outer.addLayout(footer)
        self.refresh(initial)

    def set_busy(self, busy, message=""):
        self.loading = busy
        for widget in (self.up_button, self.home_button, self.root_button,
                       self.refresh_button, self.new_button, self.choose_button,
                       self.list):
            widget.setEnabled(not busy)
        if message:
            self.status.setText(message)

    def refresh(self, path):
        if self.loading:
            return
        self.set_busy(True, "正在读取服务器目录…")
        def run():
            self.signals.loaded.emit(self.loader(self.cfg, path))
        threading.Thread(target=run, daemon=True).start()

    def show_directory(self, result):
        self.set_busy(False)
        self.current_path = str(result.get("path") or "")
        self.home = str(result.get("home") or "/")
        self.path_edit.setText(self.current_path)
        self.list.clear()
        directory_icon = self.style().standardIcon(QStyle.StandardPixmap.SP_DirIcon)
        file_icon = self.style().standardIcon(QStyle.StandardPixmap.SP_FileIcon)
        for name in result.get("directories") or []:
            item = QListWidgetItem(directory_icon, name)
            item.setData(Qt.ItemDataRole.UserRole,
                         posixpath.join(self.current_path, name))
            self.list.addItem(item)
        for name in result.get("files") or []:
            item = QListWidgetItem(file_icon, name)
            item.setFlags(item.flags() & ~(Qt.ItemFlag.ItemIsEnabled |
                                           Qt.ItemFlag.ItemIsSelectable))
            self.list.addItem(item)
        self.up_button.setEnabled(bool(self.current_path) and self.current_path != "/")
        self.home_button.setEnabled(bool(self.home))
        self.root_button.setEnabled(bool(self.current_path))
        self.refresh_button.setEnabled(bool(self.current_path))
        self.new_button.setEnabled(bool(self.current_path))
        self.choose_button.setEnabled(bool(self.current_path))
        error = str(result.get("error") or "")
        if error:
            self.status.setText(error)
        else:
            self.status.setText("共 %s 个文件夹、%s 个文件；双击文件夹可进入。" %
                                (len(result.get("directories") or []),
                                 len(result.get("files") or [])))

    def enter_directory(self, item):
        path = item.data(Qt.ItemDataRole.UserRole)
        if path:
            self.refresh(path)

    def go_up(self):
        if self.current_path and self.current_path != "/":
            self.refresh(posixpath.dirname(self.current_path) or "/")

    def go_home(self):
        if self.home:
            self.refresh(self.home)

    def go_root(self):
        self.refresh("/")

    def refresh_current(self):
        if self.current_path:
            self.refresh(self.current_path)

    def new_folder(self):
        if not self.current_path or self.loading:
            return
        name, accepted = QInputDialog.getText(
            self, "新建文件夹", "文件夹名称：", QLineEdit.EchoMode.Normal, "")
        name = str(name or "").strip()
        if not accepted or not name:
            return
        if "/" in name or "\\" in name or name in (".", "..") or len(name) > 128:
            self.status.setText("文件夹名称无效。")
            return
        target = posixpath.join(self.current_path, name)
        self.set_busy(True, "正在创建文件夹…")
        def run():
            self.signals.created.emit(target, self.creator(self.cfg, target))
        threading.Thread(target=run, daemon=True).start()

    def folder_created(self, path, error):
        self.set_busy(False)
        if error:
            self.status.setText(error)
        else:
            self.refresh(path)

    def choose_directory(self):
        if not self.current_path or self.loading:
            return
        self.selected_path = self.current_path
        self.accept()


class MainWindow(QMainWindow):
    def __init__(self, offline=False):
        super().__init__()
        apply_application_theme(QApplication.instance())
        self.setWindowTitle("ADB Team %s  ·  服务管理控制台（管理员专用）" % APP_VERSION)
        self.setWindowIcon(badge_icon())
        self.resize(1440, 860)
        self.setMinimumSize(1180, 700)
        self.setStyleSheet(STYLE)
        self.offline = offline
        self.cfg = normalize_config({}) if offline else load_config(ADMIN_CONFIG)
        self.settings = (admin_settings({}) if offline else
                         load_admin_settings(ADMIN_SETTINGS))
        self.closing = False
        self.shutting_down = False
        self.tray = None
        self.notified_to_tray = False
        self.bridge = Signals()
        self.bridge.service_row.connect(self.service_row_updated)
        self.bridge.service_done.connect(self.service_finished)
        self.bridge.remote_status.connect(self.remote_status_updated)
        self.service_states = {}
        self.job_results = {}
        self.job_indexes = []
        self.service_running = False
        self.remote_server_status = None
        self.remote_status_cache = RemoteServerStatusCache(
            resolver=resolve_server_status, ttl=DEFAULT_STATUS_CACHE_TTL)
        self.remote_status_cache.add_listener(self._emit_remote_status)
        self.package_cleanup = None
        self.pending_check_indexes = []
        self.service_completed = 0
        self.service_total = 0
        self.pending_update = None
        self.update_coordinator = UpdateCoordinator(
            "admin", APP_VERSION, AUTO_UPDATE_STATE, parent=self,
            countdown=self.settings["options"]["update_countdown_seconds"],
            offline=offline, background_provider=lambda: False)
        self.updater = self.update_coordinator.checker
        self.update_coordinator.checkingChanged.connect(self.on_update_checking)
        self.update_coordinator.stateChanged.connect(self.on_update_state)
        self.update_coordinator.updateAvailable.connect(self.on_update_available)
        self.update_coordinator.manualMessage.connect(self.on_update_message)
        self.update_coordinator.promptOpened.connect(self.on_update_prompt)
        self.update_coordinator.installerStarted.connect(self.on_update_installing)
        self.server_row_widgets = []
        self.server_checks = []
        self.build()
        self.refresh_profiles()
        self.render_service_metrics()
        self.render_service_table()
        self.remote_status_timer = QTimer(self)
        self.remote_status_timer.setInterval(60_000)
        self.remote_status_timer.timeout.connect(
            lambda: self.refresh_remote_server_status(force=False))
        if not offline:
            self.setup_tray()
            self.remote_status_timer.start()
            self.refresh_remote_server_status(force=False)
            self.update_coordinator.start()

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
        outer.addWidget(shell)

        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(316)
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
        brand_text.addWidget(label("服务管理控制台", "brand"))
        brand_text.addWidget(label("管理员专用 · 请勿分发给普通成员", "adminTag"))
        brand.addLayout(brand_text)
        side.addLayout(brand)

        section = QHBoxLayout()
        section.addWidget(label("服务器", "sectionTitle"))
        section.addStretch()
        self.select_all_button = button("全选", self.toggle_select_all_profiles,
                                       "selectAll")
        self.select_all_button.setFixedSize(64, 28)
        self.select_all_button.setToolTip("一键勾选全部服务器；再次点击取消全部勾选")
        section.addWidget(self.select_all_button)
        plus = button("+", self.add_profile, "icon")
        plus.setFixedSize(28, 28)
        plus.setToolTip("新增服务器")
        section.addWidget(plus)
        minus = button("−", self.delete_selected_profiles, "icon")
        minus.setFixedSize(28, 28)
        minus.setToolTip("删除勾选的服务器")
        section.addWidget(minus)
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
        side.addWidget(button("从客户端配置导入服务器", self.import_client_profiles,
                              "secondary"))
        side.addWidget(label("管理端使用独立的服务器清单，不修改普通成员客户端的配置。",
                             "sidebarHint"))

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
        heading.addWidget(label("服务状态", "pageTitle"))
        heading.addWidget(label("并行管理所有服务器上的 ADB Team 服务",
                                "pageSubtitle"))
        header.addLayout(heading)
        header.addStretch()
        self.service_refresh = button("刷新状态", self.refresh_services, "headerAction")
        self.update_button = button("检查更新",
                                    lambda: self.check_updates(auto=False),
                                    "headerAction")
        for control in (self.service_refresh, self.update_button):
            control.setFixedSize(90, 34)
            header.addWidget(control)
        body.addLayout(header)

        action_bar = QFrame()
        action_bar.setObjectName("actionBar")
        action_layout = QHBoxLayout(action_bar)
        action_layout.setContentsMargins(14, 10, 14, 10)
        action_layout.setSpacing(8)
        action_layout.addWidget(label("批量操作", "sectionTitle"))
        action_layout.addSpacing(2)
        self.service_toggle = button("全部开启", lambda: self.service_all(True),
                                     "headerPrimary")
        self.service_stop = button("全部关闭", lambda: self.service_all(False),
                                   "headerAction")
        self.service_stop.setProperty("tone", "danger")
        self.autostart_on = button("全开自启", lambda: self.autostart_all(True),
                                   "headerAction")
        self.autostart_on.setToolTip("为所有服务器开启开机自启动")
        self.autostart_off = button("全关自启", lambda: self.autostart_all(False),
                                    "headerAction")
        self.autostart_off.setToolTip("关闭所有服务器的开机自启动")
        self.service_package_update = button(
            "更新服务端", self.update_all_server_packages, "headerAction")
        self.service_package_update.setProperty("tone", "accent")
        self.service_package_update.setToolTip(
            "远端最新优先：默认 auto 查询 Gitee 与 GitHub 最新发布并采用"
            "数值版本更高者，同版本优先 Gitee；本地 adb-team-server.zip 仅在 "
            "server_update_source=local 时使用。")
        for control in (self.service_toggle, self.service_stop, self.autostart_on,
                        self.autostart_off, self.service_package_update):
            control.setFixedSize(90, 34)
        action_layout.addWidget(self.service_toggle)
        action_layout.addWidget(self.service_stop)
        action_layout.addSpacing(4)
        divider = QFrame()
        divider.setObjectName("toolbarDivider")
        divider.setFixedSize(1, 20)
        action_layout.addWidget(divider)
        action_layout.addSpacing(4)
        action_layout.addWidget(self.autostart_on)
        action_layout.addWidget(self.autostart_off)
        action_layout.addStretch()
        action_layout.addWidget(self.service_package_update)
        body.addWidget(action_bar)

        metrics = QHBoxLayout()
        metrics.setSpacing(8)

        def metric_card(key, title):
            box = QFrame()
            box.setObjectName("metricBox")
            row = QHBoxLayout(box)
            row.setContentsMargins(12, 10, 12, 10)
            row.setSpacing(9)
            accent = QFrame()
            accent.setObjectName("metricAccent")
            accent.setProperty("tone", key)
            accent.setFixedWidth(4)
            accent.setMinimumHeight(38)
            row.addWidget(accent)
            text_col = QVBoxLayout()
            text_col.setSpacing(0)
            value = label("0", "serviceMetric")
            value.setProperty("tone", key)
            text_col.addWidget(value)
            text_col.addWidget(label(title, "serviceMetricLabel"))
            row.addLayout(text_col, 1)
            return box, value

        total, self.service_count = metric_card("total", "已配置服务器")
        metrics.addWidget(total, 1)
        self.service_metrics = {}
        for key, title in (("running", "运行中"), ("stopped", "已停止"),
                           ("outdated", "可更新"), ("error", "异常"),
                           ("pending", "待确认指纹"), ("busy", "操作进度")):
            box, value = metric_card(key, title)
            metrics.addWidget(box, 1)
            self.service_metrics[key] = value
        body.addLayout(metrics)

        self.service_table = ServiceTableWidget(0, 10)
        self.service_table.setObjectName("serviceTable")
        self.service_table.setHorizontalHeaderLabels(
            ["IP地址", "状态", "服务版本", "PID", "端口", "空闲", "使用中",
             "说明", "自启", "操作"])
        self.service_table.verticalHeader().hide()
        self.service_table.setMouseTracking(True)
        self.service_table.setShowGrid(False)
        self.service_table.setAlternatingRowColors(True)
        self.service_table.setSelectionBehavior(
            QTableWidget.SelectionBehavior.SelectRows)
        self.service_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.service_table.setItemDelegate(ServiceItemDelegate(self.service_table))
        table_header = self.service_table.horizontalHeader()
        table_header.setStretchLastSection(False)
        table_header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        table_header.setMinimumSectionSize(48)
        table_header.setHighlightSections(True)
        for index, width in enumerate((140, 76, 126, 52, 48, 48, 72, 136, 108, 216)):
            self.service_table.setColumnWidth(index, width)
        self.service_table.doubleClicked.connect(self.show_service_detail)
        body.addWidget(self.service_table, 1)

        note_bar = QFrame()
        note_bar.setObjectName("noteBar")
        note_layout = QHBoxLayout(note_bar)
        note_layout.setContentsMargins(14, 10, 14, 10)
        self.service_note = label("检查状态时会登录服务器并读取服务 PID。", "sidebarHint")
        self.service_note.setWordWrap(True)
        note_layout.addWidget(self.service_note, 1)
        body.addWidget(note_bar)

    # ---------------------------------------------------------------- 服务器管理

    def refresh_profiles(self):
        for widget in getattr(self, "server_row_widgets", []):
            widget.setParent(None)
            widget.deleteLater()
        self.server_row_widgets = []
        self.server_checks = []
        for index, profile in enumerate(self.cfg["servers"]):
            row = QFrame()
            row.setObjectName("serverRow")
            row.setMinimumHeight(64)
            row.setMaximumHeight(64)
            layout = QHBoxLayout(row)
            layout.setContentsMargins(10, 8, 10, 8)
            layout.setSpacing(6)

            dot = label("●", "serverDot")
            dot.setFixedWidth(17)
            row.server_dot = dot
            layout.addWidget(dot)

            text = QVBoxLayout()
            text.setSpacing(0)
            name = label(self.profile_text(profile), "serverName")
            name.setFixedWidth(138)
            text.addWidget(name)
            sub = label("%s · %s" % (profile.get("host") or "未填写地址",
                                     profile.get("ssh_user") or "未填写账号"), "serverHost")
            sub.setFixedWidth(138)
            text.addWidget(sub)
            layout.addLayout(text, 1)

            check = QCheckBox()
            check.setToolTip("仅勾选，用于批量删除")
            check.setFixedWidth(16)
            check.stateChanged.connect(lambda *_: self.update_select_all_button())
            layout.addWidget(check)
            self.server_checks.append(check)

            gear = button("⚙", lambda _, n=index: self.edit_profile(n), "icon")
            gear.setFixedSize(28, 28)
            gear.setToolTip("编辑服务器")
            layout.addWidget(gear)
            minus = button("−", lambda _, n=index: self.delete_profile(n), "icon")
            minus.setFixedSize(28, 28)
            minus.setToolTip("删除服务器")
            layout.addWidget(minus)
            self.server_rows.insertWidget(self.server_rows.count() - 1, row)
            self.server_row_widgets.append(row)
        count = len(self.cfg["servers"])
        self.server_summary.setText(
            "共 %s 台服务器；勾选可批量删除" % count if count else
            "暂无服务器，点击右上角 + 新增，或从客户端配置导入")
        self.service_toggle.setEnabled(bool(count))
        self.service_stop.setEnabled(bool(count))
        self.service_refresh.setEnabled(bool(count))
        self.service_package_update.setEnabled(bool(count))
        self.autostart_on.setEnabled(bool(count))
        self.autostart_off.setEnabled(bool(count))
        self.update_select_all_button()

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

    @staticmethod
    def profile_text(profile):
        return profile.get("name") or profile.get("host") or "新服务器"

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
            return handler(data)

        dialog = ServerProfileDialog(self, title, STYLE, validated_and_protected)
        dialog.resize(520, 580)
        outer = QVBoxLayout(dialog)
        outer.setContentsMargins(26, 22, 26, 20)
        outer.setSpacing(14)
        outer.addWidget(label(title, "dialogTitle"))
        subtitle = label("管理端只需要服务器 SSH 凭据；配置只保存在管理员本机。",
                         "dialogText")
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
            ("service_dir", "服务目录（可选）", profile.get("service_dir") or ""),
            ("key", "SSH 私钥路径", profile.get("key") or ""),
        )
        for key, caption, value in fields:
            edit = QLineEdit(str(value))
            edit.setMinimumWidth(300)
            if key == "name":
                edit.setPlaceholderText("默认使用服务器 IP")
            if key == "service_dir":
                edit.setPlaceholderText("留空自动发现 team_service.py")
            if key == "password":
                edit.setEchoMode(QLineEdit.EchoMode.Password)
            inputs[key] = edit
            form.addRow(caption, edit)
        card_layout.addLayout(form)
        save_box = QCheckBox("保存 SSH 密码")
        save_box.setChecked(bool(profile.get("save_credentials", False)))
        card_layout.addWidget(save_box)
        card_layout.addWidget(label("SSH 密码只在勾选保存时写入本机配置。",
                                    "dialogText"))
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

    def persist_profile_config(self, config):
        if self.offline:
            raise OSError("当前为离线模式，未写入服务器配置")
        save_config(config, ADMIN_CONFIG)
        self.cfg = config

    def add_profile(self):
        def persist(data):
            updated = copy.deepcopy(self.cfg)
            updated["servers"].append(data)
            self.persist_profile_config(updated)
            new_index = len(updated["servers"]) - 1
            self.service_states.pop(new_index, None)
            self.refresh_profiles()
            self.render_service_table()
            self.render_service_metrics()
            self.queue_service_check([new_index])
            return data

        self.profile_dialog(default_profile(), "新增服务器", persist)

    def edit_profile(self, index):
        if not 0 <= index < len(self.cfg["servers"]):
            return
        original = dict(self.cfg["servers"][index])

        def persist(data):
            connection_changed = any(
                str(data.get(key) or "") != str(original.get(key) or "")
                for key in ("host", "ssh_user", "ssh_port", "api_port",
                            "service_dir", "key"))
            if (str(data.get("host")) != str(original.get("host")) or
                    str(data.get("ssh_port")) != str(original.get("ssh_port"))):
                data["fingerprint"] = ""
            updated = copy.deepcopy(self.cfg)
            updated["servers"][index] = data
            self.persist_profile_config(updated)
            if connection_changed:
                self.service_states.pop(index, None)
                self.job_results.pop(index, None)
                self.render_service_table()
                self.render_service_metrics()
            self.refresh_profiles()
            return data

        self.profile_dialog(original, "编辑服务器", persist)

    def delete_profile(self, index):
        if not 0 <= index < len(self.cfg["servers"]):
            return
        profile = self.cfg["servers"][index]
        if not self.confirm("删除服务器", "确定删除“%s”吗？" % self.profile_text(profile)):
            return
        del self.cfg["servers"][index]
        self.save()
        self.invalidate_service_states()
        self.refresh_profiles()

    def delete_selected_profiles(self):
        indexes = [i for i, check in enumerate(self.server_checks) if check.isChecked()]
        if not indexes:
            QMessageBox.information(self, "删除服务器", "请先勾选要删除的服务器。")
            return
        if not self.confirm("批量删除服务器",
                            "确定删除勾选的 %s 台服务器吗？" % len(indexes)):
            return
        for index in reversed(indexes):
            del self.cfg["servers"][index]
        self.save()
        self.invalidate_service_states()
        self.refresh_profiles()

    def import_client_profiles(self):
        if not CLIENT_CONFIG.exists():
            QMessageBox.information(
                self, "导入服务器",
                "本机没有普通客户端配置 %s。\n可手动新增服务器。" % CLIENT_CONFIG)
            return
        try:
            client_cfg = load_config(CLIENT_CONFIG)
        except Exception as exc:
            QMessageBox.warning(self, "导入服务器", "读取客户端配置失败：%s" % exc)
            return
        incoming = client_cfg.get("servers", [])
        if not incoming:
            QMessageBox.information(self, "导入服务器", "客户端配置里没有服务器。")
            return

        def address(profile):
            return "%s:%s" % (profile.get("host"), profile.get("ssh_port", 22))

        existing = {address(item) for item in self.cfg["servers"]}
        new_indexes = []
        for item in incoming:
            if address(item) in existing:
                continue
            data = dict(item)
            data["fingerprint"] = client_cfg.get("keys", {}).get(address(item), "")
            data.pop("adb", None)
            self.cfg["servers"].append(data)
            new_indexes.append(len(self.cfg["servers"]) - 1)
            existing.add(address(item))
        added = len(new_indexes)
        if new_indexes:
            self.save()
            self.refresh_profiles()
            self.render_service_table()
            self.render_service_metrics()
        QMessageBox.information(
            self, "导入服务器",
            "已导入 %s 台，跳过 %s 台重复。\n管理端不会修改客户端配置。" %
            (added, len(incoming) - added))
        if new_indexes:
            self.queue_service_check(new_indexes)

    def save(self):
        if self.offline:
            return
        ROOT.mkdir(parents=True, exist_ok=True)
        save_config(self.cfg, ADMIN_CONFIG)

    def persist_settings(self):
        if self.offline:
            return
        save_admin_settings(self.settings, ADMIN_SETTINGS)

    def setup_tray(self):
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        self.tray = QSystemTrayIcon(self.windowIcon(), self)
        self.tray.setToolTip("ADB Team 管理控制台")
        menu = QMenu()
        menu.addAction("打开主窗口", self.show_window)
        menu.addAction("检查更新", lambda: self.check_updates(auto=False))
        menu.addSeparator()
        menu.addAction("退出 ADB Team", self.quit_app)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self.tray_activated)
        self.tray.show()

    def tray_activated(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger,
                      QSystemTrayIcon.ActivationReason.DoubleClick):
            self.show_window()

    def show_window(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def close_to_background(self):
        self.hide()
        if self.tray and not self.notified_to_tray:
            self.tray.showMessage(
                "ADB Team 管理端已留在后台",
                "右键托盘图标可重新打开窗口或退出。",
                QSystemTrayIcon.MessageIcon.Information, 4000)
            self.notified_to_tray = True

    def quit_app(self):
        self.closing = True
        self.shutting_down = True
        self.update_coordinator.close()
        self.persist_settings()
        if self.tray:
            self.tray.hide()
        QApplication.instance().quit()

    def ask_close_action(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("关闭 ADB Team 管理端")
        dialog.resize(470, 310)
        dialog.setStyleSheet(STYLE)
        outer = QVBoxLayout(dialog)
        outer.setContentsMargins(24, 22, 24, 18)
        outer.setSpacing(12)
        outer.addWidget(label("关闭 ADB Team 管理端", "dialogTitle"))
        description = label(
            "请选择关闭窗口后的处理方式。后台运行会保留当前检查和服务操作。",
            "dialogText")
        description.setWordWrap(True)
        outer.addWidget(description)
        choices = QFrame()
        choices.setObjectName("dialogCard")
        choice_layout = QVBoxLayout(choices)
        choice_layout.setContentsMargins(14, 12, 14, 12)
        choice_layout.setSpacing(8)
        choice_layout.addWidget(button(
            "最小化到系统托盘", lambda: dialog.done(1), "secondary"))
        choice_layout.addWidget(button(
            "退出管理端", lambda: dialog.done(2), "dangerSmall"))
        outer.addWidget(choices)
        remember = QCheckBox("记住本次选择，以后不再询问")
        outer.addWidget(remember)
        outer.addStretch()
        footer = QHBoxLayout()
        footer.addStretch()
        footer.addWidget(button("取消", dialog.reject, "ghostSmall"))
        outer.addLayout(footer)
        result = dialog.exec()
        if result not in (1, 2):
            return "cancel"
        action = "background" if result == 1 else "exit"
        if remember.isChecked():
            self.settings["options"]["close_action"] = action
            self.persist_settings()
        return action

    def closeEvent(self, event):
        if getattr(self, "closing", False):
            event.accept()
            return
        if getattr(self, "shutting_down", False):
            event.ignore()
            return
        action = self.settings["options"].get("close_action", "ask")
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

    def confirm(self, title, text):
        dialog = QDialog(self)
        dialog.setWindowTitle(title)
        dialog.resize(440, 270)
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
        footer.addWidget(button("取消", dialog.reject, "ghostSmall"))
        footer.addWidget(button("确认", lambda: dialog.done(1), "dangerSmall"))
        outer.addLayout(footer)
        return dialog.exec() == 1

    # ---------------------------------------------------------------- 服务管理

    def queue_service_check(self, indexes):
        """Schedule automatic checks for newly added servers without resetting others."""
        valid = [index for index in indexes
                 if 0 <= index < len(self.cfg.get("servers", []))]
        for index in valid:
            if index not in self.pending_check_indexes:
                self.pending_check_indexes.append(index)
        if not self.service_running:
            self.run_pending_checks()

    def run_pending_checks(self):
        if self.service_running or not self.pending_check_indexes:
            return
        count = len(self.cfg.get("servers", []))
        indexes = [index for index in self.pending_check_indexes
                   if 0 <= index < count]
        self.pending_check_indexes = []
        if indexes:
            self.run_service_action(None, indexes)

    def _emit_remote_status(self, status):
        if not getattr(self, "closing", False):
            self.bridge.remote_status.emit(status)

    def refresh_remote_server_status(self, force=False):
        """Refresh verified remote releases without blocking the GUI event loop."""
        remaining = self.remote_status_cache.expires_in()
        # Timer jitter must not leave a nearly-expired "latest" visible for another poll.
        refresh_now = force or (remaining is not None and remaining <= 5.0)
        started = self.remote_status_cache.refresh_async(force=refresh_now)
        if started:
            self.render_service_table()
            self.render_service_metrics()
            if not self.service_running:
                self.note("正在后台核对 Gitee 与 GitHub 最新可校验服务端发布…")
        return started

    def remote_status_updated(self, status):
        if getattr(self, "closing", False):
            return
        self.remote_server_status = status
        self.render_service_table()
        self.render_service_metrics()
        if not self.service_running:
            if status.available:
                self.note("远端最新服务端版本 v%s（%s）；%s" % (
                    status.version,
                    SOURCE_LABELS.get(status.source, status.source),
                    remote_source_summary(status)))
            else:
                self.note("远端最新未知：Gitee 或 GitHub 均未返回可校验服务端版本，"
                          "不会标记为“最新”。", error=True)

    def refresh_services(self):
        self.refresh_remote_server_status(force=True)
        self.run_service_action(None, range(len(self.cfg.get("servers", []))))

    def service_action(self, index, start):
        if not 0 <= index < len(self.cfg.get("servers", [])):
            return
        self.run_service_action("start" if start else "stop", [index])

    def service_all(self, start):
        if self.service_running or not self.cfg.get("servers"):
            return
        count = len(self.cfg["servers"])
        action = "开启" if start else "关闭"
        if not self.confirm("全部%s服务" % action,
                            "将并行%s %s 台服务器上的 ADB Team 服务。\n\n"
                            "关闭服务会终止这些服务器上的现有端口转发。"
                            % (action, count)):
            return
        self.run_service_action("start" if start else "stop", range(count),
                                confirmed=True)

    def autostart_all(self, enabled):
        if self.service_running or not self.cfg.get("servers"):
            return
        action = "开启" if enabled else "关闭"
        message = (
            "将为所有服务器开启开机自启动；原本停止的服务会立即启动。\n\n继续？"
            if enabled else
            "将关闭所有服务器的开机自启动，当前正在运行的服务不会被停止。\n\n继续？")
        if not self.confirm("全部%s开机自启动" % action, message):
            return
        self.run_service_action(
            "autostart-enable" if enabled else "autostart-disable",
            range(len(self.cfg["servers"])), confirmed=True)

    def autostart_action(self, index, enabled):
        if self.service_running or not 0 <= index < len(self.cfg.get("servers", [])):
            return
        self.run_service_action(
            "autostart-enable" if enabled else "autostart-disable", [index])

    def prepared_server_package(self):
        options = self.settings.get("options", {})
        source = options.get("server_update_source", "auto")
        if source == "local":
            package = server_package_path()
            if package is None:
                QMessageBox.warning(
                    self, "更新服务端",
                    "当前为显式本地更新源（server_update_source=local），"
                    "未找到 adb-team-server.zip。请把它放在管理端 EXE 同目录、"
                    "源码 dist 目录或当前目录 dist 目录；如需从远端最新更新，"
                    "请把 server_update_source 改为 auto、gitee 或 github。")
                return None, None
            try:
                info = validate_server_package(package)
                version = verify_release_version(
                    info.get("release"), options.get("server_update_version", ""))
            except ValueError as exc:
                QMessageBox.warning(self, "更新服务端", str(exc))
                return None, None
            except ServerUpdateError as exc:
                QMessageBox.warning(self, "更新服务端", str(exc))
                return None, None
            info = dict(info)
            info.update(version=version, source_label=SOURCE_LABELS["local"],
                        source_url=str(package), metadata_url="")
            return package, info
        try:
            release = resolve_server_release(
                source, direct_url=options.get("server_update_url", ""),
                sha256=options.get("server_update_sha256", ""),
                version=options.get("server_update_version", ""))
            package, info = download_server_release(release)
        except (ServerUpdateError, ValueError, OSError) as exc:
            QMessageBox.warning(self, "更新服务端", str(exc))
            return None, None
        if not self.offline:
            # A package was just prepared from a public source; re-check both
            # sources in the background so the status column cannot stay behind.
            self.refresh_remote_server_status(force=True)
        return package, info

    def package_description(self, package, info):
        release = normalize_release(info.get("version") or info.get("release")) or "未知"
        size = max(1, (int(info.get("size") or 0) + 1023) // 1024)
        source = info.get("source_label")
        if not source:
            return "本地包 %s（版本 %s，%s KB）" % (package.name, release, size)
        lines = ["来源：%s" % source, "版本：v%s" % release,
                 "地址：%s" % info.get("source_url", ""),
                 "SHA-256：%s" % info.get("sha256", "")]
        return "\n".join(lines)

    def cleanup_prepared_package(self, package=None, info=None):
        if package is not None:
            cleanup_server_package(package, info or {})
        if self.package_cleanup:
            previous_package, previous_info = self.package_cleanup
            cleanup_server_package(previous_package, previous_info)
            self.package_cleanup = None

    def update_server_package(self, index):
        if self.service_running or not 0 <= index < len(self.cfg.get("servers", [])):
            return
        package, info = self.prepared_server_package()
        if package is None:
            return
        name = self.profile_text(self.cfg["servers"][index])
        detail = self.package_description(package, info)
        if not self.confirm(
                "更新服务端 · " + name,
                "管理端仍在本机运行，不会上传管理端程序。\n\n"
                "%s\n\n"
                "仅通过 SSH 将该包中的四个服务端文件更新到“%s”。"
                "如果远端找不到服务，会提示你选择部署目录。\n\n"
                "运行中的服务会短暂重启，确认继续？" %
                (detail, name)):
            self.cleanup_prepared_package(package, info)
            return
        self.package_cleanup = (package, info)
        self.run_service_action("update", [index], confirmed=True,
                                package_path=package)

    def update_all_server_packages(self):
        if self.service_running or not self.cfg.get("servers"):
            return
        package, info = self.prepared_server_package()
        if package is None:
            return
        count = len(self.cfg["servers"])
        detail = self.package_description(package, info)
        if not self.confirm(
                "更新全部服务器",
                "管理端仍在本机运行，不会上传管理端程序。\n\n"
                "%s\n\n"
                "程序将仅通过 SSH 把该包中的四个服务端文件更新到 %s 台服务器。\n\n"
                "正在运行的服务会短暂重启，现有转发会中断；失败时自动恢复旧文件。确认继续？" %
                (detail, count)):
            self.cleanup_prepared_package(package, info)
            return
        self.package_cleanup = (package, info)
        self.run_service_action("update", range(count), confirmed=True,
                                package_path=package)

    def prompt_deploy_server(self, index):
        if self.service_running:
            return
        if not 0 <= index < len(self.cfg.get("servers", [])):
            return
        package, unused = self.prepared_server_package()
        if package is None:
            return
        profile = self.cfg["servers"][index]
        name = self.profile_text(profile)
        dialog = RemoteDirectoryDialog(
            service_config(profile), profile.get("service_dir") or "~/adb-team",
            self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            self.cleanup_prepared_package(package, unused)
            return
        path = str(dialog.selected_path or "").strip()
        if not path:
            self.cleanup_prepared_package(package, unused)
            return
        profile["service_dir"] = path
        self.save()
        self.refresh_profiles()
        self.package_cleanup = (package, unused)
        self.run_service_action("update", [index], confirmed=True,
                                package_path=package, target_directory=path,
                                start_if_stopped=True)

    def accept_host_key(self, index):
        if not 0 <= index < len(self.cfg["servers"]):
            return
        state = self.service_states.get(index, {})
        fingerprint = state.get("fingerprint", "")
        profile = self.cfg["servers"][index]
        endpoint = "%s:%s" % (profile.get("host"), profile.get("ssh_port", 22))
        message = ("首次连接 %s。请先与服务器管理员核对下面的 SSH 主机指纹：\n\n%s\n\n"
                   "确认信任并保存到管理端配置？" % (endpoint, fingerprint))
        if not self.confirm("确认服务器身份", message):
            return
        profile["fingerprint"] = fingerprint
        self.cfg.setdefault("keys", {})[endpoint] = fingerprint
        self.save()
        self.run_service_action(None, [index])

    def run_service_action(self, action, indexes, confirmed=False, package_path=None,
                           target_directory=None, start_if_stopped=False):
        if self.service_running:
            self.cleanup_prepared_package()
            return
        indexes = list(indexes)
        jobs_to_run = [(i, dict(self.cfg["servers"][i])) for i in indexes]
        if not jobs_to_run:
            self.cleanup_prepared_package()
            self.note("暂无服务器，请先新增或从客户端配置导入。")
            return
        self.service_running = True
        self.job_indexes = [index for index, unused in jobs_to_run]
        self.job_results = {}
        self.service_completed = 0
        self.service_total = len(jobs_to_run)
        self.render_service_metrics()
        self.note("正在更新 %s 台服务器…" % self.service_total
                  if action == "update" else
                  "正在检查 %s 台服务器…" % self.service_total)
        for control in (self.service_refresh, self.service_package_update,
                        self.service_toggle, self.service_stop,
                        self.autostart_on, self.autostart_off):
            control.setEnabled(False)

        def run():
            workers = min(8, len(jobs_to_run))
            with ThreadPoolExecutor(max_workers=workers) as executor:
                jobs = {}
                for index, profile in jobs_to_run:
                    if action == "update":
                        future = executor.submit(
                            service_command, profile, action, package_path,
                            target_directory, start_if_stopped)
                    elif action:
                        future = executor.submit(service_command, profile, action)
                    else:
                        future = executor.submit(service_snapshot, profile)
                    jobs[future] = index
                for future in as_completed(jobs):
                    index = jobs[future]
                    try:
                        state = future.result()
                    except HostKeyConfirmation as exc:
                        state = {"state": "待确认", "detail": "首次连接，请核对 SSH 主机指纹",
                                 "fingerprint": exc.fingerprint, "pid": "", "ports": 0,
                                 "free": 0, "used": 0, "log": ""}
                    except ServiceNotFound as exc:
                        state = {"state": "未找到", "detail": str(exc),
                                 "pid": "", "ports": 0, "free": 0, "used": 0,
                                 "log": "", "needs_deploy": True}
                    except Exception as exc:
                        detail = str(exc)
                        state = {"state": "异常", "detail": detail, "pid": "",
                                 "ports": 0, "free": 0, "used": 0, "log": "",
                                 "operation": str(getattr(exc, "output", "") or
                                                   getattr(exc, "error", "") or "")}
                        if getattr(exc, "refresh", False):
                            try:
                                position = self.job_indexes.index(index)
                                refreshed = service_snapshot(jobs_to_run[position][1])
                                refreshed["operation"] = state["operation"]
                                refresh_detail = refreshed.get("detail", "")
                                refreshed["detail"] = "%s；刷新后：%s" % (
                                    detail, refresh_detail)
                                state = refreshed
                            except HostKeyConfirmation as key_exc:
                                state = {"state": "待确认",
                                         "detail": "首次连接，请核对 SSH 主机指纹",
                                         "fingerprint": key_exc.fingerprint, "pid": "",
                                         "ports": 0, "free": 0, "used": 0, "log": ""}
                            except Exception:
                                pass
                    state["index"] = index
                    self.bridge.service_row.emit(index, state)
            self.bridge.service_done.emit(len(jobs_to_run))

        threading.Thread(target=run, daemon=True).start()

    def service_row_updated(self, index, state):
        if not 0 <= index < len(self.cfg.get("servers", [])):
            return
        needs_deploy = bool(state.pop("needs_deploy", False))
        self.service_states[index] = state
        self.job_results[index] = state
        self.service_completed += 1
        self.render_service_table()
        self.render_service_metrics()
        self.note("正在处理 %s/%s" % (self.service_completed, self.service_total))
        if needs_deploy:
            QTimer.singleShot(0, lambda n=index: self.prompt_deploy_server(n))

    def service_finished(self, unused):
        self.service_running = False
        self.cleanup_prepared_package()
        for control in (self.service_refresh, self.service_package_update,
                        self.service_toggle, self.service_stop,
                        self.autostart_on, self.autostart_off):
            control.setEnabled(bool(self.cfg.get("servers")))
        errors = sum(self.service_states.get(i, {}).get("state") == "异常"
                     for i in self.job_indexes)
        done = len(self.job_results)
        self.note("操作完成：%s/%s 台，异常 %s 台" %
                  (done, self.service_total, errors))
        self.render_service_table()
        self.render_service_metrics()
        if self.pending_check_indexes:
            QTimer.singleShot(0, self.run_pending_checks)

    def render_service_metrics(self):
        if not hasattr(self, "service_metrics"):
            return
        states = list(self.service_states.values())
        remote_status = self.remote_status_cache.status()
        values = {
            "running": sum(item.get("state") == "运行中" for item in states),
            "stopped": sum(item.get("state") == "离线" for item in states),
            "outdated": sum(service_needs_update(item, remote_status) for item in states),
            "error": sum(item.get("state") == "异常" for item in states),
            "pending": sum(item.get("state") == "待确认" for item in states),
            "busy": ("%s/%s" % (self.service_completed, self.service_total)
                     if self.service_running else "就绪"),
        }
        self.service_count.setText(str(len(self.cfg.get("servers", []))))
        for key, value in values.items():
            self.service_metrics[key].setText(str(value))

    def render_service_table(self):
        servers = self.cfg.get("servers", [])
        self.service_table.setRowCount(len(servers))
        mono_font = QFont("Consolas")
        mono_font.setStyleHint(QFont.StyleHint.Monospace)
        mono_font.setPointSize(10)
        remote_status = self.remote_status_cache.status()
        checking = self.remote_status_cache.refreshing
        for i, profile in enumerate(servers):
            state = self.service_states.get(i, {})
            self.service_table.removeCellWidget(i, 6)
            self.service_table.removeCellWidget(i, 8)
            self.service_table.removeCellWidget(i, 9)
            status = state.get("state", "未检查")
            for key in ("pid", "ports", "free", "used"):
                state.setdefault(key, "—")
            try:
                used_count = int(state.get("used") or 0)
            except (TypeError, ValueError):
                used_count = 0
            presentation = service_version_presentation(
                state, remote_status, checking=checking)
            values = [profile.get("host") or "—", status, presentation.text,
                      state["pid"], state["ports"], state["free"],
                      "" if used_count > 0 else state["used"],
                      state.get("detail", "等待检查")]
            for j, value in enumerate(values):
                if j == 6 and used_count > 0:
                    item = QTableWidgetItem("")
                else:
                    item = QTableWidgetItem(
                        str(value if value not in (None, "") else "—"))
                if j in (0, 7):
                    item.setTextAlignment(
                        Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
                else:
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                if j in (0, 3, 4, 5):
                    font = QFont(mono_font)
                    if j == 0:
                        font.setBold(True)
                    item.setFont(font)
                if j == 0:
                    item.setToolTip("双击服务器 %s 可查看最近服务日志" % values[0])
                elif j == 2:
                    item.setToolTip(presentation.tooltip)
                    item.setData(int(Qt.ItemDataRole.UserRole) + 1,
                                 presentation.kind)
                elif value not in (None, ""):
                    item.setToolTip(str(value))
                self.service_table.setItem(i, j, item)
            if used_count > 0:
                used_cell = QWidget()
                used_layout = QHBoxLayout(used_cell)
                used_layout.setContentsMargins(0, 0, 0, 0)
                used_button = button(
                    str(used_count), lambda _, n=i: self.show_active_leases(n),
                    "usedCount")
                used_button.setFixedSize(56, 26)
                used_button.setToolTip("查看使用中的用户和设备详情")
                used_layout.addWidget(used_button, 0, Qt.AlignmentFlag.AlignCenter)
                self.service_table.setCellWidget(i, 6, used_cell)
            auto_enabled = bool(state.get("autostart"))
            auto_cell = QWidget()
            auto_layout = QHBoxLayout(auto_cell)
            auto_layout.setContentsMargins(2, 0, 2, 0)
            auto_button = button(
                "关闭自启" if auto_enabled else "开启自启",
                lambda _, n=i, enable=not auto_enabled:
                self.autostart_action(n, enable),
                "dangerSmall" if auto_enabled else "secondary")
            auto_button.setFixedSize(100, 28)
            mode = state.get("autostart_mode") or "disabled"
            auto_button.setToolTip(
                "当前已开启（%s），点击关闭开机自启动" % mode if auto_enabled
                else "点击开启开机自启动")
            auto_button.setEnabled(not self.service_running)
            auto_layout.addWidget(auto_button, 0, Qt.AlignmentFlag.AlignCenter)
            self.service_table.setCellWidget(i, 8, auto_cell)
            cell = QWidget()
            row = QHBoxLayout(cell)
            row.setContentsMargins(4, 0, 4, 0)
            row.setSpacing(4)
            if status == "待确认":
                control = button("确认指纹", lambda _, n=i: self.accept_host_key(n),
                                 "secondary")
                control.setFixedSize(104, 28)
                row.addWidget(control)
            else:
                start = button("开启", lambda _, n=i: self.service_action(n, True),
                               "successSmall")
                stop = button("关闭", lambda _, n=i: self.service_action(n, False),
                              "danger")
                update = button("更新", lambda _, n=i: self.update_server_package(n),
                                "neutralSmall")
                start.setEnabled(not self.service_running and status != "运行中")
                stop.setEnabled(not self.service_running and status == "运行中")
                update.setEnabled(not self.service_running)
                for control in (start, stop, update):
                    control.setFixedSize(64, 28)
                    row.addWidget(control)
            self.service_table.setCellWidget(i, 9, cell)
        self.service_table.verticalHeader().setDefaultSectionSize(46)

    def show_service_detail(self, model_index):
        index = model_index.row()
        profile = self.cfg["servers"][index] if 0 <= index < len(self.cfg["servers"]) else {}
        state = self.service_states.get(index, {})
        dialog = QDialog(self)
        dialog.setWindowTitle("服务详情 · 管理员专用")
        dialog.resize(720, 520)
        dialog.setStyleSheet(STYLE)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(24, 22, 24, 18)
        layout.addWidget(label(self.profile_text(profile), "dialogTitle"))
        presentation = service_version_presentation(
            state, self.remote_status_cache.status(),
            checking=self.remote_status_cache.refreshing)
        layout.addWidget(label("状态：%s  ·  服务版本：%s  ·  PID：%s" % (
            state.get("state", "未检查"),
            presentation.text,
            state.get("pid") or "—"), "dialogText"))
        text = QPlainTextEdit()
        text.setReadOnly(True)
        text.setMinimumHeight(220)
        text.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        text.setFont(QFont("Consolas", 10))
        text.setPlainText((state.get("operation") or "") + "\n\n" +
                          (state.get("log") or "暂无日志"))
        layout.addWidget(text, 1)
        footer = QHBoxLayout()
        footer.addStretch()
        footer.addWidget(button("关闭", dialog.accept, "ghostSmall"))
        layout.addLayout(footer)
        dialog.exec()

    def show_active_leases(self, index):
        if not 0 <= index < len(self.cfg.get("servers", [])):
            return
        profile = self.cfg["servers"][index]
        state = self.service_states.get(index, {})
        leases = list(state.get("leases") or [])
        if not leases:
            QMessageBox.information(self, "使用中用户", "当前没有使用中的端口。")
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("端口使用情况 · " + self.profile_text(profile))
        dialog.resize(920, 480)
        dialog.setStyleSheet(STYLE)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(24, 22, 24, 18)
        layout.setSpacing(12)
        layout.addWidget(label("端口使用情况", "dialogTitle"))
        layout.addWidget(label("服务器：%s    使用中：%s" % (
            self.profile_text(profile), len(leases)), "dialogText"))
        table = QTableWidget(len(leases), 6)
        table.setObjectName("serviceTable")
        table.setHorizontalHeaderLabels(
            ["端口", "状态", "使用人", "计算机", "设备序列号", "操作"])
        table.verticalHeader().hide()
        table.setShowGrid(False)
        table.setAlternatingRowColors(True)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        header = table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        for column, width in ((0, 72), (1, 82), (5, 88)):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
            table.setColumnWidth(column, width)

        def show_lease(lease):
            QMessageBox.information(
                dialog, "使用详情",
                "端口：%s\n使用人：%s\n计算机：%s\n设备序列号：%s\n"
                "ADB 版本：%s\n连接时间：%s\n流数量：%s" % (
                    lease.get("port") or "—", lease.get("username") or "—",
                    lease.get("hostname") or "—", lease.get("device_serial") or "—",
                    lease.get("adb_version") or "—",
                    time.strftime("%Y-%m-%d %H:%M:%S",
                                  time.localtime(lease.get("created_at", 0))),
                    lease.get("streams", 0)))

        for row_index, lease in enumerate(leases):
            values = [lease.get("port"), "使用中" if lease.get("online", True) else "离线",
                      lease.get("username"), lease.get("hostname"),
                      lease.get("device_serial")]
            for column, value in enumerate(values):
                text = str(value if value not in (None, "") else "—")
                item = QTableWidgetItem(text)
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                item.setToolTip(text)
                if column == 1:
                    item.setForeground(QColor("#168269" if lease.get("online", True)
                                              else BRAND_COLORS["secondary"]))
                table.setItem(row_index, column, item)
            action = button("查看", lambda _, item=lease: show_lease(item),
                            "ghostSmall")
            action.setFixedSize(72, 26)
            cell = QWidget()
            cell_layout = QHBoxLayout(cell)
            cell_layout.setContentsMargins(2, 0, 2, 0)
            cell_layout.addWidget(action)
            table.setCellWidget(row_index, 5, cell)
        table.verticalHeader().setDefaultSectionSize(40)
        layout.addWidget(table, 1)
        footer = QHBoxLayout()
        footer.addStretch()
        footer.addWidget(button("关闭", dialog.accept, "ghostSmall"))
        layout.addLayout(footer)
        dialog.exec()

    def invalidate_service_states(self):
        self.service_states.clear()
        self.job_results.clear()
        self.render_service_table()
        self.render_service_metrics()

    def note(self, message, error=False):
        self.service_note.setText(message)
        self.service_note.setToolTip(message)
        self.service_note.setStyleSheet("color:%s" %
                                        ("#b5431c" if error else "#426184"))

    def check_updates(self, auto=False):
        if auto:
            self.update_coordinator.automatic_check()
        else:
            self.update_coordinator.manual_check()

    def refresh_update_button(self, checking=False):
        phase = self.update_coordinator.phase
        release = self.update_coordinator.pending_release
        if checking:
            self.update_button.setEnabled(False)
            self.update_button.setText("正在检查…")
        elif phase in ("downloading", "installing"):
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
        self.refresh_update_button()
        self.note("发现管理端新版本 %s，请在提示中选择立即更新或明天再提醒。" %
                  release["version"])

    def on_update_message(self, title, message, error):
        if title.startswith("自动"):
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
        self.closing = True
        self.shutting_down = True
        self.update_coordinator.close()
        self.persist_settings()
        if self.tray:
            self.tray.hide()
        QApplication.instance().quit()

    def prompt_update(self):
        self.update_coordinator.show_prompt(reset_countdown=False)


def test_service_snapshot(profile, status_error=False):
    """Deterministic snapshot for headless UI tests."""
    if status_error:
        return {"state": "异常", "detail": "HTTP unavailable", "pid": 42,
                "ports": 0, "free": 0, "used": 0, "log": "service log"}
    return {"state": "运行中", "detail": "HTTP 管理接口正常", "pid": 41,
            "ports": 3, "free": 2, "used": 1, "log": "ready"}


def main():
    app = QApplication(sys.argv)
    apply_application_theme(app)
    app.setQuitOnLastWindowClosed(False)
    if "--self-test" in sys.argv:
        win = MainWindow(offline=True)
        try:
            win.show()
            app.processEvents()
            ready = (win.service_table.columnCount() == 10 and
                     win.service_toggle.text() == "全部开启" and
                     "管理员专用" in win.windowTitle() and
                     "outdated" in win.service_metrics and
                     hasattr(win, "select_all_button") and
                     hasattr(win, "accept_host_key") and
                     hasattr(win, "import_client_profiles") and
                     hasattr(win, "update_coordinator") and
                     win.update_button.text() == "检查更新")
            return 0 if ready else 1
        finally:
            win.closing = True
            win.hide()
            win.deleteLater()
            app.processEvents()
    ROOT.mkdir(parents=True, exist_ok=True)
    lock = QLockFile(str(ROOT / "admin.lock"))
    if not lock.tryLock(150):
        QMessageBox.information(
            None, "ADB Team 管理端",
            "当前用户已启动管理端，请从系统托盘打开，或先退出已有实例。")
        return 1
    if not require_admin_login():
        lock.unlock()
        return 1
    try:
        win = MainWindow()
    except Exception:
        lock.unlock()
        raise
    if "--background" not in sys.argv:
        win.show()
    try:
        return app.exec()
    finally:
        lock.unlock()


if __name__ == "__main__":
    sys.exit(main())
