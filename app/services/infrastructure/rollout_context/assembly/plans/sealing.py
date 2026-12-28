"""封存事务中的 plan CAS 与显式失败控制记录；不创建第二个提交。"""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import UTC, datetime

from app.core.identifier import create_uuid_hex
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.services.infrastructure.rollout_context.assembly.plans.manifest import (
    runtime_seal_projection,
    validate_sealed_plan,
)
from app.services.infrastructure.rollout_context.assembly.plans.registry import (
    ContextPlanRegistration,
    read_registration,
    require_owner,
    require_transaction,
)
from app.services.infrastructure.rollout_context.assembly.plans.types import (
    ContextPlanAdoption,
    ContextPlanSeal,
)


def preflight_seal(
    connection: sqlite3.Connection,
    snapshot: ContextAssemblySnapshot,
    *,
    seal_idempotency_key: str,
    seal_input_hash: str | None,
    adopted: ContextPlanAdoption | None = None,
    detail_key: str | None,
) -> ContextPlanSeal:
    require_owner(connection, snapshot.session_id, snapshot.thread_id)
    if not isinstance(seal_idempotency_key, str) or not seal_idempotency_key:
        raise ValueError("assembly-idempotency-conflict: seal 必须有非空幂等键")
    if adopted is not None:
        if (snapshot.plan_hash is not None or seal_input_hash is not None or detail_key is not None
                or adopted.assembly_id is not None or not adopted.creation_key
                or (adopted.session_id, adopted.thread_id, adopted.plan_id)
                != (snapshot.session_id, snapshot.thread_id, snapshot.plan_id)):
            raise ValueError("source-mismatch: 普通采用身份非法")
        if connection.execute(
            "SELECT 1 FROM context_assemblies WHERE session_id=? AND thread_id=? "
            "AND retired_plan_creation_key IS NOT NULL AND (plan_id=? OR retired_plan_creation_key=?)",
            (snapshot.session_id, snapshot.thread_id, snapshot.plan_id, adopted.creation_key),
        ).fetchone():
            raise ValueError("assembly-idempotency-conflict: 计划已退役")
        return ContextPlanSeal(adopted, snapshot, None, seal_idempotency_key, None, None, None)
    projection, input_bound_hash = runtime_seal_projection(
        snapshot, detail_key, seal_input_hash,
    )
    registered = read_registration(
        connection, snapshot.session_id, snapshot.thread_id, snapshot.plan_id,
    )
    if registered.plan_state == "sealed" and (
        registered.assembly_id != snapshot.assembly_id
        or registered.seal_idempotency_key != seal_idempotency_key
        or registered.seal_input_hash != seal_input_hash
        or registered.seal_hash != input_bound_hash
    ):
        raise ValueError("assembly-idempotency-conflict: 同一 plan 已封存为不同请求")
    validate_sealed_plan(registered.draft, snapshot)
    return ContextPlanSeal(
        registered=registered, snapshot=snapshot, projection=projection,
        seal_idempotency_key=seal_idempotency_key, seal_input_hash=seal_input_hash,
        detail_key=detail_key, seal_hash=input_bound_hash,
    )


def bind_sealed_registration(
    connection: sqlite3.Connection,
    prepared: ContextPlanSeal,
    *,
    snapshot_blob: bytes,
) -> ContextPlanRegistration | ContextPlanAdoption:
    """核对同事务实际写入的清单后绑定 plan；不重新展开刚封存的内容 DAG。"""
    require_transaction(connection)
    snapshot, registered = prepared.snapshot, prepared.registered
    require_owner(connection, snapshot.session_id, snapshot.thread_id)
    row = connection.execute(
        "SELECT snapshot_json, detail_ref FROM context_assemblies "
        "WHERE session_id = ? AND thread_id = ? AND plan_id = ? AND assembly_id = ?",
        (snapshot.session_id, snapshot.thread_id, snapshot.plan_id, snapshot.assembly_id),
    ).fetchone()
    if (
        row is None
        or row[1] != prepared.detail_key
        or row[0] != snapshot_blob
    ):
        raise ValueError(
            "source-mismatch: plan seal 必须与同事务 assembly snapshot 相符"
        )
    if registered.plan_state == "sealed":
        return registered
    if isinstance(registered, ContextPlanAdoption):
        now = datetime.now(UTC).isoformat()
        cursor = connection.execute(
            "INSERT INTO context_plans(session_id,thread_id,plan_id,plan_creation_idempotency_key,"
            "revision,plan_state,assembly_id,seal_idempotency_key,created_at,updated_at) "
            "VALUES(?,?,?,?,0,'sealed',?,?,?,?) ON CONFLICT DO NOTHING",
            (snapshot.session_id, snapshot.thread_id, snapshot.plan_id, registered.creation_key,
             snapshot.assembly_id, prepared.seal_idempotency_key, now, now),
        )
        if cursor.rowcount != 1:
            raise ValueError("assembly-idempotency-conflict: 计划或创建键已被采用")
        return replace(registered, assembly_id=snapshot.assembly_id)
    cursor = connection.execute(
        "UPDATE context_plans SET plan_state = 'sealed', assembly_id = ?, "
        "seal_idempotency_key = ?, seal_hash = ?, seal_input_hash = ?, updated_at = ? "
        "WHERE session_id = ? AND thread_id = ? AND plan_id = ? AND plan_state = 'unsealed' AND revision = ? "
        "AND draft_hash = ? AND draft_manifest = ? AND creation_hash = ?",
        (
            snapshot.assembly_id,
            prepared.seal_idempotency_key,
            prepared.seal_hash,
            prepared.seal_input_hash,
            datetime.now(UTC).isoformat(),
            snapshot.session_id,
            snapshot.thread_id,
            snapshot.plan_id,
            registered.revision,
            registered.draft_hash, registered.draft_manifest, registered.creation_hash,
        ),
    )
    if cursor.rowcount != 1:
        current = connection.execute(
            "SELECT revision, draft_hash, draft_manifest FROM context_plans "
            "WHERE session_id = ? AND thread_id = ? AND plan_id = ?",
            (snapshot.session_id, snapshot.thread_id, snapshot.plan_id),
        ).fetchone()
        if current is not None and current[0] == registered.revision and current[1:] != (
            registered.draft_hash, registered.draft_manifest,
        ):
            raise ValueError("source-mismatch: plan draft manifest hash/文本在 seal preflight 后变化")
        raise RuntimeError("assembly-idempotency-conflict: plan seal CAS 失败")
    return replace(
        registered, plan_state="sealed", assembly_id=snapshot.assembly_id,
        seal_idempotency_key=prepared.seal_idempotency_key,
        seal_hash=prepared.seal_hash, seal_input_hash=prepared.seal_input_hash,
        sealed_snapshot=snapshot,
    )


def record_seal_failure(
    connection: sqlite3.Connection,
    session_id: str,
    thread_id: str,
    plan_id: str,
    *,
    seal_idempotency_key: str,
    error_code: str,
) -> str:
    """失败仅记录闭合的错误分类，禁止把含敏感正文的异常信息落盘。"""
    require_transaction(connection)
    require_owner(connection, session_id, thread_id)
    registered = read_registration(connection, session_id, thread_id, plan_id)
    if registered.plan_state != "unsealed":
        raise ValueError("assembly-idempotency-conflict: sealed plan 不能新增失败尝试")
    if not isinstance(seal_idempotency_key, str) or not seal_idempotency_key:
        raise ValueError("assembly-idempotency-conflict: seal failure 缺少幂等键")
    if error_code not in {
        "source-mismatch",
        "detail-unavailable",
        "plan-order-integrity",
        "plan-hash-mismatch",
        "request-hash-mismatch",
        "seal-storage-failure",
        "context-capacity-exceeded",
    }:
        raise ValueError("seal failure error_code 不属于允许的控制分类")
    failure_id = f"seal-failure:{create_uuid_hex()}"
    connection.execute(
        "INSERT INTO context_plan_seal_failures(failure_id, session_id, thread_id, plan_id, revision, "
        "seal_idempotency_key, error_code, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            failure_id,
            session_id,
            thread_id,
            plan_id,
            registered.revision,
            seal_idempotency_key,
            error_code,
            datetime.now(UTC).isoformat(),
        ),
    )
    return failure_id
