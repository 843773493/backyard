"""在旧版 Rollout 候选事务内转换引用，保留原精确请求的校验依据。"""

import json
import sqlite3
from zlib import compress, decompress

from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.hash.hash_projection import (
    FrozenRefEvidence,
    original_preimage,
)
from app.domain.itemized.hashing import canonical_json_bytes
from app.domain.itemized.serde.registry import parse_frozen_context_ref
from app.services.infrastructure.rollout_context.assembly.content_store import (
    pack_snapshot_manifest,
    read_snapshot_manifest,
)
from app.services.infrastructure.rollout_context.assembly.plans.registry import (
    read_registration,
)


def _convert_manifest(value: dict, protected: dict[str, str], *, retired: bool = False) -> None:
    if not retired and (type(value["format_version"]) is not int or value["format_version"] != 2):
        raise ValueError("不支持的原请求清单版本，保留原件")

    def migrate_ref(raw: dict) -> dict:
        if "source_revision" not in raw or "content_hash" not in raw:
            raise ValueError("source-mismatch: 原 canonical 引用缺少来源字段")
        current = parse_frozen_context_ref(raw).to_dict()
        if protected.get(raw["ref_id"]) != raw["content_hash"]:
            current.pop("content_hash", None)
        return current

    selected = {}
    for entry in value["selection"]:
        if type(entry["format_version"]) is not int or entry["format_version"] != 2:
            raise ValueError("不支持的原选集版本，保留原件")
        entry["format_version"] = 3
        ref = entry["ref"]
        if ref["ref_type"] != "canonical_item":
            continue
        revision = entry.pop("source_revision")
        digest = entry.pop("content_hash")
        selected[(ref["thread_id"], ref["ref_id"])] = (ref, revision, digest)
        entry["ref"] = current = migrate_ref(ref)
        for key, expected in (("source_revision", revision), ("content_hash", digest)):
            if (entry["included"] or expected is not None) and expected != ref[key]:
                raise ValueError(f"source-mismatch: 原选集与引用不一致: {ref['ref_id']}/{key}")
            if expected is not None and key in current:
                entry[key] = expected
    if retired:
        return
    evidence = []
    for index, ref in enumerate(value["refs"]):
        if ref["ref_type"] != "canonical_item":
            continue
        original, revision, digest = selected.pop((ref["thread_id"], ref["ref_id"]), (ref, None, None))
        if ref != original:
            raise ValueError(f"source-mismatch: 原选集与 registry 引用不一致: {ref['ref_id']}")
        value["refs"][index] = migrate_ref(ref)
        evidence.append(FrozenRefEvidence(
            ref["thread_id"], ref["ref_id"], ref["source_revision"], ref["content_hash"], revision, digest,
        ))
    if selected:
        raise ValueError("source-mismatch: 原选集缺少对应 registry 引用")
    value["format_version"] = 3
    value["v2_evidence"] = [list(row) for row in evidence]


def validate_v2_snapshot(snapshot: dict) -> None:
    """旧版内容封装转换时只核对原签名，实际引用换版留待最后一笔迁移。"""
    value = {**snapshot, "refs": list(snapshot["refs"]), "selection": [dict(row) for row in snapshot["selection"]]}
    _convert_manifest(value, {})
    current = ContextAssemblySnapshot.from_dict(value)
    current.validate_hashes()
    if original_preimage(value, current.v2_evidence) != snapshot:
        raise ValueError("source-mismatch: 无法无损还原原请求")


def _convert_draft(raw: bytes, protected: dict[str, str]) -> bytes:
    original = decompress(raw)
    value = json.loads(original)
    _convert_manifest(value, protected)
    evidence = tuple(FrozenRefEvidence(*row) for row in value["v2_evidence"])
    if canonical_json_bytes(original_preimage(value, evidence)) != original:
        raise ValueError("source-mismatch: 无法无损还原原草稿")
    return compress(canonical_json_bytes(value), level=1)


def migrate_assembly_manifests(connection: sqlite3.Connection) -> None:
    """仅由原 owner 在停写、备份后的私有候选调用，不修改已封存的任何摘要。"""
    if not connection.in_transaction:
        raise RuntimeError("升级请求清单必须位于原 Rollout 事务")
    protected = dict(connection.execute("SELECT item_id,content_hash FROM protected_notice_hashes"))
    connection.execute("DROP TABLE temp.protected_notice_hashes")
    for assembly_id, raw, retired in connection.execute(
        "SELECT assembly_id,snapshot_json,replay_retired_at IS NOT NULL FROM context_assemblies",
    ):
        value = read_snapshot_manifest(raw)
        if ("_replay" in value) == retired or not retired and value["assembly_id"] != assembly_id:
            raise ValueError(f"source-mismatch: 封存身份或精确正文不一致: {assembly_id}")
        _convert_manifest(value, protected, retired=retired)
        connection.execute(
            "UPDATE context_assemblies SET snapshot_json=? WHERE assembly_id=?",
            (pack_snapshot_manifest(value), assembly_id),
        )
    for session, thread, plan, draft, initial in connection.execute(
        "SELECT session_id,thread_id,plan_id,draft_manifest,creation_manifest FROM context_plans",
    ):
        connection.execute(
            "UPDATE context_plans SET draft_manifest=?,creation_manifest=? "
            "WHERE session_id=? AND thread_id=? AND plan_id=?",
            (_convert_draft(draft, protected), _convert_draft(initial, protected) if initial else initial,
             session, thread, plan),
        )
        # 沿原读取边界核验草稿、初始输入、请求及封存签名，任一不符由上层回滚。
        read_registration(connection, session, thread, plan)
