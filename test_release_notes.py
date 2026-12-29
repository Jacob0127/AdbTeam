"""Fail-closed update-note synchronization across metadata and release channels."""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import publish_gitee_assets
import release_manifest
import release_notes
import team_update
import verify_release_notes
from version import APP_VERSION


ROOT = Path(__file__).resolve().parent
CANDIDATE_NOTE = (
    "客户端与管理端新增/编辑服务器配置时，按回车即可校验并保存；"
    "修复回车直接退出未保存的问题。"
)


class ReleaseNotesGateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_versioned_metadata_has_current_and_proposed_update_notes(self):
        stored = release_notes.load_release_notes()
        self.assertIn(APP_VERSION, stored)
        self.assertEqual(release_notes.require_update_notes("1.1.40"),
                         CANDIDATE_NOTE)

    def test_missing_blank_generic_and_mismatched_notes_fail_closed(self):
        cases = ({"1.2.3": ""}, {"1.2.3": "   \n"}, {"1.2.3": "包含稳定性与体验改进。"},
                 {"1.2.3": "abc"},
                 {"1.2.3": "Full Changelog: https://github.com/a/b/compare/v1...v2"},
                 {"1.2.3": "https://github.com/a/b/compare/v1...v2"})
        with tempfile.TemporaryDirectory(prefix="adbtool-notes-") as folder:
            for index, payload in enumerate(cases):
                with self.subTest(payload=payload):
                    path = Path(folder) / ("notes-%s.json" % index)
                    path.write_text(json.dumps(payload, ensure_ascii=False),
                                    encoding="utf-8")
                    with self.assertRaises(release_notes.ReleaseNotesError):
                        release_notes.require_update_notes("1.2.3", path)
        with self.assertRaises(release_notes.ReleaseNotesError):
            release_notes.require_update_notes("9.9.9")
        with self.assertRaises(release_notes.ReleaseNotesError):
            release_notes.require_supplied_notes("1.1.40", "mistaken release note")
        with tempfile.TemporaryDirectory(prefix="adbtool-reused-note-") as folder:
            path = Path(folder) / "reused.json"
            path.write_text(json.dumps({
                "1.2.3": "修复长期存在的登录稳定性问题。",
                "1.2.4": "修复长期存在的登录稳定性问题。",
            }, ensure_ascii=False), encoding="utf-8")
            with self.assertRaisesRegex(release_notes.ReleaseNotesError, "复用"):
                release_notes.require_update_notes("1.2.3", path)

    def test_github_workflow_uses_metadata_note_for_description_and_manifest(self):
        workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(
            encoding="utf-8")
        self.assertNotIn("--generate-notes", workflow)
        self.assertNotIn("修复 Windows 深色系统", workflow)
        self.assertIn("require_update_notes(APP_VERSION)", workflow)
        self.assertIn("--notes $notes", workflow)
        self.assertIn(
            "python release_manifest.py --version $version --tag $env:GITHUB_REF_NAME --dist dist",
            workflow)
        self.assertIn("python verify_release_notes.py", workflow)
        self.assertIn("gh release view", workflow)
        self.assertIn("--require-github", workflow)

    def _fake_dist(self, folder):
        dist = Path(folder) / "dist"
        dist.mkdir()
        (dist / "AdbForwardTeam.exe").write_bytes(b"candidate-client")
        (dist / "AdbForwardAdmin.exe").write_bytes(b"candidate-admin")
        (dist / "adb-team-server.zip").write_bytes(b"candidate-server")
        return dist

    def test_both_manifest_builders_emit_the_same_complete_note(self):
        with tempfile.TemporaryDirectory(prefix="adbtool-manifests-") as folder:
            dist = self._fake_dist(folder)
            github = release_manifest.build_manifest(
                "owner/repo", "v1.1.40", "1.1.40", dist)
            gitee = release_manifest.build_manifest(
                "owner/repo", "v1.1.40", "1.1.40", dist,
                asset_base_url="https://gitee.com/jacob0127/AdbTeam/raw/release-assets")
            self.assertEqual(json.loads(github.read_text(encoding="utf-8"))["notes"],
                             CANDIDATE_NOTE)
            gitee_data = json.loads(gitee.read_text(encoding="utf-8"))
            self.assertEqual(gitee_data["notes"], CANDIDATE_NOTE)
            self.assertEqual(gitee_data["version"], "1.1.40")
            self.assertTrue(gitee_data["assets"]["AdbForwardTeam.exe"]["url"].startswith(
                "https://gitee.com/jacob0127/AdbTeam/raw/release-assets/"))
            with self.assertRaises(release_notes.ReleaseNotesError):
                release_manifest.build_manifest(
                    "owner/repo", "v1.1.40", "1.1.40", dist,
                    notes="different note", output=Path(folder) / "rejected.json")
            self.assertFalse((Path(folder) / "rejected.json").exists())
            with self.assertRaisesRegex(release_notes.ReleaseNotesError, "标签"):
                release_manifest.build_manifest(
                    "owner/repo", "v1.1.39", "1.1.40", dist,
                    output=Path(folder) / "tag-mismatch.json")
            self.assertFalse((Path(folder) / "tag-mismatch.json").exists())

    def test_gitee_publisher_refuses_missing_or_mismatched_metadata(self):
        self.assertEqual(publish_gitee_assets.required_update_notes(
            "1.1.40", CANDIDATE_NOTE), CANDIDATE_NOTE)
        with self.assertRaises(release_notes.ReleaseNotesError):
            publish_gitee_assets.required_update_notes("1.1.40", "different note")
        with self.assertRaises(release_notes.ReleaseNotesError):
            publish_gitee_assets.required_update_notes("9.9.9")

    def test_gitee_release_assets_manifest_contains_exact_note(self):
        with tempfile.TemporaryDirectory(prefix="adbtool-gitee-local-") as folder:
            dist = self._fake_dist(folder)
            remote = Path(folder) / "release-assets.git"
            subprocess.run(["git", "init", "--bare", str(remote)], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            env = os.environ.copy()
            env["PYTHONIOENCODING"] = "utf-8"
            canonical_note = release_notes.require_update_notes(APP_VERSION)
            completed = subprocess.run(
                [sys.executable, str(ROOT / "publish_gitee_assets.py"),
                 "--version", APP_VERSION, "--dist", str(dist),
                 "--remote", str(remote), "--chunk-size", "8",
                 "--asset-base-url", "https://gitee.com/example/release-assets"],
                cwd=ROOT, env=env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=60)
            self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
            update = subprocess.run(
                ["git", "--git-dir", str(remote), "show",
                 "refs/heads/release-assets:update.json"],
                check=True, capture_output=True, text=True, encoding="utf-8",
                errors="replace")
            manifest = json.loads(update.stdout)
            self.assertEqual(manifest["version"], APP_VERSION)
            self.assertEqual(manifest["notes"], canonical_note)
            self.assertEqual(
                manifest["assets"]["AdbForwardTeam.exe"]["sha256"],
                hashlib.sha256(b"candidate-client").hexdigest())
            self.assertIn("parts", manifest["assets"]["AdbForwardTeam.exe"])

    def test_cli_generators_refuse_a_version_different_from_the_build(self):
        with tempfile.TemporaryDirectory(prefix="adbtool-version-gate-") as folder:
            dist = self._fake_dist(folder)
            for script in ("release_manifest.py", "publish_gitee_assets.py"):
                with self.subTest(script=script):
                    arguments = [sys.executable, str(ROOT / script),
                                 "--version", "9.9.9", "--dist", str(dist)]
                    if script == "release_manifest.py":
                        arguments += ["--repository", "owner/repo", "--tag", "v9.9.9"]
                    completed = subprocess.run(
                        arguments,
                        cwd=ROOT, capture_output=True, text=True,
                        encoding="utf-8", errors="replace", timeout=30)
                    self.assertNotEqual(completed.returncode, 0)
                    self.assertIn("程序构建版本", completed.stderr)
            self.assertFalse((dist / "update.json").exists())

    def _valid_manifest(self, note):
        payload = b"update executable"
        digest = hashlib.sha256(payload).hexdigest()
        data = {"version": "1.1.40", "assets": {}}
        if note is not None:
            data["notes"] = note
        for name in ("AdbForwardTeam.exe", "AdbForwardAdmin.exe"):
            data["assets"][name] = {
                "url": team_update.GITEE_ASSET_BASE + "/" + name,
                "sha256": digest,
                "size": len(payload),
            }
        return data

    def test_update_client_rejects_missing_and_overlong_notes(self):
        normalized = team_update.normalize_manifest(self._valid_manifest(CANDIDATE_NOTE))
        self.assertEqual(normalized["notes"], CANDIDATE_NOTE)
        with self.assertRaisesRegex(team_update.UpdateError, "缺少用户更新说明"):
            team_update.normalize_manifest(self._valid_manifest(None))
        with self.assertRaisesRegex(team_update.UpdateError, "缺少用户更新说明"):
            team_update.normalize_manifest(self._valid_manifest("  "))
        with self.assertRaisesRegex(team_update.UpdateError, "用户更新说明过长"):
            team_update.normalize_manifest(self._valid_manifest("x" * 20001))

    def test_post_release_gate_requires_exact_version_and_note_in_every_channel(self):
        github_release = {
            "tagName": "v1.1.40", "body": CANDIDATE_NOTE,
            "isDraft": False, "isPrerelease": False,
        }
        manifest = self._valid_manifest(CANDIDATE_NOTE)
        self.assertEqual(verify_release_notes.verify_release(
            "1.1.40", github_releases=[("published-release", github_release)],
            manifests=[("github-update.json", manifest),
                       ("gitee-update.json", manifest)],
            require_github=True), CANDIDATE_NOTE)

        wrong_version = dict(manifest, version="1.1.41")
        with self.assertRaisesRegex(verify_release_notes.VerificationError, "版本"):
            verify_release_notes.verify_release(
                "1.1.40", manifests=[("wrong-version", wrong_version)])
        with self.assertRaisesRegex(verify_release_notes.VerificationError, "描述"):
            verify_release_notes.verify_release(
                "1.1.40", github_releases=[(
                    "brief-body", dict(github_release, body="compare link"))],
                require_github=True)
        with self.assertRaisesRegex(verify_release_notes.VerificationError, "缺少"):
            verify_release_notes.verify_release(
                "1.1.40", manifests=[(
                    "blank-note", dict(manifest, notes="  "))])
        with self.assertRaisesRegex(verify_release_notes.VerificationError, "GitHub"):
            verify_release_notes.verify_release(
                "1.1.40", manifests=[("gitee-only", manifest)], require_github=True)

    def test_post_release_cli_reads_actual_release_and_manifest_files(self):
        with tempfile.TemporaryDirectory(prefix="adbtool-verify-") as folder:
            dist = self._fake_dist(folder)
            manifest_path = release_manifest.build_manifest(
                "owner/repo", "v1.1.40", "1.1.40", dist)
            release_path = Path(folder) / "release.json"
            release_path.write_text(json.dumps({
                "tagName": "v1.1.40", "body": CANDIDATE_NOTE,
                "isDraft": False, "isPrerelease": False,
            }, ensure_ascii=False), encoding="utf-8")
            completed = subprocess.run(
                [sys.executable, str(ROOT / "verify_release_notes.py"),
                 "--version", "1.1.40", "--require-github",
                 "--github-release-json", str(release_path),
                 "--manifest", str(manifest_path)],
                cwd=ROOT, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30)
            self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
            self.assertIn("更新说明一致", completed.stdout)
            self.assertIn(CANDIDATE_NOTE, completed.stdout)

    def test_update_dialog_shows_the_complete_manifest_note_verbatim(self):
        class IgnoredSignal:
            def connect(self, *args):
                pass

        checker = SimpleNamespace(signals=SimpleNamespace(
            progress=IgnoredSignal(), downloaded=IgnoredSignal(), failed=IgnoredSignal()))
        dialog = team_update.UpdateDialog(
            checker, {"version": "1.1.40", "notes": CANDIDATE_NOTE})
        try:
            labels = [widget.text() for widget in dialog.findChildren(team_update.QLabel)]
            self.assertIn(CANDIDATE_NOTE, labels)
        finally:
            dialog.abort()
            dialog.deleteLater()


if __name__ == "__main__":
    unittest.main(verbosity=2)
