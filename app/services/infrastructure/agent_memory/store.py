"""Backyard Home 的记忆结果和发布事实。"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from sqlite3 import Connection
from typing import Annotated

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import SQLiteStateDatabase, load_sql
from app.domain.agent_memory import HistoryMemory, MemorySource
from app.domain.itemized.hashing import canonical_json_bytes, sha256_jcs
from app.schemas.internal_v2.agent_memory import MemoryMutation, MemoryTarget

_MIGRATIONS: Annotated[
    tuple[str, ...], "backyard.version:agent-memory-sqlite", "backyard.contract-files:schema.sql,migrations/*.sql",
] = (load_sql(__package__, "schema.sql"), load_sql(__package__, "migrations/v1_sqlite_to_v2_sqlite.sql"))
_DATABASE = Path("state/agent-memory.sqlite")
_HOME_AUDIENCE = ""
_VIEW_LIMIT = 32
_VIEW_BYTES = 16 * 1024
_ENTRY_BYTES = 2048
_ELIGIBLE = (
    "source_valid=1 AND NOT EXISTS ("
    "SELECT 1 FROM extraction_results source WHERE source.source_id=memory_entries.source_id "
    "AND source.history_recheck_pending=1) AND NOT EXISTS ("
    "SELECT 1 FROM history_memory_sources source WHERE source.memory_id=memory_entries.memory_id "
    "AND source.history_recheck_pending=1)"
)


@dataclass(frozen=True, slots=True)
class MemoryEvidence:
    item_id: str
    version: str


@dataclass(frozen=True, slots=True)
class DerivedMemory:
    key: str
    text: str
    evidence: tuple[MemoryEvidence, ...]


@dataclass(frozen=True, slots=True)
class MemoryExtractionReceipt:
    revision: int
    input_id: str | None
    policy_id: str | None


@dataclass(frozen=True, slots=True)
class PublishedMemory:
    memory_id: str
    text: str


@dataclass(frozen=True, slots=True)
class MemoryView:
    revision: str
    entries: tuple[PublishedMemory, ...]


@dataclass(frozen=True, slots=True)
class ForwardedHistorySource:
    action_id: str
    source: MemorySource
    boundary: str
    target: MemoryTarget
    invalidated: bool


def _memory_text(text: str) -> str:
    value = text.strip()
    if not value or len(value.encode()) > _ENTRY_BYTES:
        raise ValueError("记忆正文不能为空，且每条最多 2048 UTF-8 字节")
    return value


class MemoryWriteConflict(ValueError):
    """同一操作身份只能对应一个冻结写入。"""


class AgentMemoryStore:
    def __init__(self, home: Path) -> None:
        self._database = SQLiteStateDatabase(
            path=home / _DATABASE,
            schema_version=len(_MIGRATIONS), migrations=_MIGRATIONS, allow_shared_processes=True,
        )

    def close(self) -> None:
        self._database.close()

    @contextmanager
    def _write(self) -> Iterator[Connection]:
        with closing(self._database.connection()) as database, database:
            database.execute("BEGIN IMMEDIATE")
            yield database

    def write_route(
        self, operation_id: str, input_identity: str, target: MemoryTarget | None = None,
        *, origin_workspace_id: str, sources: tuple[HistoryMemory, ...] = (),
    ) -> MemoryTarget | None:
        with self._write() as database:
            row = database.execute(
                "SELECT origin_workspace_id,input_identity,target_json FROM memory_write_routes WHERE operation_id=?",
                (operation_id,),
            ).fetchone()
            if row is not None:
                if tuple(row[:2]) != (origin_workspace_id, input_identity):
                    raise MemoryWriteConflict("记忆操作已绑定其它发起工作区、目标或输入")
                return MemoryTarget.model_validate_json(row[2])
            if target is not None:
                database.execute("INSERT INTO memory_write_routes VALUES(?,?,?,?)", (
                    operation_id, origin_workspace_id, input_identity, target.model_dump_json(),
                ))
                database.executemany(
                    "INSERT INTO history_publication_forwards "
                    "(action_id,source_id,origin_workspace_id,gateway_id,workspace_id,session_id,thread_id,connection_id,boundary) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    ((operation_id, entry.source.identity, origin_workspace_id, *entry.source.scope, entry.connection_id,
                      entry.boundary) for entry in sources),
                )
            return target

    def write_receipt(self, workspace_id: str, actor: str, operation_id: str) -> dict[str, object] | None:
        with closing(self._database.connection()) as database:
            row = database.execute(
                "SELECT receipt_json FROM memory_write_receipts WHERE actor=? AND operation_id=? AND workspace_id=?",
                (actor, operation_id, workspace_id),
            ).fetchone()
        return json.loads(row[0]) if row is not None else None

    def apply_write(self, workspace_id: str, actor: str, operation_id: str, input: MemoryMutation) -> dict[str, object]:
        identity = sha256_jcs([workspace_id, input.model_dump(mode="json")])
        with self._write() as database:
            row = database.execute(
                "SELECT input_identity,receipt_json FROM memory_write_receipts WHERE actor=? AND operation_id=?",
                (actor, operation_id),
            ).fetchone()
            if row is not None:
                if row[0] != identity:
                    raise MemoryWriteConflict("该记忆操作已经提交其它目标或输入")
                return json.loads(row[1])
            if input.action == "create":
                assert input.text is not None
                entry = self._create(database, input.text, workspace_id=None if input.audience == "home" else workspace_id)
            else:
                assert input.memory_id is not None
                entry = self._edit(database, input.memory_id, workspace_id=workspace_id, text=input.text)
            receipt = {"status": "committed", **(asdict(entry) if entry is not None else {"memory_id": input.memory_id})}
            database.execute("INSERT INTO memory_write_receipts VALUES(?,?,?,?,?)", (
                actor, operation_id, workspace_id, identity, json.dumps(receipt, ensure_ascii=False),
            ))
            return receipt

    @staticmethod
    def _receipt(database: Connection, source_id: str) -> MemoryExtractionReceipt:
        row = database.execute(
            "SELECT revision,input_id,policy_id FROM extraction_results WHERE source_id=?", (source_id,),
        ).fetchone()
        return MemoryExtractionReceipt(*row) if row else MemoryExtractionReceipt(0, None, None)

    def extraction_receipt(self, source: MemorySource) -> MemoryExtractionReceipt:
        with closing(self._database.connection()) as database:
            return self._receipt(database, source.identity)

    @staticmethod
    def _publication_revision(database: Connection, action_id: str) -> str | None:
        row = database.execute(
            "SELECT input_revision FROM history_publications WHERE action_id=?", (action_id,),
        ).fetchone()
        return row[0] if row else None

    def history_publication_revision(self, action_id: str) -> str | None:
        with closing(self._database.connection()) as database:
            return self._publication_revision(database, action_id)

    def forwarded_publication_revision(self, workspace_id: str, actor: str, action_id: str) -> str | None:
        with closing(self._database.connection()) as database:
            row = database.execute(
                "SELECT input_revision FROM history_publications WHERE action_id=? AND workspace_id=? AND origin_actor=?",
                (action_id, workspace_id, actor),
            ).fetchone()
        return row[0] if row else None

    def delivery_target(self, operation_id: str, *, origin_workspace_id: str) -> MemoryTarget | None:
        with closing(self._database.connection()) as database:
            row = database.execute(
                "SELECT target_json FROM memory_write_routes WHERE operation_id=? AND origin_workspace_id=?",
                (operation_id, origin_workspace_id),
            ).fetchone()
        return MemoryTarget.model_validate_json(row[0]) if row else None

    def publish_history(
        self, action_id: str, *, workspace_id: str, audience_workspace_id: str | None,
        entries: tuple[HistoryMemory, ...], actor: str | None = None,
    ) -> str:
        """原来源已由调用方核验。提交动作和记忆条目使用同一个事务。"""
        ordered = sorted(entries, key=lambda entry: entry.source.scope)
        if len({entry.source for entry in ordered}) != len(ordered):
            raise ValueError("同一次历史发布包含重复来源")
        audience = audience_workspace_id or _HOME_AUDIENCE
        revision = sha256_jcs([workspace_id, audience, [asdict(entry) for entry in ordered]])
        with self._write() as database:
            previous = database.execute("SELECT input_revision,origin_actor FROM history_publications WHERE action_id=?",
                                        (action_id,)).fetchone()
            if previous is not None:
                if tuple(previous) != (revision, actor):
                    raise MemoryWriteConflict("历史记忆动作的发起方、来源、正文或受众已变化")
                return revision
            database.execute(
                "INSERT INTO history_publications(action_id,workspace_id,input_revision,origin_actor) VALUES (?,?,?,?)",
                (action_id, workspace_id, revision, actor),
            )
            withdrawn = {row[0] for row in database.execute(
                "SELECT source_id FROM history_publication_early_withdrawals WHERE actor=? AND action_id=? AND workspace_id=?",
                (actor, action_id, workspace_id),
            )}
            for entry in ordered:
                memory_id = sha256_jcs([action_id, entry.source.scope])
                database.execute(
                    "INSERT INTO memory_entries(memory_id,audience,derived_text,source_valid) VALUES(?,?,?,?)",
                    (memory_id, audience, _memory_text(entry.text), int(entry.source.identity not in withdrawn)),
                )
                database.execute(
                    "INSERT INTO history_memory_sources"
                    "(memory_id,action_id,gateway_id,workspace_id,session_id,thread_id,connection_id,boundary) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (memory_id, action_id, *entry.source.scope, entry.connection_id, entry.boundary),
                )
            if withdrawn:
                database.execute(
                    "DELETE FROM history_publication_early_withdrawals WHERE actor=? AND action_id=? AND workspace_id=?",
                    (actor, action_id, workspace_id),
                )
        return revision

    def retire_forwarded_publication(self, workspace_id: str, actor: str, action_id: str, source: MemorySource) -> None:
        with self._write() as database:
            owner = database.execute("SELECT workspace_id,origin_actor FROM history_publications WHERE action_id=?",
                                     (action_id,)).fetchone()
            if owner is None:
                database.execute("INSERT OR IGNORE INTO history_publication_early_withdrawals VALUES (?,?,?,?)",
                                 (actor, action_id, workspace_id, source.identity))
            elif tuple(owner) != (workspace_id, actor):
                raise MemoryWriteConflict("该派生记忆动作属于其它发起身份或工作区")
            else:
                database.execute(
                    "UPDATE memory_entries SET source_valid=0 WHERE memory_id IN (SELECT memory_id FROM history_memory_sources "
                    "WHERE action_id=? AND gateway_id=? AND workspace_id=? AND session_id=? AND thread_id=?)",
                    (action_id, *source.scope),
                )

    def forwarded_history_routes(self, workspace_id: str) -> tuple[tuple[str, str, str | None], ...]:
        with closing(self._database.connection()) as database:
            return tuple(database.execute(
                "SELECT DISTINCT gateway_id,workspace_id,connection_id FROM history_publication_forwards WHERE origin_workspace_id=?",
                (workspace_id,),
            ))

    def forwarded_history_sources(
        self, origin_workspace_id: str, route: tuple[str, str, str | None], *, session_id: str | None,
        after: tuple[str, str], limit: int,
    ) -> tuple[ForwardedHistorySource, ...]:
        session_filter = " AND s.session_id=?" if session_id is not None else ""
        values = (origin_workspace_id, *route) if session_id is None else (origin_workspace_id, *route, session_id)
        with closing(self._database.connection()) as database:
            rows = database.execute(
                "SELECT s.action_id,s.gateway_id,s.workspace_id,s.session_id,s.thread_id,s.boundary,r.target_json,s.invalidated "
                "FROM history_publication_forwards s JOIN memory_write_routes r ON r.operation_id=s.action_id "
                "WHERE s.origin_workspace_id=? AND s.gateway_id=? AND s.workspace_id=? AND s.connection_id IS ?"
                f"{session_filter} AND (s.action_id,s.source_id)>(?,?) ORDER BY s.action_id,s.source_id LIMIT ?",
                (*values, *after, limit),
            )
            return tuple(ForwardedHistorySource(action_id, MemorySource(gateway, workspace, session, thread),
                                                boundary, MemoryTarget.model_validate_json(target), bool(invalidated))
                         for action_id, gateway, workspace, session, thread, boundary, target, invalidated in rows)

    def settle_forwarded_withdrawal(self, action_id: str, source: MemorySource, *, delivered: bool) -> None:
        with self._write() as database:
            statement = ("DELETE FROM history_publication_forwards" if delivered else
                         "UPDATE history_publication_forwards SET invalidated=1")
            database.execute(statement + " WHERE action_id=? AND source_id=?", (action_id, source.identity))

    def remote_history_routes(self, workspace_id: str) -> tuple[tuple[str, str, str], ...]:
        with closing(self._database.connection()) as database:
            rows = database.execute(
                "SELECT DISTINCT s.gateway_id,s.workspace_id,s.connection_id "
                "FROM history_publications p JOIN history_memory_sources s USING(action_id) "
                "JOIN memory_entries m USING(memory_id) WHERE p.workspace_id=? "
                "AND p.origin_actor IS NULL AND s.connection_id IS NOT NULL AND m.source_valid=1 AND m.withdrawn=0", (workspace_id,),
            )
            return tuple(rows)

    def remote_history_boundaries(
        self, workspace_id: str, gateway_id: str, remote_workspace_id: str, connection_id: str,
        *, session_id: str | None, after: str, limit: int,
    ) -> tuple[tuple[str, str, str, str], ...]:
        session_filter = "AND s.session_id=? " if session_id is not None else ""
        scope = (gateway_id, remote_workspace_id, connection_id, workspace_id)
        if session_id is not None:
            scope += (session_id,)
        with closing(self._database.connection()) as database:
            rows = database.execute(
                "SELECT s.memory_id,s.session_id,s.thread_id,s.boundary FROM history_memory_sources s "
                "JOIN history_publications p USING(action_id) JOIN memory_entries m USING(memory_id) "
                "WHERE s.gateway_id=? AND s.workspace_id=? AND s.connection_id=? AND p.workspace_id=? "
                f"AND p.origin_actor IS NULL AND m.source_valid=1 AND m.withdrawn=0 {session_filter}"
                "AND s.memory_id>? ORDER BY s.memory_id LIMIT ?",
                (*scope, after, limit),
            )
            return tuple(rows)

    def withdraw_history_publications(self, memory_ids: tuple[str, ...]) -> None:
        with self._write() as database:
            database.executemany("UPDATE memory_entries SET source_valid=0 WHERE memory_id=?",
                                 ((memory_id,) for memory_id in memory_ids))

    def submit_extraction(
        self, source: MemorySource, *, expected_revision: int, input_id: str, policy_id: str,
        candidates: tuple[DerivedMemory, ...], audience_workspace_id: str | None,
    ) -> MemoryExtractionReceipt:
        if len(candidates) > _VIEW_LIMIT or len({entry.key for entry in candidates}) != len(candidates):
            raise ValueError("提取结果超出条数预算或包含重复记忆身份")
        source_id = source.identity
        entries = []
        for candidate in candidates:
            if not candidate.key or len(candidate.key.encode()) > 256 or not 1 <= len(candidate.evidence) <= 64:
                raise ValueError("派生记忆必须携带稳定键和有界原文证据")
            entries.append((
                sha256_jcs((source_id, candidate.key)), source_id,
                audience_workspace_id or _HOME_AUDIENCE, _memory_text(candidate.text),
                canonical_json_bytes([(evidence.item_id, evidence.version) for evidence in candidate.evidence]).decode(),
            ))
        with self._write() as database:
            before = self._receipt(database, source_id)
            if before.revision != expected_revision:
                raise ValueError("记忆提取结果已更新，迟到结果未提交")
            revision = before.revision + 1
            database.execute(
                "INSERT INTO extraction_results(source_id,gateway_id,workspace_id,session_id,thread_id,revision,input_id,policy_id) "
                "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(source_id) DO UPDATE SET "
                "revision=excluded.revision,input_id=excluded.input_id,policy_id=excluded.policy_id",
                (source_id, *source.scope, revision, input_id, policy_id),
            )
            database.executemany(
                "INSERT INTO memory_entries(memory_id,source_id,audience,derived_text,evidence_json) "
                "VALUES(?,?,?,?,?) ON CONFLICT(memory_id) DO UPDATE SET audience=excluded.audience,"
                "derived_text=excluded.derived_text,evidence_json=excluded.evidence_json,"
                "source_valid=1",
                entries,
            )
        return MemoryExtractionReceipt(revision, input_id, policy_id)

    def begin_local_history_recheck(self, workspace_id: str, session_id: str, thread_id: str) -> bool:
        """原历史变更前，只为已登记的本机来源留下恢复标记。"""
        scope = workspace_id, session_id, thread_id
        with closing(self._database.connection()) as database:
            if database.execute(
                "SELECT 1 FROM extraction_results WHERE workspace_id=? AND session_id=? AND thread_id=? "
                "UNION ALL SELECT 1 FROM history_memory_sources WHERE workspace_id=? AND session_id=? AND thread_id=? "
                "AND connection_id IS NULL AND action_id IN "
                "(SELECT action_id FROM history_publications WHERE origin_actor IS NULL) LIMIT 1", (*scope, *scope),
            ).fetchone() is None:
                return False
        with self._write() as database:
            database.execute(
                "UPDATE extraction_results SET history_recheck_pending=1 WHERE workspace_id=? AND session_id=? AND thread_id=?",
                scope,
            )
            database.execute(
                "UPDATE history_memory_sources SET history_recheck_pending=1 "
                "WHERE workspace_id=? AND session_id=? AND thread_id=? AND connection_id IS NULL AND action_id IN "
                "(SELECT action_id FROM history_publications WHERE origin_actor IS NULL)",
                scope,
            )
        return True

    def pending_local_history_rechecks(self, workspace_id: str, *, limit: int) -> tuple[tuple[str, str], ...]:
        with closing(self._database.connection()) as database:
            rows = database.execute(
                "SELECT session_id,thread_id FROM extraction_results WHERE workspace_id=? AND history_recheck_pending=1 "
                "UNION SELECT session_id,thread_id FROM history_memory_sources "
                "WHERE workspace_id=? AND history_recheck_pending=1 AND connection_id IS NULL "
                "ORDER BY session_id,thread_id LIMIT ?", (workspace_id, workspace_id, limit),
            )
            return tuple((session_id, thread_id) for session_id, thread_id in rows)

    def local_history_evidence(
        self, *, workspace_id: str, session_id: str, thread_id: str,
    ) -> tuple[tuple[str, str], ...]:
        with closing(self._database.connection()) as database:
            rows = database.execute(
                "SELECT DISTINCT json_extract(proof.value,'$[0]'), json_extract(proof.value,'$[1]') "
                "FROM extraction_results source JOIN memory_entries entry USING(source_id) "
                "CROSS JOIN json_each(entry.evidence_json) proof "
                "WHERE source.workspace_id=? AND source.session_id=? AND source.thread_id=? AND entry.source_valid=1",
                (workspace_id, session_id, thread_id),
            )
            return tuple((item_id, version) for item_id, version in rows)

    def invalidate_local_history(
        self, *, workspace_id: str, session_id: str, thread_id: str | None,
        evidence: tuple[tuple[str, str], ...] | None = None,
        invalidated_publications: tuple[str, ...] = (),
    ) -> None:
        """按原 owner 确认的范围撤回证据及该历史上的成功回执。"""
        # 日常提取只取本原生工作区的历史。同一历史可经多个 Gateway 受理；
        # 跨端选读及完整任务结果从不写入这份日常回执。
        condition = "workspace_id=? AND session_id=?"
        scope = (workspace_id, session_id)
        if thread_id is not None:
            condition += " AND thread_id=?"
            scope += (thread_id,)
        with self._write() as database:
            task_source = (condition + " AND connection_id IS NULL AND action_id IN "
                           "(SELECT action_id FROM history_publications WHERE origin_actor IS NULL)")
            if evidence is None:
                database.execute(
                    "UPDATE memory_entries SET source_valid=0 WHERE source_valid=1 AND memory_id IN "
                    f"(SELECT memory_id FROM history_memory_sources WHERE {task_source})", scope,
                )
            elif invalidated_publications:
                database.executemany("UPDATE memory_entries SET source_valid=0 WHERE memory_id=?",
                                     ((memory_id,) for memory_id in invalidated_publications))
            database.execute(
                "UPDATE history_memory_sources SET history_recheck_pending=0 "
                f"WHERE {task_source} AND history_recheck_pending=1", scope,
            )
            if evidence == ():
                database.execute(
                    f"UPDATE extraction_results SET history_recheck_pending=0 WHERE {condition} AND history_recheck_pending=1",
                    scope,
                )
                return
            affected = ""
            values = scope
            if evidence is not None:
                affected = (
                    " AND EXISTS (SELECT 1 FROM json_each(memory_entries.evidence_json) proof "
                    "JOIN json_each(?) revoked ON revoked.value=proof.value)"
                )
                values += (canonical_json_bytes(evidence).decode(),)
            database.execute(
                "UPDATE memory_entries SET source_valid=0 WHERE source_valid=1 AND source_id IN "
                f"(SELECT source_id FROM extraction_results WHERE {condition}){affected}", values,
            )
            database.execute(
                "UPDATE extraction_results SET revision=revision+(input_id IS NOT NULL),input_id=NULL,policy_id=NULL,"
                f"history_recheck_pending=0 WHERE {condition} AND (input_id IS NOT NULL OR history_recheck_pending=1)", scope,
            )

    def pending_history_publications(
        self, *, workspace_id: str, session_id: str, thread_id: str,
    ) -> tuple[tuple[str, str], ...]:
        with closing(self._database.connection()) as database:
            return tuple(database.execute(
                "SELECT source.memory_id,source.boundary FROM history_memory_sources source "
                "JOIN memory_entries entry USING(memory_id) WHERE source.workspace_id=? AND source.session_id=? "
                "AND source.thread_id=? AND source.connection_id IS NULL AND source.history_recheck_pending=1 "
                "AND entry.source_valid=1", (workspace_id, session_id, thread_id),
            ))

    def create(self, text: str, *, workspace_id: str | None) -> PublishedMemory:
        with self._write() as database:
            return self._create(database, text, workspace_id=workspace_id)

    @staticmethod
    def _create(database: Connection, text: str, *, workspace_id: str | None) -> PublishedMemory:
        entry = PublishedMemory(create_uuid_hex(), _memory_text(text))
        database.execute(
            "INSERT INTO memory_entries(memory_id,audience,edited_text) VALUES(?,?,?)",
            (entry.memory_id, workspace_id or _HOME_AUDIENCE, entry.text),
        )
        return entry

    def edit(self, memory_id: str, *, workspace_id: str, text: str | None) -> PublishedMemory | None:
        with self._write() as database:
            return self._edit(database, memory_id, workspace_id=workspace_id, text=text)

    @staticmethod
    def _edit(database: Connection, memory_id: str, *, workspace_id: str, text: str | None) -> PublishedMemory | None:
        value = _memory_text(text) if text is not None else None
        result = database.execute(
            "UPDATE memory_entries SET edited_text=COALESCE(?,edited_text),withdrawn=? "
            f"WHERE memory_id=? AND audience IN (?,?) AND {_ELIGIBLE}",
            (value, int(value is None), memory_id, _HOME_AUDIENCE, workspace_id),
        )
        if result.rowcount != 1:
            raise KeyError("当前受众无权编辑此记忆，或记忆已经失效")
        return PublishedMemory(memory_id, value) if value is not None else None

    def read(self, memory_id: str, *, workspace_id: str) -> PublishedMemory:
        with closing(self._database.connection()) as database:
            row = database.execute(
                "SELECT memory_id,COALESCE(edited_text,derived_text) FROM memory_entries "
                f"WHERE memory_id=? AND audience IN (?,?) AND withdrawn=0 AND {_ELIGIBLE}",
                (memory_id, _HOME_AUDIENCE, workspace_id),
            ).fetchone()
        if row is None:
            raise KeyError("当前受众可见的记忆不存在")
        return PublishedMemory(*row)

    def read_view(self, workspace_id: str) -> MemoryView:
        with closing(self._database.connection()) as database, database:
            database.execute("BEGIN")
            rows = [
                PublishedMemory(*row)
                for audience in (_HOME_AUDIENCE, workspace_id)
                for row in database.execute(
                    "SELECT memory_id,COALESCE(edited_text,derived_text) FROM memory_entries "
                    f"WHERE audience=? AND withdrawn=0 AND {_ELIGIBLE} "
                    "ORDER BY memory_id LIMIT ?", (audience, _VIEW_LIMIT),
                )
            ]
        entries = []
        size = 0
        for entry in sorted(rows, key=lambda item: item.memory_id)[:_VIEW_LIMIT]:
            size += len(entry.text.encode()) + len(entry.memory_id.encode())
            if size > _VIEW_BYTES:
                break
            entries.append(entry)
        return MemoryView(sha256_jcs([(entry.memory_id, entry.text) for entry in entries]), tuple(entries))
