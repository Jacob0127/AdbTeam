"""Mandatory, versioned user-facing update notes shared by release channels."""
import hashlib
import json
import re
from pathlib import Path


NOTES_PATH = Path(__file__).with_name("release_notes.json")
HISTORY_PATH = Path(__file__).with_name("release_history.json")
MAX_UPDATE_NOTES_LENGTH = 20000
MIN_UPDATE_NOTES_LENGTH = 6
VERSION_PATTERN = re.compile(r"^[0-9]+(?:\.[0-9]+){1,3}$")
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
# Reviewed digests pin both text integrity and the immutable published history.
VERIFIED_NOTE_SHA256 = {
    "1.1.38": "d3ee1729763d4ac6433de3013d8fd4006022528e1fe6e4c116a075799f14a53e",
    "1.1.39": "bef0423d0ccb7bf5a25a4abdb9e77ddfc65542225e7770bb1d80d9e80fa280fe",
    "1.1.40": "4600c2b822fdce81a261eea4dd5c6878232c9f772d52a845ddfa3ee5aad72541",
}
GENERIC_NOTES = {"包含稳定性与体验改进。", "包含稳定性与体验改进",
                 "稳定性改进", "todo", "tbd", "placeholder", "待补充", "待填写"}
LINK_ONLY_NOTE = re.compile(
    r"^(?:https?://\S+|(?:full\s+changelog|compare(?:\s+changes?)?|"
    r"changelog|release\s+notes?|更新日志|完整变更(?:记录)?|对比变更|版本比较|"
    r"compare\s+link|see(?:\s+(?:changes|release\s+notes?))?|详见)"
    r"(?:[：:\s]+https?://\S+)?)[。.]?$",
    re.IGNORECASE)


class ReleaseNotesError(ValueError):
    """A version does not have a complete, publishable user-facing note."""


def normalize_version(value):
    version = str(value or "").strip().lower()
    if version.startswith("v"):
        version = version[1:]
    if not VERSION_PATTERN.fullmatch(version):
        raise ReleaseNotesError("版本号格式错误：%s" % value)
    return version


def note_sha256(note):
    return hashlib.sha256(str(note).encode("utf-8")).hexdigest()


def canonical_lf_bytes(content):
    """Return the canonical LF representation; reject bare CR ambiguity."""
    if isinstance(content, str):
        content = content.encode("utf-8")
    if not isinstance(content, bytes):
        raise ReleaseNotesError("规范 LF 内容必须是文本或 UTF-8 bytes")
    normalized = content.replace(b"\r\n", b"\n")
    if b"\r" in normalized:
        raise ReleaseNotesError("规范 LF 内容包含未成对的 CR 控制字符")
    return normalized


def canonical_lf_sha256(content):
    return hashlib.sha256(canonical_lf_bytes(content)).hexdigest()


def verify_note_digest(version, note, expected_digest):
    version = normalize_version(version)
    expected = str(expected_digest or "")
    if not SHA256_PATTERN.fullmatch(expected):
        raise ReleaseNotesError(
            "版本 %s 的 SHA-256 转录不是 64 位小写十六进制：%r" % (version, expected))
    actual = note_sha256(note)
    if actual != expected:
        raise ReleaseNotesError(
            "版本 %s 的 SHA-256 转录错误：预期 %s，原文实际 %s" %
            (version, expected, actual))
    return actual


def _normalize_note(version, value):
    if not isinstance(value, str):
        raise ReleaseNotesError("版本 %s 的用户更新说明必须是文本" % version)
    note = value.strip()
    if not note:
        raise ReleaseNotesError("版本 %s 缺少用户更新说明，禁止发布更新" % version)
    if len(note) > MAX_UPDATE_NOTES_LENGTH:
        raise ReleaseNotesError(
            "版本 %s 的用户更新说明超过 %s 个字符" %
            (version, MAX_UPDATE_NOTES_LENGTH))
    if len(note) < MIN_UPDATE_NOTES_LENGTH:
        raise ReleaseNotesError(
            "版本 %s 的用户更新说明过短，必须写明具体用户可见变化" % version)
    if note.casefold() in {item.casefold() for item in GENERIC_NOTES}:
        raise ReleaseNotesError(
            "版本 %s 的用户更新说明不能使用占位或通用说明" % version)
    if LINK_ONLY_NOTE.fullmatch(note):
        raise ReleaseNotesError(
            "版本 %s 的用户更新说明不能只给比较链接，必须包含完整说明" % version)
    if any(ord(character) < 32 and character not in "\n\t" for character in note):
        raise ReleaseNotesError("版本 %s 的用户更新说明包含控制字符" % version)
    return note


def load_release_history(path=HISTORY_PATH):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ReleaseNotesError("无法读取历史用户更新说明：%s" % exc)
    if not isinstance(data, dict) or not data:
        raise ReleaseNotesError("历史用户更新说明必须是非空版本索引对象")
    history = {}
    owners = {}
    for version, value in data.items():
        key = normalize_version(version)
        note = _normalize_note(key, value)
        expected = VERIFIED_NOTE_SHA256.get(key)
        if expected is None:
            raise ReleaseNotesError("历史版本 %s 缺少已审核 SHA-256 登记" % key)
        verify_note_digest(key, note, expected)
        if note in owners:
            raise ReleaseNotesError(
                "历史版本 %s 与 %s 不能保存相同说明" % (key, owners[note]))
        owners[note] = key
        history[key] = note
    return history


def validate_note(version, value, history=None):
    key = normalize_version(version)
    note = _normalize_note(key, value)
    history = load_release_history() if history is None else history
    for previous, old_note in history.items():
        if previous != key and note == old_note:
            raise ReleaseNotesError(
                "版本 %s 不能复用历史版本 %s 的用户更新说明" % (key, previous))
    return note


def load_release_notes(path=NOTES_PATH):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ReleaseNotesError("无法读取用户更新说明元数据：%s" % exc)
    if not isinstance(data, dict):
        raise ReleaseNotesError("用户更新说明元数据必须是按版本索引的对象")
    history = load_release_history()
    notes = {}
    owners = {}
    for version, value in data.items():
        key = normalize_version(version)
        validated = validate_note(key, value, history)
        previous = owners.get(validated)
        if previous is not None:
            raise ReleaseNotesError(
                "版本 %s 不能复用版本 %s 的用户更新说明" % (key, previous))
        owners[validated] = key
        notes[key] = validated
    for key, note in notes.items():
        expected = VERIFIED_NOTE_SHA256.get(key)
        if expected is None:
            raise ReleaseNotesError("版本 %s 缺少已审核 SHA-256 登记" % key)
        verify_note_digest(key, note, expected)
    return notes


def require_update_notes(version, path=NOTES_PATH):
    key = normalize_version(version)
    notes = load_release_notes(path)
    if key not in notes:
        raise ReleaseNotesError("版本 %s 缺少用户更新说明，禁止发布更新" % key)
    return notes[key]


def require_supplied_notes(version, supplied=None, path=NOTES_PATH):
    required = require_update_notes(version, path)
    if supplied is not None and str(supplied).strip() != required:
        raise ReleaseNotesError(
            "--notes 必须与 release_notes.json 中版本 %s 的说明完全一致" %
            normalize_version(version))
    return required
