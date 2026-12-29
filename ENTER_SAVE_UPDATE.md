# Item 160: Enter-to-save and mandatory update notes

## Baseline and root cause

The released v1.1.39 baseline is commit `79cb97bd3e08188ccd5ea1a545979227ccd1340d`, matching `origin/main` and `git rev-parse v1.1.39^{commit}`. The stale local `main` ref was `e589513e66958a6a396cb7cebe7f93f113f8016` (v1.1.35); this independent branch was fast-forwarded to the official release before edits. No tag or remote ref was changed.

Read-only offscreen reproduction used real `QTest.keyClick` Return events on all four v1.1.39 dialogs. Client add/edit immediately returned Accepted via `dialog.done(1)`; validation and persistence happened only after the dialog closed, so invalid input closed first and then raised a separate parent message box. Admin add/edit immediately returned Rejected (`result=0`) with no validation or save.

- Client root cause: every `QLineEdit.returnPressed` was connected directly to `dialog.done(1)`. The dialog accepted before validation, file I/O, or in-memory update.
- Admin root cause: no Return handler and no explicit default button. The first auto-default button was Cancel, so Enter activated cancel.

## Fix and scope

`server_profile_dialog.py` now owns the shared interaction transaction:

- Only Return or keypad Enter without Ctrl/Alt/Meta submits. The event filter consumes press and release before a child or default button sees them; `returnPressed` is no longer a second submission path.
- Auto-repeat key events are ignored. `_submitting` blocks signal re-entry and `_saved` blocks post-accept clicks or calls. One trigger produces at most one write.
- Enter, keypad Enter, and Save first validate and persist; only both succeeding calls `accept()`. Validation failures show a specific inline `dialogError` and preserve all fields and focus. File-write failures show “保存服务器配置失败: ...” and also keep the dialog open. Neither replaces `self.cfg`.
- Save is the only default button (`default=True, autoDefault=True`). Cancel has both flags false. Esc and Cancel still only reject.
- `team_client.py` covers host, name, SSH user, password, SSH port, API port, key path, ADB path, and Save SSH password, preserving hidden shared fields. `team_admin.py` covers host, name, SSH user, password, SSH/API ports, service directory, key path, and Save SSH password, preserving inherited fields. Changing host or SSH port clears a stale fingerprint; other hidden values are retained.
- Both write handlers build a disk copy first and replace `self.cfg` only after the write succeeds. `team_config.save_config` deep-copies and removes plaintext for profiles whose Save SSH password box is unchecked, while retaining transient credentials in memory. Admin persistence refuses to report success in offline mode.
- `test_lightweight.py` fixes a test-only race: its sweep hook signaled before executing the real sweep. It now signals after the sweep returns. Port-pool product code is unchanged.

## Mandatory update note and one source

`release_notes.json` is the version-controlled authoritative source. It retains the published v1.1.39 wording and stages proposed patch v1.1.40 with this exact user-facing text:

> 客户端与管理端新增/编辑服务器配置时，按回车即可校验并保存；修复回车直接退出未保存的问题。

That text is 45 Unicode characters and 133 UTF-8 bytes. Its SHA-256 without a trailing newline is `4600c2b822fdce81a261eea4dd5c6878232c9f772d5a845ddf3ea5aad72541`. Repository user-facing prose is Chinese; no separately maintained English summary or translation is present. The gate is a developer release-process rule documented in README, so no mechanism sentence is appended to the end-user note.

Every projection uses this source:

- GitHub Release body: `.github/workflows/release.yml` resolves `release_notes.require_update_notes(APP_VERSION)` and passes `--notes $notes` to `gh release create`. `--generate-notes` and the old inline literal are removed.
- GitHub update manifest: `release_manifest.py` takes the same literal, requires tag-after-v and manifest versions to match, requires the CLI version to equal `version.APP_VERSION`, and rejects any explicitly supplied `--notes` that differs from the source.
- Gitee update manifest: `publish_gitee_assets.py` performs the same checks before creating a temporary repository, chunking, committing, or pushing. Gitee has no formal Release body in this repository's mechanism; README documents that limit and requires the complete Chinese note in `release-assets/update.json.notes`, never a shortened English summary.
- Client and admin prompts: both use `team_update.normalize_manifest` and `UpdateDialog`. The client now rejects empty or overlong notes and the generic fallback is removed. The dialog displays the complete released `notes` verbatim for both applications.
- Post-release: `verify_release_notes.py` compares actual GitHub Release tag, body, draft/prerelease status, and actual GitHub/Gitee update manifests to the canonical version and text. The workflow automatically reads the just-created GitHub Release and downloaded manifest. Gitee publication is not complete until the same verifier reads the public Gitee update.json. Missing channels, mismatches, empty/link-only descriptions, or unreachable public metadata fail; release data is never edited to match a bad projection.
- `release_notes.py` rejects unknown/malformed versions, blank or too-short notes, generic placeholders, link-only or compare-link-only text, reuse of another version's note, control characters, and more than 20,000 characters.

For proposed v1.1.40, the GitHub body is the exact note above. Both update.json descriptions must contain `"version": "1.1.40"` and `"notes": "<the exact note above>"` plus the final GitHub/Gitee asset URLs, sizes, SHA-256 values, archive metadata, and parts generated from the final 1.1.40 binaries. Those publishable manifests are intentionally deferred to Phase 2.

## Automated acceptance mapping

`test_profile_configuration.py` contributes 16 offscreen Qt tests:

1. Each of eight client fields and each of eight admin fields acts as the focus in turn; Return and keypad Enter alternate. Each case writes exactly once, leaves the main window visible, and reloads all persisted values in a fresh Python interpreter, including protected password.
2. Client and admin add and edit check disk and reload. Edit changes every editable field and checks hidden-field preservation and fingerprint clearing only for host/SSH-port changes.
3. Both applications keep the same dialog open for empty host, nonnumeric API port, out-of-range API/SSH ports. Input remains unchanged, the specific inline error is visible, and neither disk nor in-memory server list changes.
4. Esc and Cancel save nothing in both applications.
5. For both applications, one ordinary Enter writes once; synthetic auto-repeat press/release does not write; re-entrant `submit()` and a default Save click during persistence do not add a write; calls after acceptance are ignored. Save is default and Cancel is not.
6. A simulated disk failure leaves both dialogs open, unsaved, unchanged, and showing the persistence error; Cancel then leaves no partial config.

`test_release_notes.py` contributes 11 tests for the authoritative source, rejection matrix, matching GitHub/Gitee descriptions, a real publisher run against a local bare Git remote, version/build mismatch refusal, client normalization refusal, verbatim prompt, and the post-release verifier.

## Final candidate verification

The local `python` name resolves to an unusable Store alias; verification used the installed interpreter (Python 3.14.6). In PowerShell:

```powershell
$py = "$env:LOCALAPPDATA\Python\bin\python.exe"
$env:QT_QPA_PLATFORM = "offscreen"
$env:PYTHONIOENCODING = "utf-8"
& $py test_team.py
& $py -m compileall -q .
& $py -m pip check
& $py -m PyInstaller --noconfirm AdbForwardTeam.spec
& $py -m PyInstaller --noconfirm AdbForwardAdmin.spec
& $py -m zipfile -c dist\adb-team-server.zip team_server.py team_service.py ai_adb.py README.md
```

- Full suite on the final source tree: `Ran 135 tests in 85.267s`, `OK (skipped=1)`, exit 0. The sole skip is opt-in `Integration.test_real_adb` requiring `TEAM_TEST_ADB=1`. Packaged-asset tests ran against the built EXEs rather than being skipped.
- Compileall: exit 0, empty output. Pip check: `No broken requirements found.`, exit 0.
- Both PyInstaller commands exited 0. The server zip command exited 0.
- Isolated self-tests created fresh temporary USERPROFILE/HOME/TMP/TEMP/APPDATA/LOCALAPPDATA directories, set `PYTHONNOUSERSITE=1`, pointed `PYTHONHOME/PYTHONPATH/_MEIPASS` at nonexistent old runtimes, and launched each EXE with `--self-test -PassThru -Wait -WindowStyle Hidden`. Native Windows mode unset `QT_QPA_PLATFORM`: client exit 0 (16.650 s), admin exit 0 (14.406 s). Offscreen mode: client exit 0 (12.416 s), admin exit 0 (12.171 s). Isolated temp leftovers were zero.
- Two earlier full-suite runs hit the existing port-pool test race described above. After correcting only that notification ordering, both the isolated test and the final 135-test suite passed.

Final candidate artifacts:

| Artifact | Bytes | SHA-256 |
|---|---:|---|
| `C:/Users/admin38/orca/workspaces/adbtool/adbtool-enter-save-update-notes/dist/AdbForwardTeam.exe` | 41,202,752 | `f4575c8ea1995c86a74551876aefc4f14ac7973bb476c0f6342fd870bbfdb278` |
| `C:/Users/admin38/orca/workspaces/adbtool/adbtool-enter-save-update-notes/dist/AdbForwardAdmin.exe` | 41,163,418 | `9f58e0b5aefbdacd7b722b587d7677a6b61f791746e34c13eb78b9a4388384d5` |
| `C:/Users/admin38/orca/workspaces/adbtool/adbtool-enter-save-update-notes/dist/adb-team-server.zip` | 30,475 | `12468938ec6cfd2b06763d030f272629500ae8b4fc0ddff42e623d7ba3152829` |

The release_notes.json file hash is `35e6b9b291eebbacaedbf309e8b328aa82770a2bfc6a2e6f3d5e9aeba58be` when hashed as stored with its JSON formatting; the canonical note hash above hashes only the exact task text.

## Phase boundary and unverified items

- Phase 1 leaves `version.py` at official `1.1.39`. Proposed next patch is `1.1.40`. No version bump, push, tag, or GitHub/Gitee publication was performed. QA PASS does not itself authorize publication; Phase 2 requires separate explicit release authorization and credentials.
- Candidate EXEs correctly identify as 1.1.39, so no publishable 1.1.40 manifest was fabricated from them. CLI generators refuse version/build mismatch. Phase 2 must bump to 1.1.40, rerun the full suite, compileall/pip check, both builds and isolated self-tests, then generate final manifests and run the public post-release verifier plus old-version checks.
- Actual public GitHub/Gitee metadata, final release URLs, and old v1.1.38/v1.1.39 online update checks are unverified until those authorized writes happen. Local unit and bare-remote tests validate the mechanisms but are not represented as live publication success.
