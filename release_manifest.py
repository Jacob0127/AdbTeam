"""Build the update manifest attached to a GitHub Release."""
import argparse
import hashlib
import json
import os
from pathlib import Path
from urllib.parse import quote


ASSETS = ("AdbForwardTeam.exe", "AdbForwardAdmin.exe")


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


def build_manifest(repository, tag, version, dist, notes=""):
    dist = Path(dist)
    missing = [name for name in ASSETS if not (dist / name).is_file()]
    if missing:
        raise SystemExit("缺少发布文件：%s" % ", ".join(missing))
    manifest = {
        "version": version,
        "notes": notes.strip(),
        "assets": {name: asset_record(repository, tag, dist / name)
                   for name in ASSETS},
    }
    destination = dist / "update.json"
    destination.write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                           encoding="utf-8")
    return destination


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repository", default=os.getenv("GITHUB_REPOSITORY", ""))
    parser.add_argument("--tag", default=os.getenv("GITHUB_REF_NAME", ""))
    parser.add_argument("--version", required=True)
    parser.add_argument("--dist", default="dist")
    parser.add_argument("--notes", default=os.getenv("RELEASE_NOTES", ""))
    args = parser.parse_args()
    if not args.repository or "/" not in args.repository:
        parser.error("--repository 必须是 owner/repository")
    if not args.tag:
        parser.error("--tag 不能为空")
    path = build_manifest(args.repository, args.tag, args.version,
                          args.dist, args.notes)
    print(path)


if __name__ == "__main__":
    main()
