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
- Both write handlers build a disk copy first and replace `self.cfg` only after the write succeeds. `team_config.save_config` deep-copies and removes plaintext for profiles whose Save SSH password box is unchecked, while retaining transient credentials in memory. It serializes the complete JSON, writes a unique same-directory temporary file, flushes and calls `os.fsync`, closes it, then atomically invokes `os.replace`. Any exception before replacement closes/removes the temporary file and leaves the old target byte-identically intact, including a valid old JSON file. Admin persistence refuses to report success in offline mode.
- `test_lightweight.py` no longer couples the wake/scale assertion to OS ephemeral port availability. It injects deterministic selectable bind listeners to test capacity growth, background wake, and listener consistency; a second deterministic test makes a scale-up bind raise `OSError`, asserts the active slot is reported occupied by the real pool status, then retries it successfully. This matches the product contract of tolerating busy external ports without masking it or changing port-pool code.

## Mandatory update note and one source

`release_notes.json` is the version-controlled authoritative source. It retains the published v1.1.39 wording and stages proposed patch v1.1.40 with this exact user-facing text:

> 客户端与管理端新增/编辑服务器配置时，按回车即可校验并保存；修复回车直接退出未保存的问题。

That text is 45 Unicode characters and 133 UTF-8 bytes. Its verified SHA-256 without a trailing newline is `4600c2b822fdce81a261eea4dd5c6878232c9f772d52a845ddfa3ee5aad72541`. Repository user-facing prose is Chinese; no separately maintained English summary or translation is present. The gate is a developer release-process rule documented in README, so no mechanism sentence is appended to the end-user note.

Checkout EOL is an explicit contract, not an accident of local Git configuration. `.gitattributes` forces `eol=lf` for `release_notes.json`, `release_history.json`, `release_notes.py`, `delivered_artifacts.json`, `delivery_evidence.py`, and this evidence file even when `core.autocrlf=true`. The evidence-hash self-test still requires the reviewed metadata bytes and fixed `35e6b9b291eebbacaedbf309e89b328aa82770a2bfe64ec2f6e3d5e9aeba58be` SHA-256, but it first converts CRLF materialization to LF and rejects lone CR. Its regression turns the canonical 588-byte LF JSON into a simulated 592-byte CRLF checkout, proves normalization restores the same 588-byte LF bytes/hash, and proves a content change or fixed-hash mismatch fails rather than being normalized away.

Every projection uses this source:

- GitHub Release body: `.github/workflows/release.yml` resolves `release_notes.require_update_notes(APP_VERSION)` and passes `--notes $notes` to `gh release create`. `--generate-notes` and the old inline literal are removed.
- GitHub update manifest: `release_manifest.py` takes the same literal, requires tag-after-v and manifest versions to match, requires the CLI version to equal `version.APP_VERSION`, and rejects any explicitly supplied `--notes` that differs from the source.
- Gitee update manifest: `publish_gitee_assets.py` performs the same checks before creating a temporary repository, chunking, committing, or pushing. Gitee has no formal Release body and this publisher does not call Gitee Releases APIs; README now explicitly documents that platform/mechanism limit and requires the complete Chinese note in `release-assets/update.json.notes`, never a shortened English summary.
- Client and admin prompts: both use `team_update.normalize_manifest` and `UpdateDialog`. The client now rejects empty or overlong notes and the generic fallback is removed. The dialog displays the complete released `notes` verbatim for both applications.
- Post-release: `verify_release_notes.py` compares actual GitHub Release tag, body, draft/prerelease status, and actual complete GitHub/Gitee update manifests to the canonical version and text. Its default and the final delivered command require all three: a GitHub Release description, a complete GitHub `update.json`, and a complete Gitee release-assets `update.json`. It rejects notes-only/empty manifests and enforces exact top-level and asset fields, authoritative URLs, 64-digit lowercase SHA-256, positive sizes, Gitee archive member/archive hash/archive size, consecutive parts with exact URLs, part-size sum equal to archive size, and matching original asset/server-package hash/size across the GitHub and Gitee manifests. The GitHub Actions post-create step explicitly requires only its immediately available GitHub Release and GitHub manifest; it is a partial GitHub check and does not claim Gitee completion. Gitee publication is not complete until the strict combined verifier reads the public Gitee update.json; release data is never edited to match a bad projection.
- `release_notes.py` pins reviewed 64-hex SHA-256 values for v1.1.38, v1.1.39, and proposed v1.1.40 and rejects truncated, uppercase, or wrong digest transcriptions. `release_history.json` pins the actual Git-history text/digests of v1.1.38 and v1.1.39; reusing either old literal for v1.1.40 is rejected even when the old version is no longer a registered current-note neighbor. Syntax validation still rejects unknown/malformed versions, blank or too-short notes, generic placeholders, link-only or compare-link-only text, control characters, and more than 20,000 characters.

For proposed v1.1.40, the GitHub body is the exact note above. Both update.json descriptions must contain `"version": "1.1.40"` and `"notes": "<the exact note above>"` plus the final GitHub/Gitee asset URLs, sizes, SHA-256 values, archive metadata, and parts generated from the final 1.1.40 binaries. Those publishable manifests are intentionally deferred to Phase 2.

## Automated acceptance mapping

`test_profile_configuration.py` contributes 19 offscreen Qt tests:

1. Each of eight client fields and each of eight admin fields acts as the focus in turn; Return and keypad Enter alternate. Each case writes exactly once, leaves the main window visible, and reloads all persisted values in a fresh Python interpreter, including protected password.
2. Client and admin add and edit check disk and reload. Edit changes every editable field and checks hidden-field preservation and fingerprint clearing only for host/SSH-port changes.
3. Both applications keep the same dialog open for empty host, nonnumeric API port, out-of-range API/SSH ports. Input remains unchanged, the specific inline error is visible, and neither disk nor in-memory server list changes.
4. Esc and Cancel save nothing in both applications.
5. For both applications, one ordinary Enter writes once; synthetic auto-repeat press/release does not write; re-entrant `submit()` and a default Save click during persistence do not add a write; calls after acceptance are ignored. Save is default and Cancel is not.
6. Both applications drive the real atomic writer through actual `os.fsync` failure and actual `os.replace` failure after a valid old config exists. The dialog stays open, inline error is visible, input/memory are unchanged, old bytes are identical and valid, and no temporary file remains. A direct writer test interrupts real write after 37 bytes, real flush, fsync, and replace in turn; every case preserves old bytes and cleans the temp.

`test_release_notes.py` contributes 20 tests for the authoritative source, exact JSON types and pinned versions, fixed digest transcription, canonical-LF checkout normalization, row-bound delivered-manifest/evidence transcription, swap/duplicate/extension/move rejection, independent-rebuild versus strict-delivered artifact modes, injected truncated/wrong/mutated hash rejection, historical v1.1.38/v1.1.39 reuse rejection, rejection matrix, matching complete GitHub/Gitee projections, a real publisher run against a local bare Git remote, version/build mismatch refusal, client normalization refusal, verbatim prompt, and strict full-channel post-release verification.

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

- Independent-rebuild mode used a fresh detached worktree created with `git -c core.autocrlf=true worktree add --detach C:/Users/admin38/AppData/Local/Temp/adbtool-mode-rebuild-2b11b49 <commit>` with no delivered binaries copied. Both PyInstaller specs ran there to completion (86.673 s Team, 87.655 s Admin), the ZIP command exited 0, and normalization mode left `ADB_VERIFY_DELIVERED_ARTIFACTS` unset. After the QA-B33 validator fixes at d947852, normal `test_release_notes.py` passed `Ran 20 tests in 4.939s ... OK`. Three consecutive official suites on those independently rebuilt bytes: run 1 `Ran 148 tests in 52.955s` (55.899 s wall), run 2 `Ran 148 tests in 55.332s` (58.106 s wall), run 3 `Ran 148 tests in 54.654s` (57.376 s wall); all `OK (skipped=1)` and exit 0. The only skips were opt-in real ADB; packaged tests ran. A deliberately enabled strict mode on the same rebuilt bytes returned nonzero with the actual/declared Team hash mismatch, as required.
- Explicit delivered mode used a second fresh `core.autocrlf=true` checkout at `C:/Users/admin38/AppData/Local/Temp/adbtool-mode-delivered-45ea0f7` populated with the exact delivered artifacts. Its `delivered_artifacts.json` materialized as 538 bytes LF/no CR. With `ADB_VERIFY_DELIVERED_ARTIFACTS=delivered`, `test_release_notes.py` passed `Ran 20 tests in 5.174s ... OK`; three consecutive official strict-mode suites passed: run 1 `Ran 148 tests in 52.910s` (55.642 s wall), run 2 `Ran 148 tests in 52.624s` (55.657 s wall), run 3 `Ran 148 tests in 53.190s` (56.052 s wall), all `OK (skipped=1)`.
- Compileall exit 0 with empty output and pip check `No broken requirements found.` exit 0 in both fresh modes. The deterministic cache-fixture helper also passed five isolated repeats after its ZIP entries were pinned to fixed dates; this test-only change prevents identical logical packages from crossing a wall-clock timestamp boundary.
- Isolated self-tests on the independently rebuilt EXEs used fresh temporary USERPROFILE/HOME/TMP/TEMP/APPDATA/LOCALAPPDATA directories, `PYTHONNOUSERSITE=1`, nonexistent old `PYTHONHOME/PYTHONPATH/_MEIPASS` paths, and `--self-test -PassThru -Wait -WindowStyle Hidden`. Native Windows: Team exit 0 (11.07 s), Admin exit 0 (11.89 s); offscreen: Team exit 0 (10.81 s), Admin exit 0 (10.81 s); temp leftovers zero. The exact delivered strict suites ran the packaged tests as well.
- Both modes ran every prior Qt, atomic-save, port-pool, verifier, history, projection, EOL, and release regression; `test_profile_configuration.py` remains 19 tests and `test_release_notes.py` is 20. No skip, disable, relaxed length check, or timing sleep replaced the behavioral or provenance assertions.
- QA's unchanged `independent_delivery_mode_audit.py`, pointed at the independent-rebuild checkout and d947852, passed `12/12`: all 61 structural manifest mutations, exact type/version checks, swapped Team/Admin digests, 65-hex extension, mode mappings, byte-mode separation, and trust-boundary limit checks passed.

Final candidate artifacts:

| Artifact | Bytes | SHA-256 |
|---|---:|---|
| `C:/Users/admin38/orca/workspaces/adbtool/adbtool-enter-save-update-notes/dist/AdbForwardTeam.exe` | 41,202,291 | `b6572d48ed9e16f5e3263354447bf062754817f609abf1bdd7111cd3fd8e6d62` |
| `C:/Users/admin38/orca/workspaces/adbtool/adbtool-enter-save-update-notes/dist/AdbForwardAdmin.exe` | 41,164,506 | `4b2af34c63ef2edcd83a8c5640f8f8378e1b648219ab77eafee4de372af02272` |
| `C:/Users/admin38/orca/workspaces/adbtool/adbtool-enter-save-update-notes/dist/adb-team-server.zip` | 30,878 | `7e8ba4e2bafda8fa1c84c4844543da069eb8245008fdd2c7edfbb5aa7eacf5fb` |

The independently rebuilt artifacts are intentionally different bytes and are not claimed as the delivered set:

| Rebuilt artifact in the fresh temporary worktree | Bytes | SHA-256 |
|---|---:|---|
| `C:/Users/admin38/AppData/Local/Temp/adbtool-mode-rebuild-2b11b49/dist/AdbForwardTeam.exe` | 41,201,599 | `3112625aba6ffc83b844274f39372aa3a1a1646a6acd66ad942464131dff4912` |
| `C:/Users/admin38/AppData/Local/Temp/adbtool-mode-rebuild-2b11b49/dist/AdbForwardAdmin.exe` | 41,163,501 | `2dc9fe13a363a27536cd94a8293c0f76e6128f84ef4f424e71a99d890a634693` |
| `C:/Users/admin38/AppData/Local/Temp/adbtool-mode-rebuild-2b11b49/dist/adb-team-server.zip` | 31,289 | `30d5dfb2bec9b2e372921b784b6ad33df4e2c05746100df5b40fb7fcc09848ae` |

The `release_notes.json` file hash is `35e6b9b291eebbacaedbf309e89b328aa82770a2bfe64ec2f6e3d5e9aeba58be` when hashed as stored (588 bytes, LF), and `release_history.json` is `23afc15b7a518aba6ad41cb16215fc654ffb793d03eed88aabf9074f112a0623`. The canonical note hash above hashes only the exact task text.

Artifact transcription has two explicit modes. `delivered_artifacts.json` (LF, SHA-256 `df6b90d5f15d5e463950fd8737d4f3920b675b798722241accd36d72d1b40b09`) is the fixed machine manifest for the delivered candidate byte set; the evidence table is checked against it. The default normal mode is an independent source rebuild: it validates manifest/hash formatting and evidence transcription but deliberately does not require ignored local `dist` files to equal historical delivered bytes, because PyInstaller EXEs and ZIP container headers are not byte-reproducible. Their structure, trimming, and isolated `--self-test` remain required in packaged tests. Setting `ADB_VERIFY_DELIVERED_ARTIFACTS` to `1`, `delivered`, or `strict` explicitly requires every local delivered EXE/ZIP to exist and match both declared byte size and 64-hex SHA-256 exactly; missing or differing files fail, never skip. Setting it to `0` or `independent` selects normal rebuild mode and any other value fails. Tests inject a non-delivered rebuild hash (accepted only in independent mode), exact delivered fixture bytes (accepted in strict mode), truncated/uppercase/wrong manifest hashes, and mutations on either side of the manifest/evidence transcription; all required comparisons remain exact.

Trust boundary: `delivered_artifacts.json` is an unsigned reviewed Git blob with no MAC or digital signature and is not cryptographically self-authenticating. Strict mode proves exact agreement between local artifact bytes and this reviewed declaration; it is not supply-chain signing, signer authentication, or proof against a committer who coherently changes manifest, evidence transcription, and local artifact bytes together. The trust root is the reviewed and authorized Git commit plus an independently recorded external hash. The library rejects one-sided manifest/evidence changes and ambiguous type or transcription mutations, but must not be described as tamper-proof against a coherent self-edit.

## Phase boundary and unverified items

- Phase 1 leaves `version.py` at official `1.1.39`. Proposed next patch is `1.1.40`. No version bump, push, tag, or GitHub/Gitee publication was performed. QA PASS does not itself authorize publication; Phase 2 requires separate explicit release authorization and credentials.
- Candidate EXEs correctly identify as 1.1.39, so no publishable 1.1.40 manifest was fabricated from them. CLI generators refuse version/build mismatch. Phase 2 must bump to 1.1.40, rerun the full suite, compileall/pip check, both builds and isolated self-tests, then generate final manifests and run the public post-release verifier plus old-version checks.
- Actual public GitHub/Gitee metadata, final release URLs, and old v1.1.38/v1.1.39 online update checks are unverified until those authorized writes happen. Local unit and bare-remote tests validate the mechanisms but are not represented as live publication success.
