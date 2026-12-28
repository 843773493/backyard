"""独立 plan identity 的创建、修订和恢复；不拥有连接或提交。"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, NamedTuple
from zlib import compress, decompress

from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.hash.hash_projection import original_preimage
from app.domain.itemized.hashing import (
    canonical_json_bytes,
    canonical_json_bytes_and_hash,
)
from app.domain.itemized.plans.request import ContextRequestPlan
from app.domain.itemized.records import CanonicalItemRecord
from app.domain.itemized.serde.plan import unsealed_context_plan_from_dict
from app.services.infrastructure.rollout_context.assembly.content_store import (
    load_snapshot,
    restore_adopted_frames,
)
from app.services.infrastructure.rollout_context.assembly.plans.manifest import (
    _creation_hash_manifest,
    draft_manifest,
    persisted_runtime_seal_hash,
    validate_sealed_plan,
)
from app.services.infrastructure.rollout_context.assembly.plans.types import (
    ContextPlanRegistration,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    require_historical_scope,
)
from app.services.infrastructure.rollout_context.storage.serialization import (
    canonical_json_text as json_text,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.storage.service import (
        RolloutStorage,
    )


class _ValidatedPredecessor(NamedTuple):
    plan: tuple[object, ...]
    assembly: tuple[object, ...]
    registration: ContextPlanRegistration
    revision: int | None = None
    items: dict[str, CanonicalItemRecord] | None = None


_ValidatedPredecessors = dict[tuple[str, str, str], _ValidatedPredecessor]


def restored_items(
    connection: sqlite3.Connection, validated: _ValidatedPredecessors, predecessor: ContextAssemblySnapshot,
) -> dict[str, CanonicalItemRecord] | None:
    """仅在本次准备、同一前驱与相同目录版本内复用冷恢复已验证的本地正文。"""
    prior = validated.get((predecessor.session_id, predecessor.thread_id, predecessor.plan_id))
    if (prior is None or prior.registration.sealed_snapshot is not predecessor or not prior.items
            or connection.execute("SELECT selection_revision FROM database_meta WHERE singleton_id=1").fetchone()
            != (prior.revision,)):
        return None
    return prior.items


def require_transaction(connection: sqlite3.Connection) -> None:
    if not connection.in_transaction:
        raise RuntimeError("context plan 写入必须属于 storage owner 的显式事务")


def require_owner(
    connection: sqlite3.Connection, session_id: str, thread_id: str
) -> None:
    row = connection.execute(
        "SELECT session_id, thread_id, database_state FROM database_meta WHERE singleton_id = 1",
    ).fetchone()
    if row != (session_id, thread_id, "active"):
        raise ValueError(
            "source-mismatch: plan session/thread owner 不一致或数据库不是 active"
        )


def require_plan_not_retired(
    connection: sqlite3.Connection, session_id: str, thread_id: str, plan_id: str,
) -> None:
    row = connection.execute(
        "SELECT assembly_id FROM context_assemblies WHERE plan_id=? AND session_id=? AND thread_id=? "
        "AND retired_plan_creation_key IS NOT NULL", (plan_id, session_id, thread_id),
    ).fetchone()
    if row is not None:
        raise KeyError(f"context-request-expired: {row[0]}")


def read_registration(
    connection: sqlite3.Connection,
    session_id: str,
    thread_id: str,
    plan_id: str,
    *,
    validated_predecessors: _ValidatedPredecessors | None = None,
    expected_creation_hash: str | None = None,
    storage: RolloutStorage | None = None, checkpoint_ns: str = "",
) -> ContextPlanRegistration:
    require_historical_scope(connection, session_id, thread_id)
    row = connection.execute(
        "SELECT draft_manifest, draft_hash, creation_hash, revision, plan_state, assembly_id, "
        "seal_idempotency_key, seal_hash, plan_creation_idempotency_key, creation_manifest, "
        "seal_input_hash, created_at, updated_at "
        "FROM context_plans WHERE session_id = ? AND thread_id = ? AND plan_id = ?",
        (session_id, thread_id, plan_id),
    ).fetchone()
    if row is None:
        require_plan_not_retired(connection, session_id, thread_id, plan_id)
        raise KeyError(f"context plan 不存在: {plan_id}")
    if (row[4] == "unsealed" and row[10] is not None) or (
        row[4] == "sealed" and row[0] is not None and (not isinstance(row[10], str) or not row[10].strip())
    ):
        raise ValueError("source-mismatch: plan seal input binding 不一致")
    key = (session_id, thread_id, plan_id)
    assembly = None
    if row[4] == "sealed":
        assembly = connection.execute(
            "SELECT snapshot_json, detail_ref, status, assembly_id, session_id, thread_id, "
            "plan_id, plan_hash, request_hash, turn_id, execution_id, history_view_revision, "
            "source_overlay_epoch, model_call_id, outcome, created_at, sealed_at, terminal_at "
            "FROM context_assemblies "
            "WHERE session_id = ? AND thread_id = ? AND plan_id = ? AND assembly_id = ?",
            (session_id, thread_id, plan_id, row[5]),
        ).fetchone()
        if assembly is None or assembly[2] not in {"sealed", "terminal"}:
            raise ValueError("source-mismatch: sealed plan 缺少同一 assembly")
        # 写事务重新读取两行及历史归属。仅同一次准备中原文和标量完全相同，
        # 才复用已验的冻结值。派发、选集、来源及详情仍由 reader 在当前事务核对。
        if validated_predecessors is not None and expected_creation_hash is None:
            prior = validated_predecessors.get(key)
            if prior is not None and prior[:2] == (row, assembly):
                return prior.registration
    if row[0] is None:
        if assembly is None or assembly[7:9] != (None, None) or expected_creation_hash is not None:
            raise ValueError("plan-idempotency-conflict: 普通采用不能作为精确草稿或重放")
        if storage is None:
            raise ValueError("assembly-idempotency-conflict: 普通采用不可复用为注册草稿")
        value = load_snapshot(connection, assembly[0])
        items = restore_adopted_frames(connection, value, storage, checkpoint_ns)
        snapshot = ContextAssemblySnapshot.from_dict(value)
        if (snapshot.session_id, snapshot.thread_id, snapshot.plan_id, snapshot.assembly_id, snapshot.request_hash) != (
            session_id, thread_id, plan_id, row[5], None,
        ):
            raise ValueError("source-mismatch: 普通请求与登记身份不一致")
        registration = ContextPlanRegistration(
            session_id, thread_id, snapshot.as_sealed_plan().with_same_tool_snapshot(plan_creation_idempotency_key=row[8]),
            None, None, None, row[3], row[4], row[5], row[6], None, sealed_snapshot=snapshot,
        )
        if validated_predecessors is not None:
            revision, = connection.execute("SELECT selection_revision FROM database_meta WHERE singleton_id=1").fetchone()
            validated_predecessors[key] = _ValidatedPredecessor(row, assembly, registration, revision, items)
        return registration
    draft_json = decompress(row[0])
    value = json.loads(draft_json)
    manifest_bytes, manifest_hash = canonical_json_bytes_and_hash(value)
    if draft_json != manifest_bytes or ("v2_evidence" not in value and row[1] != manifest_hash):
        raise ValueError("source-mismatch: plan draft manifest hash 不一致")
    plan = unsealed_context_plan_from_dict(value)
    if plan.v2_evidence is not None:
        _, manifest_hash = canonical_json_bytes_and_hash(original_preimage(value, plan.v2_evidence))
        if row[1] != manifest_hash:
            raise ValueError("source-mismatch: plan draft manifest hash 不一致")
    if any(item.body is not None for item in plan.contributions):
        raise ValueError("source-mismatch: plan registry 不得包含 inline body")
    if (plan.session_id, plan.thread_id, plan.plan_id, plan.plan_creation_idempotency_key) != (
        session_id,
        thread_id,
        plan_id,
        row[8],
    ):
        raise ValueError("source-mismatch: plan header 与 draft owner 不一致")
    if type(row[3]) is not int or row[3] < 0:
        raise ValueError("source-mismatch: plan revision 非法")
    if row[4] not in {"unsealed", "sealed"}:
        raise ValueError("source-mismatch: plan_state 非法")
    binding = row[5:8]
    if (row[4] == "unsealed" and any(item is not None for item in binding)) or (
        row[4] == "sealed"
        and any(not isinstance(item, str) or not item for item in binding)
    ):
        raise ValueError("source-mismatch: plan seal binding 不一致")
    creation_manifest = row[9]
    same_json = not creation_manifest or creation_manifest == row[0]
    if same_json:
        # 空 BLOB 表示初始清单与当前草稿共用同一份已校验的清单。
        initial = plan
        initial_manifest = plan.to_dict(include_plan_hash=False)
    else:
        initial_json = decompress(creation_manifest).decode("utf-8")
        initial_value = json.loads(initial_json)
        if initial_json != json_text(initial_value):
            raise ValueError("source-mismatch: 初始 creation manifest 不是规范 JSON")
        initial = unsealed_context_plan_from_dict(initial_value)
        if any(item.body is not None for item in initial.contributions):
            raise ValueError("source-mismatch: creation registry 不得包含 inline body")
        initial_manifest = initial.to_dict(include_plan_hash=False)
    if (initial.session_id, initial.thread_id, initial.plan_id, initial.plan_creation_idempotency_key) != (
        session_id,
        thread_id,
        plan_id,
        row[8],
    ) or row[2] != _creation_hash_manifest(original_preimage(initial_manifest, initial.v2_evidence)):
        raise ValueError("source-mismatch: plan creation preimage 不一致")
    if row[3] == 0 and not same_json and initial_manifest != plan.to_dict(include_plan_hash=False):
        raise ValueError(
            "source-mismatch: 未修订 draft 与初始 creation manifest 不一致"
        )
    if expected_creation_hash is not None:
        # 原签名已按旧证据复核，同键重试按当前的业务输入比对。
        current_hash = row[2]
        if initial.v2_evidence is not None:
            initial_manifest.pop("v2_evidence")
            current_hash = _creation_hash_manifest(initial_manifest)
        if current_hash != expected_creation_hash:
            raise ValueError("plan-idempotency-conflict: 同一创建键的初始输入不一致")
    snapshot = None
    if assembly is not None:
        snapshot_value = load_snapshot(connection, assembly[0])
        snapshot = ContextAssemblySnapshot.from_dict(snapshot_value)
        validate_sealed_plan(plan, snapshot)
        seal_hash = persisted_runtime_seal_hash(
            canonical_json_bytes(original_preimage(snapshot_value, snapshot.v2_evidence)).decode("utf-8"),
            assembly[1], row[10],
        )
        if row[7] != seal_hash:
            raise ValueError("source-mismatch: sealed plan preimage 与 assembly 不一致")
    registration = ContextPlanRegistration(
        session_id=session_id,
        thread_id=thread_id,
        draft=plan,
        creation_hash=row[2],
        draft_hash=row[1], draft_manifest=row[0],
        revision=row[3],
        plan_state=row[4],
        assembly_id=row[5],
        seal_idempotency_key=row[6],
        seal_hash=row[7],
        seal_input_hash=row[10],
        sealed_snapshot=snapshot,
    )
    if validated_predecessors is not None and assembly is not None:
        validated_predecessors[key] = _ValidatedPredecessor(row, assembly, registration)
    return registration


def create_registration(
    connection: sqlite3.Connection, plan: ContextRequestPlan,
) -> ContextPlanRegistration:
    require_transaction(connection)
    require_owner(connection, plan.session_id, plan.thread_id)
    manifest = draft_manifest(plan)
    input_hash = _creation_hash_manifest(manifest)
    creation = (plan.session_id, plan.thread_id, plan.plan_creation_idempotency_key)
    existing = connection.execute(
        "SELECT plan_id FROM context_plans WHERE session_id=? AND thread_id=? AND plan_creation_idempotency_key=? "
        "UNION ALL SELECT plan_id FROM context_assemblies WHERE session_id=? AND thread_id=? "
        "AND retired_plan_creation_key=?", (*creation, *creation),
    ).fetchone()
    if existing is not None:
        return read_registration(
            connection, plan.session_id, plan.thread_id, existing[0], expected_creation_hash=input_hash,
        )
    identity = (plan.session_id, plan.thread_id, plan.plan_id)
    if connection.execute(
        "SELECT 1 FROM context_plans WHERE session_id = ? AND thread_id = ? AND plan_id = ?",
        identity,
    ).fetchone() or connection.execute(
        "SELECT 1 FROM context_assemblies WHERE session_id=? AND thread_id=? AND plan_id=? "
        "AND retired_plan_creation_key IS NOT NULL", identity,
    ).fetchone():
        raise ValueError("plan-idempotency-conflict: plan_id 已被另一创建键占用")
    timestamp = datetime.now(UTC).isoformat()
    manifest_bytes, manifest_hash = canonical_json_bytes_and_hash(manifest)
    packed_manifest = compress(manifest_bytes, level=1)
    connection.execute(
        "INSERT INTO context_plans(session_id, thread_id, plan_id, plan_creation_idempotency_key, "
        "creation_hash, creation_manifest, draft_manifest, draft_hash, revision, plan_state, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, X'', ?, ?, 0, 'unsealed', ?, ?)",
        (
            plan.session_id,
            plan.thread_id,
            plan.plan_id,
            plan.plan_creation_idempotency_key,
            input_hash,
            packed_manifest,
            manifest_hash,
            timestamp,
            timestamp,
        ),
    )
    draft = replace(plan, v2_evidence=None, contributions=tuple(
        replace(item, body=None) for item in plan.contributions
    ), tool_snapshot=())
    return ContextPlanRegistration(
        session_id=plan.session_id, thread_id=plan.thread_id, draft=draft,
        creation_hash=input_hash, draft_hash=manifest_hash, draft_manifest=packed_manifest,
        revision=0, plan_state="unsealed",
        assembly_id=None, seal_idempotency_key=None, seal_hash=None,
    )


def revise_registration(
    connection: sqlite3.Connection,
    plan: ContextRequestPlan,
    *,
    expected_revision: int,
) -> ContextPlanRegistration:
    require_transaction(connection)
    require_owner(connection, plan.session_id, plan.thread_id)
    if type(expected_revision) is not int or expected_revision < 0:
        raise ValueError("plan-revision-conflict: expected_revision 必须是非负整数")
    manifest = draft_manifest(plan)
    existing = read_registration(
        connection, plan.session_id, plan.thread_id, plan.plan_id,
    )
    if existing.plan_state != "unsealed":
        raise ValueError("assembly-idempotency-conflict: sealed plan 不可修订")
    if (
        existing.draft.plan_creation_idempotency_key
        != plan.plan_creation_idempotency_key
    ):
        raise ValueError("plan-idempotency-conflict: 修订不能改变 creation key")
    if existing.revision != expected_revision:
        raise ValueError("plan-revision-conflict: draft 已被其它写入修订")
    if draft_manifest(existing.draft) == manifest:
        return existing
    timestamp = datetime.now(UTC).isoformat()
    draft = replace(plan, v2_evidence=None, contributions=tuple(
        replace(item, body=None) for item in plan.contributions
    ), tool_snapshot=())
    manifest_bytes, manifest_hash = canonical_json_bytes_and_hash(manifest)
    packed_manifest = compress(manifest_bytes, level=1)
    cursor = connection.execute(
        "UPDATE context_plans SET creation_manifest = CASE "
        "WHEN creation_manifest = ? THEN X'' "
        "WHEN creation_manifest = X'' THEN draft_manifest ELSE creation_manifest END, "
        "draft_manifest = ?, draft_hash = ?, revision = revision + 1, updated_at = ? "
        "WHERE session_id = ? AND thread_id = ? AND plan_id = ? AND revision = ? AND plan_state = 'unsealed' "
        "AND draft_hash = ? AND draft_manifest = ?",
        (
            packed_manifest,
            packed_manifest,
            manifest_hash,
            timestamp,
            plan.session_id,
            plan.thread_id,
            plan.plan_id,
            expected_revision,
            existing.draft_hash, existing.draft_manifest,
        ),
    )
    if cursor.rowcount != 1:
        raise RuntimeError("plan-revision-conflict: draft CAS 写入失败")
    return replace(
        existing, draft=draft, draft_hash=manifest_hash,
        draft_manifest=packed_manifest, revision=expected_revision + 1,
    )
