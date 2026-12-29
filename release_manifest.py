"""Build the update manifest attached to a GitHub Release."""
import argparse
import hashlib
import json
import os
from pathlib import Path
from urllib.parse import quote

import release_notes
from version import APP_VERSION


ASSETS = ("AdbForwardTeam.exe", "AdbForwardAdmin.exe")
SERVER_PACKAGE = "adb-team-server.zip"


def asset_record(repository, tag, path):
    path = Path(path)
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return {
        "url": "https://github.com/%s/releases/download/%s/%s" % (
            repository, quote(tag, safe=""), quote(path.name)),
        "sha256": digest.hexdigest(),
        "size": path.stat().st_size,
    }


def asset_record_at(base_url, path):
    path = Path(path)
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return {
        "url": "%s/%s" % (str(base_url).rstrip("/"), quote(path.name, safe="")),
        "sha256": digest.hexdigest(),
        "size": path.stat().st_size,
    }


def build_manifest(repository, tag, version, dist, notes=None, asset_base_url="",
                   output=""):
    version = release_notes.normalize_version(version)
    tag_version = release_notes.normalize_version(tag)
    if tag_version != version:
        raise release_notes.ReleaseNotesError(
            "发布标签 %s 与清单版本 %s 不一致" % (tag, version))
    notes = release_notes.require_supplied_notes(version, notes)
    dist = Path(dist)
    missing = [name for name in ASSETS + (SERVER_PACKAGE,)
               if not (dist / name).is_file()]
    if missing:
        raise SystemExit("缺少发布文件：%s" % ", ".join(missing))
    assets = {
        name: (asset_record_at(asset_base_url, dist / name) if asset_base_url else
               asset_record(repository, tag, dist / name))
        for name in ASSETS
    }
    manifest = {
        "version": version,
        "notes": notes,
        "assets": assets,
        "server_package": (
            asset_record_at(asset_base_url, dist / SERVER_PACKAGE) if asset_base_url else
            asset_record(repository, tag, dist / SERVER_PACKAGE)),
    }
    destination = Path(output) if output else dist / "update.json"
    destination.write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                           encoding="utf-8")
    return destination


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repository", default=os.getenv("GITHUB_REPOSITORY", ""))
    parser.add_argument("--tag", default=os.getenv("GITHUB_REF_NAME", ""))
    parser.add_argument("--version", required=True)
    parser.add_argument("--dist", default="dist")
    parser.add_argument("--notes", default=os.getenv("RELEASE_NOTES") or None)
    parser.add_argument("--asset-base-url", default="")
    parser.add_argument("--output", default="")
    args = parser.parse_args()
    if not args.repository or "/" not in args.repository:
        parser.error("--repository 必须是 owner/repository")
    if not args.tag:
        parser.error("--tag 不能为空")
    try:
        version = release_notes.normalize_version(args.version)
        if version != release_notes.normalize_version(APP_VERSION):
            parser.error(
                "--version %s 与当前程序构建版本 %s 不一致" % (version, APP_VERSION))
        path = build_manifest(args.repository, args.tag, args.version,
                              args.dist, args.notes, args.asset_base_url, args.output)
    except release_notes.ReleaseNotesError as exc:
        parser.error(str(exc))
    print(path)


if __name__ == "__main__":
    main()
