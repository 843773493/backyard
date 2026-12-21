"""同一 Session collaboration board/event/fanout 的权威事务与恢复记录。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime

from app.core.identifier import validate_session_id, validate_thread_id
from app.core.session_control_thread_catalog.thread_catalog import read_fence_row
from app.core.session_lifecycle_gate import SessionOperationLease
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


def _digest(value: object) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()


_RETIRED_PAYLOAD_VERSION = 1


def _retired_receipt_digest(
    preimage: str, board_hash: str, wakeup_hash: str, wakeup: dict | None,
    recipients: tuple[str, ...],
) -> str:
    return _digest({
        "preimage": preimage, "board_hash": board_hash, "wakeup_hash": wakeup_hash,
        "wakeup": wakeup, "recipients": recipients,
    })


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
    payload_json: str | None
    lease_id: str
    wakeup_json: str | None
    wakeup_receipt_json: str | None
    state: str
    recipients: tuple[CollaborationDelivery, ...]
    event_json: str
    board_hash: str
    wakeup_hash: str

    def matches_wakeup(self, wakeup: dict[str, object] | None) -> bool:
        return self.wakeup_hash == _digest(wakeup)

    def require_payload(self) -> str:
        if self.payload_json is None:
            raise RuntimeError(f"原团队投递快照已回收: revision={self.ledger_revision}")
        return self.payload_json


class CollaborationFanoutMixin:
    """board、成员 publication 与逐 recipient 状态复用同一 control owner。"""

    def collaboration_board_summaries(self, *, thread_id: str, include_tasks: bool) -> tuple[str, ...]:
        """只投影当前 Thread 可读的团队及其任务摘要。"""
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
            "FROM collaboration_boards "
            "WHERE json_extract(board_json,'$.coordinator_thread_id')=? OR team_id=("
            "SELECT team_id FROM collaboration_team_memberships WHERE child_thread_id=?) "
            "ORDER BY team_id",
            (include_tasks, thread_id, thread_id),
        ))

    def _freeze_collaboration_change_transaction(
        self, connection: sqlite3.Connection, *, session_id: str,
        event: dict[str, object], wakeup: dict[str, object] | None = None,
        departing_thread_id: str | None = None,
    ) -> int:
        if connection is not self._connection or not connection.in_transaction:
            raise RuntimeError("collaboration fanout 必须在原 ledger 事务中冻结")
        fence = read_fence_row(connection, database_path=self.database_path)
        if fence["state"] != "active":
            raise RuntimeError("collaboration ledger 的 lifecycle fence 已关闭")
        connection.execute("UPDATE collaboration_ledger SET revision=revision+1 WHERE id=1")
        revision = self.get_collaboration_ledger_revision()
        memberships = self.list_team_memberships()
        board_rows = connection.execute(
            "SELECT team_id,board_json,task_version FROM collaboration_boards ORDER BY team_id",
        ).fetchall()
        boards = [json.loads(row["board_json"]) for row in board_rows]
        task_versions = {row["team_id"]: row["task_version"] for row in board_rows}
        main = self.get_main_thread()["thread_id"]
        recipient_ids = {str(main), *(str(member["child_thread_id"]) for member in memberships)}
        if departing_thread_id is not None:
            recipient_ids.add(departing_thread_id)
        recipients = tuple(sorted(recipient_ids))
        if any(member["coordinator_session_id"] != session_id for member in memberships):
            raise RuntimeError("collaboration member 与冻结 Session owner 不一致")
        if any(thread == "None" for thread in recipients):
            raise RuntimeError("published collaboration member 缺少精确 child thread")
        retained_recipients = []
        for thread in recipients:
            validate_thread_id(thread)
            try:
                state = self.thread_archive_state(thread)
            except KeyError as error:
                raise RuntimeError(f"collaboration recipient 不在权威 thread catalog: {thread}") from error
            if state["deletion_revision"] is None:
                retained_recipients.append(thread)
        recipients = tuple(retained_recipients)
        if wakeup is not None:
            CollaborationFanoutMixin._validate_wakeup(wakeup, recipients)
        self.schedule_collaboration_maintenance()
        event_hash = _digest(event)
        payload = _json({"session_id": session_id, "ledger_revision": revision,
                         "event_hash": event_hash, "event": event, "members": memberships, "boards": boards,
                         "task_versions": task_versions})
        lease = self.create_or_get_lease(
            operation_kind="collaboration_fanout", operation_identity=f"collaboration:{revision}",
            preimage_hash=_digest({"payload": payload, "recipients": recipients, "wakeup": wakeup}),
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

    def commit_collaboration_board(
        self, *, session_id: str, team_id: str, version: int,
        board_json: str, event_json: str, session_archive_sequence: int, wakeup_json: str | None = None,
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
        with self._write_transaction() as writer:
            existing_event = writer.execute(
                "SELECT ledger_revision FROM collaboration_events WHERE event_id=?", (event["event_id"],),
            ).fetchone()
            if existing_event is not None:
                original = self.get_collaboration_fanout(int(existing_event[0]))
                original_event = json.loads(original.event_json)
                original_event["payload"].pop("archive_boundary", None)
                if (original.board_hash != _digest(board) or _json(original_event) != _json(event)
                        or not original.matches_wakeup(wakeup)):
                    raise RuntimeError("collaboration event 幂等 preimage 冲突")
                return original.ledger_revision
            current = writer.execute("SELECT version FROM collaboration_boards WHERE team_id=?", (team_id,)).fetchone()
            if (0 if current is None else int(current[0])) != version - 1:
                raise RuntimeError(f"collaboration board version CAS 冲突: team_id={team_id}, incoming={version}")
            membership_only = event["type"] in {"member.joined", "member.left"} and not event["payload"].get("cancelled_task_ids")
            writer.execute("INSERT INTO collaboration_boards(team_id,version,task_version,board_json) VALUES (?,?,?,?) "
                           "ON CONFLICT(team_id) DO UPDATE SET version=excluded.version,board_json=excluded.board_json,"
                           "task_version=CASE WHEN ? THEN task_version ELSE excluded.task_version END",
                           (team_id, version, version, _json(board), membership_only))
            departing_thread_id = None
            if event["type"] in {"member.joined", "member.left"}:
                departing_thread_id = self._change_team_membership(writer, board, event)
            target = None if wakeup is None else wakeup["target_thread_id"]
            if event["type"] == "member.joined" and target is not None and target != event["payload"]["thread_id"]:
                raise ValueError("成员启动必须指向本次加入的 Thread")
            if event["type"] == "task.assigned":
                assignee = event["payload"]["assignee_thread_id"]
                if target is not None and target != assignee:
                    raise ValueError("团队任务唤醒必须指向原指派 Thread")
                target = assignee
            if target is not None:
                event["payload"]["archive_boundary"] = [session_archive_sequence, self.latest_thread_archive_sequence(target)]
            revision = self._freeze_collaboration_change_transaction(
                writer, session_id=session_id, event=event, wakeup=wakeup,
                departing_thread_id=departing_thread_id,
            )
            writer.execute("INSERT INTO collaboration_events VALUES (?,?,?,?)",
                               (event["event_id"], team_id, revision, _json(event)))
            return revision

    def collaboration_fanout_for_event(self, event_id: str) -> CollaborationFanoutRecord | None:
        self._ensure_open()
        row = self._connection.execute(
            "SELECT ledger_revision FROM collaboration_events WHERE event_id=?", (event_id,),
        ).fetchone()
        return self.get_collaboration_fanout(row[0]) if row is not None else None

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

    def collaboration_boards(self, team_id: str | None = None) -> tuple[tuple[str, str], ...]:
        self._ensure_open()
        return tuple((str(row[0]), str(row[1])) for row in self._connection.execute(
            "SELECT team_id,board_json FROM collaboration_boards" + (" WHERE team_id=?" if team_id is not None else " ORDER BY team_id"),
            () if team_id is None else (team_id,),
        ))

    def collaboration_pending_wakeups(
        self, team_id: str, thread_id: str, *, limit: int, connection: sqlite3.Connection,
    ) -> list[dict[str, object]]:
        """读取指定团队和 Thread 的原待交付启动意图。"""
        self._ensure_open()
        return [dict(row) for row in connection.execute(
            """SELECT ledger_revision,json_extract(wakeup_json,'$.source_id') AS source_id
               FROM collaboration_fanouts WHERE state='pending' AND wakeup_receipt_json IS NULL
               AND json_extract(wakeup_json,'$.target_thread_id')=?
               AND json_extract(wakeup_json,'$.metadata.team_id')=?
               ORDER BY ledger_revision LIMIT ?""", (thread_id, team_id, limit),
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
        return int(self._collaboration_assignment(team_id, task_id, connection=connection)[0])

    def collaboration_assignment_execution(self, team_id: str, task_id: str) -> str | None:
        """团队结论只关联原分派的协调者执行。"""
        return self._collaboration_assignment(team_id, task_id)[1]

    def _collaboration_assignment(self, team_id: str, task_id: str, *, connection: sqlite3.Connection | None = None) -> sqlite3.Row:
        row = (connection or self._connection).execute(
            "SELECT ledger_revision,json_extract(event_json,'$.payload.source_execution_id') "
            "FROM collaboration_events WHERE team_id=? "
            "AND json_extract(event_json,'$.payload.task_id')=? AND json_extract(event_json,'$.type')='task.assigned'",
            (team_id, task_id),
        ).fetchone()
        if row is None:
            raise KeyError(f"团队任务缺少原派发登记: {task_id}")
        return row

    def collaboration_assignment_has_membership(self, team_id: str, task_id: str, thread_id: str) -> bool:
        """只有派发时的成员资格仍有效，退队再加入也不会恢复原资格。"""
        revision = self.collaboration_assignment_revision(team_id, task_id)
        return self._connection.execute(
            "SELECT 1 FROM collaboration_team_memberships "
            "WHERE team_id=? AND child_thread_id=? AND registered_revision<=?",
            (team_id, thread_id, revision),
        ).fetchone() is not None

    def collaboration_target_follows_latest_archive(
        self, revision: int, thread_id: str, *, session_archive_sequence: int,
    ) -> bool:
        """从原工作项或唤醒登记比较目标归档边界。"""
        row = self._connection.execute(
            "SELECT COALESCE(json_extract(fanout.wakeup_json,'$.target_thread_id'), "
            "CASE WHEN json_extract(event.event_json,'$.type')='task.assigned' "
            "THEN json_extract(event.event_json,'$.payload.assignee_thread_id') END), "
            "json_extract(event.event_json,'$.payload.archive_boundary') "
            "FROM collaboration_events AS event JOIN collaboration_fanouts AS fanout USING (ledger_revision) "
            "WHERE event.ledger_revision=?",
            (revision,),
        ).fetchone()
        if row is None or row[0] != thread_id:
            raise RuntimeError("团队任务或唤醒缺少精确目标的原事件")
        boundary = (0, 0) if row[1] is None else tuple(json.loads(row[1]))
        return boundary == (session_archive_sequence, self.latest_thread_archive_sequence(thread_id))

    def get_collaboration_fanout(self, revision: int) -> CollaborationFanoutRecord:
        self._ensure_open()
        row = self._connection.execute(
            "SELECT fanout.*, event.event_json FROM collaboration_fanouts AS fanout "
            "JOIN collaboration_events AS event USING(ledger_revision) WHERE ledger_revision=?", (revision,),
        ).fetchone()
        if row is None:
            raise KeyError(f"collaboration fanout 不存在: revision={revision}")
        payload = json.loads(row["payload_json"])
        event = json.loads(row["event_json"])
        lease = self.get_lease(row["lease_id"])
        wakeup = None if row["wakeup_json"] is None else json.loads(row["wakeup_json"])
        recipients = tuple(CollaborationDelivery(str(item[0]), str(item[1]), item[2]) for item in self._connection.execute(
            "SELECT recipient_thread_id,state,error FROM collaboration_deliveries WHERE ledger_revision=? "
            "ORDER BY recipient_thread_id", (revision,),
        ))
        retired = "retired_version" in payload
        if retired:
            if (set(payload) != {"retired_version", "board_hash", "wakeup_hash", "receipt_hash"}
                    or payload["retired_version"] != _RETIRED_PAYLOAD_VERSION
                    or payload["receipt_hash"] != _retired_receipt_digest(
                        lease.preimage_hash, payload["board_hash"], payload["wakeup_hash"], wakeup,
                        tuple(item.thread_id for item in recipients),
                    )):
                raise RuntimeError("collaboration fanout 回收回执损坏")
            board_hash, wakeup_hash = payload["board_hash"], payload["wakeup_hash"]
        else:
            if set(payload) != {"session_id", "ledger_revision", "event_hash", "event", "members", "boards", "task_versions"}:
                raise RuntimeError("collaboration fanout 冻结 payload 字段损坏")
            if (payload["session_id"], payload["ledger_revision"], payload["event_hash"], payload["event"]) != (
                row["session_id"], revision, row["event_hash"], event,
            ):
                raise RuntimeError("collaboration fanout 冻结 owner/revision/hash 不一致")
            board = next((board for board in payload["boards"] if board["team_id"] == event["team_id"]), None)
            if board is None:
                raise RuntimeError("collaboration fanout 缺少原事件对应的冻结看板")
            board_hash = _digest(board)
            wakeup_hash = _digest(wakeup)
        record = CollaborationFanoutRecord(
            revision, str(row["session_id"]), str(row["event_hash"]), None if retired else row["payload_json"],
            str(row["lease_id"]), row["wakeup_json"], row["wakeup_receipt_json"], str(row["state"]),
            recipients, row["event_json"], board_hash, wakeup_hash,
        )
        CollaborationFanoutMixin._validate_fanout(record, lease, event, wakeup)
        return record

    @staticmethod
    def _validate_wakeup(wakeup: dict[str, object], recipients: tuple[str, ...], *, retired: bool = False) -> None:
        text_fields = ("target_thread_id", "source_id", "idempotency_key")
        if not retired:
            text_fields += ("content",)
        if set(wakeup) != {*text_fields, "metadata"}:
            raise ValueError("collaboration wakeup 字段不完整或包含未知字段")
        if any(not isinstance(wakeup[key], str) or not wakeup[key] for key in text_fields):
            raise ValueError("collaboration wakeup identity/content 必须为非空字符串")
        if not isinstance(wakeup["metadata"], dict) or wakeup["target_thread_id"] not in recipients:
            raise ValueError("collaboration wakeup 必须指向原冻结 recipient")

    @staticmethod
    def _validate_fanout(
        record: CollaborationFanoutRecord, lease: SessionOperationLease, event: dict, wakeup: dict | None,
    ) -> None:
        """读取也核冻结 preimage；损坏不能变成新目标或虚假 ready。"""
        validate_session_id(record.session_id)
        if record.ledger_revision < 1 or event["session_id"] != record.session_id or _digest(event) != record.event_hash:
            raise RuntimeError("collaboration fanout 冻结 event hash 不一致")
        recipients = tuple(item.thread_id for item in record.recipients)
        if not recipients or recipients != tuple(sorted(set(recipients))):
            raise RuntimeError("collaboration fanout 冻结 recipient 集合损坏")
        for thread_id in recipients:
            validate_thread_id(thread_id)
        if record.payload_json is None:
            if record.state == "pending":
                raise RuntimeError("待投递的 collaboration fanout 缺少冻结正文")
            if wakeup is not None:
                CollaborationFanoutMixin._validate_wakeup(wakeup, recipients, retired=True)
            digest = lease.preimage_hash
        else:
            if wakeup is not None:
                CollaborationFanoutMixin._validate_wakeup(wakeup, recipients)
            digest = _digest({"payload": record.payload_json, "recipients": recipients, "wakeup": wakeup})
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

    def pending_collaboration_fanout_page(
        self, *, after: int, limit: int,
    ) -> tuple[CollaborationFanoutRecord, ...]:
        self._ensure_open()
        return tuple(self.get_collaboration_fanout(row[0]) for row in self._connection.execute(
            "SELECT ledger_revision FROM collaboration_fanouts WHERE state='pending' AND ledger_revision>? "
            "ORDER BY ledger_revision LIMIT ?", (after, limit),
        ))

    def has_collaboration_settlement(self) -> bool:
        """制品不可用时只判定原账本是否还可能需要插件结算。"""
        self._ensure_open()
        pending = self._connection.execute(
            "SELECT 1 FROM collaboration_fanouts WHERE state='pending' LIMIT 1",
        ).fetchone()
        return pending is not None or bool(self.collaboration_settlement_assignments(after=("", ""), limit=1))

    def collaboration_settlement_assignments(
        self, *, after: tuple[str, str], limit: int,
    ) -> tuple[tuple[str, str, str, str], ...]:
        """分批投影仍可撤回的原任务及唤醒身份，跳过自行执行的任务。"""
        self._ensure_open()
        rows = self._connection.execute(
            "SELECT b.team_id,json_extract(t.value,'$.task_id') AS task_id,f.ledger_revision,"
            "json_extract(f.wakeup_json,'$.target_thread_id'),json_extract(f.wakeup_json,'$.idempotency_key') "
            "FROM collaboration_boards b JOIN json_each(b.board_json,'$.tasks') t "
            "LEFT JOIN collaboration_events e ON e.team_id=b.team_id "
            "AND json_extract(e.event_json,'$.type')='task.assigned' "
            "AND json_extract(e.event_json,'$.payload.task_id')=json_extract(t.value,'$.task_id') "
            "LEFT JOIN collaboration_fanouts f ON f.ledger_revision=e.ledger_revision "
            "WHERE (json_extract(t.value,'$.status') IN ('queued','in_progress','blocked') "
            "OR (json_extract(t.value,'$.status')='failed' AND json_extract(t.value,'$.error') IS NOT NULL)) "
            "AND (b.team_id,json_extract(t.value,'$.task_id'))>(?,?) "
            "AND (f.wakeup_json IS NOT NULL OR f.ledger_revision IS NULL) "
            "ORDER BY b.team_id,task_id LIMIT ?", (*after, limit),
        )
        assignments: list[tuple[str, str, str, str]] = []
        for team_id, task_id, revision, thread_id, wakeup_key in rows:
            if revision is None:
                raise KeyError(f"团队任务缺少原派发登记: {task_id}")
            if not isinstance(thread_id, str) or not isinstance(wakeup_key, str):
                raise TypeError(f"团队任务缺少原唤醒身份: {task_id}")
            assignments.append((team_id, task_id, thread_id, wakeup_key))
        return tuple(assignments)

    def latest_collaboration_fanouts(self) -> tuple[tuple[CollaborationFanoutRecord, tuple[str, ...]], ...]:
        self._ensure_open()
        heads: dict[int, list[str]] = {}
        for thread_id, revision in self._connection.execute(
            "SELECT recipient_thread_id,MAX(ledger_revision) FROM collaboration_deliveries "
            "JOIN thread_catalog ON thread_id=recipient_thread_id WHERE deletion_revision IS NULL "
            "GROUP BY recipient_thread_id",
        ):
            heads.setdefault(revision, []).append(thread_id)
        return tuple((self.get_collaboration_fanout(revision), tuple(heads[revision])) for revision in sorted(heads))

    def retire_collaboration_payloads(
        self, *, after: int, limit: int,
    ) -> tuple[int, bool, int | None, int]:
        """返回本页位置、是否还有后续、最早受保护版本与释放的 UTF-8 字节。"""
        if limit < 1:
            raise ValueError("团队快照维护批量必须大于 0")
        # 没有后续正文的 Session（包括从未开团队的 Session）保持只读。
        if self._connection.execute(
            "SELECT 1 FROM collaboration_fanouts WHERE ledger_revision>? LIMIT 1", (after,),
        ).fetchone() is None:
            return after, False, None, 0
        with self._write_transaction(notify=False) as connection:
            if read_fence_row(connection, database_path=self.database_path)["state"] != "active":
                raise RuntimeError("团队快照维护需要 active Session fence")
            revisions = [row[0] for row in connection.execute(
                "SELECT ledger_revision FROM collaboration_fanouts WHERE ledger_revision>? "
                "ORDER BY ledger_revision LIMIT ?", (after, limit + 1),
            )]
            first_retained = None
            released = 0
            for revision in revisions[:limit]:
                full = connection.execute(
                    "SELECT json_type(payload_json,'$.retired_version') IS NULL "
                    "FROM collaboration_fanouts WHERE ledger_revision=?", (revision,),
                ).fetchone()[0]
                if not full:
                    continue
                record = self.get_collaboration_fanout(revision)
                if record.state == "pending" or connection.execute(
                    """SELECT 1 FROM collaboration_deliveries AS old
                       JOIN thread_catalog ON thread_id=old.recipient_thread_id
                       WHERE old.ledger_revision=? AND deletion_revision IS NULL
                         AND NOT EXISTS (
                             SELECT 1 FROM collaboration_deliveries AS newer
                             WHERE newer.ledger_revision>old.ledger_revision
                               AND newer.recipient_thread_id=old.recipient_thread_id
                               AND (old.state!='delivered' OR newer.state='delivered'))
                       LIMIT 1""", (revision,),
                ).fetchone() is not None:
                    if first_retained is None:
                        first_retained = revision
                    continue
                wakeup = None if record.wakeup_json is None else json.loads(record.wakeup_json)
                if wakeup is not None:
                    del wakeup["content"]
                wakeup_json = None if wakeup is None else _json(wakeup)
                receipt = _json({
                    "retired_version": _RETIRED_PAYLOAD_VERSION,
                    "board_hash": record.board_hash,
                    "wakeup_hash": record.wakeup_hash,
                    "receipt_hash": _retired_receipt_digest(
                        self.get_lease(record.lease_id).preimage_hash, record.board_hash, record.wakeup_hash,
                        wakeup, tuple(item.thread_id for item in record.recipients),
                    ),
                })
                connection.execute(
                    "UPDATE collaboration_fanouts SET payload_json=?,wakeup_json=? WHERE ledger_revision=?",
                    (receipt, wakeup_json, revision),
                )
                released += (len(record.require_payload().encode()) + len((record.wakeup_json or "").encode())
                             - len(receipt.encode()) - len((wakeup_json or "").encode()))
        # 最后一个游标写在回收事务之后。进程中断只会让下一次重复检查已回收行。
        return revisions[:limit][-1] if revisions else after, len(revisions) > limit, first_retained, released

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
            if outcome == "delivered":
                self.schedule_collaboration_maintenance()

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
            self.schedule_collaboration_maintenance()
            connection.execute("UPDATE collaboration_fanouts SET state=? WHERE ledger_revision=?", ("cancelled" if cancelled else "completed", revision))
            if lease.state == "active":
                lease = self.mark_lease_settling(lease_id=lease.lease_id, expected_fencing_token=fencing_token,
                                                transaction_connection=connection)
            self.settle_lease(lease_id=lease.lease_id, expected_fencing_token=fencing_token,
                              outcome="cancelled" if cancelled else "completed", transaction_connection=connection)

    def settle_collaboration_for_session_delete(self) -> None:
        """目录已关闭准入。删除 owner 持 Session exclusive 结清原投递和租约。"""
        for record in self.list_collaboration_fanouts(pending_only=True):
            lease = self.get_lease(record.lease_id)
            lease = self.takeover_lease(lease_id=lease.lease_id, expected_fencing_token=lease.fencing_token)
            for item in record.recipients:
                if item.state == "pending":
                    self.finish_collaboration_delivery(record.ledger_revision, item.thread_id,
                                                       fencing_token=lease.fencing_token, outcome="fence_closed")
            self.finish_collaboration_fanout(record.ledger_revision, fencing_token=lease.fencing_token, cancelled=True)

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
