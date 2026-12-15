"""同一 Session collaboration board/event/fanout 的权威事务与恢复记录。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime

from app.core.identifier import validate_session_id, validate_thread_id
from app.core.session_control_store.collaboration import validate_collaboration_member
from app.core.session_control_thread_catalog.thread_catalog import read_fence_row
from app.core.sqlite_state import load_sql

COLLABORATION_STATE_DDL = (
    load_sql(__package__, "migrations/collaboration_boards.sql"),
    load_sql(__package__, "migrations/collaboration_team_memberships.sql"),
    load_sql(__package__, "migrations/collaboration_events.sql"),
    load_sql(__package__, "migrations/collaboration_fanouts.sql"),
    load_sql(__package__, "migrations/collaboration_fanouts_pending.sql"),
    load_sql(__package__, "migrations/collaboration_deliveries.sql"),
    load_sql(__package__, "migrations/collaboration_deliveries_pending.sql"),
)


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True, slots=True)
class CollaborationDelivery:
    thread_id: str
    state: str
    error: str | None


@dataclass(frozen=True, slots=True)
class CollaborationFanoutRecord:
    ledger_revision: int
    session_id: str
    event_hash: str
    payload_json: str
    lease_id: str
    wakeup_json: str | None
    wakeup_receipt_json: str | None
    state: str
    recipients: tuple[CollaborationDelivery, ...]


class CollaborationFanoutMixin:
    """board、成员 publication 与逐 recipient 状态复用同一 control owner。"""

    def collaboration_board_summaries(self, *, include_tasks: bool) -> tuple[str, ...]:
        """在 SQLite 投影列表字段，不把任务输入、说明和事件正文送入列表链路。"""
        self._ensure_open()
        return tuple(row[0] for row in self._connection.execute(
            "SELECT json_object('team_id',team_id,'name',json_extract(board_json,'$.name'),"
            "'session_id',json_extract(board_json,'$.session_id'),"
            "'coordinator_thread_id',json_extract(board_json,'$.coordinator_thread_id'),"
            "'version',json_extract(board_json,'$.version'),'tasks',json(("
            "SELECT json_group_array(json_object('task_id',json_extract(value,'$.task_id'),"
            "'title',json_extract(value,'$.title'),'status',json_extract(value,'$.status'),"
            "'assignee_thread_id',json_extract(value,'$.assignee_thread_id'),"
            "'phase',json_extract(value,'$.phase'),'cycle',json_extract(value,'$.cycle'),"
            "'summary',json_extract(value,'$.summary'),'error',json_extract(value,'$.error'),"
            "'plan_reference',json_extract(value,'$.plan_reference'),"
            "'assigned_turn_id',json_extract(value,'$.assigned_turn_id'))) "
            "FROM json_each(board_json,'$.tasks') WHERE ? OR ("
            "json_extract(value,'$.assigned_turn_id') IS NOT NULL AND "
            "(json_extract(value,'$.status') IN ('queued','in_progress','blocked') OR "
            "(json_extract(value,'$.status')='failed' AND json_extract(value,'$.error') IS NOT NULL)))))) "
            "FROM collaboration_boards ORDER BY team_id",
            (include_tasks,),
        ))

    def _freeze_collaboration_change_transaction(
        self, connection: sqlite3.Connection, *, session_id: str,
        event: dict[str, object], wakeup: dict[str, object] | None = None,
        bump_revision: bool = True,
        cancelled_member_snapshot: dict[str, object] | None = None,
        departing_thread_id: str | None = None,
    ) -> int:
        if connection is not self._connection or not connection.in_transaction:
            raise RuntimeError("collaboration fanout 必须在原 ledger 事务中冻结")
        fence = read_fence_row(connection, database_path=self.database_path)
        if fence["state"] != "active":
            raise RuntimeError("collaboration ledger 的 lifecycle fence 已关闭")
        if bump_revision:
            connection.execute("UPDATE collaboration_ledger SET revision=revision+1 WHERE id=1")
        revision = self.get_collaboration_ledger_revision()
        member_rows = self.list_collaboration_member_summaries(coordinator_session_id=session_id)
        members = []
        for row in member_rows:
            if row["team_id"] is not None and row["state"] == "published":
                continue
            if cancelled_member_snapshot is not None and row["delegation_id"] == cancelled_member_snapshot["delegation_id"]:
                continue
            members.append(dict(row))
        if cancelled_member_snapshot is not None:
            if event != {"type": "member.cancelled", "delegation_id": cancelled_member_snapshot["delegation_id"]}:
                raise RuntimeError("取消快照只能冻结原 member.cancelled 事件")
            validate_collaboration_member(connection, cancelled_member_snapshot)
            members.append({key: value for key, value in cancelled_member_snapshot.items() if key != "task_seed"})
        memberships = self.list_team_memberships()
        members.extend(memberships)
        members.sort(key=lambda member: (member["registered_at"], member["registered_revision"]))
        boards = [json.loads(row[0]) for row in connection.execute(
            "SELECT board_json FROM collaboration_boards ORDER BY team_id",
        )]
        main = self.get_main_thread()["thread_id"]
        recipient_ids = {str(main), *(str(member["child_thread_id"]) for member in memberships)}
        if departing_thread_id is not None:
            recipient_ids.add(departing_thread_id)
        recipients = tuple(sorted(recipient_ids))
        if any(member["coordinator_session_id"] != session_id for member in members):
            raise RuntimeError("collaboration member 与冻结 Session owner 不一致")
        if any(thread == "None" for thread in recipients):
            raise RuntimeError("published collaboration member 缺少精确 child thread")
        active_recipients = []
        for thread in recipients:
            validate_thread_id(thread)
            try:
                state = self.thread_archive_state(thread)
            except KeyError as error:
                raise RuntimeError(f"collaboration recipient 不在权威 thread catalog: {thread}") from error
            if state["archived_at"] is None and state["deletion_revision"] is None and not state["pending"]:
                active_recipients.append(thread)
        recipients = tuple(active_recipients)
        if wakeup is not None:
            CollaborationFanoutMixin._validate_wakeup(wakeup, recipients)
        event_hash = hashlib.sha256(_json(event).encode()).hexdigest()
        payload = _json({"session_id": session_id, "ledger_revision": revision,
                         "event_hash": event_hash, "event": event, "members": members, "boards": boards})
        lease = self.create_or_get_lease(
            operation_kind="collaboration_fanout", operation_identity=f"collaboration:{revision}",
            preimage_hash=hashlib.sha256(_json({"payload": payload, "recipients": recipients,
                                              "wakeup": wakeup}).encode()).hexdigest(),
            expected_generation=int(fence["generation"]), recovery_ref=f"collaboration:{revision}",
            transaction_connection=connection,
        )
        connection.execute(
            "INSERT INTO collaboration_fanouts VALUES (?,?,?,?,?,?,NULL,'pending',?)",
            (revision, session_id, event_hash, payload, lease.lease_id,
             None if wakeup is None else _json(wakeup), datetime.now(UTC).isoformat()),
        )
        connection.executemany("INSERT INTO collaboration_deliveries VALUES (?,?,'pending',NULL)",
                               ((revision, thread) for thread in recipients))
        self._collaboration_notifications.append(revision)
        return revision

    def registered_collaboration_member_snapshot(self, creation: sqlite3.Row) -> dict[str, object]:
        """取消只读取原登记 outbox 的不可变正文，禁止用漂移 live row 补齐。"""
        revision = creation["collaboration_precondition_revision"]
        if revision is None:
            raise RuntimeError("取消成员缺少 creation 冻结的 registered revision")
        original = self.get_collaboration_fanout(int(revision))
        payload = json.loads(original.payload_json)
        if payload["event"] != {"type": "member.registered", "delegation_id": creation["delegation_id"]}:
            raise RuntimeError("取消成员的原 registered fanout event identity 不一致")
        matches = [member for member in payload["members"] if member["delegation_id"] == creation["delegation_id"]]
        if len(matches) != 1:
            raise RuntimeError("取消成员的原 registered fanout 缺少唯一 member snapshot")
        member = matches[0]
        # 历史快照不复制任务输入；取消用原 creation 的冻结输入作完整核验。
        member["task_seed"] = creation["task_seed"]
        if (original.session_id, member["creation_idempotency_key"], member["child_thread_id"],
            member["membership_preimage_hash"], member["registered_revision"], member["state"]) != (
                member["coordinator_session_id"], creation["thread_creation_idempotency_key"],
                creation["child_thread_id"], creation["membership_preimage_hash"], revision, "registering"):
            raise RuntimeError("取消成员的原 registered fanout 与 creation 冻结 identity/preimage 不一致")
        validate_collaboration_member(self._connection, member)
        return member

    def cancel_prepared_collaboration_member(
        self, connection: sqlite3.Connection, *, member_snapshot: dict[str, object],
    ) -> None:
        """原取消事件与 terminal record 同事务；关闭 fence 只结算原 revision。"""
        if connection is not self._connection or not connection.in_transaction:
            raise RuntimeError("成员取消必须在原 creation 事务中冻结")
        now = datetime.now(UTC).isoformat()
        cancelled = connection.execute(
            "UPDATE collaboration_members SET state = 'cancelled', updated_at = ? "
            "WHERE delegation_id = ? AND state = 'registering'",
            (now, member_snapshot["delegation_id"]),
        ).rowcount
        if cancelled != 1:
            raise RuntimeError("thread creation abort 的原 registering member 缺失或已被改动")
        member_snapshot.update(state="cancelled", updated_at=now)
        validate_collaboration_member(connection, member_snapshot)
        if read_fence_row(connection, database_path=self.database_path)["state"] != "active":
            connection.execute("UPDATE collaboration_ledger SET revision=revision+1 WHERE id=1")
            return
        self._freeze_collaboration_change_transaction(
            connection, session_id=str(member_snapshot["coordinator_session_id"]),
            event={"type": "member.cancelled", "delegation_id": member_snapshot["delegation_id"]},
            cancelled_member_snapshot=member_snapshot,
        )

    def _freeze_collaboration_member_change_transaction(
        self, connection: sqlite3.Connection, delegation_id: str, event_type: str,
        *, bump_revision: bool = True,
    ) -> None:
        member = self.get_collaboration_member(delegation_id)
        if event_type == "member.published":
            connection.execute(
                "INSERT INTO collaboration_team_memberships "
                "SELECT child_thread_id,team_id,?,delegation_id,role,work_mode,updated_at "
                "FROM collaboration_members WHERE delegation_id=? AND team_id IS NOT NULL",
                (self.get_collaboration_ledger_revision() + 1, delegation_id),
            )
        self._freeze_collaboration_change_transaction(
            connection, session_id=member.coordinator_session_id,
            event={"type": event_type, "delegation_id": delegation_id}, bump_revision=bump_revision,
        )

    def commit_collaboration_board(
        self, *, session_id: str, team_id: str, version: int,
        board_json: str, event_json: str, wakeup_json: str | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> int:
        validate_session_id(session_id)
        board, event = json.loads(board_json), json.loads(event_json)
        if (board["session_id"], board["team_id"], board["version"]) != (session_id, team_id, version):
            raise ValueError("collaboration board owner/version 与提交字段不一致")
        if (event["session_id"], event["team_id"]) != (session_id, team_id):
            raise ValueError("collaboration event owner 与 board 不一致")
        if board["members"] or board["recent_events"]:
            raise ValueError("board 不得存入第二份成员或事件权威")
        wakeup = None if wakeup_json is None else json.loads(wakeup_json)
        with (self._write_transaction() if connection is None else nullcontext(connection)) as writer:
            existing_event = writer.execute(
                "SELECT ledger_revision,event_json FROM collaboration_events WHERE event_id=?", (event["event_id"],),
            ).fetchone()
            if existing_event is not None:
                original = self.get_collaboration_fanout(int(existing_event[0]))
                original_board = next(value for value in json.loads(original.payload_json)["boards"] if value["team_id"] == team_id)
                if _json(original_board) != _json(board) or _json(json.loads(existing_event[1])) != _json(event) or original.wakeup_json != (None if wakeup is None else _json(wakeup)):
                    raise RuntimeError("collaboration event 幂等 preimage 冲突")
                return int(existing_event[0])
            current = writer.execute("SELECT version FROM collaboration_boards WHERE team_id=?", (team_id,)).fetchone()
            if (0 if current is None else int(current[0])) != version - 1:
                raise RuntimeError(f"collaboration board version CAS 冲突: team_id={team_id}, incoming={version}")
            writer.execute("INSERT INTO collaboration_boards VALUES (?,?,?) ON CONFLICT(team_id) "
                               "DO UPDATE SET version=excluded.version,board_json=excluded.board_json",
                               (team_id, version, _json(board)))
            departing_thread_id = None
            if event["type"] in {"member.joined", "member.left"}:
                departing_thread_id = self._change_team_membership(writer, board, event)
            revision = self._freeze_collaboration_change_transaction(
                writer, session_id=session_id, event=event, wakeup=wakeup,
                departing_thread_id=departing_thread_id,
            )
            writer.execute("INSERT INTO collaboration_events VALUES (?,?,?,?)",
                               (event["event_id"], team_id, revision, _json(event)))
            return revision

    def collaboration_task_activity(self, team_id: str, task_id: str, *, connection: sqlite3.Connection | None = None) -> dict[str, object]:
        self._ensure_open()
        row = (connection or self._connection).execute(
            "SELECT json_extract(t.value,'$.assignee_thread_id') AS thread_id,"
            "json_extract(t.value,'$.status') AS status,json_extract(t.value,'$.assigned_turn_id') AS turn_id "
            "FROM collaboration_boards b JOIN json_each(b.board_json,'$.tasks') t "
            "WHERE b.team_id=? AND json_extract(t.value,'$.task_id')=? LIMIT 1", (team_id, task_id),
        ).fetchone()
        if row is None:
            raise KeyError(f"团队任务不存在: {task_id}")
        return dict(row)

    def collaboration_boards(self, team_id: str | None = None) -> tuple[str, ...]:
        self._ensure_open()
        return tuple(str(row[0]) for row in self._connection.execute(
            "SELECT board_json FROM collaboration_boards" + (" WHERE team_id=?" if team_id is not None else " ORDER BY team_id"),
            () if team_id is None else (team_id,),
        ))

    def collaboration_pending_wakeups(self, thread_id: str, *, limit: int) -> list[dict[str, object]]:
        """只查原待交付的明确启动意图；面板变更不包含 wakeup。"""
        self._ensure_open()
        return [dict(row) for row in self._connection.execute(
            """SELECT ledger_revision,json_extract(wakeup_json,'$.source_id') AS source_id
               FROM collaboration_fanouts WHERE state='pending' AND wakeup_receipt_json IS NULL
               AND json_extract(wakeup_json,'$.target_thread_id')=?
               ORDER BY ledger_revision LIMIT ?""", (thread_id, limit),
        )]

    def collaboration_recent_events(
        self, team_id: str, limit: int, *, membership_only: bool = False,
    ) -> tuple[str, ...]:
        if limit < 1:
            raise ValueError("collaboration event limit 必须大于0")
        self._ensure_open()
        if membership_only and self._connection.execute(
            "SELECT 1 FROM collaboration_boards WHERE team_id=?", (team_id,),
        ).fetchone() is None:
            raise KeyError(f"团队不存在: {team_id}")
        membership_filter = (
            "AND json_extract(event_json,'$.type') IN ('member.joined','member.left') "
            if membership_only else ""
        )
        rows = self._connection.execute(
            "SELECT event_json FROM collaboration_events WHERE team_id=? "
            + membership_filter + "ORDER BY ledger_revision DESC LIMIT ?", (team_id, limit),
        ).fetchall()
        return tuple(str(row[0]) for row in reversed(rows))

    def collaboration_latest_task_event(self, team_id: str, task_id: str) -> str | None:
        """精确读取原任务的末次事件；恢复判断不依赖面板最近20条展示页。"""
        self._ensure_open()
        row = self._connection.execute(
            "SELECT event_json FROM collaboration_events WHERE team_id=? "
            "AND json_extract(event_json,'$.payload.task_id')=? ORDER BY ledger_revision DESC LIMIT 1",
            (team_id, task_id),
        ).fetchone()
        return None if row is None else str(row[0])

    def collaboration_assignment_revision(self, team_id: str, task_id: str, *, connection: sqlite3.Connection | None = None) -> int:
        row = (connection or self._connection).execute(
            "SELECT ledger_revision FROM collaboration_events WHERE team_id=? "
            "AND json_extract(event_json,'$.payload.task_id')=? AND json_extract(event_json,'$.type')='task.assigned'",
            (team_id, task_id),
        ).fetchone()
        if row is None:
            raise KeyError(f"团队任务缺少原派发登记: {task_id}")
        return int(row[0])

    def get_collaboration_fanout(self, revision: int) -> CollaborationFanoutRecord:
        self._ensure_open()
        row = self._connection.execute("SELECT * FROM collaboration_fanouts WHERE ledger_revision=?", (revision,)).fetchone()
        if row is None:
            raise KeyError(f"collaboration fanout 不存在: revision={revision}")
        record = CollaborationFanoutRecord(
            revision, str(row["session_id"]), str(row["event_hash"]), str(row["payload_json"]),
            str(row["lease_id"]), row["wakeup_json"], row["wakeup_receipt_json"], str(row["state"]),
            tuple(CollaborationDelivery(str(item[0]), str(item[1]), item[2]) for item in self._connection.execute(
                "SELECT recipient_thread_id,state,error FROM collaboration_deliveries WHERE ledger_revision=? ORDER BY recipient_thread_id", (revision,),
            )),
        )
        CollaborationFanoutMixin._validate_fanout(record, self.get_lease(record.lease_id))
        return record

    @staticmethod
    def _validate_wakeup(wakeup: dict[str, object], recipients: tuple[str, ...]) -> None:
        if set(wakeup) != {"target_thread_id", "source_id", "idempotency_key", "content", "metadata"}:
            raise ValueError("collaboration wakeup 字段不完整或包含未知字段")
        if any(not isinstance(wakeup[key], str) or not wakeup[key]
               for key in ("target_thread_id", "source_id", "idempotency_key", "content")):
            raise ValueError("collaboration wakeup identity/content 必须为非空字符串")
        if not isinstance(wakeup["metadata"], dict) or wakeup["target_thread_id"] not in recipients:
            raise ValueError("collaboration wakeup 必须指向原冻结 recipient")

    @staticmethod
    def _validate_fanout(record: CollaborationFanoutRecord, lease) -> None:
        """读取也核冻结 preimage；损坏不能变成新目标或虚假 ready。"""
        validate_session_id(record.session_id)
        payload = json.loads(record.payload_json)
        if set(payload) != {"session_id", "ledger_revision", "event_hash", "event", "members", "boards"}:
            raise RuntimeError("collaboration fanout 冻结 payload 字段损坏")
        if (payload["session_id"], payload["ledger_revision"], payload["event_hash"]) != (record.session_id, record.ledger_revision, record.event_hash):
            raise RuntimeError("collaboration fanout 冻结 owner/revision/hash 不一致")
        if record.ledger_revision < 1 or hashlib.sha256(_json(payload["event"]).encode()).hexdigest() != record.event_hash:
            raise RuntimeError("collaboration fanout 冻结 event hash 不一致")
        recipients = tuple(item.thread_id for item in record.recipients)
        if not recipients or recipients != tuple(sorted(set(recipients))):
            raise RuntimeError("collaboration fanout 冻结 recipient 集合损坏")
        for thread_id in recipients:
            validate_thread_id(thread_id)
        wakeup = None if record.wakeup_json is None else json.loads(record.wakeup_json)
        if wakeup is not None:
            CollaborationFanoutMixin._validate_wakeup(wakeup, recipients)
        digest = hashlib.sha256(_json({"payload": record.payload_json, "recipients": recipients, "wakeup": wakeup}).encode()).hexdigest()
        if (lease.operation_kind, lease.operation_identity, lease.preimage_hash, lease.recovery_ref) != (
            "collaboration_fanout", f"collaboration:{record.ledger_revision}", digest, f"collaboration:{record.ledger_revision}",
        ):
            raise RuntimeError("collaboration fanout 与原 operation lease preimage 不一致")
        expected_states = {"active", "settling"} if record.state == "pending" else {record.state}
        if lease.state not in expected_states:
            raise RuntimeError("collaboration fanout 与原 operation lease terminal 不一致")
        if record.state != "pending" and any(item.state == "pending" for item in record.recipients):
            raise RuntimeError("collaboration fanout 提前终结但仍有 pending recipient")
        if record.state == "completed" and wakeup is not None and record.wakeup_receipt_json is None:
            raise RuntimeError("collaboration fanout 提前完成但缺少 wakeup receipt")

    def list_collaboration_fanouts(self, *, pending_only: bool = False) -> tuple[CollaborationFanoutRecord, ...]:
        self._ensure_open()
        return tuple(self.get_collaboration_fanout(int(row[0])) for row in self._connection.execute(
            "SELECT ledger_revision FROM collaboration_fanouts" + (" WHERE state='pending'" if pending_only else "") + " ORDER BY ledger_revision",
        ))

    def latest_collaboration_fanouts(self) -> tuple[CollaborationFanoutRecord, ...]:
        self._ensure_open()
        return tuple(self.get_collaboration_fanout(int(row[0])) for row in self._connection.execute(
            "SELECT DISTINCT max_revision FROM (SELECT MAX(ledger_revision) AS max_revision "
            "FROM collaboration_deliveries GROUP BY recipient_thread_id) ORDER BY max_revision",
        ))

    def last_delivered_collaboration_fanout(self, thread_id: str, before_revision: int) -> CollaborationFanoutRecord | None:
        row = self._connection.execute(
            "SELECT ledger_revision FROM collaboration_deliveries WHERE recipient_thread_id=? "
            "AND ledger_revision<? AND state='delivered' ORDER BY ledger_revision DESC LIMIT 1",
            (thread_id, before_revision),
        ).fetchone()
        return self.get_collaboration_fanout(int(row[0])) if row is not None else None

    def _require_collaboration_token(self, connection: sqlite3.Connection, revision: int, token: int):
        record = self.get_collaboration_fanout(revision)
        lease = self.get_lease(record.lease_id)
        if record.state != "pending" or lease.state not in {"active", "settling"} or lease.fencing_token != token:
            raise RuntimeError("collaboration callback 的原 lease/token 已失效")
        return record, lease

    def finish_collaboration_delivery(self, revision: int, thread_id: str, *, fencing_token: int, outcome: str, error: str | None = None) -> None:
        if outcome not in {"delivered", "recipient_deleted", "fence_closed"}:
            raise ValueError(f"非法 collaboration delivery outcome: {outcome}")
        with self._write_transaction() as connection:
            _record, lease = self._require_collaboration_token(connection, revision, fencing_token)
            if outcome == "delivered" and self.get_fence() != ("active", lease.captured_lifecycle_generation):
                raise RuntimeError("collaboration delivery 的原 lifecycle generation 已失效")
            changed = connection.execute("UPDATE collaboration_deliveries SET state=?,error=? "
                                         "WHERE ledger_revision=? AND recipient_thread_id=? AND state='pending'",
                                         (outcome, error, revision, thread_id)).rowcount
            if changed != 1:
                raise RuntimeError("collaboration delivery 已终结或 recipient 不在冻结集合")

    def record_collaboration_wakeup_receipt(self, revision: int, *, fencing_token: int, receipt_json: str) -> None:
        with self._write_transaction() as connection:
            record, lease = self._require_collaboration_token(connection, revision, fencing_token)
            if record.wakeup_json is None or self.get_fence() != ("active", lease.captured_lifecycle_generation):
                raise RuntimeError("collaboration wakeup 无原描述或 lifecycle 已失效")
            receipt = _json(json.loads(receipt_json))
            if record.wakeup_receipt_json is not None and record.wakeup_receipt_json != receipt:
                raise RuntimeError("collaboration wakeup receipt 冲突")
            connection.execute("UPDATE collaboration_fanouts SET wakeup_receipt_json=? WHERE ledger_revision=?", (receipt, revision))

    def finish_collaboration_fanout(self, revision: int, *, fencing_token: int, cancelled: bool = False) -> None:
        with self._write_transaction() as connection:
            record, lease = self._require_collaboration_token(connection, revision, fencing_token)
            if any(item.state == "pending" for item in record.recipients):
                raise RuntimeError("collaboration fanout 仍有未终结 recipient")
            if not cancelled and record.wakeup_json is not None and record.wakeup_receipt_json is None:
                raise RuntimeError("collaboration fanout 的显式 wakeup 尚未确认")
            connection.execute("UPDATE collaboration_fanouts SET state=? WHERE ledger_revision=?", ("cancelled" if cancelled else "completed", revision))
            if lease.state == "active":
                lease = self.mark_lease_settling(lease_id=lease.lease_id, expected_fencing_token=fencing_token,
                                                transaction_connection=connection)
            self.settle_lease(lease_id=lease.lease_id, expected_fencing_token=fencing_token,
                              outcome="cancelled" if cancelled else "completed", transaction_connection=connection)

    def collaboration_recipient_pending(self, thread_id: str, through_revision: int) -> bool:
        self._ensure_open()
        return self._connection.execute(
            "SELECT 1 FROM collaboration_deliveries WHERE recipient_thread_id=? "
            "AND ledger_revision<=? AND state='pending' LIMIT 1", (thread_id, through_revision),
        ).fetchone() is not None

    def record_collaboration_delivery_failure(self, revision: int, thread_id: str, *, fencing_token: int, error: str) -> None:
        with self._write_transaction() as connection:
            self._require_collaboration_token(connection, revision, fencing_token)
            updated = connection.execute("UPDATE collaboration_deliveries SET error=? WHERE ledger_revision=? "
                                         "AND recipient_thread_id=? AND state='pending'", (error, revision, thread_id)).rowcount
            if updated != 1:
                raise RuntimeError("不能覆盖已终结的 collaboration delivery")
