"""Post-release gate for actual GitHub descriptions and update manifests."""
import argparse
import json
import urllib.request
from pathlib import Path

import release_notes


MAX_REMOTE_METADATA_SIZE = 256 * 1024


class VerificationError(ValueError):
    """A published description, manifest, or version disagrees with the source."""


def _manifest_record(source, data, version, note):
    if not isinstance(data, dict):
        raise VerificationError("%s 清单不是 JSON 对象" % source)
    published_version = release_notes.normalize_version(data.get("version"))
    if published_version != version:
        raise VerificationError(
            "%s 清单版本 %s 与预期版本 %s 不一致" %
            (source, published_version, version))
    published_note = str(data.get("notes") or "").strip()
    if not published_note:
        raise VerificationError("%s 清单缺少用户更新说明" % source)
    if published_note != note:
        raise VerificationError("%s 清单更新说明与 release_notes.json 不一致" % source)


def _github_release_record(source, data, version, note):
    if not isinstance(data, dict):
        raise VerificationError("%s GitHub Release 元数据不是对象" % source)
    tag = str(data.get("tagName") or "").strip()
    if not tag:
        raise VerificationError("%s GitHub Release 缺少标签" % source)
    if release_notes.normalize_version(tag) != version:
        raise VerificationError(
            "%s GitHub Release 标签 %s 与预期版本 %s 不一致" %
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


def verify_release(version, github_releases=(), manifests=(), require_github=False):
    """Verify all supplied channel records against one version-note source."""
    version = release_notes.normalize_version(version)
    note = release_notes.require_update_notes(version)
    github_releases = tuple(github_releases)
    manifests = tuple(manifests)
    if not github_releases and not manifests:
        raise VerificationError("没有可核验的已发布描述或更新清单")
    if require_github and not github_releases:
        raise VerificationError("GitHub Release 描述未纳入核验")
    for source, data in github_releases:
        _github_release_record(source, data, version, note)
    for source, data in manifests:
        _manifest_record(source, data, version, note)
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
    parser.add_argument("--require-github", action="store_true")
    args = parser.parse_args()
    try:
        releases = [(path, _load_json(path)) for path in args.github_release_json]
        manifests = [(path, _load_json(path)) for path in args.manifest]
        for url in args.remote_manifest_url:
            manifests.append((url, fetch_remote_manifest(url)))
        note = verify_release(
            args.version, github_releases=releases, manifests=manifests,
            require_github=args.require_github)
    except (release_notes.ReleaseNotesError, VerificationError) as exc:
        parser.error(str(exc))
    print("已核验版本 %s 的 %s 个发布描述/清单，更新说明一致" %
          (release_notes.normalize_version(args.version),
           len(releases) + len(manifests)))
    print(note)


if __name__ == "__main__":
    main()
