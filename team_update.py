"""Signed-channel update checks and Windows in-place replacement."""
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

from PyQt6.QtCore import QObject, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QProgressBar, QPushButton, QVBoxLayout,
)


REPOSITORY = "Jacob0127/AdbTeam"
GITEE_REPOSITORY = "jacob0127/AdbTeam"
GITEE_ASSET_BASE = "https://gitee.com/%s/raw/release-assets" % GITEE_REPOSITORY
GITEE_MANIFEST_URL = GITEE_ASSET_BASE + "/update.json"
MANIFEST_URL = "https://github.com/%s/releases/latest/download/update.json" % REPOSITORY
LATEST_RELEASE_URL = "https://github.com/%s/releases/latest" % REPOSITORY
ASSET_NAMES = {
    "team": "AdbForwardTeam.exe",
    "admin": "AdbForwardAdmin.exe",
}
MAX_MANIFEST_SIZE = 256 * 1024
MAX_ASSET_SIZE = 300 * 1024 * 1024
HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")
LOG = logging.getLogger("adb-team.client.update")


class UpdateError(Exception):
    """An update could not be checked, downloaded, or installed."""


def version_tuple(value):
    text = str(value or "").strip().lower()
    if text.startswith("v"):
        text = text[1:]
    parts = text.split(".")
    if not 1 <= len(parts) <= 4 or any(not part.isdigit() for part in parts):
        raise ValueError("版本号格式错误")
    numbers = tuple(int(part) for part in parts)
    return numbers + (0,) * (4 - len(numbers))


def is_newer(remote, current):
    return version_tuple(remote) > version_tuple(current)


def _trusted_asset_url(value):
    parsed = urllib.parse.urlsplit(str(value or ""))
    if parsed.username or parsed.password or parsed.fragment:
        return False
    if parsed.scheme != "https":
        return False
    if (parsed.hostname == "github.com" and
            parsed.path.startswith("/%s/releases/download/" % REPOSITORY)):
        return True
    return (parsed.hostname == "gitee.com" and
            parsed.path.startswith("/%s/raw/release-assets/" % GITEE_REPOSITORY))


def normalize_manifest(data):
    if not isinstance(data, dict):
        raise UpdateError("更新清单格式错误")
    version = str(data.get("version") or "").strip()
    try:
        version_tuple(version)
    except ValueError:
        raise UpdateError("更新清单中的版本号无效")
    notes = str(data.get("notes") or "").strip()
    if len(notes) > 20000:
        notes = notes[:20000]
    raw_assets = data.get("assets")
    if not isinstance(raw_assets, dict):
        raise UpdateError("更新清单缺少程序文件")
    assets = {}
    for app, expected_name in ASSET_NAMES.items():
        item = raw_assets.get(expected_name)
        if not isinstance(item, dict):
            raise UpdateError("更新清单缺少 %s" % expected_name)
        digest = str(item.get("sha256") or "").strip().lower()
        if not HASH_PATTERN.fullmatch(digest):
            raise UpdateError("更新文件缺少有效的 SHA-256 校验值")
        try:
            size = int(item.get("size"))
        except (TypeError, ValueError):
            raise UpdateError("更新文件大小无效")
        if not 0 < size <= MAX_ASSET_SIZE:
            raise UpdateError("更新文件大小超出限制")
        raw_parts = item.get("parts")
        record = {"sha256": digest, "size": size}
        if raw_parts is not None:
            if not isinstance(raw_parts, list) or not raw_parts:
                raise UpdateError("更新文件分片无效")
            parts = []
            for part in raw_parts:
                if not isinstance(part, dict):
                    raise UpdateError("更新文件分片无效")
                url = str(part.get("url") or "").strip()
                if not _trusted_asset_url(url):
                    raise UpdateError("更新文件地址不是受信任的发布源")
                part_digest = str(part.get("sha256") or "").strip().lower()
                if not HASH_PATTERN.fullmatch(part_digest):
                    raise UpdateError("更新文件分片缺少有效的 SHA-256 校验值")
                try:
                    part_size = int(part.get("size"))
                except (TypeError, ValueError):
                    raise UpdateError("更新文件分片大小无效")
                if not 0 < part_size <= MAX_ASSET_SIZE:
                    raise UpdateError("更新文件分片大小超出限制")
                parts.append({"url": url, "sha256": part_digest, "size": part_size})
            record["parts"] = parts
            record["url"] = parts[0]["url"]
        else:
            url = str(item.get("url") or "").strip()
            if not _trusted_asset_url(url):
                raise UpdateError("更新文件地址不是受信任的发布源")
            record["url"] = url
        archive_member = str(item.get("archive_member") or "").strip()
        if archive_member:
            if archive_member != expected_name:
                raise UpdateError("更新压缩包中的文件名无效")
            archive_digest = str(item.get("archive_sha256") or "").strip().lower()
            if not HASH_PATTERN.fullmatch(archive_digest):
                raise UpdateError("更新压缩包缺少有效的 SHA-256 校验值")
            try:
                archive_size = int(item.get("archive_size"))
            except (TypeError, ValueError):
                raise UpdateError("更新压缩包大小无效")
            if not 0 < archive_size <= MAX_ASSET_SIZE:
                raise UpdateError("更新压缩包大小超出限制")
            record.update(archive_member=archive_member,
                          archive_sha256=archive_digest,
                          archive_size=archive_size)
        assets[expected_name] = record
    return {"version": version, "notes": notes or "包含稳定性与体验改进。",
            "assets": assets}


def fetch_manifest(opener=urllib.request.urlopen, url=MANIFEST_URL):
    LOG.info("请求更新清单 url=%s", url)
    request = urllib.request.Request(
        url, headers={"Accept": "application/json", "User-Agent": "AdbTeam-Updater"})
    try:
        with opener(request, timeout=20) as response:
            raw = response.read(MAX_MANIFEST_SIZE + 1)
    except Exception as exc:
        LOG.warning("更新清单请求失败 url=%s error=%s: %s",
                    url, type(exc).__name__, exc)
        raise UpdateError("无法连接更新服务器：%s" % exc)
    if len(raw) > MAX_MANIFEST_SIZE:
        raise UpdateError("更新清单异常过大")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError):
        LOG.warning("更新清单解析失败 url=%s bytes=%s", url, len(raw))
        raise UpdateError("更新服务器返回了无效清单")
    result = normalize_manifest(data)
    LOG.info("更新清单有效 url=%s version=%s assets=%s",
             url, result["version"], ",".join(sorted(result["assets"])))
    return result


def latest_tag(url=LATEST_RELEASE_URL, opener=urllib.request.urlopen):
    """Resolve the latest tag without relying on GitHub's stale latest/download alias."""
    LOG.info("解析 GitHub 最新标签 url=%s", url)
    request = urllib.request.Request(
        url, headers={"Accept": "text/html", "User-Agent": "AdbTeam-Updater"})
    try:
        with opener(request, timeout=20) as response:
            html = response.read(2 * 1024 * 1024).decode("utf-8", "replace")
    except Exception as exc:
        LOG.warning("解析最新标签失败 url=%s error=%s: %s",
                    url, type(exc).__name__, exc)
        raise UpdateError("无法解析最新发布版本：%s" % exc)
    # GitHub redirects /releases/latest to the tag page. The tag can appear
    # in either the visible path or the page's embedded JSON.
    match = re.search(
        r"(?:/|\")%s/releases/tag/(?P<tag>[A-Za-z0-9._-]+)" %
        re.escape(REPOSITORY), html)
    if not match:
        match = re.search(r"[\"']tagName[\"']\s*:\s*[\"'](?P<tag>[A-Za-z0-9._-]+)", html)
    if not match:
        raise UpdateError("无法识别的 GitHub 最新发布页")
    tag = match.group("tag")
    LOG.info("GitHub 最新标签 tag=%s", tag)
    return tag


def check_for_update(app, current_version, opener=urllib.request.urlopen):
    if app not in ASSET_NAMES:
        raise ValueError("unknown application")
    LOG.info("开始检查更新 app=%s current=%s primary=gitee", app, current_version)
    try:
        release = fetch_manifest(opener=opener, url=GITEE_MANIFEST_URL)
        newer = is_newer(release["version"], current_version)
        LOG.info("Gitee 更新检查完成 version=%s newer=%s", release["version"], newer)
        return release if newer else None
    except UpdateError as exc:
        LOG.warning("Gitee 更新源不可用，回退 GitHub：%s", exc)
    try:
        tag = latest_tag(opener=opener)
        url = "https://github.com/%s/releases/download/%s/update.json" % (
            REPOSITORY, urllib.parse.quote(tag, safe=""))
        release = fetch_manifest(opener=opener, url=url)
    except UpdateError as exc:
        LOG.warning("GitHub 标签检查失败，尝试 latest/download：%s", exc)
        # Keep working if GitHub changes the release page markup.
        release = fetch_manifest(opener=opener)
    newer = is_newer(release["version"], current_version)
    LOG.info("GitHub 更新检查完成 version=%s newer=%s", release["version"], newer)
    return release if newer else None


def download_update(app, release, opener=urllib.request.urlopen, progress=None):
    asset = release["assets"].get(ASSET_NAMES[app])
    if not asset:
        raise UpdateError("更新清单中没有对应的程序")
    LOG.info("开始下载更新 app=%s version=%s url=%s size=%s parts=%s archive=%s",
             app, release["version"], asset.get("url"), asset["size"],
             len(asset.get("parts") or []), bool(asset.get("archive_member")))
    folder = Path(tempfile.mkdtemp(prefix="adb-team-update-"))
    destination = folder / ASSET_NAMES[app]
    part = destination.with_suffix(destination.suffix + ".part")
    archive_path = part.with_suffix(part.suffix + ".zip")
    try:
        archive_member = asset.get("archive_member")
        if archive_member:
            digest = hashlib.sha256()
            received = 0
            parts = asset.get("parts") or [{
                "url": asset["url"], "sha256": asset["archive_sha256"],
                "size": asset["archive_size"]}]
            with archive_path.open("wb") as handle:
                for part_info in parts:
                    LOG.info("下载更新分片 url=%s expected_size=%s",
                             part_info["url"], part_info["size"])
                    request = urllib.request.Request(
                        part_info["url"], headers={"User-Agent": "AdbTeam-Updater"})
                    part_digest = hashlib.sha256()
                    part_received = 0
                    with opener(request, timeout=60) as response:
                        expected = int(response.headers.get("Content-Length") or 0)
                        if expected > MAX_ASSET_SIZE:
                            raise UpdateError("更新文件分片异常过大")
                        while True:
                            chunk = response.read(256 * 1024)
                            if not chunk:
                                break
                            part_received += len(chunk)
                            received += len(chunk)
                            if part_received > part_info["size"] or received > MAX_ASSET_SIZE:
                                raise UpdateError("更新文件分片异常过大")
                            handle.write(chunk)
                            digest.update(chunk)
                            part_digest.update(chunk)
                            if progress:
                                progress(min(99, int(received * 100 / asset["archive_size"])))
                    if part_received != part_info["size"]:
                        raise UpdateError("更新文件分片大小校验失败")
                    if part_digest.hexdigest() != part_info["sha256"]:
                        raise UpdateError("更新文件分片 SHA-256 校验失败")
                    LOG.info("更新分片校验通过 url=%s bytes=%s",
                             part_info["url"], part_received)
            if received != asset["archive_size"]:
                raise UpdateError("更新压缩包大小校验失败")
            if digest.hexdigest() != asset["archive_sha256"]:
                raise UpdateError("更新压缩包 SHA-256 校验失败")
            LOG.info("更新压缩包校验通过 bytes=%s sha256=%s",
                     received, asset["archive_sha256"])
            with zipfile.ZipFile(archive_path) as archive:
                member = archive.getinfo(archive_member)
                if member.file_size != asset["size"]:
                    raise UpdateError("更新程序大小校验失败")
                inner_digest = hashlib.sha256()
                inner_received = 0
                with archive.open(member) as source, part.open("wb") as handle:
                    while True:
                        chunk = source.read(256 * 1024)
                        if not chunk:
                            break
                        inner_received += len(chunk)
                        if inner_received > MAX_ASSET_SIZE:
                            raise UpdateError("更新文件异常过大")
                        handle.write(chunk)
                        inner_digest.update(chunk)
                if inner_received != asset["size"]:
                    raise UpdateError("更新程序大小校验失败")
                if inner_digest.hexdigest() != asset["sha256"]:
                    raise UpdateError("更新程序 SHA-256 校验失败")
            LOG.info("更新程序解压并校验通过 file=%s bytes=%s sha256=%s",
                     archive_member, inner_received, asset["sha256"])
        else:
            request = urllib.request.Request(
                asset["url"], headers={"User-Agent": "AdbTeam-Updater"})
            digest = hashlib.sha256()
            received = 0
            with opener(request, timeout=60) as response, part.open("wb") as handle:
                expected = int(response.headers.get("Content-Length") or 0)
                if expected > MAX_ASSET_SIZE:
                    raise UpdateError("更新文件异常过大")
                while True:
                    chunk = response.read(256 * 1024)
                    if not chunk:
                        break
                    received += len(chunk)
                    if received > MAX_ASSET_SIZE:
                        raise UpdateError("更新文件异常过大")
                    handle.write(chunk)
                    digest.update(chunk)
                    if progress:
                        progress(min(99, int(received * 100 / asset["size"])))
            if received != asset["size"]:
                raise UpdateError("更新文件大小校验失败")
            if digest.hexdigest() != asset["sha256"]:
                raise UpdateError("更新文件 SHA-256 校验失败")
            LOG.info("更新文件校验通过 file=%s bytes=%s sha256=%s",
                     ASSET_NAMES[app], received, asset["sha256"])
        os.replace(part, destination)
        LOG.info("更新文件准备完成 path=%s", destination)
        if progress:
            progress(100)
        return str(destination)
    except UpdateError:
        LOG.exception("下载或校验更新失败 app=%s version=%s", app, release["version"])
        raise
    except Exception as exc:
        LOG.exception("下载更新发生异常 app=%s version=%s", app, release["version"])
        raise UpdateError("下载更新失败：%s" % exc)
    finally:
        try:
            part.unlink(missing_ok=True)
            archive_path.unlink(missing_ok=True)
        except OSError:
            pass


UPDATE_SCRIPT = r'''param(
    [Parameter(Mandatory=$true)][string]$Target,
    [Parameter(Mandatory=$true)][string]$Source,
    [Parameter(Mandatory=$true)][int]$ProcessId,
    [string]$RunArguments = "",
    [string]$LogFile = ""
)
$ErrorActionPreference = "Stop"
if ($LogFile) { $log = $LogFile } else { $log = Join-Path $PSScriptRoot "update.log" }
$logDir = Split-Path $log -Parent
if ($logDir) { New-Item -ItemType Directory -Path $logDir -Force | Out-Null }
function Write-Log([string]$Message) {
    "$(Get-Date -Format o) $Message" | Add-Content -LiteralPath $log -Encoding UTF8
}
function Start-UpdatedApp {
    $launch = @{
        FilePath = $Target
        WorkingDirectory = (Split-Path $Target -Parent)
    }
    if ($RunArguments) { $launch.ArgumentList = $RunArguments }
    # The old one-file bootloader may export loader-specific variables. Do not
    # let the replacement inherit them; a fresh Explorer-like environment makes
    # the new bootloader extract and load its own Python runtime cleanly.
    $variables = [Environment]::GetEnvironmentVariables()
    foreach ($name in @($variables.Keys)) {
        if ($name -match '^(TCL_LIBRARY|TK_LIBRARY|PYTHONHOME|PYTHONPATH|_MEIPASS|_PYI_.*)$') {
            Remove-Item -LiteralPath "Env:$name" -ErrorAction SilentlyContinue
        }
    }
    Start-Process @launch
}
try {
    # One-file applications can keep the executable image open for a moment
    # after the Python process exits, so retry the rename until it is free.
    $process = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    if ($process) { Wait-Process -Id $ProcessId -Timeout 90 -ErrorAction SilentlyContinue }
    $backup = "$Target.old"
    $locked = $true
    for ($i = 0; $i -lt 120; $i++) {
        try {
            [IO.File]::Delete($backup)
            [IO.File]::Move($Target, $backup)
            $locked = $false
            break
        } catch {
            Start-Sleep -Milliseconds 500
        }
    }
    if ($locked) { throw "目标文件仍被占用" }
    Write-Log "Old executable moved to $backup"
    $installed = $false
    for ($i = 0; $i -lt 30; $i++) {
        try {
            Copy-Item -LiteralPath $Source -Destination $Target -Force
            $installed = $true
            break
        } catch {
            Start-Sleep -Milliseconds 500
        }
    }
    if (-not $installed) { throw "无法替换程序文件" }
    Write-Log "Updated $Target from $Source"
    Start-UpdatedApp
    Start-Sleep -Seconds 2
    Remove-Item -LiteralPath $backup -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $Source -Force -ErrorAction SilentlyContinue
} catch {
    Write-Log $_.Exception.ToString()
    if (-not (Test-Path -LiteralPath $Target) -and (Test-Path -LiteralPath $backup)) {
        Copy-Item -LiteralPath $backup -Destination $Target -Force -ErrorAction SilentlyContinue
    }
    if (Test-Path -LiteralPath $Target) {
        Start-UpdatedApp
    }
}
'''


def launch_installer(source, target=None, background=False):
    """Start a hidden helper that waits for this process, replaces it, and restarts."""
    if not getattr(sys, "frozen", False):
        raise UpdateError("开发模式不会替换 Python 文件，请在打包后的 EXE 中测试更新。")
    source = Path(source)
    target = Path(target or sys.executable)
    if not source.is_file():
        raise UpdateError("更新文件不存在")
    if not target.is_file():
        raise UpdateError("当前程序路径不存在")
    log_file = Path.home() / ".adb-team" / "logs" / (
        "admin-update.log" if "Admin" in target.name else "client-update.log")
    log_file.parent.mkdir(parents=True, exist_ok=True)
    workdir = Path(tempfile.gettempdir()) / "adb-team-updater"
    workdir.mkdir(parents=True, exist_ok=True)
    script = workdir / "install-update.ps1"
    script.write_text(UPDATE_SCRIPT, encoding="utf-8-sig")
    arguments = [
        "powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-WindowStyle", "Hidden", "-File", str(script), "-Target", str(target),
        "-Source", str(source), "-ProcessId", str(os.getpid()),
        "-RunArguments", "--background" if background else "",
        "-LogFile", str(log_file),
    ]
    try:
        LOG.info("启动更新替换程序 source=%s target=%s helper_log=%s background=%s",
                 source, target, log_file, background)
        process = subprocess.Popen(arguments, close_fds=True,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        LOG.info("更新替换程序已启动 pid=%s", process.pid)
    except Exception as exc:
        LOG.exception("无法启动更新替换程序 source=%s target=%s", source, target)
        raise UpdateError("无法启动更新程序：%s" % exc)


class UpdateSignals(QObject):
    available = pyqtSignal(dict)
    up_to_date = pyqtSignal(str)
    failed = pyqtSignal(str)
    progress = pyqtSignal(int)
    downloaded = pyqtSignal(str)


class UpdateChecker(QObject):
    def __init__(self, app, current_version, parent=None):
        super().__init__(parent)
        self.app = app
        self.current_version = current_version
        self.signals = UpdateSignals(self)
        self.busy = False
        self.downloading = False

    def check(self):
        if self.busy:
            return
        self.busy = True
        LOG.info("更新检查线程启动 app=%s current=%s", self.app, self.current_version)

        def run():
            try:
                release = check_for_update(self.app, self.current_version)
                if release:
                    LOG.info("发现新版本 app=%s version=%s", self.app, release["version"])
                    self.signals.available.emit(release)
                else:
                    LOG.info("当前已是最新版本 app=%s version=%s",
                             self.app, self.current_version)
                    self.signals.up_to_date.emit(self.current_version)
            except Exception as exc:
                LOG.exception("更新检查失败 app=%s current=%s", self.app, self.current_version)
                self.signals.failed.emit(str(exc))
            finally:
                self.busy = False

        threading.Thread(target=run, daemon=True).start()

    def download(self, release):
        if self.downloading:
            return
        self.downloading = True
        LOG.info("更新下载线程启动 app=%s version=%s", self.app, release.get("version"))

        def run():
            try:
                path = download_update(
                    self.app, release, progress=self.signals.progress.emit)
                self.signals.downloaded.emit(path)
            except Exception as exc:
                LOG.exception("更新下载线程失败 app=%s version=%s",
                              self.app, release.get("version"))
                self.signals.failed.emit(str(exc))
            finally:
                self.downloading = False

        threading.Thread(target=run, daemon=True).start()


class UpdateDialog(QDialog):
    """Download an update and return its verified local path when accepted."""
    def __init__(self, checker, release, parent=None):
        super().__init__(parent)
        self.checker = checker
        self.release = release
        self.downloaded_path = ""
        self.downloading = False
        self.setWindowTitle("发现新版本")
        self.resize(510, 350)
        self.setStyleSheet("""
            QDialog { background:#f4f7fb; color:#29364d; }
            QLabel { color:#29364d; background:transparent; }
            QLabel#title { font:700 22px 'Microsoft YaHei UI'; color:#1b3154; }
            QLabel#text { font:13px 'Microsoft YaHei UI'; color:#65758b; }
            QPushButton { font:13px 'Microsoft YaHei UI'; padding:8px 13px;
                          border:1px solid #d4deeb; border-radius:8px; background:white; }
            QPushButton#primary { color:white; font-weight:600;
                                  border-color:#2f6fde; background:#2f6fde; }
            QProgressBar { min-height:16px; border:0; border-radius:8px;
                           background:#e6edf6; text-align:center; }
            QProgressBar::chunk { border-radius:8px; background:#2f6fde; }
        """)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(26, 22, 26, 18)
        outer.setSpacing(12)
        title = QLabel("发现新版本 %s" % release["version"])
        title.setObjectName("title")
        outer.addWidget(title)
        notes = QLabel(release.get("notes") or "包含稳定性与体验改进。")
        notes.setObjectName("text")
        notes.setWordWrap(True)
        notes.setTextInteractionFlags(notes.textInteractionFlags())
        outer.addWidget(notes)
        self.status = QLabel("更新会先校验 SHA-256，再自动替换并重启程序。")
        self.status.setObjectName("text")
        self.status.setWordWrap(True)
        outer.addWidget(self.status)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.hide()
        outer.addWidget(self.progress)
        outer.addStretch()
        footer = QHBoxLayout()
        footer.addStretch()
        self.later = QPushButton("稍后")
        self.later.clicked.connect(self.reject)
        self.download = QPushButton("下载并更新")
        self.download.setObjectName("primary")
        self.download.clicked.connect(self.start_download)
        footer.addWidget(self.later)
        footer.addWidget(self.download)
        outer.addLayout(footer)
        checker.signals.progress.connect(self.show_progress)
        checker.signals.downloaded.connect(self.downloaded)
        checker.signals.failed.connect(self.failed)

    def reject(self):
        if not self.downloading:
            super().reject()

    def start_download(self):
        self.downloading = True
        self.download.setEnabled(False)
        self.later.setEnabled(False)
        self.status.setText("正在下载并校验更新…")
        self.progress.setValue(0)
        self.progress.show()
        self.checker.download(self.release)

    def show_progress(self, value):
        self.progress.setValue(int(value))

    def downloaded(self, path):
        self.downloaded_path = path
        self.downloading = False
        self.status.setText("校验完成，程序即将重启并完成更新。")
        QTimer.singleShot(100, self.accept)

    def failed(self, message):
        self.downloading = False
        self.download.setEnabled(True)
        self.later.setEnabled(True)
        self.progress.hide()
        self.status.setText(message)
