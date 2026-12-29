"""Post-release gate for actual GitHub descriptions and complete update manifests."""
import argparse
import json
import re
import urllib.request
from pathlib import Path

import release_notes


MAX_REMOTE_METADATA_SIZE = 256 * 1024
MAX_ASSET_SIZE = 300 * 1024 * 1024
ASSETS = ("AdbForwardTeam.exe", "AdbForwardAdmin.exe")
SERVER_PACKAGE = "adb-team-server.zip"
GITHUB_ASSET_ROOT = "https://github.com/Jacob0127/AdbTeam/releases/download/"
GITEE_ASSET_ROOT = "https://gitee.com/jacob0127/AdbTeam/raw/release-assets/"
HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")


class VerificationError(ValueError):
    """A published description, manifest, asset reference, or version disagrees."""


def _require_object(source, value, description):
    if not isinstance(value, dict):
        raise VerificationError("%s %s不是 JSON 对象" % (source, description))
    return value


def _require_hash(source, field, value):
    digest = str(value or "")
    if not HASH_PATTERN.fullmatch(digest):
        raise VerificationError("%s 的 %s 不是 64 位小写 SHA-256" % (source, field))
    return digest


def _require_size(source, field, value):
    if type(value) is not int or not 0 < value <= MAX_ASSET_SIZE:
        raise VerificationError("%s 的 %s 不是有效正整数大小" % (source, field))
    return value


def _require_url(source, field, value, expected):
    if str(value or "") != expected:
        raise VerificationError("%s 的 %s 不是预期权威地址：%s" %
                                (source, field, expected))
    return expected


def _require_fields(source, record, required, description):
    _require_object(source, record, description)
    missing = sorted(set(required) - set(record))
    if missing:
        raise VerificationError("%s 的 %s 缺少字段：%s" %
                                (source, description, ", ".join(missing)))
    extra = sorted(set(record) - set(required))
    if extra:
        raise VerificationError("%s 的 %s 含意外字段：%s" %
                                (source, description, ", ".join(extra)))


def _github_manifest(source, data, version, note):
    _require_fields(source, data, ("version", "notes", "assets", "server_package"),
                    "GitHub 清单")
    assets = _require_object(source, data["assets"], "assets")
    if set(assets) != set(ASSETS):
        raise VerificationError("%s 的 assets 必须恰含两端 EXE" % source)
    for name in ASSETS:
        record_source = "%s/%s" % (source, name)
        record = assets[name]
        _require_fields(record_source, record, ("url", "sha256", "size"),
                        "GitHub 资产")
        _require_url(record_source, "url", record["url"],
                     GITHUB_ASSET_ROOT + "v%s/%s" % (version, name))
        _require_hash(record_source, "sha256", record["sha256"])
        _require_size(record_source, "size", record["size"])
    package_source = "%s/%s" % (source, SERVER_PACKAGE)
    package = data["server_package"]
    _require_fields(package_source, package, ("url", "sha256", "size"),
                    "GitHub 服务端资产")
    _require_url(package_source, "url", package["url"],
                 GITHUB_ASSET_ROOT + "v%s/%s" % (version, SERVER_PACKAGE))
    _require_hash(package_source, "sha256", package["sha256"])
    _require_size(package_source, "size", package["size"])


def _gitee_manifest(source, data, version, note):
    _require_fields(source, data, ("version", "notes", "assets", "server_package"),
                    "Gitee 清单")
    assets = _require_object(source, data["assets"], "assets")
    if set(assets) != set(ASSETS):
        raise VerificationError("%s 的 assets 必须恰含两端 EXE" % source)
    for name in ASSETS:
        record_source = "%s/%s" % (source, name)
        record = assets[name]
        fields = ("url", "sha256", "size", "archive_member", "archive_sha256",
                  "archive_size", "parts")
        _require_fields(record_source, record, fields, "Gitee 分片资产")
        if record["archive_member"] != name:
            raise VerificationError("%s 的 archive_member 必须为 %s" %
                                    (record_source, name))
        _require_hash(record_source, "sha256", record["sha256"])
        _require_size(record_source, "size", record["size"])
        archive_size = _require_size(record_source, "archive_size",
                                     record["archive_size"])
        _require_hash(record_source, "archive_sha256", record["archive_sha256"])
        parts = record["parts"]
        if not isinstance(parts, list) or not parts:
            raise VerificationError("%s 的 parts 必须是非空数组" % record_source)
        stem = Path(name).stem
        total = 0
        for index, part in enumerate(parts, start=1):
            part_source = "%s.part%03d" % (record_source, index)
            _require_fields(part_source, part, ("url", "sha256", "size"),
                            "Gitee 清单分片")
            _require_url(part_source, "url", part["url"],
                         GITEE_ASSET_ROOT + "%s.zip.part%03d" % (stem, index))
            _require_hash(part_source, "sha256", part["sha256"])
            total += _require_size(part_source, "size", part["size"])
        if total != archive_size:
            raise VerificationError("%s 的分片总大小与 archive_size 不一致" %
                                    record_source)
        _require_url(record_source, "url", record["url"], parts[0]["url"])
    package_source = "%s/%s" % (source, SERVER_PACKAGE)
    package = data["server_package"]
    _require_fields(package_source, package, ("url", "sha256", "size"),
                    "Gitee 服务端资产")
    _require_url(package_source, "url", package["url"],
                 GITEE_ASSET_ROOT + SERVER_PACKAGE)
    _require_hash(package_source, "sha256", package["sha256"])
    _require_size(package_source, "size", package["size"])


def _manifest_record(source, data, version, note):
    data = _require_object(source, data, "更新清单")
    if data.get("version") != version:
        raise VerificationError("%s 清单版本 %r 与预期版本 %s 不一致" %
                                (source, data.get("version"), version))
    published_note = data.get("notes")
    if not isinstance(published_note, str) or not published_note:
        raise VerificationError("%s 清单缺少用户更新说明" % source)
    if published_note != note:
        raise VerificationError("%s 清单更新说明与 release_notes.json 不一致" % source)
    if "assets" not in data:
        raise VerificationError("%s 清单缺少完整 assets" % source)
    assets = data.get("assets")
    if not isinstance(assets, dict) or not assets:
        raise VerificationError("%s 清单的 assets 为空或不完整" % source)
    first = next(iter(assets.values()))
    first_url = str(first.get("url") or "") if isinstance(first, dict) else ""
    if first_url.startswith(GITHUB_ASSET_ROOT):
        _github_manifest(source, data, version, note)
        return "github"
    if first_url.startswith(GITEE_ASSET_ROOT):
        _gitee_manifest(source, data, version, note)
        return "gitee"
    raise VerificationError("%s 清单的资产 URL 不属于受信任发布源" % source)


def _github_release_record(source, data, version, note):
    if not isinstance(data, dict):
        raise VerificationError("%s GitHub Release 元数据不是对象" % source)
    tag = str(data.get("tagName") or "").strip()
    if not tag:
        raise VerificationError("%s GitHub Release 缺少标签" % source)
    if release_notes.normalize_version(tag) != version:
        raise VerificationError("%s GitHub Release 标签 %s 与预期版本 %s 不一致" %
                                (source, tag, version))
    if data.get("isDraft") is True:
        raise VerificationError("%s GitHub Release 仍是草稿" % source)
    if data.get("isPrerelease") is True:
        raise VerificationError("%s GitHub Release 仍标记为预发布" % source)
    if data.get("isDraft") is not False or data.get("isPrerelease") is not False:
        raise VerificationError("%s GitHub Release 缺少发布状态核验字段" % source)
    body = str(data.get("body") or "").strip()
    if not body:
        raise VerificationError("%s GitHub Release 描述为空" % source)
    if body != note:
        raise VerificationError("%s GitHub Release 描述与 release_notes.json 不一致" % source)


def _cross_channel_records(manifests, source_names):
    by_channel = {"github": [], "gitee": []}
    for index, (channel, data) in enumerate(manifests):
        by_channel[channel].append((source_names[index], data))
    for records in by_channel.values():
        if not records:
            continue
        reference_source, reference = records[0]
        for source, data in records[1:]:
            if data != reference:
                raise VerificationError("%s 与 %s 的版本说明或资产引用不一致" %
                                        (source, reference_source))
    github = by_channel["github"]
    gitee = by_channel["gitee"]
    if not github or not gitee:
        return by_channel
    github_data = github[0][1]
    gitee_data = gitee[0][1]
    for name in ASSETS + (SERVER_PACKAGE,):
        github_record = (github_data["server_package"] if name == SERVER_PACKAGE
                         else github_data["assets"][name])
        gitee_record = (gitee_data["server_package"] if name == SERVER_PACKAGE
                        else gitee_data["assets"][name])
        for field in ("sha256", "size"):
            if github_record[field] != gitee_record[field]:
                raise VerificationError("GitHub 与 Gitee 清单的 %s.%s 不一致" %
                                        (name, field))
    return by_channel


def verify_release(version, github_releases=(), manifests=(),
                   require_github=True, require_gitee=True,
                   require_github_manifest=True):
    """Verify complete authoritative GitHub and Gitee publication records."""
    version = release_notes.normalize_version(version)
    note = release_notes.require_update_notes(version)
    github_releases = tuple(github_releases)
    manifests = tuple(manifests)
    if require_github and not require_github_manifest and not require_gitee:
        raise VerificationError("部分发布检查至少需要清单或双通道要求")
    records = []
    record_sources = []
    for source, data in manifests:
        channel = _manifest_record(source, data, version, note)
        records.append((channel, data))
        record_sources.append(source)
    for source, data in github_releases:
        _github_release_record(source, data, version, note)
    channels = _cross_channel_records(records, record_sources)
    if require_github and not github_releases:
        raise VerificationError("GitHub Release 描述未纳入核验")
    if require_github_manifest and not channels["github"]:
        raise VerificationError("缺少完整 GitHub update.json：%s" %
                                (GITHUB_ASSET_ROOT + "v%s/update.json" % version))
    if require_gitee and not channels["gitee"]:
        raise VerificationError("缺少完整 Gitee release-assets/update.json")
    if not github_releases and not manifests:
        raise VerificationError("没有可核验的已发布描述或更新清单")
    return note


def _load_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise VerificationError("无法读取 %s：%s" % (path, exc))


def fetch_remote_manifest(url):
    request = urllib.request.Request(
        url, headers={"Accept": "application/json", "User-Agent": "AdbTeam-Release-Verify"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read(MAX_REMOTE_METADATA_SIZE + 1)
    except Exception as exc:
        raise VerificationError("无法读取已发布清单 %s：%s" % (url, exc))
    if len(raw) > MAX_REMOTE_METADATA_SIZE:
        raise VerificationError("已发布清单异常过大：%s" % url)
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError) as exc:
        raise VerificationError("已发布清单不是有效 UTF-8 JSON %s：%s" % (url, exc))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", required=True)
    parser.add_argument("--github-release-json", action="append", default=[])
    parser.add_argument("--manifest", action="append", default=[])
    parser.add_argument("--remote-manifest-url", action="append", default=[])
    parser.add_argument("--require-github-release", action="store_true")
    parser.add_argument("--require-github-manifest", action="store_true")
    parser.add_argument("--require-gitee-manifest", action="store_true")
    args = parser.parse_args()
    explicit = (args.require_github_release or args.require_github_manifest or
                args.require_gitee_manifest)
    require_github = args.require_github_release if explicit else True
    require_github_manifest = args.require_github_manifest if explicit else True
    require_gitee = args.require_gitee_manifest if explicit else True
    try:
        releases = [(path, _load_json(path)) for path in args.github_release_json]
        manifests = [(path, _load_json(path)) for path in args.manifest]
        for url in args.remote_manifest_url:
            manifests.append((url, fetch_remote_manifest(url)))
        note = verify_release(
            args.version, github_releases=releases, manifests=manifests,
            require_github=require_github,
            require_github_manifest=require_github_manifest,
            require_gitee=require_gitee)
    except (release_notes.ReleaseNotesError, VerificationError) as exc:
        parser.error(str(exc))
    print("已核验版本 %s 的完整发布描述/清单，更新说明和资产引用一致" %
          release_notes.normalize_version(args.version))
    print(note)


if __name__ == "__main__":
    main()
