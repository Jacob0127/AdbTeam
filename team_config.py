"""ADB Team 客户端配置、凭据和后台启动设置。"""
import base64
import copy
import ctypes
import getpass
import json
import os
import platform
import sys
import tempfile
from pathlib import Path


ROOT = Path.home() / ".adb-team"
CONFIG = ROOT / "client.json"
DEFAULT_INTERVAL = 60
DEFAULT_UPDATE_COUNTDOWN = 60
MIN_UPDATE_COUNTDOWN = 15
MAX_UPDATE_COUNTDOWN = 300
STARTUP_NAME = "ADB Team"
DEFAULT_SERVICE_DIR = ""


def current_username():
    try:
        value = getpass.getuser().strip()
    except Exception:
        value = ""
    return (value or platform.node().split(".")[0] or "unknown")[:64]


class DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32),
                ("pbData", ctypes.c_void_p)]


def _blob(data):
    buffer = ctypes.create_string_buffer(data)
    return DataBlob(len(data), ctypes.cast(buffer, ctypes.c_void_p)), buffer


def _dpapi(protect, data):
    if platform.system() != "Windows":
        return None
    source_blob, keep = _blob(data)
    target = DataBlob()
    fn = ctypes.windll.crypt32.CryptProtectData if protect else ctypes.windll.crypt32.CryptUnprotectData
    fn.argtypes = [
        ctypes.POINTER(DataBlob), ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
        ctypes.POINTER(DataBlob),
    ]
    fn.restype = ctypes.c_bool
    if not fn(ctypes.byref(source_blob), None, None, None, None, 0,
              ctypes.byref(target)):
        return None
    try:
        return ctypes.string_at(target.pbData, target.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(target.pbData))


def protect_secret(value):
    if not value or platform.system() != "Windows":
        return ""
    raw = _dpapi(True, value.encode("utf-8"))
    if raw is None:
        return ""
    return "dpapi:" + base64.b64encode(raw).decode("ascii")


def unprotect_secret(value):
    if not value:
        return ""
    if not value.startswith("dpapi:"):
        return value
    if platform.system() != "Windows":
        return ""
    try:
        raw = base64.b64decode(value[6:])
        data = _dpapi(False, raw)
        if data is None:
            return ""
        return data.decode("utf-8")
    except Exception:
        return ""


def default_profile():
    return {
        "name": "", "host": "", "ssh_user": "", "ssh_port": 22,
        "api_port": 8000, "service_dir": DEFAULT_SERVICE_DIR,
        "key": "", "adb": "adb", "fingerprint": "",
        "save_credentials": False,
    }


def default_options():
    return {
        "start_with_windows": False,
        "auto_connect": False,
        "device_notifications": True,
        "stop_when_empty": False,
        "multi_server": False,
        "device_interval": DEFAULT_INTERVAL,
        "save_password": False,
        "close_action": "ask",
        "update_countdown_seconds": DEFAULT_UPDATE_COUNTDOWN,
    }


def admin_options(raw=None):
    """Persistent close behavior and service-package source settings."""
    values = dict(raw or {}) if isinstance(raw, dict) else {}
    source = values.get("server_update_source")
    if source not in ("auto", "local", "gitee", "github", "url"):
        source = "auto"
    url = str(values.get("server_update_url") or "").strip()
    if len(url) > 2048 or any(not ch.isprintable() for ch in url):
        url = ""
    digest = str(values.get("server_update_sha256") or "").strip().lower()
    if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
        digest = ""
    version = str(values.get("server_update_version") or "").strip().lstrip("vV")
    if not version or len(version) > 32 or any(ch not in "0123456789." for ch in version):
        version = ""
    return {
        "close_action": values.get("close_action") if values.get("close_action") in
                        ("ask", "background", "exit") else "ask",
        "server_update_source": source,
        "server_update_url": url,
        "server_update_sha256": digest,
        "server_update_version": version,
        "update_countdown_seconds": normalize_update_countdown(
            values.get("update_countdown_seconds")),
    }


def admin_settings(raw=None):
    return {"options": admin_options((raw or {}).get("options") if isinstance(raw, dict) else None)}


def normalize_admin_settings(raw):
    return admin_settings(raw)


VALID_HOST_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-_:[]")


def validate_profile(profile, require_credentials=False):
    """Validate and normalize one server profile without changing its meaning."""
    if not isinstance(profile, dict):
        raise ValueError("服务器配置格式错误")
    result = default_profile()
    result.update(profile)
    host = str(result.get("host") or "").strip()
    if not host:
        raise ValueError("服务器 IP 或主机名不能为空")
    if len(host) > 253:
        raise ValueError("服务器 IP 或主机名不能超过 253 个字符")
    if any(ch not in VALID_HOST_CHARS for ch in host):
        raise ValueError("服务器 IP 或主机名只能包含字母、数字、点、横线、下划线、冒号和方括号")
    if host.count("[") != host.count("]"):
        raise ValueError("服务器地址的 IPv6 方括号不匹配")
    result["host"] = host
    name = str(result.get("name") or "").strip()
    if len(name) > 64:
        raise ValueError("配置名称不能超过 64 个字符")
    if any(not ch.isprintable() for ch in name):
        raise ValueError("配置名称不能包含控制字符")
    result["name"] = name or host
    user = str(result.get("ssh_user") or "").strip()
    if not user:
        raise ValueError("SSH 用户名不能为空")
    if len(user) > 64:
        raise ValueError("SSH 用户名不能超过 64 个字符")
    if any(ch.isspace() or not ch.isprintable() or ch in "/\\@:" for ch in user):
        raise ValueError("SSH 用户名不能包含空格、斜杠、@ 或冒号")
    result["ssh_user"] = user
    for key in ("ssh_port", "api_port"):
        try:
            value = int(result.get(key))
        except (TypeError, ValueError):
            raise ValueError("%s 必须是整数" % key)
        if not 1 <= value <= 65535:
            raise ValueError("%s 必须在 1 到 65535 之间" % key)
        result[key] = value
    if result["ssh_port"] == 5037 or result["api_port"] == 5037:
        raise ValueError("客户端端口不能使用系统 ADB 常用的 5037")
    password = str(result.get("password") or "")
    if require_credentials and not password and not result.get("key"):
        raise ValueError("密码和 SSH 私钥路径至少填写一个")
    for label, value, limit in (("SSH 密码", password, 256),):
        if value and len(value) > limit:
            raise ValueError("%s不能超过 %s 个字符" % (label, limit))
        if value and any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise ValueError("%s不能包含空格或控制字符" % label)
    result["password"] = password
    result.pop("token", None)
    for key, label, limit in (("service_dir", "服务目录", 1024),
                              ("key", "SSH 私钥路径", 1024),
                              ("adb", "ADB 路径", 1024)):
        value = str(result.get(key) or "").strip()
        if len(value) > limit:
            raise ValueError("%s不能超过 %s 个字符" % (label, limit))
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise ValueError("%s不能包含控制字符" % label)
        result[key] = value or ("adb" if key == "adb" else "")
    return result


def validate_interval(value, minimum=5, maximum=86400):
    try:
        value = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError("检查间隔必须是整数")
    if not minimum <= value <= maximum:
        raise ValueError("检查间隔必须在 %s 到 %s 秒之间" % (minimum, maximum))
    return value


def normalize_update_countdown(value):
    """Clamp configured update countdowns to the documented 15–300 second range."""
    if isinstance(value, bool):
        return DEFAULT_UPDATE_COUNTDOWN
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return DEFAULT_UPDATE_COUNTDOWN
    return min(MAX_UPDATE_COUNTDOWN, max(MIN_UPDATE_COUNTDOWN, seconds))


def validate_update_countdown(value):
    if isinstance(value, bool):
        raise ValueError("自动更新倒计时必须是整数")
    text = str(value).strip()
    if not text.isdigit():
        raise ValueError("自动更新倒计时必须是整数")
    seconds = int(text)
    if not MIN_UPDATE_COUNTDOWN <= seconds <= MAX_UPDATE_COUNTDOWN:
        raise ValueError("自动更新倒计时必须在 %s 到 %s 秒之间" %
                         (MIN_UPDATE_COUNTDOWN, MAX_UPDATE_COUNTDOWN))
    return seconds


def normalize_config(raw):
    if not isinstance(raw, dict):
        raw = {}
    if "servers" not in raw:
        profile = default_profile()
        for key in ("host", "ssh_user", "ssh_port", "api_port", "service_dir",
                    "key", "adb"):
            if key in raw:
                profile[key] = raw[key]
        endpoint = "%s:%s" % (profile.get("host", ""), profile.get("ssh_port", 22))
        keys = raw.get("keys", {})
        profile["fingerprint"] = keys.get(endpoint, "")
        options = raw.get("options", {})
        raw = {"servers": [profile], "active": 0, "keys": keys,
               "options": options}
    raw.setdefault("servers", [])
    raw.setdefault("keys", {})
    raw.setdefault("options", {})
    for profile in raw["servers"]:
        if isinstance(profile, dict):
            profile.pop("token", None)
    try:
        raw["active"] = int(raw.get("active", 0))
    except (TypeError, ValueError):
        raw["active"] = 0
    if not raw["servers"]:
        raw["active"] = -1
    elif not 0 <= raw["active"] < len(raw["servers"]):
        raw["active"] = 0
    for key, value in default_options().items():
        raw["options"].setdefault(key, value)
    try:
        raw["options"]["device_interval"] = max(5, int(raw["options"]["device_interval"]))
    except (TypeError, ValueError):
        raw["options"]["device_interval"] = DEFAULT_INTERVAL
    raw["options"]["update_countdown_seconds"] = normalize_update_countdown(
        raw["options"].get("update_countdown_seconds"))
    return raw


def load_config(path=CONFIG):
    try:
        raw = json.loads(Path(path).read_text(encoding="utf8"))
    except (OSError, ValueError):
        raw = {}
    return normalize_config(raw)


def save_config(config, path=CONFIG):
    path = Path(path)
    staged = copy.deepcopy(config)
    for profile in staged.get("servers", []):
        if isinstance(profile, dict) and not profile.get("save_credentials", False):
            profile.pop("password", None)
    payload = json.dumps(normalize_config(staged), ensure_ascii=False, indent=2)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = None
    temporary = None
    try:
        descriptor, temporary = tempfile.mkstemp(
            prefix=".%s." % path.name, suffix=".tmp", dir=str(path.parent))
        with os.fdopen(descriptor, "w", encoding="utf8") as handle:
            descriptor = None
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
    except Exception:
        if descriptor is not None:
            os.close(descriptor)
        if temporary is not None:
            try:
                Path(temporary).unlink()
            except FileNotFoundError:
                pass
        raise


def startup_command():
    if getattr(sys, "frozen", False):
        return '"%s" --background' % sys.executable
    return '"%s" "%s" --background' % (
        sys.executable, Path(sys.argv[0]).resolve())


def set_startup(enabled):
    if platform.system() != "Windows":
        return True
    try:
        import winreg
        path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        key = winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, path, 0,
                                 winreg.KEY_SET_VALUE)
        try:
            if enabled:
                winreg.SetValueEx(key, STARTUP_NAME, 0, winreg.REG_SZ,
                                  startup_command())
            else:
                try:
                    winreg.DeleteValue(key, STARTUP_NAME)
                except FileNotFoundError:
                    pass
        finally:
            winreg.CloseKey(key)
        return True
    except Exception:
        return False
