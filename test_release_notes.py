"""Fail-closed update-note synchronization across metadata and release channels."""
import copy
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
import delivery_evidence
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
VERIFIED_CANDIDATE_SHA256 = (
    "4600c2b822fdce81a261eea4dd5c6878232c9f772d52a845ddfa3ee5aad72541"
)
VERIFIED_METADATA_LF_SHA256 = (
    "35e6b9b291eebbacaedbf309e89b328aa82770a2bfe64ec2f6e3d5e9aeba58be"
)
VERIFIED_HISTORY_LF_SHA256 = (
    "9fbd5945921e1538a2f3b8c17450d37bc9f5aaed36dde4714c4e7efdc8533681"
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
        self.assertEqual(len(CANDIDATE_NOTE), 45)
        self.assertEqual(len(CANDIDATE_NOTE.encode("utf-8")), 133)
        self.assertEqual(len(VERIFIED_CANDIDATE_SHA256), 64)
        self.assertEqual(release_notes.note_sha256(CANDIDATE_NOTE),
                         VERIFIED_CANDIDATE_SHA256)
        self.assertEqual(release_notes.verify_note_digest(
            "1.1.40", CANDIDATE_NOTE, VERIFIED_CANDIDATE_SHA256),
            VERIFIED_CANDIDATE_SHA256)

    def test_digest_transcription_rejects_truncated_wrong_and_nonlowercase_values(self):
        wrong = (
            VERIFIED_CANDIDATE_SHA256[:-1],
            VERIFIED_CANDIDATE_SHA256[:-4],
            VERIFIED_CANDIDATE_SHA256[:-1] + "0",
            VERIFIED_CANDIDATE_SHA256.upper(),
            "ddfa3ee5aad72541",
        )
        for value in wrong:
            with self.subTest(value=value):
                with self.assertRaises(release_notes.ReleaseNotesError):
                    release_notes.verify_note_digest(
                        "1.1.40", CANDIDATE_NOTE, value)

    def test_evidence_hash_transcriptions_match_canonical_source_and_artifacts(self):
        evidence = (ROOT / "ENTER_SAVE_UPDATE.md").read_text(encoding="utf-8")
        manifest = delivery_evidence.load_manifest()
        self.assertEqual(manifest["application_version"], APP_VERSION)
        self.assertEqual(manifest["proposed_update_version"], "1.1.40")
        delivery_evidence.validate_evidence(evidence, manifest)
        self.assertIn(VERIFIED_CANDIDATE_SHA256, evidence)
        metadata_hash = release_notes.canonical_lf_sha256(
            (ROOT / "release_notes.json").read_bytes())
        self.assertEqual(len(metadata_hash), 64)
        self.assertEqual(metadata_hash, VERIFIED_METADATA_LF_SHA256)
        self.assertIn(metadata_hash, evidence)
        history_hash = release_notes.canonical_lf_sha256(
            (ROOT / "release_history.json").read_bytes())
        self.assertEqual(history_hash, VERIFIED_HISTORY_LF_SHA256)
        self.assertIn(history_hash, evidence)
        if delivery_evidence.delivered_mode():
            observations = delivery_evidence.inspect_artifacts(
                ROOT / "dist", manifest, require_delivery_match=True)
            self.assertTrue(all(item["matches_delivery"]
                                for item in observations.values()))
        # Normal mode is an independent build/rebuild. PackagedAssetTests
        # validates its selftests, manifest shape, and trimmed runtime; bytes
        # from PyInstaller/ZIP wrappers are explicitly allowed to differ from
        # the historical delivered set.

    def test_delivery_rebuild_and_strict_modes_accept_only_the_right_bytes(self):
        for value in ("", "0", "independent"):
            self.assertFalse(delivery_evidence.delivered_mode(
                {delivery_evidence.VERIFY_ENV: value}))
        for value in ("1", "delivered", "strict"):
            self.assertTrue(delivery_evidence.delivered_mode(
                {delivery_evidence.VERIFY_ENV: value}))
        with self.assertRaises(delivery_evidence.DeliveryEvidenceError):
            delivery_evidence.delivered_mode({delivery_evidence.VERIFY_ENV: "maybe"})

        delivered_bytes = b"historical delivered bytes"
        rebuilt_bytes = b"independent rebuilt bytes"
        fixture = {
            "schema": 1, "application_version": "1.1.40",
            "proposed_update_version": "1.1.40",
            "artifacts": {
                name: {"size": len(delivered_bytes),
                       "sha256": hashlib.sha256(delivered_bytes).hexdigest()}
                for name in delivery_evidence.ARTIFACTS
            },
        }
        manifest = delivery_evidence.validate_manifest(fixture)
        with tempfile.TemporaryDirectory(prefix="adbtool-artifact-mode-") as folder:
            dist = Path(folder)
            for name in delivery_evidence.ARTIFACTS:
                (dist / name).write_bytes(delivered_bytes)
            strict = delivery_evidence.inspect_artifacts(
                dist, manifest, require_delivery_match=True)
            self.assertTrue(all(item["matches_delivery"] for item in strict.values()))

            for name in delivery_evidence.ARTIFACTS:
                (dist / name).write_bytes(rebuilt_bytes)
            independent = delivery_evidence.inspect_artifacts(
                dist, manifest, require_delivery_match=False)
            self.assertTrue(all(not item["matches_delivery"]
                                for item in independent.values()))
            for item in independent.values():
                self.assertEqual(len(item["sha256"]), 64)
            with self.assertRaisesRegex(delivery_evidence.DeliveryEvidenceError,
                                        "不匹配已交付字节"):
                delivery_evidence.inspect_artifacts(
                    dist, manifest, require_delivery_match=True)
            (dist / "AdbForwardTeam.exe").unlink()
            with self.assertRaisesRegex(delivery_evidence.DeliveryEvidenceError,
                                        "缺少交付产物"):
                delivery_evidence.inspect_artifacts(
                    dist, manifest, require_delivery_match=False)

    def test_delivery_hash_mutations_and_truncated_transcriptions_fail(self):
        manifest = delivery_evidence.load_manifest()
        evidence = (ROOT / "ENTER_SAVE_UPDATE.md").read_text(encoding="utf-8")
        delivery_evidence.validate_evidence(evidence, manifest)
        for name in delivery_evidence.ARTIFACTS:
            actual = manifest["artifacts"][name]["sha256"]
            for bad in (actual[:-1], actual.upper()):
                mutated = copy.deepcopy(manifest)
                mutated["artifacts"][name]["sha256"] = bad
                with self.subTest(name=name, bad=bad):
                    with self.assertRaisesRegex(delivery_evidence.DeliveryEvidenceError,
                                                "64 位"):
                        delivery_evidence.validate_manifest(mutated)
            wrong = copy.deepcopy(manifest)
            replacement = ("0" if actual[0] != "0" else "1") + actual[1:]
            wrong["artifacts"][name]["sha256"] = replacement
            validated = delivery_evidence.validate_manifest(wrong)
            with self.subTest(name=name, mode="manifest-mutation"):
                with self.assertRaisesRegex(delivery_evidence.DeliveryEvidenceError,
                                            "篡改|绑定|缺少"):
                    delivery_evidence.validate_evidence(evidence, validated)
            mutated_evidence = evidence.replace(actual, replacement)
            with self.subTest(name=name, mode="evidence-mutation"):
                with self.assertRaisesRegex(delivery_evidence.DeliveryEvidenceError,
                                            "篡改|绑定|缺少"):
                    delivery_evidence.validate_evidence(mutated_evidence, manifest)

    def test_delivery_manifest_rejects_bool_float_numeric_and_wrong_versions(self):
        manifest = delivery_evidence.load_manifest()
        self.assertIs(type(manifest["schema"]), int)
        self.assertIs(type(manifest["application_version"]), str)
        self.assertIs(type(manifest["proposed_update_version"]), str)
        self.assertEqual(manifest["application_version"], "1.1.40")
        self.assertEqual(manifest["proposed_update_version"], "1.1.40")

        for value in (False, True, 0, 2, 1.0, "1", None, [], {}):
            mutated = copy.deepcopy(manifest)
            mutated["schema"] = value
            with self.subTest(field="schema", value=value):
                with self.assertRaisesRegex(delivery_evidence.DeliveryEvidenceError,
                                            "schema"):
                    delivery_evidence.validate_manifest(mutated)

        version_cases = {
            "application_version": (
                "", "1", "1.1.x", "v1.1.40", "1..40", "1.1.38", "1.1.39", "1.1.41",
                1.139, 1.14, 1.0, True, False, None, [], {}),
            "proposed_update_version": (
                "", "1", "1.1.x", "v1.1.40", "1..40", "1.1.39", "1.1.41",
                1.14, 1.40, 1.0, True, False, None, [], {}),
        }
        for field, values in version_cases.items():
            for value in values:
                mutated = copy.deepcopy(manifest)
                mutated[field] = value
                with self.subTest(field=field, value=value):
                    with self.assertRaises(delivery_evidence.DeliveryEvidenceError):
                        delivery_evidence.validate_manifest(mutated)

        for name in delivery_evidence.ARTIFACTS:
            for field, value in (("sha256", 123), ("sha256", True),
                                 ("sha256", None), ("sha256", []),
                                 ("size", True), ("size", 1.0), ("size", "12")):
                mutated = copy.deepcopy(manifest)
                mutated["artifacts"][name][field] = value
                with self.subTest(name=name, field=field, value=value):
                    with self.assertRaises(delivery_evidence.DeliveryEvidenceError):
                        delivery_evidence.validate_manifest(mutated)

    def test_delivery_evidence_rejects_swaps_duplicates_extensions_and_moves(self):
        manifest = delivery_evidence.load_manifest()
        evidence = (ROOT / "ENTER_SAVE_UPDATE.md").read_text(encoding="utf-8")
        team_hash = manifest["artifacts"]["AdbForwardTeam.exe"]["sha256"]
        admin_hash = manifest["artifacts"]["AdbForwardAdmin.exe"]["sha256"]
        team_row = next(line for line in evidence.splitlines()
                        if line.startswith("|") and "/dist/AdbForwardTeam.exe" in line
                        and team_hash in line)
        admin_row = next(line for line in evidence.splitlines()
                         if line.startswith("|") and "/dist/AdbForwardAdmin.exe" in line
                         and admin_hash in line)

        swapped = evidence.replace(team_hash, "__TEAM_DIGEST__").replace(
            admin_hash, team_hash).replace("__TEAM_DIGEST__", admin_hash)
        moved_rows = evidence.replace(team_row, "__TEAM_ROW__").replace(
            admin_row, team_row).replace("__TEAM_ROW__", admin_row)
        cases = {
            "swap-digests": swapped,
            "move-rows": moved_rows,
            "duplicate-row": evidence.replace(team_row, team_row + "\n" + team_row),
            "repeat-token-outside-table": evidence + "\n" + team_hash,
            "duplicate-team-token-in-admin-row": evidence.replace(admin_hash, team_hash),
        }
        for name, digest in (("AdbForwardTeam.exe", team_hash),
                             ("AdbForwardAdmin.exe", admin_hash),
                             ("adb-team-server.zip",
                              manifest["artifacts"]["adb-team-server.zip"]["sha256"])):
            replacement = ("0" if digest[0] != "0" else "1") + digest[1:]
            cases.update({
                name + "-63-hex": evidence.replace(digest, digest[:-1]),
                name + "-65-hex-suffix0": evidence.replace(digest, digest + "0"),
                name + "-66-hex-suffix00": evidence.replace(digest, digest + "00"),
                name + "-prefix-hex-a": evidence.replace(digest, "a" + digest),
                name + "-prefix-nonhex-x": evidence.replace(digest, "x" + digest),
                name + "-suffix-nonhex-z": evidence.replace(digest, digest + "z"),
                name + "-uppercase": evidence.replace(digest, digest.upper()),
                name + "-wrong-valid64": evidence.replace(digest, replacement),
            })
        for label, mutated in cases.items():
            with self.subTest(mutation=label):
                with self.assertRaises(delivery_evidence.DeliveryEvidenceError):
                    delivery_evidence.validate_evidence(mutated, manifest)

    def test_crlf_materialization_normalizes_to_pinned_canonical_lf_blob(self):
        attributes = (ROOT / ".gitattributes").read_text(encoding="utf-8").splitlines()
        for contract in ("release_notes.json text eol=lf",
                         "release_history.json text eol=lf",
                         "release_notes.py text eol=lf",
                         "delivered_artifacts.json text eol=lf",
                         "delivery_evidence.py text eol=lf",
                         "ENTER_SAVE_UPDATE.md text eol=lf"):
            self.assertIn(contract, attributes)
        source = release_notes.canonical_lf_bytes(
            (ROOT / "release_notes.json").read_bytes())
        self.assertEqual(len(source), 588)
        simulated_crlf = source.replace(b"\n", b"\r\n")
        self.assertEqual(len(simulated_crlf), 592)
        normalized = release_notes.canonical_lf_bytes(simulated_crlf)
        self.assertEqual(normalized, source)
        self.assertEqual(len(normalized), 588)
        self.assertEqual(release_notes.canonical_lf_sha256(simulated_crlf),
                         VERIFIED_METADATA_LF_SHA256)
        corrupted = release_notes.canonical_lf_bytes(
            simulated_crlf.replace(b'"1.1.40"', b'"1.1.41"'))
        self.assertNotEqual(
            hashlib.sha256(corrupted).hexdigest(), VERIFIED_METADATA_LF_SHA256)
        with self.assertRaisesRegex(release_notes.ReleaseNotesError, "未成对"):
            release_notes.canonical_lf_sha256(b'{"broken\rvalue": true}')

    def test_pinned_history_rejects_reused_v1138_and_v1139_text(self):
        history = release_notes.load_release_history()
        self.assertEqual(set(history), {"1.1.38", "1.1.39", "1.1.40"})
        self.assertEqual(release_notes.note_sha256(history["1.1.38"]),
                         "d3ee1729763d4ac6433de3013d8fd4006022528e1fe6e4c116a075799f14a53e")
        self.assertEqual(release_notes.note_sha256(history["1.1.39"]),
                         "bef0423d0ccb7bf5a25a4abdb9e77ddfc65542225e7770bb1d80d9e80fa280fe")
        self.assertEqual(release_notes.note_sha256(history["1.1.40"]),
                         VERIFIED_CANDIDATE_SHA256)
        current = json.loads(release_notes.NOTES_PATH.read_text(encoding="utf-8"))
        for previous in ("1.1.38", "1.1.39"):
            with self.subTest(previous=previous), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "reused-history.json"
                changed = dict(current)
                changed["1.1.40"] = history[previous]
                path.write_text(json.dumps(changed, ensure_ascii=False),
                                encoding="utf-8")
                with self.assertRaisesRegex(release_notes.ReleaseNotesError, "历史版本"):
                    release_notes.require_update_notes("1.1.40", path)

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
        self.assertIn("PYTHONIOENCODING: utf-8", workflow)
        self.assertIn("--notes-file $notesFile", workflow)
        self.assertIn("RELEASE_NOTE_FILE", workflow)
        self.assertNotIn("--notes $notes", workflow)
        self.assertIn(
            "python release_manifest.py --version $version --tag $env:GITHUB_REF_NAME --dist dist",
            workflow)
        self.assertIn("python verify_release_notes.py", workflow)
        self.assertIn("gh release view", workflow)
        self.assertIn("--require-github-release", workflow)
        self.assertIn("--require-github-manifest", workflow)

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
                 "--remote", str(remote), "--chunk-size", "8"],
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
            github_path = release_manifest.build_manifest(
                "Jacob0127/AdbTeam", "v" + APP_VERSION, APP_VERSION, dist)
            github_manifest = json.loads(github_path.read_text(encoding="utf-8"))
            self.assertEqual(verify_release_notes.verify_release(
                APP_VERSION,
                github_releases=[("local-release-fixture", {
                    "tagName": "v" + APP_VERSION, "body": canonical_note,
                    "isDraft": False, "isPrerelease": False})],
                manifests=[("github-update.json", github_manifest),
                           ("gitee-update.json", manifest)]), canonical_note)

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

    def _github_manifest(self, note, version="1.1.40"):
        payloads = {
            "AdbForwardTeam.exe": b"candidate-client",
            "AdbForwardAdmin.exe": b"candidate-admin",
            "adb-team-server.zip": b"candidate-server",
        }
        assets = {
            name: {
                "url": "%sv%s/%s" % (verify_release_notes.GITHUB_ASSET_ROOT,
                                      version, name),
                "sha256": hashlib.sha256(payloads[name]).hexdigest(),
                "size": len(payloads[name]),
            }
            for name in ("AdbForwardTeam.exe", "AdbForwardAdmin.exe")
        }
        package = payloads["adb-team-server.zip"]
        return {
            "version": version, "notes": note, "assets": assets,
            "server_package": {
                "url": "%sv%s/adb-team-server.zip" %
                       (verify_release_notes.GITHUB_ASSET_ROOT, version),
                "sha256": hashlib.sha256(package).hexdigest(),
                "size": len(package),
            },
        }

    def _gitee_manifest(self, note, version="1.1.40"):
        github = self._github_manifest(note, version)
        assets = {}
        for name in ("AdbForwardTeam.exe", "AdbForwardAdmin.exe"):
            archive = b"compressed-" + name.encode("ascii") + b"-archive-payload"
            split = len(archive) // 2
            chunks = (archive[:split], archive[split:])
            stem = Path(name).stem
            parts = [{
                "url": "%s%s.zip.part%03d" %
                       (verify_release_notes.GITEE_ASSET_ROOT, stem, index),
                "sha256": hashlib.sha256(chunk).hexdigest(),
                "size": len(chunk),
            } for index, chunk in enumerate(chunks, start=1)]
            assets[name] = {
                "url": parts[0]["url"],
                "sha256": github["assets"][name]["sha256"],
                "size": github["assets"][name]["size"],
                "archive_member": name,
                "archive_sha256": hashlib.sha256(archive).hexdigest(),
                "archive_size": len(archive),
                "parts": parts,
            }
        package = github["server_package"]
        return {
            "version": version, "notes": note, "assets": assets,
            "server_package": {
                "url": verify_release_notes.GITEE_ASSET_ROOT + "adb-team-server.zip",
                "sha256": package["sha256"], "size": package["size"],
            },
        }

    def test_post_release_gate_requires_exact_version_and_note_in_every_channel(self):
        github_release = {
            "tagName": "v1.1.40", "body": CANDIDATE_NOTE,
            "isDraft": False, "isPrerelease": False,
        }
        github_manifest = self._github_manifest(CANDIDATE_NOTE)
        gitee_manifest = self._gitee_manifest(CANDIDATE_NOTE)
        self.assertEqual(verify_release_notes.verify_release(
            "1.1.40", github_releases=[("published-release", github_release)],
            manifests=[("github-update.json", github_manifest),
                       ("gitee-update.json", gitee_manifest)]),
            CANDIDATE_NOTE)

        wrong_version = dict(github_manifest, version="1.1.41")
        with self.assertRaisesRegex(verify_release_notes.VerificationError, "版本"):
            verify_release_notes.verify_release(
                "1.1.40", manifests=[("wrong-version", wrong_version)])
        with self.assertRaisesRegex(verify_release_notes.VerificationError, "描述"):
            verify_release_notes.verify_release(
                "1.1.40", github_releases=[(
                    "brief-body", dict(github_release, body="compare link"))],
                manifests=[("github-update.json", github_manifest),
                           ("gitee-update.json", gitee_manifest)])
        with self.assertRaisesRegex(verify_release_notes.VerificationError, "缺少"):
            verify_release_notes.verify_release(
                "1.1.40", manifests=[(
                    "blank-note", dict(gitee_manifest, notes=""))])

    def test_post_release_gate_rejects_missing_channels_and_incomplete_manifests(self):
        release = {
            "tagName": "v1.1.40", "body": CANDIDATE_NOTE,
            "isDraft": False, "isPrerelease": False,
        }
        github = self._github_manifest(CANDIDATE_NOTE)
        gitee = self._gitee_manifest(CANDIDATE_NOTE)
        cases = []
        cases.append(("missing-gitee", [("github-update.json", github)], "Gitee"))
        cases.append(("missing-github-manifest", [("gitee-update.json", gitee)],
                      "GitHub update.json"))
        cases.append(("missing-all-manifests", [], "GitHub update.json"))
        cases.append(("notes-only", [("notes-only", {
            "version": "1.1.40", "notes": CANDIDATE_NOTE})], "assets"))

        no_server = copy.deepcopy(github)
        del no_server["server_package"]
        cases.append(("github-missing-server-package", [("changed", no_server)],
                      "缺少字段"))

        evil_url = copy.deepcopy(github)
        evil_url["assets"]["AdbForwardTeam.exe"]["url"] = "https://evil.example/team.exe"
        cases.append(("untrusted-url", [("changed", evil_url)], "受信任"))

        short_hash = copy.deepcopy(github)
        short_hash["assets"]["AdbForwardTeam.exe"]["sha256"] = "a" * 63
        cases.append(("truncated-hash", [("changed", short_hash)], "64 位"))

        zero_size = copy.deepcopy(github)
        zero_size["assets"]["AdbForwardAdmin.exe"]["size"] = 0
        cases.append(("zero-size", [("changed", zero_size)], "大小"))

        wrong_part_url = copy.deepcopy(gitee)
        wrong_part_url["assets"]["AdbForwardTeam.exe"]["parts"][1]["url"] = (
            "https://gitee.com/evil/release-assets/AdbForwardTeam.zip.part002")
        cases.append(("untrusted-part-url", [("changed", wrong_part_url)], "权威地址"))

        wrong_part_sum = copy.deepcopy(gitee)
        wrong_part_sum["assets"]["AdbForwardTeam.exe"]["archive_size"] += 1
        cases.append(("parts-size-mismatch", [("changed", wrong_part_sum)],
                      "分片总大小"))

        wrong_archive_member = copy.deepcopy(gitee)
        wrong_archive_member["assets"]["AdbForwardAdmin.exe"]["archive_member"] = "other.exe"
        cases.append(("wrong-archive-member", [("changed", wrong_archive_member)],
                      "archive_member"))

        cross_mismatch = copy.deepcopy(gitee)
        cross_mismatch["assets"]["AdbForwardTeam.exe"]["sha256"] = "0" * 64
        cases.append(("cross-channel-hash-mismatch", [("github", github),
                      ("changed", cross_mismatch)], "不一致"))

        for label, supplied, expected in cases:
            with self.subTest(case=label):
                with self.assertRaisesRegex(
                        verify_release_notes.VerificationError, expected):
                    verify_release_notes.verify_release(
                        "1.1.40", github_releases=[("actual-release", release)],
                        manifests=supplied)

    def test_post_release_cli_reads_actual_release_and_manifest_files(self):
        with tempfile.TemporaryDirectory(prefix="adbtool-verify-") as folder:
            github_path = Path(folder) / "github-update.json"
            gitee_path = Path(folder) / "gitee-update.json"
            github_path.write_text(json.dumps(
                self._github_manifest(CANDIDATE_NOTE), ensure_ascii=False), encoding="utf-8")
            gitee_path.write_text(json.dumps(
                self._gitee_manifest(CANDIDATE_NOTE), ensure_ascii=False), encoding="utf-8")
            release_path = Path(folder) / "release.json"
            release_path.write_text(json.dumps({
                "tagName": "v1.1.40", "body": CANDIDATE_NOTE,
                "isDraft": False, "isPrerelease": False,
            }, ensure_ascii=False), encoding="utf-8")
            arguments = [sys.executable, str(ROOT / "verify_release_notes.py"),
                         "--version", "1.1.40",
                         "--require-github-release", "--require-github-manifest",
                         "--require-gitee-manifest",
                         "--github-release-json", str(release_path),
                         "--manifest", str(github_path), "--manifest", str(gitee_path)]
            completed = subprocess.run(
                arguments,
                cwd=ROOT, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30)
            self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
            self.assertIn("完整发布描述/清单", completed.stdout)
            self.assertIn(CANDIDATE_NOTE, completed.stdout)
            partial = subprocess.run(
                [sys.executable, str(ROOT / "verify_release_notes.py"),
                 "--version", "1.1.40", "--github-release-json", str(release_path),
                 "--manifest", str(github_path)],
                cwd=ROOT, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30)
            self.assertNotEqual(partial.returncode, 0)
            self.assertIn("Gitee", partial.stderr)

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
