"""per-session ``session-control.sqlite`` 的 collaboration 成员账本垂直链路。

承载 ``collaboration_ledger``/``collaboration_members`` 两张表的唯一实现：
member 登记幂等准入（create-or-get）、ledger revision 单调推进与读取、member
投影读取。成员登记与转正由本模块写入，成员事件和取消由同库 fanout owner 结算。
Thread 创建与成员变更共享原 Session 事务。

错误分类沿用宿主约定：``TypeError`` 输入类型错误、``ValueError`` 输入形态
非法、``KeyError`` 目标行不存在、``RuntimeError`` 语义冲突。
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, TypedDict, cast

from app.core.identifier import validate_session_id, validate_thread_id
from app.core.session_control_primitives import validate_thread_creation_key
from app.core.session_control_store.sql import (
    SELECT_COLLABORATION_LEDGER_REVISION,
)
from app.core.sqlite_state import load_sql

if TYPE_CHECKING:
    from app.core.session_control_store.contracts import ThreadSelection
    from app.core.session_control_store.thread_creation_record import (
        ThreadCreationRecord,
    )

# collaboration ledger（8.5-B，R25）：owner session 内 delegation/member
# 的权威协作账本。revision 随 member 登记、发布、取消与 board 变更单调推进；
# thread creation record 冻结登记 revision 与 membership preimage，publish
# 校验账本未回退及本 member 冻结内容一致；member 行随 thread catalog publish
# 在同一事务内 registering → published（原子可见性）。
_COLLABORATION_LEDGER_TABLE_DDL = load_sql(__package__, "migrations/collaboration_ledger.sql")

_COLLABORATION_MEMBERS_TABLE_DDL = load_sql(__package__, "migrations/collaboration_members.sql")

_COLLABORATION_MEMBER_COLUMNS = (
    "delegation_id, creation_idempotency_key, membership_preimage_hash, "
    "registered_revision, coordinator_session_id, coordinator_thread_id, "
    "child_thread_id, role, subagent_type, title, task_seed, team_id, work_mode, state, "
    "registered_at, updated_at"
)


class CollaborationMemberSummary(TypedDict):
    delegation_id: str
    creation_idempotency_key: str
    membership_preimage_hash: str
    registered_revision: int
    coordinator_session_id: str
    coordinator_thread_id: str
    child_thread_id: str
    role: str
    subagent_type: str
    title: str
    team_id: str | None
    work_mode: str | None
    state: str
    registered_at: str
    updated_at: str
    admission_state: str | None


def task_team_id(task_seed: str) -> str | None:
    context = json.loads(task_seed).get("trusted_context")
    team_id = context.get("team_id") if isinstance(context, dict) else None
    return team_id if isinstance(team_id, str) else None


def task_work_mode(task_seed: str) -> str | None:
    context = json.loads(task_seed).get("trusted_context")
    return context.get("work_mode") if isinstance(context, dict) else None


@dataclass(frozen=True, slots=True)
class CollaborationMemberInput:
    """创建请求中显式冻结的成员定义；child/creation/revision 由同库 owner 分配。"""

    coordinator_session_id: str
    coordinator_thread_id: str
    role: str
    subagent_type: str
    title: str


def membership_preimage_hash(
    *, creation_idempotency_key: str, creation_preimage_hash: str,
    delegation_id: str, child_thread_id: str, task_seed: str, task_reference: str,
    member: CollaborationMemberInput, registered_revision: int,
) -> str:
    """冻结成员内容及其精确创建归属；状态变化不改变这个 preimage。"""
    value = {
        "creation_idempotency_key": creation_idempotency_key,
        "creation_preimage_hash": creation_preimage_hash,
        "delegation_id": delegation_id, "child_thread_id": child_thread_id,
        "coordinator_session_id": member.coordinator_session_id,
        "coordinator_thread_id": member.coordinator_thread_id,
        "role": member.role, "subagent_type": member.subagent_type,
        "title": member.title, "task_seed": task_seed, "task_reference": task_reference,
        "registered_revision": registered_revision,
    }
    return hashlib.sha256(json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode()).hexdigest()


def prepare_collaboration_member(
    connection: sqlite3.Connection, *, creation_idempotency_key: str,
    creation_preimage_hash: str, delegation_id: str, child_thread_id: str,
    task_seed: str, task_reference: str, member: CollaborationMemberInput,
) -> tuple[int, str]:
    """只在 creation owner 的原事务内登记，禁止独立 member 准入。"""
    if not connection.in_transaction:
        raise RuntimeError("collaboration member 必须随 creation 在同一事务准备")
    if connection.execute(
        "SELECT 1 FROM thread_catalog WHERE thread_id=?", (member.coordinator_thread_id,),
    ).fetchone() is None:
        raise RuntimeError("delegated parent thread 不在 owner catalog")
    if connection.execute(
        "SELECT 1 FROM collaboration_members WHERE delegation_id=? OR creation_idempotency_key=?",
        (delegation_id, creation_idempotency_key),
    ).fetchone() is not None:
        raise RuntimeError("collaboration member 已绑定其他 creation，拒绝换绑")
    connection.execute("UPDATE collaboration_ledger SET revision=revision+1 WHERE id=1")
    revision = int(connection.execute(SELECT_COLLABORATION_LEDGER_REVISION).fetchone()[0])
    frozen_hash = membership_preimage_hash(
        creation_idempotency_key=creation_idempotency_key,
        creation_preimage_hash=creation_preimage_hash, delegation_id=delegation_id,
        child_thread_id=child_thread_id, task_seed=task_seed, task_reference=task_reference, member=member,
        registered_revision=revision,
    )
    now = datetime.now(UTC).isoformat()
    connection.execute(
        f"INSERT INTO collaboration_members ({_COLLABORATION_MEMBER_COLUMNS}) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'registering',?,?)",
        (delegation_id, creation_idempotency_key, frozen_hash, revision,
         member.coordinator_session_id, member.coordinator_thread_id, child_thread_id,
         member.role, member.subagent_type, member.title, task_seed, task_team_id(task_seed), task_work_mode(task_seed), now, now),
    )
    return revision, frozen_hash


def validate_collaboration_member(
    connection: sqlite3.Connection, row: sqlite3.Row | dict[str, object],
) -> None:
    """所有读取、发布及执行准入都比较同一 creation 冻结值，不接纳漂移成员。"""
    creation = connection.execute(
        "SELECT * FROM thread_creation_records WHERE thread_creation_idempotency_key=?",
        (row["creation_idempotency_key"],),
    ).fetchone()
    if creation is None:
        raise RuntimeError("collaboration member 缺少原 creation record")
    if (creation["delegation_id"] is None or creation["task_seed"] is None
        or creation["task_reference"] is None
        or creation["collaboration_precondition_revision"] is None
        or creation["membership_preimage_hash"] is None):
        raise RuntimeError("collaboration member 的 creation 缺少冻结 membership 字段")
    member = CollaborationMemberInput(
        coordinator_session_id=str(row["coordinator_session_id"]),
        coordinator_thread_id=str(row["coordinator_thread_id"]),
        role=str(row["role"]), subagent_type=str(row["subagent_type"]),
        title=str(row["title"]),
    )
    try:
        reference = json.loads(creation["task_reference"])
    except ValueError as error:
        raise RuntimeError("collaboration member 的 creation task reference 损坏") from error
    if not isinstance(reference, dict):
        raise RuntimeError("collaboration member 的 creation task reference 必须是对象")  # noqa: TRY004
    expected = membership_preimage_hash(
        creation_idempotency_key=str(creation["thread_creation_idempotency_key"]),
        creation_preimage_hash=str(creation["preimage_hash"]),
        delegation_id=str(creation["delegation_id"]),
        child_thread_id=str(creation["child_thread_id"]), task_seed=str(creation["task_seed"]),
        task_reference=str(creation["task_reference"]),
        member=member, registered_revision=int(creation["collaboration_precondition_revision"]),
    )
    if (
        row["delegation_id"] != creation["delegation_id"]
        or row["child_thread_id"] != creation["child_thread_id"]
        or row["task_seed"] != creation["task_seed"]
        or row["team_id"] != task_team_id(str(creation["task_seed"]))
        or row["work_mode"] != task_work_mode(str(creation["task_seed"]))
        or row["registered_revision"] != creation["collaboration_precondition_revision"]
        or row["membership_preimage_hash"] != expected
        or creation["membership_preimage_hash"] != expected
        or reference.get("parent_session_id") != member.coordinator_session_id
        or reference.get("parent_thread_id") != member.coordinator_thread_id
        or reference.get("delegation_id") != row["delegation_id"]
    ):
        raise RuntimeError("collaboration member 与 creation 冻结 membership preimage 不一致")
    states = {"preparing": "registering", "published": "published", "aborted": "cancelled"}
    if row["state"] != states[creation["state"]]:
        raise RuntimeError("collaboration member 与 creation publication 状态不一致")
    ledger = connection.execute(SELECT_COLLABORATION_LEDGER_REVISION).fetchone()
    if ledger is None or int(ledger[0]) < int(row["registered_revision"]):
        raise RuntimeError("collaboration ledger revision 已回退或缺失")
    if connection.execute(
        "SELECT 1 FROM thread_catalog WHERE thread_id=?", (member.coordinator_thread_id,),
    ).fetchone() is None:
        raise RuntimeError("collaboration member 的 parent thread 不在同 owner catalog")



@dataclass(frozen=True, slots=True)
class CollaborationMember:
    """collaboration_members 表行的不可变投影（8.5-B 协作账本）。

    ``state`` 闭集为 ``registering/published/cancelled``；member 随
    thread catalog publish 在同一事务内转正（child 身份在 prepare 时冻结，
    原子可见性）；record abort 定点取消且同 delegation 不换绑。
    """

    delegation_id: str
    creation_idempotency_key: str
    membership_preimage_hash: str
    registered_revision: int
    coordinator_session_id: str
    coordinator_thread_id: str
    child_thread_id: str
    role: str
    subagent_type: str
    title: str
    task_seed: str
    state: str
    registered_at: str
    updated_at: str


class CollaborationMixin:
    """collaboration ledger 与 member 账本方法族（装配进 SessionControlStore）。"""

    def create_or_get_thread_creation_record(
        self,
        *,
        idempotency_key: str,
        initial_state: str,
        preimage_hash: str,
        graph_binding: str,
        capability_profile: str,
        created_at: datetime | None = None,
        thread_id: str | None = None,
        delegation_id: str | None = None,
        task_seed: str | None = None,
        task_reference: str | None = None,
        owner_session_id: str | None = None,
        collaboration_member: CollaborationMemberInput | None = None,
        purpose: str = "task",
        request_intent_json: str | None = None,
        fork_delivery_request_id: str | None = None,
        selection: ThreadSelection | None = None,
        source_thread_id: str | None = None,
    ) -> ThreadCreationRecord:
        """同一事务冻结 Thread 和委派成员，重复请求核对原登记身份。"""
        with self._write_transaction() as connection:
            record, inserted = self._prepare_thread_creation_transaction(
                idempotency_key=idempotency_key, initial_state=initial_state,
                preimage_hash=preimage_hash, graph_binding=graph_binding,
                capability_profile=capability_profile, created_at=created_at,
                thread_id=thread_id, delegation_id=delegation_id, task_seed=task_seed,
                task_reference=task_reference, purpose=purpose, request_intent_json=request_intent_json,
                fork_delivery_request_id=fork_delivery_request_id, selection=selection,
                source_thread_id=source_thread_id,
            )
            if (delegation_id is None) != (collaboration_member is None):
                raise ValueError("delegated creation 必须同时提供 delegation 与 member")
            if collaboration_member is None:
                return record
            if not isinstance(collaboration_member, CollaborationMemberInput):
                raise TypeError("collaboration_member 必须是 CollaborationMemberInput")
            if task_seed is None or task_reference is None or owner_session_id is None:
                raise ValueError("delegated creation 必须冻结 owner、task seed/reference")
            validate_session_id(owner_session_id)
            validate_thread_id(collaboration_member.coordinator_thread_id)
            for value in (collaboration_member.coordinator_session_id,
                          collaboration_member.coordinator_thread_id,
                          collaboration_member.role, collaboration_member.subagent_type,
                          collaboration_member.title):
                if not isinstance(value, str) or not value:
                    raise ValueError("collaboration member 冻结字段不能为空")
            reference = json.loads(task_reference)
            if (reference.get("parent_session_id"), reference.get("parent_thread_id"),
                reference.get("delegation_id"), collaboration_member.coordinator_session_id) != (
                    owner_session_id, collaboration_member.coordinator_thread_id,
                    delegation_id, owner_session_id):
                raise RuntimeError("collaboration member 与 owner/task reference 不一致")
            if not inserted:
                if (record.initial_state, record.graph_binding, record.capability_profile,
                    record.task_seed, record.task_reference) != (
                        initial_state, graph_binding, capability_profile, task_seed, task_reference):
                    raise RuntimeError("delegated creation 同 key 的冻结请求 preimage 冲突")
                member = self.get_collaboration_member(delegation_id)
                if record.state == "aborted" or (
                    member.coordinator_session_id, member.coordinator_thread_id,
                    member.role, member.subagent_type, member.title, member.task_seed,
                ) != (
                    collaboration_member.coordinator_session_id, collaboration_member.coordinator_thread_id,
                    collaboration_member.role, collaboration_member.subagent_type,
                    collaboration_member.title, task_seed,
                ):
                    raise RuntimeError("collaboration member 幂等 preimage 冲突或已取消")
                return record
            revision, membership_hash = prepare_collaboration_member(
                connection, creation_idempotency_key=idempotency_key,
                creation_preimage_hash=preimage_hash, delegation_id=delegation_id,
                child_thread_id=record.child_thread_id, task_seed=task_seed,
                task_reference=task_reference, member=collaboration_member,
            )
            connection.execute(
                "UPDATE thread_creation_records SET collaboration_precondition_revision=?, "
                "membership_preimage_hash=? WHERE thread_creation_idempotency_key=?",
                (revision, membership_hash, idempotency_key),
            )
            self._freeze_collaboration_member_change_transaction(
                connection, delegation_id, "member.registered", bump_revision=False,
            )
            return replace(record, collaboration_precondition_revision=revision, membership_preimage_hash=membership_hash)

    def publish_thread_creation_record(
        self, idempotency_key: str, *, session_id: str,
    ) -> ThreadCreationRecord:
        """同一事务发布 Thread；委派同时转正成员并冻结投递。"""
        validate_thread_creation_key(idempotency_key)
        with self._write_transaction(notify=False) as connection:
            row = self._fetch_thread_creation_record(connection, idempotency_key)
            if row is None:
                raise KeyError(f"thread creation record 不存在: key={idempotency_key!r}")
            delegated = row["delegation_id"] is not None or row["collaboration_precondition_revision"] is not None
            before_publish = (
                partial(self._publish_prepared_collaboration_member, connection, row, session_id=session_id)
                if delegated else None
            )
            published = self._publish_thread_creation_transaction(
                connection, row, session_id=session_id, before_publish=before_publish,
            )
            if delegated:
                self._freeze_collaboration_member_change_transaction(
                    connection, str(row["delegation_id"]), "member.published",
                )
        self.notify_thread_directory_change(self.database_path)
        return published

    def abort_thread_creation_record(
        self,
        idempotency_key: str,
        reason: str,
    ) -> ThreadCreationRecord:
        """终结 ThreadCreationRecord：preparing → aborted（记 reason）。

        ``published`` 不可撤销（RuntimeError，8.5-A：CAS 失败不发布、
        已发布不回退）；已 aborted 幂等返回既有 record（不覆盖原
        abort_reason）。
        """
        validate_thread_creation_key(idempotency_key)
        if not isinstance(reason, str):
            raise TypeError(f"abort reason 必须是字符串: {reason!r}")
        if not reason:
            raise ValueError("abort reason 不能为空")
        integrity_error: RuntimeError | None = None
        integrity_cause: KeyError | RuntimeError | None = None
        with self._write_transaction() as connection:
            row = self._fetch_thread_creation_record(connection, idempotency_key)
            if row is None:
                raise KeyError(
                    f"thread creation record 不存在: key={idempotency_key!r}"
                )
            state = str(row["state"])
            if state == "published":
                raise RuntimeError(
                    f"thread creation record 已发布，不可撤销: key={idempotency_key!r}"
                )
            if state == "aborted":
                if row["delegation_id"] is not None:
                    self.get_collaboration_member(str(row["delegation_id"]))
                return self._thread_creation_record_from_row(row)
            member_snapshot = None
            if row["delegation_id"] is not None:
                member_snapshot = self.registered_collaboration_member_snapshot(row)
                try:
                    self.get_collaboration_member(str(row["delegation_id"]))
                except (KeyError, RuntimeError) as error:
                    # 损坏不阻止终结原 operation；提交后仍显式报告，绝不重基。
                    integrity_cause = error
                    integrity_error = RuntimeError(
                        "thread creation abort 已终结原 operation，但 membership 完整性失败: "
                        f"key={idempotency_key!r}, delegation={row['delegation_id']!r}, "
                        f"thread_id={row['child_thread_id']}, stage=abort_membership, error={type(error).__name__}"
                    )
                    logging.getLogger(__name__).error("%s；完整诊断见异常链", integrity_error, exc_info=error)
            aborted = self._abort_thread_creation_transaction(
                connection, row, reason if integrity_error is None else f"{reason}; {integrity_error}",
            )
            if member_snapshot is not None:
                self.cancel_prepared_collaboration_member(connection, member_snapshot=member_snapshot)
        if integrity_error is not None:
            raise integrity_error from integrity_cause
        return aborted

    def mark_thread_creation_published(self, idempotency_key: str) -> ThreadCreationRecord:
        """响应前核对已发布的 Thread，以及适用的原委派登记。"""
        record = self._require_published_thread_creation(idempotency_key)
        if record.delegation_id is not None:
            self.get_collaboration_member(record.delegation_id)
        return record

    def _publish_prepared_collaboration_member(
        self, connection: sqlite3.Connection, creation: sqlite3.Row, *, session_id: str,
    ) -> None:
        """在 Thread 创建事务中将冻结成员转正，随后由原 fanout 记录投递。"""
        delegation_id = creation["delegation_id"]
        revision = creation["collaboration_precondition_revision"]
        if revision is None:
            raise RuntimeError(
                "delegated thread creation record 缺少 collaboration precondition revision: "
                f"key={creation['thread_creation_idempotency_key']!r}"
            )
        try:
            member = self.get_collaboration_member(str(delegation_id))
        except KeyError as error:
            raise RuntimeError("thread creation publish 的 collaboration member 缺失") from error
        if member.coordinator_session_id != session_id:
            raise RuntimeError("collaboration member 与 publish owner Session 不一致")
        connection.execute(
            "UPDATE collaboration_members SET state = 'published', updated_at = ? WHERE delegation_id = ?",
            (datetime.now(UTC).isoformat(), delegation_id),
        )

    def list_collaboration_member_summaries(
        self, *, coordinator_session_id: str | None = None, active_threads_only: bool = False,
    ) -> tuple[CollaborationMemberSummary, ...]:
        """普通投影只读归属和状态；任务正文的完整核验留给执行、发布及恢复。"""
        self._ensure_open()
        rows = self._connection.execute(
            "SELECT m.delegation_id,m.creation_idempotency_key,m.membership_preimage_hash,"
            "m.registered_revision,m.coordinator_session_id,m.coordinator_thread_id,"
            "m.child_thread_id,m.role,m.subagent_type,m.title,m.team_id,m.work_mode,m.state,"
            "m.registered_at,m.updated_at,i.state AS admission_state "
            "FROM collaboration_members m LEFT JOIN thread_execution_intents i "
            "ON i.thread_id=m.child_thread_id "
            + ("WHERE m.child_thread_id IN (SELECT thread_id FROM thread_catalog WHERE archived_at IS NULL) "
               if active_threads_only else "")
            + "ORDER BY m.registered_at,m.delegation_id"
        ).fetchall()
        if coordinator_session_id is not None and any(
            row["coordinator_session_id"] != coordinator_session_id for row in rows
        ):
            raise RuntimeError("collaboration member 与读取 Session owner 不一致")
        return tuple(cast(CollaborationMemberSummary, dict(row)) for row in rows)
    # collaboration ledger（8.5-B，R25：delegation/member 权威账本）
    # ------------------------------------------------------------------

    def _collaboration_member_from_row(self, row: sqlite3.Row) -> CollaborationMember:
        validate_collaboration_member(self._connection, row)
        return CollaborationMember(
            delegation_id=str(row["delegation_id"]),
            creation_idempotency_key=str(row["creation_idempotency_key"]),
            membership_preimage_hash=str(row["membership_preimage_hash"]),
            registered_revision=int(row["registered_revision"]),
            coordinator_session_id=str(row["coordinator_session_id"]),
            coordinator_thread_id=str(row["coordinator_thread_id"]),
            child_thread_id=str(row["child_thread_id"]),
            role=str(row["role"]),
            subagent_type=str(row["subagent_type"]),
            title=str(row["title"]),
            task_seed=str(row["task_seed"]),
            state=str(row["state"]),
            registered_at=str(row["registered_at"]),
            updated_at=str(row["updated_at"]),
        )

    def get_collaboration_ledger_revision(self) -> int:
        """返回 collaboration ledger 当前单调 revision。"""
        self._ensure_open()
        row = self._connection.execute(
            SELECT_COLLABORATION_LEDGER_REVISION
        ).fetchone()
        if row is None:
            raise RuntimeError(
                "collaboration ledger row 缺失（库被外部改动，fail closed）: "
                f"path={self.database_path}"
            )
        return int(row["revision"])

    def get_collaboration_member(self, delegation_id: str) -> CollaborationMember:
        """按 delegation 幂等键返回 member 投影；不存在抛 KeyError。"""
        validate_thread_creation_key(delegation_id)
        self._ensure_open()
        row = self._connection.execute(
            f"SELECT {_COLLABORATION_MEMBER_COLUMNS} "
            "FROM collaboration_members WHERE delegation_id = ?",
            (delegation_id,),
        ).fetchone()
        if row is None:
            raise KeyError(
                f"collaboration member 不存在: delegation_id={delegation_id!r}"
            )
        return self._collaboration_member_from_row(row)

    def list_collaboration_members(
        self,
        *,
        coordinator_session_id: str | None = None,
    ) -> tuple[CollaborationMember, ...]:
        """列出 member（可选按 coordinator session 过滤；确定性排序）。"""
        self._ensure_open()
        if coordinator_session_id is not None:
            validate_session_id(coordinator_session_id)
        rows = self._connection.execute(
            f"SELECT {_COLLABORATION_MEMBER_COLUMNS} FROM collaboration_members "
            "ORDER BY registered_at, delegation_id"
        ).fetchall()
        if coordinator_session_id is not None and any(
            row["coordinator_session_id"] != coordinator_session_id for row in rows
        ):
            raise RuntimeError("collaboration member 与读取 Session owner 不一致")
        return tuple(
            self._collaboration_member_from_row(row) for row in rows
        )

    @staticmethod
    def _team_member_revision(connection: sqlite3.Connection, team_id: str, thread_id: str) -> int:
        row = connection.execute(
            "SELECT CASE WHEN json_extract(b.board_json,'$.coordinator_thread_id')=? THEN 0 "
            "ELSE m.registered_revision END FROM collaboration_boards b "
            "LEFT JOIN collaboration_team_memberships m ON m.team_id=b.team_id AND m.child_thread_id=? "
            "WHERE b.team_id=?", (thread_id, thread_id, team_id),
        ).fetchone()
        if row is None or row[0] is None:
            raise PermissionError("目标或来源 Thread 不具有当前团队成员资格")
        return row[0]

    def team_member_revision(self, team_id: str, thread_id: str) -> int:
        self._ensure_open()
        return self._team_member_revision(self._connection, team_id, thread_id)

    def list_team_memberships(self) -> tuple[dict[str, object], ...]:
        """只投影当前资格；委派的初始准入状态继续来自原 intent。"""
        self._ensure_open()
        rows = self._connection.execute(
            "SELECT q.*, 'published' AS state, "
            "json_extract(b.board_json,'$.session_id') AS coordinator_session_id, "
            "json_extract(b.board_json,'$.coordinator_thread_id') AS coordinator_thread_id, "
            "i.state AS admission_state "
            "FROM collaboration_team_memberships q "
            "JOIN collaboration_boards b ON b.team_id=q.team_id "
            "LEFT JOIN thread_execution_intents i ON i.thread_id=q.child_thread_id AND q.delegation_id IS NOT NULL "
            "ORDER BY q.registered_revision"
        ).fetchall()
        return tuple(dict(row) for row in rows)

    def _change_team_membership(
        self, connection: sqlite3.Connection, board: dict[str, object], event: dict[str, object],
    ) -> str | None:
        """在原 board CAS 事务里改变资格，并为离开者保留一次撤回投递。"""
        thread_id = cast(dict[str, str], event["payload"])["thread_id"]
        validate_thread_id(thread_id)
        coordinator = board["coordinator_thread_id"]
        if event["actor_thread_id"] != coordinator or thread_id == coordinator:
            raise PermissionError("只有团队协调者可以管理子 Thread 的成员资格")
        if connection.execute(
            "SELECT 1 FROM thread_catalog WHERE thread_id=? AND kind='child'", (thread_id,),
        ).fetchone() is None:
            raise KeyError(f"当前 Session 未发布此子 Thread: {thread_id}")
        current = self.team_membership_admission(thread_id, connection=connection)
        revision = self.get_collaboration_ledger_revision() + 1
        if event["type"] == "member.joined":
            if current is not None:
                raise ValueError(f"Thread 已加入团队: {current['team_id']}")
            connection.execute(
                "INSERT INTO collaboration_team_memberships VALUES (?,?,?,NULL,'member','write',?)",
                (thread_id, board["team_id"], revision, event["created_at"]),
            )
            return None
        if current is None or current["team_id"] != board["team_id"]:
            raise ValueError(f"Thread 当前没有此团队的资格: {thread_id}")
        self.check_team_departure(connection, board, thread_id, current["admission_state"])
        connection.execute("DELETE FROM collaboration_team_memberships WHERE child_thread_id=?", (thread_id,))
        return thread_id

    def team_membership_admission(
        self, thread_id: str, *, connection: sqlite3.Connection,
    ) -> sqlite3.Row | None:
        return connection.execute(
            "SELECT q.team_id, i.state AS admission_state FROM collaboration_team_memberships q "
            "LEFT JOIN thread_execution_intents i ON i.thread_id=q.child_thread_id AND q.delegation_id IS NOT NULL "
            "WHERE q.child_thread_id=?",
            (thread_id,),
        ).fetchone()

    @staticmethod
    def check_team_departure(
        connection: sqlite3.Connection, board: dict[str, object], thread_id: str, admission_state: str | None,
    ) -> None:
        if admission_state == "pending":
            raise ValueError(f"Thread 仍有未结团队初始派发: {thread_id}")
        tasks = cast(list[dict[str, object]], board["tasks"])
        blockers = [str(task["task_id"]) for task in tasks if task["assignee_thread_id"] == thread_id and (
            task["status"] in {"queued", "in_progress", "blocked"}
            or (task["status"] == "failed" and task.get("error") is not None)
        )]
        if blockers:
            raise ValueError(f"Thread 仍有未结团队任务: {', '.join(blockers)}")
        cancelled = {task["task_id"] for task in tasks if task["status"] == "cancelled"}
        pending = next((row[0] for row in connection.execute(
            "SELECT json_extract(wakeup_json,'$.metadata.team_task_id') FROM collaboration_fanouts "
            "WHERE state='pending' AND json_extract(wakeup_json,'$.target_thread_id')=? "
            "AND json_extract(wakeup_json,'$.metadata.team_id')=? "
            "AND json_extract(wakeup_json,'$.metadata.source')='team_task_assignment'",
            (thread_id, board["team_id"]),
        ) if row[0] not in cancelled), None)
        if pending is not None:
            raise ValueError(f"Thread 仍有未结团队派发: {pending}")
