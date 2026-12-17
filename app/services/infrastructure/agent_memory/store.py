"""BoxTeam Home 的记忆结果和发布事实。"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from sqlite3 import Connection
from typing import Annotated

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import SQLiteStateDatabase, load_sql
from app.domain.itemized.hashing import canonical_json_bytes, sha256_jcs

_MIGRATIONS: Annotated[
    tuple[str, ...], "boxteam.version:agent-memory-sqlite", "boxteam.contract-files:schema.sql",
] = (load_sql(__package__, "schema.sql"),)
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
class MemorySource:
    gateway_id: str
    workspace_id: str
    session_id: str
    thread_id: str

    @property
    def scope(self) -> tuple[str, str, str, str]:
        return self.gateway_id, self.workspace_id, self.session_id, self.thread_id

    @property
    def identity(self) -> str:
        return sha256_jcs(self.scope)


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
class HistoryMemory:
    source: MemorySource
    connection_id: str | None
    boundary: str
    text: str


@dataclass(frozen=True, slots=True)
class PublishedMemory:
    memory_id: str
    text: str


@dataclass(frozen=True, slots=True)
class MemoryView:
    revision: str
    entries: tuple[PublishedMemory, ...]


def _memory_text(text: str) -> str:
    value = text.strip()
    if not value or len(value.encode()) > _ENTRY_BYTES:
        raise ValueError("记忆正文不能为空，且每条最多 2048 UTF-8 字节")
    return value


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

    def publish_history(
        self, action_id: str, *, workspace_id: str, audience_workspace_id: str | None,
        entries: tuple[HistoryMemory, ...],
    ) -> str:
        """原来源已由调用方核验。提交动作和记忆条目使用同一个事务。"""
        ordered = sorted(entries, key=lambda entry: entry.source.scope)
        if len({entry.source for entry in ordered}) != len(ordered):
            raise ValueError("同一次历史发布包含重复来源")
        audience = audience_workspace_id or _HOME_AUDIENCE
        revision = sha256_jcs([workspace_id, audience, [asdict(entry) for entry in ordered]])
        with self._write() as database:
            previous = self._publication_revision(database, action_id)
            if previous is not None:
                if previous != revision:
                    raise ValueError("历史记忆动作的来源、正文或受众已变化")
                return previous
            database.execute("INSERT INTO history_publications VALUES (?,?,?)", (action_id, workspace_id, revision))
            for entry in ordered:
                memory_id = sha256_jcs([action_id, entry.source.scope])
                database.execute(
                    "INSERT INTO memory_entries(memory_id,audience,derived_text) VALUES(?,?,?)",
                    (memory_id, audience, _memory_text(entry.text)),
                )
                database.execute(
                    "INSERT INTO history_memory_sources"
                    "(memory_id,action_id,gateway_id,workspace_id,session_id,thread_id,connection_id,boundary) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (memory_id, action_id, *entry.source.scope, entry.connection_id, entry.boundary),
                )
        return revision

    def remote_history_routes(self, workspace_id: str) -> tuple[tuple[str, str, str], ...]:
        with closing(self._database.connection()) as database:
            rows = database.execute(
                "SELECT DISTINCT s.gateway_id,s.workspace_id,s.connection_id "
                "FROM history_publications p JOIN history_memory_sources s USING(action_id) "
                "JOIN memory_entries m USING(memory_id) WHERE p.workspace_id=? "
                "AND s.connection_id IS NOT NULL AND m.source_valid=1 AND m.withdrawn=0", (workspace_id,),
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
                f"AND m.source_valid=1 AND m.withdrawn=0 {session_filter}"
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
                "AND connection_id IS NULL LIMIT 1", (*scope, *scope),
            ).fetchone() is None:
                return False
        with self._write() as database:
            database.execute(
                "UPDATE extraction_results SET history_recheck_pending=1 WHERE workspace_id=? AND session_id=? AND thread_id=?",
                scope,
            )
            database.execute(
                "UPDATE history_memory_sources SET history_recheck_pending=1 "
                "WHERE workspace_id=? AND session_id=? AND thread_id=? AND connection_id IS NULL",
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
            task_source = condition + " AND connection_id IS NULL"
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
        entry = PublishedMemory(create_uuid_hex(), _memory_text(text))
        with self._write() as database:
            database.execute(
                "INSERT INTO memory_entries(memory_id,audience,edited_text) VALUES(?,?,?)",
                (entry.memory_id, workspace_id or _HOME_AUDIENCE, entry.text),
            )
        return entry

    def edit(self, memory_id: str, *, workspace_id: str, text: str | None) -> PublishedMemory | None:
        value = _memory_text(text) if text is not None else None
        with self._write() as database:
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
