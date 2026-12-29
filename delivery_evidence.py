"""Artifact provenance modes separating independent rebuilds from delivered bytes."""
import hashlib
import json
import os
import re
from pathlib import Path


MANIFEST_PATH = Path(__file__).with_name("delivered_artifacts.json")
VERIFY_ENV = "ADB_VERIFY_DELIVERED_ARTIFACTS"
ARTIFACTS = ("AdbForwardTeam.exe", "AdbForwardAdmin.exe", "adb-team-server.zip")
HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")
EXPECTED_APPLICATION_VERSION = "1.1.39"
EXPECTED_PROPOSED_VERSION = "1.1.40"
DELIVERY_EVIDENCE_HEADING = "Final candidate artifacts:"


class DeliveryEvidenceError(ValueError):
    """A delivery manifest, evidence transcription, or artifact byte set disagrees."""


def _record(name, value):
    if not isinstance(value, dict) or set(value) != {"size", "sha256"}:
        raise DeliveryEvidenceError("%s 必须恰含 size 和 sha256" % name)
    size = value["size"]
    if type(size) is not int or size <= 0:
        raise DeliveryEvidenceError("%s.size 必须是正整数" % name)
    digest = value["sha256"]
    if type(digest) is not str:
        raise DeliveryEvidenceError("%s.sha256 必须是 JSON 字符串" % name)
    if not HASH_PATTERN.fullmatch(digest):
        raise DeliveryEvidenceError("%s.sha256 必须是 64 位小写十六进制" % name)
    return {"size": size, "sha256": digest}


def validate_manifest(data):
    if not isinstance(data, dict) or set(data) != {
            "schema", "application_version", "proposed_update_version", "artifacts"}:
        raise DeliveryEvidenceError("交付清单必须含 schema、版本和 artifacts")
    if type(data["schema"]) is not int or data["schema"] != 1:
        raise DeliveryEvidenceError("不支持的交付清单 schema")
    expected_versions = {
        "application_version": EXPECTED_APPLICATION_VERSION,
        "proposed_update_version": EXPECTED_PROPOSED_VERSION,
    }
    for field, expected in expected_versions.items():
        value = data[field]
        if type(value) is not str:
            raise DeliveryEvidenceError("交付清单 %s 必须是 JSON 字符串" % field)
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}", value):
            raise DeliveryEvidenceError("交付清单 %s 格式错误" % field)
        if value != expected:
            raise DeliveryEvidenceError(
                "交付清单 %s 必须为 %s" % (field, expected))
    artifacts = data["artifacts"]
    if not isinstance(artifacts, dict) or set(artifacts) != set(ARTIFACTS):
        raise DeliveryEvidenceError("交付清单 artifacts 必须恰含两端 EXE 与服务端 ZIP")
    return {
        "schema": 1,
        "application_version": data["application_version"],
        "proposed_update_version": data["proposed_update_version"],
        "artifacts": {name: _record(name, artifacts[name]) for name in ARTIFACTS},
    }


def load_manifest(path=MANIFEST_PATH):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise DeliveryEvidenceError("无法读取交付清单：%s" % exc)
    return validate_manifest(data)


def validate_evidence(evidence, manifest):
    if not isinstance(evidence, str) or not evidence:
        raise DeliveryEvidenceError("交付证据文本为空")
    if evidence.count(DELIVERY_EVIDENCE_HEADING) != 1:
        raise DeliveryEvidenceError("交付证据缺少或重复了交付产物表标题")
    after_heading = evidence.split(DELIVERY_EVIDENCE_HEADING, 1)[1].lstrip("\r\n")
    table_lines = []
    for line in after_heading.splitlines():
        if line.startswith("|"):
            table_lines.append(line)
        elif table_lines:
            break
    if len(table_lines) != 5:
        raise DeliveryEvidenceError("交付证据缺少或篡改了产物表行数")

    def cells(line):
        return [cell.strip().strip("`") for cell in line.strip().strip("|").split("|")]

    if cells(table_lines[0]) != ["Artifact", "Bytes", "SHA-256"]:
        raise DeliveryEvidenceError("交付证据的交付产物表表头被篡改")
    if cells(table_lines[1]) != ["---", "---:", "---"]:
        raise DeliveryEvidenceError("交付证据的交付产物表分隔行被篡改")
    rows = []
    seen_digests = set()
    for line in table_lines[2:]:
        row = cells(line)
        if len(row) != 3:
            raise DeliveryEvidenceError("交付证据的交付产物表列数被篡改")
        label, size_text, digest = row
        normalized_label = label.replace("\\", "/")
        matched = [name for name in ARTIFACTS if normalized_label.endswith("/dist/" + name)]
        if len(matched) != 1:
            raise DeliveryEvidenceError("交付证据的交付产物行标签不明确：%s" % label)
        name = matched[0]
        record = manifest["artifacts"][name]
        if (not re.fullmatch(r"[1-9][0-9,]*", size_text) or
                int(size_text.replace(",", "")) != record["size"]):
            raise DeliveryEvidenceError("交付证据缺少或篡改了 %s 的绑定字节数" % name)
        if not HASH_PATTERN.fullmatch(digest) or digest != record["sha256"]:
            raise DeliveryEvidenceError("交付证据缺少或篡改了 %s 的绑定完整哈希" % name)
        bounded = re.findall(
            r"(?<![0-9a-f])" + re.escape(record["sha256"]) + r"(?![0-9a-f])",
            evidence)
        if len(bounded) != 1:
            raise DeliveryEvidenceError(
                "交付证据的 %s 完整哈希必须唯一且具有小写十六进制边界" % name)
        if digest in seen_digests:
            raise DeliveryEvidenceError("交付证据重复或交换了产物哈希")
        seen_digests.add(digest)
        rows.append((name, record["sha256"]))
    if rows != [(name, manifest["artifacts"][name]["sha256"]) for name in ARTIFACTS]:
        raise DeliveryEvidenceError("交付证据缺少、重复、交换或移动了产物哈希行")
    return evidence


def inspect_artifact(path, record):
    path = Path(path)
    if not path.is_file():
        raise DeliveryEvidenceError("缺少交付产物：%s" % path)
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    observed = {"size": path.stat().st_size, "sha256": digest.hexdigest()}
    if observed["size"] <= 0 or not HASH_PATTERN.fullmatch(observed["sha256"]):
        raise DeliveryEvidenceError("无法形成合法的交付产物观测值：%s" % path)
    return {"path": str(path), "size": observed["size"], "sha256": observed["sha256"],
            "matches_delivery": observed == record}


def inspect_artifacts(dist, manifest, require_delivery_match=False):
    """Inspect explicit artifacts; normal rebuild mode accepts different bytes."""
    observations = {}
    for name in ARTIFACTS:
        observed = inspect_artifact(Path(dist) / name, manifest["artifacts"][name])
        if require_delivery_match and not observed["matches_delivery"]:
            expected = manifest["artifacts"][name]
            raise DeliveryEvidenceError(
                "%s 不匹配已交付字节：实际 size=%s sha256=%s；"
                "声明 size=%s sha256=%s" %
                (name, observed["size"], observed["sha256"],
                 expected["size"], expected["sha256"]))
        observations[name] = observed
    return observations


def delivered_mode(environ=None):
    values = os.environ if environ is None else environ
    value = str(values.get(VERIFY_ENV, "")).strip().lower()
    if value in ("", "0", "independent"):
        return False
    if value in ("1", "delivered", "strict"):
        return True
    raise DeliveryEvidenceError("%s 只接受 0/independent 或 1/delivered/strict" %
                                VERIFY_ENV)
