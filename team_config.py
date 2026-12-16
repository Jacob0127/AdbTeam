"""ADB Team 客户端配置、凭据和后台启动设置。"""
import base64
import ctypes
import getpass
import json
import platform
import sys
from pathlib import Path


ROOT = Path.home() / ".adb-team"
CONFIG = ROOT / "client.json"
DEFAULT_INTERVAL = 60
STARTUP_NAME = "ADB Team"


def current_username():
    try:
        value = getpass.getuser().strip()
    except Exception:
        value = ""
    return (value or platform.node().split(".")[0] or "unknown")[:64]


class DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32),
                ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def _blob(data):
    buffer = ctypes.create_string_buffer(data)
    return DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))), buffer


def protect_secret(value):
    if not value or platform.system() != "Windows":
        return ""
    source_blob, keep = _blob(value.encode("utf-8"))
    target = DataBlob()
    ok = ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(source_blob), None, None, None, None, 0, ctypes.byref(target))
    if not ok:
        return ""
    try:
        raw = ctypes.string_at(target.pbData, target.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(target.pbData)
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
        source_blob, keep = _blob(raw)
        target = DataBlob()
        ok = ctypes.windll.crypt32.CryptUnprotectData(
            ctypes.byref(source_blob), None, None, None, None, 0, ctypes.byref(target))
        if not ok:
            return ""
        try:
            data = ctypes.string_at(target.pbData, target.cbData)
        finally:
            ctypes.windll.kernel32.LocalFree(target.pbData)
        return data.decode("utf-8")
    except Exception:
        return ""


def default_profile():
    return {
        "name": "", "host": "", "ssh_user": "", "ssh_port": 22,
        "api_port": 8000, "key": "", "adb": "adb", "fingerprint": "",
        "save_credentials": False,
    }


def default_options():
    return {
        "start_with_windows": False,
        "auto_connect": False,
        "device_notifications": True,
        "stop_when_empty": False,
        "device_interval": DEFAULT_INTERVAL,
        "save_password": False,
        "close_action": "ask",
    }


def normalize_config(raw):
    if not isinstance(raw, dict):
        raw = {}
    if "servers" not in raw:
        profile = default_profile()
        for key in ("host", "ssh_user", "ssh_port", "api_port", "key", "adb"):
            if key in raw:
                profile[key] = raw[key]
        endpoint = "%s:%s" % (profile.get("host", ""), profile.get("ssh_port", 22))
        keys = raw.get("keys", {})
        profile["fingerprint"] = keys.get(endpoint, "")
        raw = {"servers": [profile], "active": 0, "keys": keys}
    raw.setdefault("servers", [])
    raw.setdefault("keys", {})
    raw.setdefault("options", {})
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
    return raw


def load_config(path=CONFIG):
    try:
        raw = json.loads(Path(path).read_text(encoding="utf8"))
    except (OSError, ValueError):
        raw = {}
    return normalize_config(raw)


def save_config(config, path=CONFIG):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(normalize_config(config), ensure_ascii=False, indent=2),
                    encoding="utf8")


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
