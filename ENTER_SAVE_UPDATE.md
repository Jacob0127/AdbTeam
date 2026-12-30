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

`release_notes.json` is the version-controlled authoritative source. It retains the published v1.1.39 wording and the reviewed v1.1.40 release note with this exact user-facing text:

> 客户端与管理端新增/编辑服务器配置时，按回车即可校验并保存；修复回车直接退出未保存的问题。

That text is 45 Unicode characters and 133 UTF-8 bytes. Its verified SHA-256 without a trailing newline is `4600c2b822fdce81a261eea4dd5c6878232c9f772d52a845ddfa3ee5aad72541`. Repository user-facing prose is Chinese; no separately maintained English summary or translation is present. The gate is a developer release-process rule documented in README, so no mechanism sentence is appended to the end-user note.

Checkout EOL is an explicit contract, not an accident of local Git configuration. `.gitattributes` forces `eol=lf` for `release_notes.json`, `release_history.json`, `release_notes.py`, `delivered_artifacts.json`, `delivery_evidence.py`, and this evidence file even when `core.autocrlf=true`. The evidence-hash self-test still requires the reviewed metadata bytes and fixed `35e6b9b291eebbacaedbf309e89b328aa82770a2bfe64ec2f6e3d5e9aeba58be` SHA-256, but it first converts CRLF materialization to LF and rejects lone CR. Its regression turns the canonical 588-byte LF JSON into a simulated 592-byte CRLF checkout, proves normalization restores the same 588-byte LF bytes/hash, and proves a content change or fixed-hash mismatch fails rather than being normalized away.

Every projection uses this source:

- GitHub Release body: `.github/workflows/release.yml` sets UTF-8, resolves `release_notes.require_update_notes(APP_VERSION)`, writes that exact literal to a UTF-8 `release-notes.txt`, and passes `--notes-file $notesFile` to `gh release create`. This avoids the Windows cp1252 capture failure seen in the first v1.1.40 Actions run; `--generate-notes` and the old inline literal stay removed.
- GitHub update manifest: `release_manifest.py` takes the same literal, requires tag-after-v and manifest versions to match, requires the CLI version to equal `version.APP_VERSION`, and rejects any explicitly supplied `--notes` that differs from the source.
- Gitee update manifest: `publish_gitee_assets.py` performs the same checks before creating a temporary repository, chunking, committing, or pushing. Gitee has no formal Release body and this publisher does not call Gitee Releases APIs; README now explicitly documents that platform/mechanism limit and requires the complete Chinese note in `release-assets/update.json.notes`, never a shortened English summary.
- Client and admin prompts: both use `team_update.normalize_manifest` and `UpdateDialog`. The client now rejects empty or overlong notes and the generic fallback is removed. The dialog displays the complete released `notes` verbatim for both applications.
- Post-release: `verify_release_notes.py` compares actual GitHub Release tag, body, draft/prerelease status, and actual complete GitHub/Gitee update manifests to the canonical version and text. Its default and the final delivered command require all three: a GitHub Release description, a complete GitHub `update.json`, and a complete Gitee release-assets `update.json`. It rejects notes-only/empty manifests and enforces exact top-level and asset fields, authoritative URLs, 64-digit lowercase SHA-256, positive sizes, Gitee archive member/archive hash/archive size, consecutive parts with exact URLs, part-size sum equal to archive size, and matching original asset/server-package hash/size across the GitHub and Gitee manifests. The GitHub Actions post-create step explicitly requires only its immediately available GitHub Release and GitHub manifest; it is a partial GitHub check and does not claim Gitee completion. Gitee publication is not complete until the strict combined verifier reads the public Gitee update.json; release data is never edited to match a bad projection.
- `release_notes.py` pins reviewed 64-hex SHA-256 values for v1.1.38, v1.1.39, and released v1.1.40 and rejects truncated, uppercase, or wrong digest transcriptions. `release_history.json` pins the actual Git-history text/digests of v1.1.38, v1.1.39, and v1.1.40; reusing either old literal for v1.1.40 is rejected even when the old version is no longer a registered current-note neighbor. Syntax validation still rejects unknown/malformed versions, blank or too-short notes, generic placeholders, link-only or compare-link-only text, control characters, and more than 20,000 characters.

For released v1.1.40, the GitHub body is the exact note above. Both update.json descriptions must contain `"version": "1.1.40"` and `"notes": "<the exact note above>"` plus the final GitHub/Gitee asset URLs, sizes, SHA-256 values, archive metadata, and parts generated from the final 1.1.40 binaries. The final release binaries are now generated and pinned below.

## Automated acceptance mapping

`test_profile_configuration.py` contributes 19 offscreen Qt tests:

1. Each of eight client fields and each of eight admin fields acts as the focus in turn; Return and keypad Enter alternate. Each case writes exactly once, leaves the main window visible, and reloads all persisted values in a fresh Python interpreter, including protected password.
2. Client and admin add and edit check disk and reload. Edit changes every editable field and checks hidden-field preservation and fingerprint clearing only for host/SSH-port changes.
3. Both applications keep the same dialog open for empty host, nonnumeric API port, out-of-range API/SSH ports. Input remains unchanged, the specific inline error is visible, and neither disk nor in-memory server list changes.
4. Esc and Cancel save nothing in both applications.
5. For both applications, one ordinary Enter writes once; synthetic auto-repeat press/release does not write; re-entrant `submit()` and a default Save click during persistence do not add a write; calls after acceptance are ignored. Save is default and Cancel is not.
6. Both applications drive the real atomic writer through actual `os.fsync` failure and actual `os.replace` failure after a valid old config exists. The dialog stays open, inline error is visible, input/memory are unchanged, old bytes are identical and valid, and no temporary file remains. A direct writer test interrupts real write after 37 bytes, real flush, fsync, and replace in turn; every case preserves old bytes and cleans the temp.

`test_release_notes.py` contributes 20 tests for the authoritative source, exact JSON types and pinned versions, fixed digest transcription, canonical-LF checkout normalization, row-bound delivered-manifest/evidence transcription, swap/duplicate/extension/move rejection, independent-rebuild versus strict-delivered artifact modes, injected truncated/wrong/mutated hash rejection, historical v1.1.38/v1.1.39 reuse rejection, rejection matrix, matching complete GitHub/Gitee projections, a real publisher run against a local bare Git remote, version/build mismatch refusal, client normalization refusal, verbatim prompt, and strict full-channel post-release verification.

## Final v1.1.40 release verification

Phase 1 QA accepted commit `a62c9b17fcc7a1c7a18975bd8f596582b1bcebc5` and its embedded-v1.1.39 candidate artifacts remain immutable history. Those candidate bytes were never published or relabelled. Under explicit owner release authorization, this final release commit increments `version.py` to `1.1.40`, sets `team_service.py` `RELEASE` to `1.1.40`, keeps `release_notes.json` as the sole canonical note source, adds that already-reviewed 1.1.40 text to the pinned history, and declares only freshly built v1.1.40 bytes below.

Pre-release commands and results (real interpreter `%LOCALAPPDATA%\\Python\\bin\\python.exe`, Python 3.14.6):

- `compileall -q .`: exit 0, zero output. `pip check`: `No broken requirements found.`, exit 0.
- `PyInstaller --noconfirm AdbForwardTeam.spec`: exit 0 in 107.204 s. `PyInstaller --noconfirm AdbForwardAdmin.spec`: exit 0 in 98.230 s. `zipfile -c dist\\adb-team-server.zip team_server.py team_service.py ai_adb.py README.md`: exit 0.
- `ADB_VERIFY_DELIVERED_ARTIFACTS=delivered python test_release_notes.py`: `Ran 20 tests in 6.938s ... OK`, exit 0.
- Three consecutive official `test_team.py` runs on the final release tree: run 1 `Ran 148 tests in 68.427s` (71.693 s wall), run 2 `Ran 148 tests in 82.138s` (86.784 s wall), run 3 `Ran 148 tests in 82.861s` (87.513 s wall); all `OK (skipped=1)`, exit 0. Only opt-in `Integration.test_real_adb` was skipped; packaged tests ran.
- Isolated packaged self-tests used fresh temporary USERPROFILE/HOME/TMP/TEMP/APPDATA/LOCALAPPDATA directories, `PYTHONNOUSERSITE=1`, nonexistent old `PYTHONHOME/PYTHONPATH/_MEIPASS` paths, and `--self-test -PassThru -Wait -WindowStyle Hidden`. Native Windows: Team exit 0 (27.00 s), Admin exit 0 (28.82 s). Offscreen: Team exit 0 (21.35 s), Admin exit 0 (16.93 s). Isolated temp leftovers were zero.
- Local GitHub manifest generation `release_manifest.py --version 1.1.40 --tag v1.1.40 --repository Jacob0127/AdbTeam --dist dist`: exit 0. `dist/update.json` SHA-256 is `3e32196584df695efb5944567e740229502b5e0df686a8ccbd17c41b0fb00392`.

Final candidate artifacts:
| Artifact | Bytes | SHA-256 |
|---|---:|---|
| `C:/Users/admin38/orca/workspaces/adbtool/adbtool-enter-save-update-notes/dist/AdbForwardTeam.exe` | 41,202,476 | `d22a840c00c1dc11cfc0c239e047c6d5c168d968ee6a1e20070228d767970726` |
| `C:/Users/admin38/orca/workspaces/adbtool/adbtool-enter-save-update-notes/dist/AdbForwardAdmin.exe` | 41,164,706 | `c7189e740d12a40c55b3c1d66675d814d3722405a802eb722faf409dfb0cc871` |
| `C:/Users/admin38/orca/workspaces/adbtool/adbtool-enter-save-update-notes/dist/adb-team-server.zip` | 31,562 | `2e4f32d4affad62ffb3adbc622263bd0871651ff121f08102f97d355c8efae43` |

Canonical user note (45 Unicode characters, 133 UTF-8 bytes, no trailing newline):

> 客户端与管理端新增/编辑服务器配置时，按回车即可校验并保存；修复回车直接退出未保存的问题。

Canonical note SHA-256: `4600c2b822fdce81a261eea4dd5c6878232c9f772d52a845ddfa3ee5aad72541`.

Release metadata/document hashes (canonical LF bytes):

- `release_notes.json`: 588 bytes, `35e6b9b291eebbacaedbf309e89b328aa82770a2bfe64ec2f6e3d5e9aeba58be`.
- `release_history.json`: 1,182 bytes, `9fbd5945921e1538a2f3b8c17450d37bc9f5aaed36dde4714c4e7efdc8533681`.
- `delivered_artifacts.json`: 538 bytes, `656c12930a236d8f0baeb7fe49994e4e9da992d5fc52cf1d3c38273b9d9efec8`.
- `delivery_evidence.py`: 7,779 bytes, `b122e41462e9e2c56ebedae7f0b93b91e491cbc882beeabee61a83f527b395e0`.

The artifact table is the ordered, label/size/hash-bound transcription of `delivered_artifacts.json`; default independent-rebuild mode does not compare ignored local rebuild bytes to this fixed delivered set, while `ADB_VERIFY_DELIVERED_ARTIFACTS=delivered`/`strict`/`1` requires exact final bytes. Truncated, wrong, swapped, duplicated, moved, prefixed, suffixed, or 65/66-hex transcriptions fail. The unsigned-manifest trust boundary stated above remains in force: reviewed Git commit plus an independently recorded external hash is the trust root; strict mode is not code signing or supply-chain attestation.

Publication status at this committed release evidence: final local gates above passed; GitHub Actions is the established GitHub publisher after pushing tag `v1.1.40`, and `publish_gitee_assets.py` is the established Gitee `release-assets` publisher. Post-publication checks must read the actual GitHub Release body and GitHub/Gitee `update.json` with `verify_release_notes.py`, then run the old v1.1.39 client and admin online update paths. Gitee has no formal Release body; its authoritative program-facing description is `release-assets/update.json.notes`. Credentials are never written to this repository or evidence.
