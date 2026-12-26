"""Resolve, download, and verify a server package from public release sources.

The administrator downloads the package itself; the Linux service does not need
access to Gitee or GitHub.  :mod:`team_link` still performs the authenticated
upload, locked replacement, backup, restart, and rollback.
"""
import argparse
import base64
import binascii
import dataclasses
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path


REPOSITORY = "Jacob0127/AdbTeam"
GITEE_REPOSITORY = "jacob0127/AdbTeam"
GITEE_ASSET_BASE = "https://gitee.com/%s/raw/release-assets" % GITEE_REPOSITORY
GITEE_MANIFEST_URL = GITEE_ASSET_BASE + "/update.json"
GITEE_SERVER_URL = GITEE_ASSET_BASE + "/adb-team-server.zip"
GITEE_CONTENTS_URL = ("https://gitee.com/api/v5/repos/%s/contents/"
                      "adb-team-server.zip?ref=release-assets" % GITEE_REPOSITORY)
GITHUB_MANIFEST_URL = ("https://github.com/%s/releases/latest/download/update.json"
                       % REPOSITORY)
GITHUB_LATEST_RELEASE_URL = ("https://api.github.com/repos/%s/releases/latest"
                             % REPOSITORY)
SERVER_PACKAGE_NAME = "adb-team-server.zip"
MAX_DOWNLOAD_SIZE = 20 * 1024 * 1024
MAX_MANIFEST_SIZE = 256 * 1024
MAX_GITHUB_API_SIZE = 512 * 1024
MAX_API_RESPONSE_SIZE = (((MAX_DOWNLOAD_SIZE + 2) // 3) * 4
                         + MAX_MANIFEST_SIZE)
METADATA_TIMEOUT = 20.0
DOWNLOAD_TIMEOUT = 60.0
STATUS_METADATA_TIMEOUT = 8.0
STATUS_DOWNLOAD_TIMEOUT = 15.0
DEFAULT_STATUS_CACHE_TTL = 300.0
READ_CHUNK_SIZE = 256 * 1024
HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")
VERSION_PATTERN = re.compile(r"^[0-9]+(?:\.[0-9]+){0,3}$")

LOG = logging.getLogger("adb-team.server.update")
SOURCE_LABELS = {
    "gitee": "Gitee release-assets",
    "github": "GitHub Release",
    "direct": "Gitee/GitHub 指定地址",
    "local": "本地离线包（显式 local）",
}

# v1.1.35 was published before update.json recorded server_package. Keep its
# observed public release digests so GitHub API rate limits or a Gitee API
# outage cannot weaken verification. Newer manifests must carry this record.
LEGACY_SERVER_PACKAGES = {
    ("gitee", "1.1.35"): ("29fb640cd4ddb9dbabb88019e08431ccac56f60ccaf9cee847c1e0a6a37a5dfb", 20785),
    ("github", "1.1.35"): ("50594acebf477e8ec7cfa715fe226a7bb429e25b13df655bc83f9c6a6dda8fda", 20503),
}


class ServerUpdateError(Exception):
    """A server package could not be resolved, downloaded, or safely verified."""


@dataclasses.dataclass(frozen=True)
class ServerRelease:
    version: str
    source: str
    url: str
    sha256: str
    size: int | None = None
    metadata_url: str = ""


@dataclasses.dataclass(frozen=True)
class SourceCheck:
    """One public release source's verified server package, or its failure."""
    source: str
    release: ServerRelease | None = None
    error: str = ""

    @property
    def available(self):
        return self.release is not None


@dataclasses.dataclass(frozen=True)
class RemoteServerStatus:
    """Read-only result of checking both public server release sources."""
    release: ServerRelease | None
    sources: tuple[SourceCheck, ...]
    checked_at: float = 0.0

    @property
    def available(self):
        return self.release is not None

    @property
    def version(self):
        return self.release.version if self.release is not None else ""

    @property
    def source(self):
        return self.release.source if self.release is not None else ""

    @property
    def error(self):
        return "；".join("%s：%s" % (SOURCE_LABELS.get(check.source, check.source),
                                     check.error)
                          for check in self.sources if check.error)


@dataclasses.dataclass(frozen=True)
class VerifiedPackageSummary:
    """Immutable result of a completed package RELEASE verification."""
    version: str
    sha256: str
    size: int


class VerifiedPackageCache:
    """Remember only verified public release summaries, never package bytes or URLs.

    Metadata is resolved and checked on every status pass. A source, version,
    size, or SHA-256 change misses the cache and downloads the new candidate.
    Explicit forced verification bypasses lookup so every byte is checked again.
    """

    def __init__(self, max_entries=32):
        if not 1 <= int(max_entries) <= 1024:
            raise ValueError("package summary cache size is invalid")
        self.max_entries = int(max_entries)
        self._entries = OrderedDict()
        self._lock = threading.RLock()

    @staticmethod
    def key(release):
        if not isinstance(release, ServerRelease):
            raise TypeError("cache key requires a ServerRelease")
        return (release.source, release.version, int(release.size or 0),
                _normalize_hash(release.sha256))

    def lookup(self, release):
        key = self.key(release)
        with self._lock:
            summary = self._entries.get(key)
            if summary is not None:
                self._entries.move_to_end(key)
            return summary

    def store(self, release):
        key = self.key(release)
        summary = VerifiedPackageSummary(key[1], key[3], key[2])
        with self._lock:
            self._entries[key] = summary
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)
        return summary

    def clear(self):
        with self._lock:
            self._entries.clear()

    def __len__(self):
        with self._lock:
            return len(self._entries)


def normalize_version(value):
    text = str(value or "").strip()
    if text[:1].lower() == "v":
        text = text[1:]
    if not VERSION_PATTERN.fullmatch(text):
        raise ServerUpdateError("更新源版本号无效")
    return text


def _version_key(value):
    """Return a numeric key so 1.1.10 sorts after 1.1.9."""
    parts = [int(part) for part in normalize_version(value).split(".")]
    return tuple(parts + [0] * (4 - len(parts)))


def compare_versions(left, right):
    """Numeric comparison matching release selection; None means invalid input."""
    try:
        left_key = _version_key(left)
        right_key = _version_key(right)
    except ServerUpdateError:
        return None
    return (left_key > right_key) - (left_key < right_key)


def _select_latest_release(gitee=None, github=None):
    """Pick the higher verified version; ties deterministically prefer Gitee."""
    if gitee is None and github is None:
        return None, ""
    if gitee is None:
        return github, "only_github"
    if github is None:
        return gitee, "only_gitee"
    if _version_key(github.version) > _version_key(gitee.version):
        return github, "higher_github"
    return gitee, "higher_or_tie_gitee"


def select_latest_server_release(gitee=None, github=None):
    """Public seam for deterministic selection of already-verified releases."""
    return _select_latest_release(gitee, github)[0]


def verify_release_version(actual_version, expected_version=""):
    """Normalize a package RELEASE value and enforce an optional expected version."""
    actual_text = str(actual_version or "").strip()
    if not actual_text:
        raise ServerUpdateError("服务端包未声明 RELEASE 版本")
    try:
        actual = normalize_version(actual_text)
    except ServerUpdateError:
        raise ServerUpdateError("服务端包 RELEASE 版本号无效")
    if str(expected_version or "").strip():
        expected = normalize_version(expected_version)
        if actual != expected:
            raise ServerUpdateError(
                "服务端包版本 %s 与期望版本 %s 不一致" % (actual, expected))
    return actual


def locate_local_server_package(search_dir=None):
    """Locate an explicitly requested offline server package."""
    root = Path(search_dir or Path.cwd()).expanduser().resolve()
    candidates = [
        root / SERVER_PACKAGE_NAME,
        Path(sys.executable).resolve().parent / SERVER_PACKAGE_NAME,
        Path(__file__).resolve().parent / "dist" / SERVER_PACKAGE_NAME,
        root / "dist" / SERVER_PACKAGE_NAME,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def prepare_local_server_package(path=None, expected_version=""):
    """Validate an offline package only when the caller explicitly selected local."""
    package = Path(path).expanduser() if path else locate_local_server_package()
    if package is None:
        raise ServerUpdateError(
            "显式 local 模式未找到 adb-team-server.zip；请将其放到当前目录、"
            "dist 目录或管理端程序同目录，或改用远端更新源")
    package = package.resolve()
    from team_link import validate_server_package
    try:
        info = validate_server_package(package)
    except (ValueError, OSError) as exc:
        raise ServerUpdateError(str(exc) or "本地服务端压缩包校验失败")
    version = verify_release_version(info.get("release"), expected_version)
    result = dict(info)
    result.update({
        "version": version,
        "source": "local",
        "source_label": SOURCE_LABELS["local"],
        "source_url": str(package),
        "metadata_url": "",
        "temporary_directory": "",
    })
    LOG.info("本地服务端包校验通过 version=%s bytes=%s sha256=%s path=%s",
             version, result.get("size"), result.get("sha256"), str(package))
    return package, result


def _normalize_hash(value):
    digest = str(value or "").strip().lower()
    if digest.startswith("sha256:"):
        digest = digest[7:]
    if not HASH_PATTERN.fullmatch(digest):
        raise ServerUpdateError("服务端包缺少有效的 SHA-256 校验值")
    return digest


def _url_parts(value):
    try:
        parsed = urllib.parse.urlsplit(str(value or "").strip())
        port = parsed.port
    except ValueError:
        raise ServerUpdateError("更新地址格式无效")
    if (parsed.scheme != "https" or parsed.username or parsed.password or
            parsed.fragment or port not in (None, 443)):
        raise ServerUpdateError("更新地址必须是受信任的 HTTPS 地址")
    host = (parsed.hostname or "").lower()
    return parsed, host


def _trusted_gitee_asset_url(value):
    try:
        parsed, host = _url_parts(value)
    except ServerUpdateError:
        return False
    parts = [part for part in parsed.path.split("/") if part]
    return (host == "gitee.com" and parsed.query == "" and
            parts == ["jacob0127", "AdbTeam", "raw", "release-assets",
                      SERVER_PACKAGE_NAME])


def _trusted_github_asset_url(value):
    try:
        parsed, host = _url_parts(value)
    except ServerUpdateError:
        return False
    parts = [part for part in parsed.path.split("/") if part]
    return (host == "github.com" and parsed.query == "" and len(parts) == 6 and
            parts[:4] == ["Jacob0127", "AdbTeam", "releases", "download"] and
            parts[5] == SERVER_PACKAGE_NAME)


def _trusted_direct_url(value):
    try:
        parsed, host = _url_parts(value)
    except ServerUpdateError:
        return False
    return (host in ("gitee.com", "github.com") and parsed.query == "" and
            parsed.path.endswith("/" + SERVER_PACKAGE_NAME))


def _trusted_source_url(value, source):
    if source == "gitee":
        return _trusted_gitee_asset_url(value)
    if source == "github":
        return _trusted_github_asset_url(value)
    if source == "direct":
        return _trusted_direct_url(value)
    return False


def _redirect_hosts(url):
    parsed, host = _url_parts(url)
    if host == "gitee.com":
        return {"gitee.com", "raw.giteeusercontent.com"}
    if host in ("github.com", "api.github.com"):
        return {"github.com", "objects.githubusercontent.com",
                "release-assets.githubusercontent.com"}
    return {host}


def _safe_redirect(url, allowed_hosts):
    try:
        parsed, host = _url_parts(url)
    except ServerUpdateError:
        return False
    return host in allowed_hosts


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow CDN redirects while preventing downgrade or cross-source hops."""
    def __init__(self, allowed_hosts):
        super().__init__()
        self.allowed_hosts = set(allowed_hosts)

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        if not _safe_redirect(target, self.allowed_hosts):
            raise ServerUpdateError("更新源返回了不受信任的重定向地址")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _default_opener(url):
    return urllib.request.build_opener(SafeRedirectHandler(_redirect_hosts(url)))


def _open_response(request, url, opener, timeout):
    if opener is not None:
        return opener(request, timeout=timeout)
    return _default_opener(url).open(request, timeout=timeout)


def _header_value(headers, name):
    if headers is None:
        return None
    value = headers.get(name)
    if value is not None:
        return value
    lowered = name.lower()
    for key, candidate in getattr(headers, "items", lambda: [])():
        if str(key).lower() == lowered:
            return candidate
    return None


def _api_headers(url, headers=None):
    result = {"User-Agent": "AdbTeam-Server-Updater", "Accept": "application/json"}
    result.update(headers or {})
    parsed, host = _url_parts(url)
    token = ""
    if host == "api.github.com":
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
        if token:
            result["Authorization"] = "Bearer " + token.strip()
    elif url == GITEE_CONTENTS_URL:
        token = os.environ.get("GITEE_TOKEN") or ""
        if token:
            result["Authorization"] = "token " + token.strip()
    if token and any(ch in token for ch in "\r\n"):
        raise ServerUpdateError("更新源令牌格式无效")
    return result


def _status(response):
    value = getattr(response, "status", None)
    if value is None and hasattr(response, "getcode"):
        value = response.getcode()
    return 200 if value is None else int(value)


def _request_error(message, exc):
    if isinstance(exc, ServerUpdateError):
        return exc
    if isinstance(exc, urllib.error.HTTPError):
        return ServerUpdateError("%s（HTTP %s）" % (message, exc.code))
    if isinstance(exc, TimeoutError):
        return ServerUpdateError("%s：请求超时" % message)
    if isinstance(exc, urllib.error.URLError):
        reason = "超时" if isinstance(exc.reason, TimeoutError) else type(exc.reason).__name__
        return ServerUpdateError("%s：%s" % (message, reason))
    return ServerUpdateError("%s：%s" % (message, type(exc).__name__))


def _display_url(url):
    """Strip queries because CDN redirect URLs can contain signatures."""
    parsed = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


def _read_limited(response, limit):
    chunks = []
    total = 0
    while True:
        chunk = response.read(min(READ_CHUNK_SIZE, limit - total + 1))
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise ServerUpdateError("更新源响应大小超出限制")
        chunks.append(chunk)
    return b"".join(chunks)


def _fetch_json(url, maximum, label, opener=None, timeout=METADATA_TIMEOUT,
                auth=False):
    headers = _api_headers(url) if auth else {"User-Agent": "AdbTeam-Server-Updater"}
    request = urllib.request.Request(url, headers=headers)
    LOG.info("请求服务端发布信息 source=%s url=%s", label, _display_url(url))
    try:
        with _open_response(request, url, opener, timeout) as response:
            if _status(response) != 200:
                raise ServerUpdateError("%s 返回了非 200 响应" % label)
            declared = _header_value(response.headers, "Content-Length")
            if declared is not None:
                try:
                    size = int(declared)
                except (TypeError, ValueError):
                    raise ServerUpdateError("%s 返回的响应长度无效" % label)
                if size < 0 or size > maximum:
                    raise ServerUpdateError("%s 返回的响应过大" % label)
            raw = _read_limited(response, maximum)
            if declared is not None and len(raw) != int(declared):
                raise ServerUpdateError("%s 返回的响应长度不一致" % label)
    except ServerUpdateError:
        raise
    except Exception as exc:
        LOG.warning("请求服务端发布信息失败 source=%s url=%s error=%s",
                    label, _display_url(url), type(exc).__name__)
        raise _request_error("无法连接 %s" % label, exc)
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError):
        raise ServerUpdateError("%s 返回了无效的 JSON 响应" % label)


def _record_from_manifest(data, source, label, manifest_url):
    version = normalize_version(data.get("version"))
    record = data.get("server_package")
    if not isinstance(record, dict):
        raise ServerUpdateError("%s 更新清单缺少 server_package" % label)
    url = str(record.get("url") or "").strip()
    if not _trusted_source_url(url, source):
        raise ServerUpdateError("服务端包地址不是受信任的 %s 发布源" % label)
    digest = _normalize_hash(record.get("sha256"))
    try:
        size = int(record.get("size"))
    except (TypeError, ValueError):
        raise ServerUpdateError("服务端包大小无效")
    if not 0 < size <= MAX_DOWNLOAD_SIZE:
        raise ServerUpdateError("服务端包大小超出限制")
    return ServerRelease(version, source, url, digest, size, manifest_url)


def resolve_gitee_release(opener=None, timeout=METADATA_TIMEOUT):
    """Resolve the Gitee package, including already-published legacy manifests."""
    data = _fetch_json(GITEE_MANIFEST_URL, MAX_MANIFEST_SIZE, "Gitee",
                       opener=opener, timeout=timeout)
    if not isinstance(data, dict):
        raise ServerUpdateError("Gitee 更新清单格式无效")
    version = normalize_version(data.get("version"))
    if isinstance(data.get("server_package"), dict):
        return _record_from_manifest(data, "gitee", "Gitee", GITEE_MANIFEST_URL)

    # Older update.json files only recorded the Windows executables. The
    # public Contents API returns the server zip bytes as base64; hashing that
    # independent response gives the raw download URL an expected digest.
    LOG.info("Gitee 旧版清单缺少服务端摘要，使用 Contents API 校验 version=%s", version)
    try:
        api = _fetch_json(GITEE_CONTENTS_URL, MAX_API_RESPONSE_SIZE, "Gitee",
                          opener=opener, timeout=timeout, auth=True)
    except ServerUpdateError as exc:
        legacy = LEGACY_SERVER_PACKAGES.get(("gitee", version))
        if not legacy:
            raise
        LOG.warning("Gitee Contents API 不可用，使用已发布版本的内置校验值：%s", exc)
        return ServerRelease(version, "gitee", GITEE_SERVER_URL, legacy[0], legacy[1],
                             GITEE_MANIFEST_URL)
    if not isinstance(api, dict):
        raise ServerUpdateError("Gitee Contents API 响应格式无效")
    try:
        size = int(api.get("size"))
    except (TypeError, ValueError):
        raise ServerUpdateError("Gitee 服务端包大小无效")
    if (api.get("type") != "file" or api.get("name") != SERVER_PACKAGE_NAME or
            api.get("encoding") != "base64" or api.get("download_url") != GITEE_SERVER_URL or
            not 0 < size <= MAX_DOWNLOAD_SIZE):
        raise ServerUpdateError("Gitee 未返回可校验的 adb-team-server.zip")
    encoded = str(api.get("content") or "").strip()
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise ServerUpdateError("Gitee Contents API 的服务端包编码无效")
    if len(raw) != size:
        raise ServerUpdateError("Gitee Contents API 的服务端包大小不一致")
    digest = hashlib.sha256(raw).hexdigest()
    return ServerRelease(version, "gitee", GITEE_SERVER_URL, digest, size,
                         GITEE_CONTENTS_URL)


def _resolve_github_api(opener, timeout):
    data = _fetch_json(GITHUB_LATEST_RELEASE_URL, MAX_GITHUB_API_SIZE,
                       "GitHub API", opener=opener, timeout=timeout, auth=True)
    if not isinstance(data, dict):
        raise ServerUpdateError("GitHub API 响应格式无效")
    version = normalize_version(data.get("tag_name"))
    assets = data.get("assets")
    if not isinstance(assets, list):
        raise ServerUpdateError("GitHub API 响应缺少发布文件")
    matches = [item for item in assets if isinstance(item, dict) and
               item.get("name") == SERVER_PACKAGE_NAME]
    if len(matches) != 1:
        raise ServerUpdateError("GitHub 最新发布中没有唯一的 adb-team-server.zip")
    item = matches[0]
    digest = _normalize_hash(item.get("digest"))
    try:
        size = int(item.get("size"))
    except (TypeError, ValueError):
        raise ServerUpdateError("GitHub 服务端包大小无效")
    if not 0 < size <= MAX_DOWNLOAD_SIZE:
        raise ServerUpdateError("GitHub 服务端包大小超出限制")
    url = str(item.get("browser_download_url") or "").strip()
    if not _trusted_github_asset_url(url):
        raise ServerUpdateError("GitHub 服务端包地址不受信任")
    parsed = urllib.parse.urlsplit(url)
    tag = urllib.parse.unquote([part for part in parsed.path.split("/") if part][4])
    if tag != str(data.get("tag_name") or "").strip():
        raise ServerUpdateError("GitHub 服务端包地址与发布标签不一致")
    return ServerRelease(version, "github", url, digest, size,
                         GITHUB_LATEST_RELEASE_URL)


def _resolve_github_manifest(opener, timeout, api_error):
    LOG.warning("GitHub API 获取失败，尝试使用发布清单：%s", api_error)
    try:
        data = _fetch_json(GITHUB_MANIFEST_URL, MAX_MANIFEST_SIZE, "GitHub",
                           opener=opener, timeout=timeout)
        if not isinstance(data, dict):
            raise ServerUpdateError("GitHub 更新清单格式无效")
        version = normalize_version(data.get("version"))
        if isinstance(data.get("server_package"), dict):
            return _record_from_manifest(data, "github", "GitHub", GITHUB_MANIFEST_URL)
        legacy = LEGACY_SERVER_PACKAGES.get(("github", version))
        if not legacy:
            raise ServerUpdateError("GitHub 更新清单缺少 server_package")
        url = ("https://github.com/%s/releases/download/%s/%s" %
               (REPOSITORY, urllib.parse.quote("v" + version, safe=""), SERVER_PACKAGE_NAME))
        LOG.warning("GitHub 旧版清单缺少服务端摘要，使用已发布版本的内置校验值 version=%s", version)
        return ServerRelease(version, "github", url, legacy[0], legacy[1],
                             GITHUB_MANIFEST_URL)
    except ServerUpdateError as exc:
        raise ServerUpdateError("无法从 GitHub 获取带校验信息的服务端包：%s" % exc)


def resolve_github_release(opener=None, timeout=METADATA_TIMEOUT):
    try:
        return _resolve_github_api(opener, timeout)
    except ServerUpdateError as exc:
        return _resolve_github_manifest(opener, timeout, exc)


def resolve_direct_release(url, sha256, version=""):
    if not _trusted_direct_url(url):
        raise ServerUpdateError("指定地址必须是 Gitee 或 GitHub 上 adb-team-server.zip 的 HTTPS 直链")
    digest = _normalize_hash(sha256)
    normalized = normalize_version(version) if str(version or "").strip() else ""
    return ServerRelease(normalized, "direct", str(url).strip(), digest, None, "")


def resolve_server_release(source="auto", direct_url="", sha256="", version="",
                           opener=None, timeout=METADATA_TIMEOUT):
    """Return a pinned remote release with its URL, version, size, and SHA-256."""
    source = str(source or "auto").strip().lower()
    if source == "auto":
        gitee = None
        github = None
        errors = []
        try:
            gitee = resolve_gitee_release(opener=opener, timeout=timeout)
            LOG.info("Gitee 最新可校验服务端版本 version=%s size=%s",
                     gitee.version, gitee.size)
        except ServerUpdateError as exc:
            errors.append("Gitee：%s" % exc)
            LOG.warning("Gitee 服务端最新发布不可用：%s", exc)
        try:
            github = resolve_github_release(opener=opener, timeout=timeout)
            LOG.info("GitHub 最新可校验服务端版本 version=%s size=%s",
                     github.version, github.size)
        except ServerUpdateError as exc:
            errors.append("GitHub：%s" % exc)
            LOG.warning("GitHub 服务端最新发布不可用：%s", exc)
        if gitee is None and github is None:
            raise ServerUpdateError(
                "无法从 Gitee 或 GitHub 获取可校验的服务端更新包（%s）" %
                "；".join(errors))
        release, choice = _select_latest_release(gitee, github)
        if choice == "higher_github":
            LOG.info("两源最新版本不同，选择数值更高的 GitHub version=%s；Gitee version=%s",
                     github.version, gitee.version)
        elif choice == "higher_or_tie_gitee":
            LOG.info("两源同版本或 Gitee 数值更高，按确定性优先级选择 Gitee version=%s；GitHub version=%s",
                     gitee.version, github.version)
        LOG.info("使用服务端发布源 source=%s version=%s size=%s",
                 release.source, release.version, release.size)
    elif source == "gitee":
        release = resolve_gitee_release(opener=opener, timeout=timeout)
    elif source == "github":
        release = resolve_github_release(opener=opener, timeout=timeout)
    elif source == "url":
        release = resolve_direct_release(direct_url, sha256, version)
    else:
        raise ServerUpdateError("未知的服务端更新源")
    if str(version or "").strip() and release.version != normalize_version(version):
        raise ServerUpdateError(
            "更新源最新版本 %s 与期望版本 %s 不一致" %
            (release.version, normalize_version(version)))
    return release


def download_server_release(release, opener=None, timeout=DOWNLOAD_TIMEOUT):
    """Download to a private temp directory and verify before returning it."""
    if not isinstance(release, ServerRelease):
        raise ServerUpdateError("服务端发布信息格式无效")
    if not _trusted_source_url(release.url, release.source):
        raise ServerUpdateError("服务端包下载地址不受信任")
    expected_hash = _normalize_hash(release.sha256)
    expected_size = release.size
    if expected_size is not None:
        if not 0 < expected_size <= MAX_DOWNLOAD_SIZE:
            raise ServerUpdateError("服务端包预期大小超出限制")
    LOG.info("开始下载服务端包 source=%s version=%s url=%s",
             SOURCE_LABELS.get(release.source, release.source), release.version,
             _display_url(release.url))
    folder = Path(tempfile.mkdtemp(prefix="adb-team-server-"))
    destination = folder / SERVER_PACKAGE_NAME
    part = destination.with_suffix(".zip.part")
    try:
        request = urllib.request.Request(release.url, headers={
            "User-Agent": "AdbTeam-Server-Updater",
            "Accept": "application/octet-stream",
        })
        with _open_response(request, release.url, opener, timeout) as response:
            if _status(response) != 200:
                raise ServerUpdateError("服务端更新源返回了非 200 响应")
            content_type = str(_header_value(response.headers, "Content-Type") or "")
            media_type = content_type.split(";", 1)[0].strip().lower()
            if media_type in ("text/html", "application/json", "text/plain"):
                raise ServerUpdateError("服务端更新源返回了非压缩包响应")
            declared = _header_value(response.headers, "Content-Length")
            declared_size = None
            if declared is not None:
                try:
                    declared_size = int(declared)
                except (TypeError, ValueError):
                    raise ServerUpdateError("服务端包响应长度无效")
                if declared_size <= 0 or declared_size > MAX_DOWNLOAD_SIZE:
                    raise ServerUpdateError("服务端包大小异常")
                if expected_size is not None and declared_size != expected_size:
                    raise ServerUpdateError("服务端包响应长度与发布清单不一致")
            limit = expected_size if expected_size is not None else MAX_DOWNLOAD_SIZE
            digest = hashlib.sha256()
            received = 0
            with part.open("wb") as handle:
                while True:
                    chunk = response.read(READ_CHUNK_SIZE)
                    if not chunk:
                        break
                    received += len(chunk)
                    if received > limit or received > MAX_DOWNLOAD_SIZE:
                        raise ServerUpdateError("服务端包下载大小超出限制")
                    handle.write(chunk)
                    digest.update(chunk)
                handle.flush()
                os.fsync(handle.fileno())
        if declared_size is not None and received != declared_size:
            raise ServerUpdateError("服务端包响应长度校验失败")
        if expected_size is not None and received != expected_size:
            raise ServerUpdateError("服务端包大小校验失败")
        if digest.hexdigest() != expected_hash:
            raise ServerUpdateError("服务端包 SHA-256 校验失败")

        from team_link import validate_server_package
        try:
            info = validate_server_package(part)
        except (ValueError, OSError) as exc:
            raise ServerUpdateError(str(exc) or "服务端压缩包校验失败")
        actual_version = verify_release_version(info.get("release"))
        if release.version and actual_version != release.version:
            raise ServerUpdateError(
                "服务端包版本 %s 与更新源版本 %s 不一致" %
                (actual_version, release.version))
        os.replace(part, destination)
        result = dict(info)
        result.update({
            "version": actual_version,
            "source": release.source,
            "source_label": SOURCE_LABELS.get(release.source, release.source),
            "source_url": _display_url(release.url),
            "metadata_url": _display_url(release.metadata_url) if release.metadata_url else "",
            "sha256": expected_hash,
            "temporary_directory": str(folder),
        })
        LOG.info("服务端包下载并校验通过 source=%s version=%s bytes=%s sha256=%s",
                 result["source_label"], actual_version, received, expected_hash)
        return destination, result
    except Exception as exc:
        shutil.rmtree(folder, ignore_errors=True)
        if isinstance(exc, ServerUpdateError):
            LOG.warning("服务端包下载或校验失败 source=%s version=%s error=%s",
                        release.source, release.version, exc)
            raise
        LOG.warning("服务端包下载发生异常 source=%s version=%s error=%s",
                    release.source, release.version, type(exc).__name__)
        raise _request_error("下载服务端包失败", exc)


def cleanup_server_package(package_path, info):
    """Remove the private download directory after it is no longer needed."""
    folder_text = str((info or {}).get("temporary_directory") or "")
    if not folder_text:
        return
    folder = Path(folder_text).resolve()
    package = Path(package_path).resolve()
    if (folder.name.startswith("adb-team-server-") and
            package.parent == folder and package.name == SERVER_PACKAGE_NAME):
        shutil.rmtree(folder, ignore_errors=True)


def _probe_release_source(source, opener=None, metadata_timeout=STATUS_METADATA_TIMEOUT,
                          download_timeout=STATUS_DOWNLOAD_TIMEOUT,
                          verification_cache=None, force_verification=False):
    """Resolve, download, verify, and discard one public server package."""
    if source == "gitee":
        release = resolve_gitee_release(opener=opener, timeout=metadata_timeout)
    elif source == "github":
        release = resolve_github_release(opener=opener, timeout=metadata_timeout)
    else:
        raise ServerUpdateError("未知的服务端状态来源")
    if verification_cache is not None and not force_verification:
        summary = verification_cache.lookup(release)
        if summary is not None:
            LOG.info("服务端包摘要已完成真实校验，复用摘要记录 source=%s version=%s size=%s sha256=%s",
                     source, summary.version, summary.size, summary.sha256)
            return dataclasses.replace(release, version=summary.version,
                                       sha256=summary.sha256, size=summary.size)
    package = None
    info = {}
    try:
        package, info = download_server_release(
            release, opener=opener, timeout=download_timeout)
        actual = verify_release_version(info.get("release"), release.version)
        verified = dataclasses.replace(
            release, version=actual,
            sha256=_normalize_hash(info.get("sha256") or release.sha256),
            size=int(info.get("size") or release.size or 0))
        if verification_cache is not None:
            verification_cache.store(verified)
        return verified
    finally:
        if package is not None:
            cleanup_server_package(package, info)


def _check_error_text(exc):
    message = str(exc).strip()
    if message:
        return message
    return type(exc).__name__


def resolve_server_status(opener=None, metadata_timeout=STATUS_METADATA_TIMEOUT,
                          download_timeout=STATUS_DOWNLOAD_TIMEOUT, verification_cache=None,
                          force_verification=False):
    """Check Gitee and GitHub in parallel and verify each real package RELEASE.

    A source only counts when its manifest/API record, size, SHA-256, safe ZIP
    structure, and embedded team_service.RELEASE all validate. Failures never
    raise from this read-only status operation; they are returned for display.
    """
    started = time.time()
    checks = [None, None]
    with ThreadPoolExecutor(max_workers=2,
                            thread_name_prefix="adb-team-status") as executor:
        jobs = {
            executor.submit(_probe_release_source, "gitee", opener,
                            metadata_timeout, download_timeout, verification_cache,
                            force_verification): (0, "gitee"),
            executor.submit(_probe_release_source, "github", opener,
                            metadata_timeout, download_timeout, verification_cache,
                            force_verification): (1, "github"),
        }
        for future in as_completed(jobs):
            position, source = jobs[future]
            try:
                verified = future.result()
            except Exception as exc:
                checks[position] = SourceCheck(source, error=_check_error_text(exc))
                LOG.warning("%s 服务端状态校验失败：%s",
                            SOURCE_LABELS.get(source, source), _check_error_text(exc))
            else:
                checks[position] = SourceCheck(source, release=verified)
                LOG.info("%s 服务端状态校验通过 version=%s size=%s sha256=%s",
                         SOURCE_LABELS.get(source, source), verified.version,
                         verified.size, verified.sha256)
    gitee = checks[0].release if checks[0] is not None else None
    github = checks[1].release if checks[1] is not None else None
    selected, choice = _select_latest_release(gitee, github)
    if selected is not None:
        if choice == "higher_github":
            LOG.info("服务状态采用数值更高的 GitHub version=%s；Gitee version=%s",
                     github.version, gitee.version)
        elif choice == "higher_or_tie_gitee":
            LOG.info("服务状态采用 Gitee version=%s（同版本优先 Gitee）；GitHub version=%s",
                     gitee.version, github.version)
    return RemoteServerStatus(selected, tuple(check for check in checks if check is not None),
                              checked_at=started)


class RemoteServerStatusCache:
    """Thread-safe, expiring cache that runs remote verification off the GUI thread."""

    def __init__(self, resolver=None, ttl=DEFAULT_STATUS_CACHE_TTL, clock=time.monotonic,
                 opener=None, verification_cache=None):
        self._default_resolver = resolver is None or resolver is resolve_server_status
        self.resolver = resolver or resolve_server_status
        self.ttl = max(0.0, float(ttl))
        self.clock = clock
        self.opener = opener
        self.verification_cache = verification_cache or VerifiedPackageCache()
        self._lock = threading.RLock()
        self._listeners = []
        self._value = None
        self._stored_at = None
        self._refreshing = False
        self._rerun = False
        self._rerun_force = False

    def add_listener(self, callback):
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def status(self):
        """Return only an unexpired result; expired releases become unknown again."""
        with self._lock:
            if self._value is None or self._stored_at is None:
                return None
            if self.clock() - self._stored_at >= self.ttl:
                return None
            return self._value

    def expires_in(self):
        """Seconds until the stored result expires; None when nothing is stored."""
        with self._lock:
            if self._value is None or self._stored_at is None:
                return None
            return max(0.0, self.ttl - (self.clock() - self._stored_at))

    @property
    def refreshing(self):
        with self._lock:
            return self._refreshing

    def refresh_async(self, force=False):
        """Start background verification; return whether a worker was started."""
        with self._lock:
            now = self.clock()
            fresh = (self._value is not None and self._stored_at is not None and
                     now - self._stored_at < self.ttl)
            if not force and fresh:
                return False
            if self._refreshing:
                if force:
                    self._rerun = True
                    self._rerun_force = True
                return False
            self._refreshing = True
            # Never keep an old "latest" visible while a replacement is pending.
            self._value = None
            self._stored_at = None
            thread = threading.Thread(
                target=self._run, args=(bool(force),), name="adb-team-remote-status", daemon=True)
        try:
            thread.start()
        except Exception:
            with self._lock:
                self._refreshing = False
            raise
        return True

    def _resolve_for_pass(self, force):
        if self._default_resolver:
            return resolve_server_status(opener=self.opener,
                                         verification_cache=self.verification_cache,
                                         force_verification=bool(force))
        return self.resolver()

    def _run(self, force=False):
        while True:
            try:
                result = self._resolve_for_pass(force)
                if not isinstance(result, RemoteServerStatus):
                    raise TypeError("服务端状态解析器返回值无效")
            except Exception as exc:
                LOG.warning("服务端状态后台刷新失败：%s", _check_error_text(exc))
                result = RemoteServerStatus(
                    None,
                    (SourceCheck("gitee", error=_check_error_text(exc)),
                     SourceCheck("github", error=_check_error_text(exc))),
                    checked_at=time.time())
            with self._lock:
                self._value = result
                self._stored_at = self.clock()
                listeners = list(self._listeners)
                rerun = self._rerun
                self._rerun = False
                rerun_force = self._rerun_force
                self._rerun_force = False
                if not rerun:
                    self._refreshing = False
                else:
                    # A forced refresh arrived while this pass was running.
                    self._value = None
                    self._stored_at = None
            for callback in listeners:
                try:
                    callback(result)
                except Exception:
                    LOG.exception("服务端状态监听器执行失败")
            if not rerun:
                return
            force = rerun_force


def _move_to_output(package_path, output):
    destination = Path(output).expanduser().resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".part")
    try:
        shutil.copy2(str(package_path), str(temporary))
        os.replace(str(temporary), str(destination))
    finally:
        temporary.unlink(missing_ok=True)
    return destination


def _load_admin_profiles(config_path):
    from team_config import load_config
    path = Path(config_path).expanduser() if config_path else Path.home() / ".adb-team" / "admin.json"
    return load_config(path).get("servers", [])


def _apply_profiles(profiles, package_path, names=None):
    from team_config import current_username, unprotect_secret
    from team_link import update_server_package
    wanted = {str(name).casefold() for name in (names or [])}
    selected = []
    for profile in profiles:
        labels = {str(profile.get("name") or "").casefold(),
                  str(profile.get("host") or "").casefold()}
        if not wanted or labels & wanted:
            selected.append(profile)
    if not selected:
        raise ServerUpdateError("管理端配置中没有匹配的服务器")
    results = []
    failed = False
    for profile in selected:
        cfg = dict(profile)
        cfg["username"] = current_username()
        if str(cfg.get("password") or "").startswith("dpapi:"):
            cfg["password"] = unprotect_secret(cfg["password"])
        try:
            result = update_server_package(cfg, package_path)
            results.append({"server": profile.get("name") or profile.get("host"),
                            "ok": True, "release": result.get("release"),
                            "backup": result.get("backup", "")})
        except Exception as exc:
            failed = True
            results.append({"server": profile.get("name") or profile.get("host"),
                            "ok": False, "error": str(exc) or type(exc).__name__})
    return results, failed


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="从公开 Gitee/GitHub 发布源下载并校验 adb-team-server.zip；"
                    "可选择通过 SSH 更新管理端配置中的服务器。")
    parser.add_argument("--source", choices=("auto", "local", "gitee", "github", "url"),
                        default="auto", help="发布源（默认 auto：查询 Gitee 与 GitHub 最新发布，"
                        "选数值版本更高者，同版本 Gitee 优先；local 仅显式离线使用）")
    parser.add_argument("--url", default="", help="--source url 时使用的 Gitee/GitHub HTTPS 直链")
    parser.add_argument("--sha256", default="", help="指定直链时必须提供的 SHA-256")
    parser.add_argument("--version", default="", help="期望版本；指定后核对更新源版本和包内 RELEASE")
    parser.add_argument("--output", default="", help="将已校验压缩包保存到该路径")
    parser.add_argument("--apply", action="store_true", help="通过 SSH 更新管理端配置中的服务器")
    parser.add_argument("--server", action="append", default=[], help="只更新匹配的名称或主机，可重复")
    parser.add_argument("--config", default="", help="管理端服务器配置路径，默认 ~/.adb-team/admin.json")
    parser.add_argument("--metadata-timeout", type=float, default=METADATA_TIMEOUT)
    parser.add_argument("--download-timeout", type=float, default=DOWNLOAD_TIMEOUT)
    args = parser.parse_args(argv)
    if not 0 < args.metadata_timeout <= 300 or not 0 < args.download_timeout <= 600:
        parser.error("超时时间超出允许范围")
    if args.source == "url" and not args.url:
        parser.error("--source url 必须同时提供 --url 和 --sha256")
    if args.source != "url" and args.url:
        parser.error("--url 只能与 --source url 一起使用")
    package = None
    info = {}
    try:
        if args.source == "local":
            package, info = prepare_local_server_package(
                expected_version=args.version)
        else:
            release = resolve_server_release(
                args.source, direct_url=args.url, sha256=args.sha256,
                version=args.version, timeout=args.metadata_timeout)
            package, info = download_server_release(release, timeout=args.download_timeout)
        summary = {
            "ok": True, "version": info["version"], "source": info["source_label"],
            "source_url": info["source_url"], "size": info["size"],
            "sha256": info["sha256"],
        }
        if args.apply:
            profiles = _load_admin_profiles(args.config or None)
            results, failed = _apply_profiles(profiles, package, args.server)
            summary["servers"] = results
            summary["ok"] = not failed
        if args.output:
            saved = _move_to_output(package, args.output)
            summary["saved"] = str(saved)
            cleanup_server_package(package, info)
            package = None
        else:
            summary["verified"] = True
        if args.apply:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 0 if not failed else 1
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    except (ServerUpdateError, OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False),
              file=sys.stderr)
        return 1
    finally:
        if package is not None and info:
            cleanup_server_package(package, info)


if __name__ == "__main__":
    sys.exit(main())
