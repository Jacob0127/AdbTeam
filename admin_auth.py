"""Local login gate for the ADB Team administrator console."""
import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton,
    QVBoxLayout,
)

from theme import apply_application_theme
from team_config import protect_secret, unprotect_secret


ROOT = Path.home() / ".adb-team"
AUTH_FILE = ROOT / "admin-auth.json"
LOGIN_FILE = ROOT / "admin-login.json"
ITERATIONS = 600_000
MAX_FAILURES = 5
LOCK_SECONDS = 300
PASSWORD_MIN = 10
PASSWORD_MAX = 256
USERNAME_MAX = 64


class AuthError(Exception):
    pass


def load_login(path=LOGIN_FILE):
    """Read saved administrator login preferences for this Windows user."""
    result = {"remember": False, "auto_login": False,
              "username": "", "password": ""}
    path = Path(path)
    if not path.exists():
        return result
    try:
        raw = json.loads(path.read_text(encoding="utf8"))
        if isinstance(raw, dict):
            result.update(raw)
    except (OSError, ValueError, TypeError):
        return result
    result["remember"] = bool(result.get("remember"))
    result["auto_login"] = bool(result.get("auto_login")) and result["remember"]
    result["username"] = str(result.get("username") or "")[:USERNAME_MAX]
    saved_password = result.get("password") or ""
    result["password"] = unprotect_secret(saved_password) if result["remember"] else ""
    return result


def save_login(username, password, remember, auto_login, path=LOGIN_FILE):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    protected = ""
    if remember and password:
        protected = protect_secret(password)
        if not protected:
            raise OSError("无法使用 Windows 凭据保护保存密码")
    data = {
        "version": 1,
        "remember": bool(remember),
        "auto_login": bool(remember and auto_login),
        "username": str(username or "").strip()[:USERNAME_MAX],
        "password": protected,
    }
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                         encoding="utf8")
    try:
        os.chmod(temporary, 0o600)
    except OSError:
        pass
    os.replace(temporary, path)


def _validate_username(value):
    value = str(value or "").strip()
    if not value:
        raise AuthError("管理员用户名不能为空")
    if len(value) > USERNAME_MAX:
        raise AuthError("管理员用户名不能超过 %s 个字符" % USERNAME_MAX)
    if any(not ch.isprintable() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise AuthError("管理员用户名不能包含控制字符")
    return value


def _validate_password(value):
    value = str(value or "")
    if len(value) < PASSWORD_MIN:
        raise AuthError("管理员密码至少需要 %s 个字符" % PASSWORD_MIN)
    if len(value) > PASSWORD_MAX:
        raise AuthError("管理员密码不能超过 %s 个字符" % PASSWORD_MAX)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise AuthError("管理员密码不能包含控制字符")
    return value


def _password_hash(password, salt, iterations):
    return hashlib.pbkdf2_hmac(
        "sha256", str(password).encode("utf8"), salt, int(iterations))


def _encode(value):
    return base64.b64encode(value).decode("ascii")


def _decode(value):
    return base64.b64decode(str(value), validate=True)


def load_auth(path=AUTH_FILE):
    path = Path(path)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf8"))
        username = _validate_username(data["username"])
        salt = _decode(data["salt"])
        digest = _decode(data["hash"])
        iterations = int(data["iterations"])
        if len(salt) < 16 or len(digest) != 32:
            raise AuthError("管理员登录凭据文件损坏")
        if not 100_000 <= iterations <= 2_000_000:
            raise AuthError("管理员登录凭据参数异常")
        failed = max(0, int(data.get("failed_attempts", 0)))
        locked_until = max(0.0, float(data.get("locked_until", 0)))
        return {
            "username": username,
            "salt": salt,
            "hash": digest,
            "iterations": iterations,
            "failed_attempts": failed,
            "locked_until": locked_until,
        }
    except AuthError:
        raise
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise AuthError("无法读取管理员登录凭据：%s" % exc)


def save_auth(record, path=AUTH_FILE):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    data = {
        "version": 1,
        "username": record["username"],
        "salt": _encode(record["salt"]),
        "hash": _encode(record["hash"]),
        "iterations": int(record["iterations"]),
        "failed_attempts": int(record.get("failed_attempts", 0)),
        "locked_until": float(record.get("locked_until", 0)),
    }
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf8")
    try:
        os.chmod(temporary, 0o600)
    except OSError:
        pass
    os.replace(temporary, path)


def create_admin(username, password, confirmation, path=AUTH_FILE):
    if Path(path).exists():
        raise AuthError("管理员账号已经存在")
    username = _validate_username(username)
    password = _validate_password(password)
    if password != confirmation:
        raise AuthError("两次输入的管理员密码不一致")
    salt = secrets.token_bytes(32)
    record = {
        "username": username,
        "salt": salt,
        "hash": _password_hash(password, salt, ITERATIONS),
        "iterations": ITERATIONS,
        "failed_attempts": 0,
        "locked_until": 0,
    }
    save_auth(record, path)
    return record


def verify_admin(username, password, path=AUTH_FILE):
    record = load_auth(path)
    if record is None:
        raise AuthError("尚未设置管理员账号")
    now = time.time()
    if record["locked_until"] > now:
        raise AuthError(
            "登录失败次数过多，请等待 %s 秒后再试"
            % max(1, int(record["locked_until"] - now + .999)))
    if record["locked_until"]:
        record["locked_until"] = 0
        record["failed_attempts"] = 0
    username_ok = hmac.compare_digest(
        str(username or "").encode("utf8"),
        record["username"].encode("utf8"))
    candidate = _password_hash(
        password, record["salt"], record["iterations"])
    password_ok = hmac.compare_digest(candidate, record["hash"])
    if username_ok and password_ok:
        record["failed_attempts"] = 0
        record["locked_until"] = 0
        save_auth(record, path)
        return True
    record["failed_attempts"] += 1
    remaining = MAX_FAILURES - record["failed_attempts"]
    if remaining <= 0:
        record["failed_attempts"] = 0
        record["locked_until"] = now + LOCK_SECONDS
        save_auth(record, path)
        raise AuthError(
            "登录失败次数过多，已锁定 %s 分钟"
            % (LOCK_SECONDS // 60))
    save_auth(record, path)
    raise AuthError("用户名或密码错误，还可尝试 %s 次" % remaining)


STYLE = """
QDialog {background:#edf2f8;}
QWidget {font:13px 'Microsoft YaHei UI';color:#243449;}
QFrame#card {background:#ffffff;border:1px solid #dfe7f1;border-radius:16px;}
QLabel#title {font-size:24px;font-weight:700;color:#12233b;}
QLabel#subtitle {font-size:12px;color:#5f7189;}
QLabel#error {font-size:12px;color:#b42318;}
QLabel#field {font-size:12px;font-weight:600;color:#4a5f7a;}
QLineEdit {border:1px solid #d5dfec;background:#f8fafd;padding:10px 11px;
           color:#243449;border-radius:9px;selection-background-color:#2563eb;selection-color:#ffffff;}
QLineEdit:focus {border-color:#4c84e8;background:#ffffff;}
QLineEdit:disabled {background:#eef2f7;color:#53657e;}
QCheckBox {color:#3d526e;spacing:7px;}
QPushButton {background:#ffffff;border:1px solid #d7e1ee;border-radius:9px;
             padding:9px 15px;color:#33465f;font-weight:600;}
QPushButton:hover {background:#f5f9ff;border-color:#aac5ee;color:#1f5fd1;}
QPushButton#primary {background:#2563eb;border-color:#2563eb;
                     color:#ffffff;font-weight:700;}
QPushButton#primary:hover {background:#1d4ed8;border-color:#1d4ed8;}
QPushButton#quiet {background:#f5f8fc;color:#64748b;border-color:#e2e9f2;}
QPushButton#quiet:hover {background:#eaf2fb;color:#3d526e;}
QPushButton:disabled {background:#eef2f7;color:#53657e;border-color:#cbd5e1;}
"""


def _label(text, kind):
    result = QLabel(text)
    result.setObjectName(kind)
    result.setTextFormat(Qt.TextFormat.PlainText)
    return result


class SetupDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        apply_application_theme(QApplication.instance())
        self.setWindowTitle("初始化管理员控制台")
        self.setFixedSize(500, 440)
        self.setStyleSheet(STYLE)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(30, 26, 30, 24)
        outer.setSpacing(12)
        outer.addWidget(_label("初始化管理员账号", "title"))
        hint = _label(
            "首次使用需要设置本机管理员用户名和密码。"
            "该账号只保护管理员控制台，不代替服务器 SSH 权限。",
            "subtitle")
        hint.setWordWrap(True)
        outer.addWidget(hint)
        card = QFrame()
        card.setObjectName("card")
        form = QVBoxLayout(card)
        form.setContentsMargins(20, 18, 20, 18)
        form.setSpacing(9)
        self.username = self._field(form, "管理员用户名")
        self.password = self._field(form, "管理员密码（至少 10 位）", True)
        self.confirmation = self._field(form, "再次输入管理员密码", True)
        outer.addWidget(card)
        self.error = _label("", "error")
        self.error.setWordWrap(True)
        outer.addWidget(self.error)
        outer.addStretch()
        footer = QHBoxLayout()
        footer.addStretch()
        cancel = QPushButton("退出")
        cancel.setObjectName("quiet")
        cancel.clicked.connect(self.reject)
        submit = QPushButton("创建并进入")
        submit.setObjectName("primary")
        submit.clicked.connect(self.submit)
        footer.addWidget(cancel)
        footer.addWidget(submit)
        outer.addLayout(footer)
        self.confirmation.returnPressed.connect(self.submit)

    def _field(self, layout, title, secret=False):
        layout.addWidget(_label(title, "field"))
        field = QLineEdit()
        field.setMaxLength(PASSWORD_MAX if secret else USERNAME_MAX)
        if secret:
            field.setEchoMode(QLineEdit.EchoMode.Password)
        layout.addWidget(field)
        return field

    def submit(self):
        try:
            create_admin(
                self.username.text(),
                self.password.text(),
                self.confirmation.text())
        except (AuthError, OSError) as exc:
            self.error.setText(str(exc))
            return
        self.accept()


class LoginDialog(QDialog):
    def __init__(self, account_name, parent=None):
        super().__init__(parent)
        apply_application_theme(QApplication.instance())
        self.setWindowTitle("ADB Team 管理员登录")
        self.setFixedSize(480, 440)
        self.setStyleSheet(STYLE)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(30, 28, 30, 24)
        outer.setSpacing(12)
        outer.addWidget(_label("管理员控制台", "title"))
        outer.addWidget(_label("请输入管理员用户名和密码。", "subtitle"))
        card = QFrame()
        card.setObjectName("card")
        form = QVBoxLayout(card)
        form.setContentsMargins(20, 18, 20, 18)
        form.setSpacing(8)
        form.addWidget(_label("管理员用户名", "field"))
        self.username = QLineEdit()
        self.username.setMaxLength(USERNAME_MAX)
        self.username.setText(account_name or "")
        form.addWidget(self.username)
        form.addWidget(_label("管理员密码", "field"))
        self.password = QLineEdit()
        self.password.setMaxLength(PASSWORD_MAX)
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        form.addWidget(self.password)
        self.remember = QCheckBox("记住用户名和密码（仅保存在本机）")
        form.addWidget(self.remember)
        self.auto_login = QCheckBox("以后启动时自动登录")
        self.auto_login.setEnabled(False)
        self.auto_login.setToolTip("启用自动登录前，需要先记住用户名和密码")
        form.addWidget(self.auto_login)
        self.remember.toggled.connect(self.toggle_auto_login)
        outer.addWidget(card)
        self.error = _label("", "error")
        self.error.setWordWrap(True)
        outer.addWidget(self.error)
        outer.addStretch()
        footer = QHBoxLayout()
        footer.addStretch()
        cancel = QPushButton("退出")
        cancel.setObjectName("quiet")
        cancel.clicked.connect(self.reject)
        login = QPushButton("登录")
        login.setObjectName("primary")
        login.clicked.connect(self.submit)
        login.setDefault(True)
        footer.addWidget(cancel)
        footer.addWidget(login)
        outer.addLayout(footer)
        self.username.setFocus(Qt.FocusReason.ActiveWindowFocusReason)
        self.password.returnPressed.connect(self.submit)

    def toggle_auto_login(self, checked):
        self.auto_login.setEnabled(bool(checked))
        if not checked:
            self.auto_login.setChecked(False)

    def submit(self):
        try:
            verify_admin(self.username.text(), self.password.text())
        except (AuthError, OSError) as exc:
            self.error.setText(str(exc))
            self.password.clear()
            self.password.setFocus(Qt.FocusReason.OtherFocusReason)
            return
        try:
            save_login(
                self.username.text(), self.password.text(),
                self.remember.isChecked(), self.auto_login.isChecked())
        except OSError as exc:
            QMessageBox.warning(
                self, "无法记住登录信息",
                "登录已通过，但无法安全保存密码：%s\n本次仍可继续使用。" % exc)
        self.password.clear()
        self.accept()


def require_admin_login():
    """Return True only after local administrator authentication succeeds."""
    try:
        record = load_auth()
    except AuthError as exc:
        QMessageBox.critical(None, "管理员登录不可用", str(exc))
        return False
    if record is None:
        dialog = SetupDialog()
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return False
        QMessageBox.information(
            None,
            "管理员账号已创建",
            "管理员账号只保存在这台电脑。请妥善保管密码。")
        return True
    saved = load_login()
    if saved["auto_login"] and saved["password"]:
        try:
            if verify_admin(saved["username"], saved["password"]):
                return True
        except (AuthError, OSError):
            # Do not repeat an invalid cached password on every launch and
            # accidentally exhaust the five-attempt lockout.
            try:
                save_login(saved["username"], saved["password"],
                           saved["remember"], False)
            except OSError:
                pass
    dialog = LoginDialog(saved["username"] or record["username"])
    dialog.username.setText(saved["username"] or record["username"])
    dialog.password.setText(saved["password"])
    dialog.remember.setChecked(saved["remember"])
    dialog.auto_login.setChecked(saved["auto_login"])
    if dialog.password.text():
        dialog.password.setFocus(Qt.FocusReason.OtherFocusReason)
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return False
    # Refresh the preference after the modal dialog returns so cleanup cannot
    # clear the freshly saved values.
    return True
