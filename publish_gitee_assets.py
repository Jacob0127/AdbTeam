"""Publish the current release files to the Gitee update-assets branch."""
import argparse
import hashlib
import json
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path

import release_manifest
import release_notes
from version import APP_VERSION


GITEE_REPOSITORY = "jacob0127/AdbTeam"
DEFAULT_REMOTE = "git@gitee.com:jacob0127/AdbTeam.git"
DEFAULT_ASSET_BASE = "https://gitee.com/%s/raw/release-assets" % GITEE_REPOSITORY


def run(*args, cwd):
    subprocess.run(args, cwd=str(cwd), check=True)


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def required_update_notes(version, supplied=None):
    """Resolve the single versioned note that Gitee must publish verbatim."""
    return release_notes.require_supplied_notes(version, supplied)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", required=True)
    parser.add_argument("--dist", default="dist")
    parser.add_argument("--remote", default=DEFAULT_REMOTE)
    parser.add_argument("--asset-base-url", default=DEFAULT_ASSET_BASE)
    parser.add_argument("--chunk-size", type=int, default=10 * 1024 * 1024)
    parser.add_argument("--notes", default=None)
    args = parser.parse_args()
    try:
        version = release_notes.normalize_version(args.version)
        if version != release_notes.normalize_version(APP_VERSION):
            parser.error(
                "--version %s 与当前程序构建版本 %s 不一致" % (version, APP_VERSION))
        notes = required_update_notes(version, args.notes)
    except release_notes.ReleaseNotesError as exc:
        parser.error(str(exc))
    dist = Path(args.dist).resolve()
    executables = [dist / name for name in release_manifest.ASSETS]
    server_zip = dist / "adb-team-server.zip"
    missing = [path.name for path in executables + [server_zip]
               if not path.is_file()]
    if missing:
        raise SystemExit("缺少发布文件：%s" % ", ".join(missing))

    with tempfile.TemporaryDirectory(prefix="adb-team-gitee-") as folder:
        work = Path(folder)
        run("git", "init", cwd=work)
        run("git", "config", "user.name", "AdbTeam Release", cwd=work)
        run("git", "config", "user.email", "release@adb-team.local", cwd=work)
        run("git", "checkout", "--orphan", "release-assets", cwd=work)
        manifest_assets = {}
        archive_names = []
        for executable in executables:
            archive_name = executable.stem + ".zip"
            archive_path = work / archive_name
            with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED,
                                 compresslevel=9) as archive:
                archive.write(executable, executable.name)
            parts = []
            with archive_path.open("rb") as source:
                index = 1
                while True:
                    chunk = source.read(args.chunk_size)
                    if not chunk:
                        break
                    part_name = "%s.part%03d" % (archive_name, index)
                    part_path = work / part_name
                    part_path.write_bytes(chunk)
                    parts.append({
                        "url": "%s/%s" % (args.asset_base_url.rstrip("/"), part_name),
                        "sha256": sha256(part_path),
                        "size": len(chunk),
                    })
                    archive_names.append(part_name)
                    index += 1
            manifest_assets[executable.name] = {
                "url": parts[0]["url"],
                "sha256": sha256(executable),
                "size": executable.stat().st_size,
                "archive_member": executable.name,
                "archive_sha256": sha256(archive_path),
                "archive_size": archive_path.stat().st_size,
                "parts": parts,
            }
        shutil.copy2(server_zip, work / server_zip.name)
        manifest = {"version": version, "notes": notes,
                    "assets": manifest_assets,
                    "server_package": release_manifest.asset_record_at(
                        args.asset_base_url, server_zip)}
        (work / "update.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        run("git", "add", "update.json", server_zip.name, *archive_names, cwd=work)
        run("git", "commit", "-m", "更新 Gitee 发布包 %s" % args.version, cwd=work)
        run("git", "remote", "add", "origin", args.remote, cwd=work)
        run("git", "push", "--force", "origin",
            "HEAD:refs/heads/release-assets", cwd=work)
    print("%s/update.json" % args.asset_base_url.rstrip("/"))


if __name__ == "__main__":
    main()
