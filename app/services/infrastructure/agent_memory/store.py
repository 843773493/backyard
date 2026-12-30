"""Gateway 个人库与 Workspace 项目库的记忆结果和发布事实。"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from sqlite3 import Connection, connect
from threading import Lock
from typing import Annotated, Self

from app.core.identifier import create_uuid_hex
from app.core.sqlite_state import SQLiteStateDatabase, load_sql, sqlite_file_uri
from app.domain.agent_memory import HistoryMemory, MemorySource
from app.domain.itemized.hashing import canonical_json_bytes, sha256_jcs
from app.schemas.internal_v2.agent_memory import (
    HistoryMemoryContribution,
    MemoryAudience,
    MemoryMutation,
    MemoryRoute,
    MemoryTarget,
)

_MIGRATIONS: Annotated[
    tuple[str, ...], "backyard.version:agent-memory-sqlite", "backyard.contract-files:schema.sql", "backyard.contract-files:migrations/*.sql",
] = (
    load_sql(__package__, "schema.sql"),
    load_sql(__package__, "migrations/v1_sqlite_to_v2_sqlite.sql"),
    load_sql(__package__, "migrations/v2_sqlite_to_v3_sqlite.sql"),
)
MEMORY_SCHEMA_VERSION = len(_MIGRATIONS)
PERSONAL_DATABASE = Path("state/agent-memory.sqlite")
WORKSPACE_DATABASE = Path(".bkyd/agent-memory.sqlite")
VIEW_LIMIT = 32
VIEW_BYTES = 16 * 1024
ENTRY_BYTES = 2048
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
    version: int


@dataclass(frozen=True, slots=True)
class MemoryView:
    revision: str
    entries: tuple[PublishedMemory, ...]

    @classmethod
    def from_entries(cls, entries: tuple[PublishedMemory, ...]) -> Self:
        return cls(sha256_jcs([(entry.memory_id, entry.text) for entry in entries]), entries)


@dataclass(frozen=True, slots=True)
class ForwardedHistorySource:
    action_id: str
    source: MemorySource
    boundary: str
    route: MemoryRoute
    invalidated: bool
    withdrawal_pending: bool

    @property
    def contribution_id(self) -> str:
        return history_contribution_id(self.action_id, self.source)


def history_contribution_id(action_id: str, source: MemorySource) -> str:
    return sha256_jcs([action_id, source.scope])


def _memory_text(text: str) -> str:
    value = text.strip()
    if not value or len(value.encode()) > ENTRY_BYTES:
        raise ValueError("记忆正文不能为空，且每条最多 2048 UTF-8 字节")
    return value


class MemoryWriteConflict(ValueError):
    """同一操作身份只能对应一个冻结写入。"""


# TODO：1.0.23 Insiders 退出支持范围后移除空混合库的来源识别。
def _require_empty_home_v2(database: Connection, path: Path) -> None:
    def schema(db: Connection) -> list[tuple[str, str, str]]:
        return [tuple(row) for row in db.execute(
            "SELECT type,name,sql FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' "
            "AND name!='schema_migrations' ORDER BY type,name"
        )]

    with closing(connect(":memory:")) as reference:
        reference.executescript("".join(_MIGRATIONS[:2]))
        expected = schema(reference)
    if schema(database) != expected:
        raise RuntimeError(f"记忆混合库 v2 与 1.0.23 Insiders 结构不符，保留原件: {path}")
    for kind, table, _ in expected:
        if kind == "table" and database.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone():
            raise RuntimeError(f"记忆混合库 v2 的 {table} 有待分配的数据，保留原件: {path}")


def _validate_memory_source(
    database: Connection, current: int, path: Path, scope: MemoryAudience, read_owner: Callable[[], str],
) -> str:
    if current < 3:
        if current != 2 or scope != "home":
            raise RuntimeError(f"记忆混合库 v{current} 缺少已确认的拆分来源，保留原件: {path}")
        _require_empty_home_v2(database, path)
        return read_owner()
    expected = scope, read_owner()
    owner = [tuple(row) for row in database.execute("SELECT scope,owner_id FROM memory_owner")]
    if owner != [expected]:
        raise RuntimeError(f"记忆库归属冲突，保留原件: {path}，预期 {expected}，实际 {owner}")
    return expected[1]


def _owned_migrations(scope: MemoryAudience, owner_id: str) -> tuple[str, ...]:
    if not owner_id or scope not in {"home", "workspace"}:
        raise ValueError("记忆库必须绑定明确的 Gateway 或工作区身份")
    # 初始化和停写升级都在建表事务内登记身份，SQL 脚本以 UTF-8 字节绑定。
    stamp = f"INSERT INTO memory_owner VALUES(1,'{scope}',CAST(X'{owner_id.encode().hex()}' AS TEXT));"
    return (*_MIGRATIONS[:2], _MIGRATIONS[2] + stamp, *_MIGRATIONS[3:])


@dataclass(frozen=True, slots=True)
class MemoryUpgrade:
    path: Path
    scope: MemoryAudience
    owner_id: str
    version: int

    def commit(self, read_owner: Callable[[], str]) -> SQLiteStateDatabase:
        def validate(database: Connection, current: int) -> None:
            if current != self.version or _validate_memory_source(
                database, current, self.path, self.scope, read_owner,
            ) != self.owner_id:
                raise RuntimeError(f"记忆库在预检后发生变化，请重新预检: {self.path}")

        return SQLiteStateDatabase(
            path=self.path, schema_version=len(_MIGRATIONS), minimum_version=self.version,
            migrations=_owned_migrations(self.scope, self.owner_id), validate_source=validate,
        )


def plan_memory_upgrade(path: Path, scope: MemoryAudience, read_owner: Callable[[], str]) -> MemoryUpgrade | None:
    """预检既有账本及真实归属。不存在的目标不创建数据库或身份文件。"""
    if not path.exists():
        return None
    with closing(connect(sqlite_file_uri(path) + "?mode=ro", uri=True)) as database:
        database.execute("BEGIN")
        current = SQLiteStateDatabase.read_registered_schema_version(database, path=path, target=len(_MIGRATIONS))
        if not current:
            return None
        SQLiteStateDatabase.require_migrated_tables(database, current, path=path, migrations=_MIGRATIONS)
        owner_id = _validate_memory_source(database, current, path, scope, read_owner)
        return MemoryUpgrade(path, scope, owner_id, current) if current < len(_MIGRATIONS) else None


def preview_memory_database(path: Path, scope: MemoryAudience, read_owner: Callable[[], str]) -> int | None:
    plan = plan_memory_upgrade(path, scope, read_owner)
    return plan.version if plan else None


class AgentMemoryStore:
    @classmethod
    def personal(cls, home: Path, gateway_id: str) -> Self:
        return cls(home / PERSONAL_DATABASE, scope="home", owner_id=gateway_id)

    @classmethod
    def workspace(cls, workspace_root: Path, workspace_id: str) -> Self:
        return cls(workspace_root / WORKSPACE_DATABASE, scope="workspace", owner_id=workspace_id)

    def __init__(self, path: Path, *, scope: MemoryAudience, owner_id: str) -> None:
        self.workspace_id = owner_id if scope == "workspace" else None
        self._scope = scope
        if plan_memory_upgrade(path, scope, lambda: owner_id):
            raise RuntimeError(f"记忆库需要停写升级，请沿 Launcher 重启服务: {path}")
        self._database = SQLiteStateDatabase(
            path=path, schema_version=MEMORY_SCHEMA_VERSION, allow_shared_processes=True,
            migrations=_owned_migrations(scope, owner_id),
        )
        # 两个打开者可能都在建库前完成预检，最终以事务中先登记的身份为准。
        with closing(self._database.connection()) as database:
            if database.execute("SELECT 1 FROM memory_owner WHERE scope=? AND owner_id=?", (scope, owner_id)).fetchone() is None:
                raise RuntimeError(f"记忆库归属冲突，保留原件: {path}")
            self._published_view: MemoryView | None = self._view(database)
            self._prior_versions = {(gateway_id, memory_id): version for gateway_id, memory_id, version in database.execute(
                "SELECT json_extract(route_json,'$.target.gateway_id'),edited_memory_id,MAX(prior_version) "
                "FROM memory_write_routes WHERE edited_memory_id IS NOT NULL GROUP BY 1,2",
            )}
        self._lock = Lock()
        self._subscribers: dict[object, Callable[[], None]] = {}
        self._notifying = False

    def _require_workspace(self, workspace_id: str) -> None:
        if self.workspace_id is None or self.workspace_id != workspace_id:
            raise MemoryWriteConflict("记忆操作与当前工作区库归属不一致")

    def close(self) -> None:
        with self._lock:
            self._subscribers.clear()
            self._published_view = None
            self._database.close()

    @property
    def published_view(self) -> MemoryView:
        """本实例最近一次提交的不可变快照。外部连接的工具查询使用 read_view。"""
        view = self._published_view
        if view is None:
            raise RuntimeError("记忆库已关闭")
        return view

    def subscribe(self, callback: Callable[[], None]) -> Callable[[], None]:
        """先登记，再取 published_view。回调在提交线程中只通知重新取最新快照。"""
        token = object()
        with self._lock:
            if self._published_view is None:
                raise RuntimeError("记忆库已关闭")
            self._subscribers[token] = callback

        def release() -> None:
            with self._lock:
                self._subscribers.pop(token, None)

        return release

    @contextmanager
    def _write(self, *, affects_view: bool = True, personal_edit: tuple[str, str] | None = None) -> Iterator[Connection]:
        with self._lock, closing(self._database.connection()) as database:
            with database:
                database.execute("BEGIN IMMEDIATE")
                yield database
                if not database.total_changes:
                    return
                if personal_edit is not None:
                    version, = database.execute(
                        "SELECT MAX(prior_version) FROM memory_write_routes "
                        "WHERE json_extract(route_json,'$.target.gateway_id')=? AND edited_memory_id=?", personal_edit,
                    ).fetchone()
                if affects_view:
                    view = self._view(database)
            # 提交失败不发布。先替换有界视图，再在事务与锁外唤醒观察者。
            if personal_edit is not None:
                if version is None:
                    self._prior_versions.pop(personal_edit, None)
                else:
                    self._prior_versions[personal_edit] = version
            if not affects_view or view == self._published_view:
                return
            self._published_view = view
            if self._notifying or not self._subscribers:
                return
            self._notifying = True
        errors = []
        while True:
            with self._lock:
                current = self._published_view
                callbacks = tuple(self._subscribers.values())
            for callback in callbacks:
                try:
                    callback()
                except Exception as error:  # noqa: BLE001 - 同批观察者全部通知后上抛。
                    errors.append(error)
            with self._lock:
                # 通知期间的并发写入和回调重入合并为一次补读，不回放旧版本。
                if current is self._published_view:
                    self._notifying = False
                    break
        if errors:
            raise ExceptionGroup("记忆已提交，但视图通知失败", errors)

    def _route(
        self, database: Connection, operation_id: str, input_identity: str, route: MemoryRoute | None,
    ) -> MemoryRoute | None:
        row = database.execute(
            "SELECT input_identity,route_json FROM memory_write_routes WHERE operation_id=?", (operation_id,),
        ).fetchone()
        if row is not None:
            frozen = MemoryRoute.model_validate_json(row[1])
            if row[0] != input_identity or (route is not None and frozen != route):
                raise MemoryWriteConflict("记忆操作已绑定其它目标或输入")
            return frozen
        if route is not None:
            database.execute(
                "INSERT INTO memory_write_routes(operation_id,origin_workspace_id,input_identity,route_json) VALUES(?,?,?,?)",
                (operation_id, self.workspace_id, input_identity, route.model_dump_json()),
            )
        return route

    def write_route(
        self, operation_id: str, input_identity: str, route: MemoryRoute | None = None, *, origin_workspace_id: str,
    ) -> MemoryRoute | None:
        self._require_workspace(origin_workspace_id)
        with self._write(affects_view=False) as database:
            return self._route(database, operation_id, input_identity, route)

    def begin_delivery(
        self, operation_id: str, input_identity: str, route: MemoryRoute,
        *, origin_workspace_id: str, sources: tuple[HistoryMemory, ...] = (), mutation: MemoryMutation | None = None,
    ) -> bool:
        self._require_workspace(origin_workspace_id)
        edit = mutation if route.target.workspace_id is None else None
        key = (route.target.gateway_id, edit.memory_id) if edit and edit.memory_id else None
        with self._write(affects_view=False, personal_edit=key) as database:
            self._route(database, operation_id, input_identity, route)
            if not database.execute(
                "UPDATE memory_write_routes SET handed_off=1,edited_memory_id=?,prior_version=? "
                "WHERE operation_id=? AND handed_off=0",
                (edit.memory_id if edit else None, edit.expected_version if edit else None, operation_id),
            ).rowcount:
                return False
            database.executemany(
                "INSERT INTO history_publication_forwards "
                "(action_id,source_id,origin_workspace_id,gateway_id,workspace_id,session_id,thread_id,connection_id,boundary) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                ((operation_id, entry.source.identity, origin_workspace_id, *entry.source.scope, entry.connection_id,
                  entry.boundary) for entry in sources),
            )
            return True

    def filter_personal_view(self, view: MemoryView, target: MemoryTarget) -> MemoryView:
        """仅比较原库和条目版本。换连接、迟到的旧快照或查无回执都不能恢复旧值。"""
        if not self._prior_versions:
            return view
        visible = tuple(entry for entry in view.entries
                        if entry.version > self._prior_versions.get((target.gateway_id, entry.memory_id), 0))
        return view if len(visible) == len(view.entries) else MemoryView.from_entries(visible)

    def reject_personal_edit(self, operation_id: str, gateway_id: str, memory_id: str) -> None:
        """只有权威拒绝或确定未发送可撤销本次限制。其它同条目操作仍独立生效。"""
        with self._write(affects_view=False, personal_edit=(gateway_id, memory_id)) as database:
            database.execute(
                "UPDATE memory_write_routes SET edited_memory_id=NULL,prior_version=NULL "
                "WHERE operation_id=? AND json_extract(route_json,'$.target.gateway_id')=? AND edited_memory_id=?",
                (operation_id, gateway_id, memory_id),
            )

    def delivery_target(self, operation_id: str, *, origin_workspace_id: str, handed_off: bool = False) -> MemoryRoute | None:
        with closing(self._database.connection()) as database:
            row = database.execute(
                "SELECT route_json FROM memory_write_routes WHERE operation_id=? AND origin_workspace_id=? AND handed_off>=?",
                (operation_id, origin_workspace_id, handed_off),
            ).fetchone()
        return MemoryRoute.model_validate_json(row[0]) if row else None

    def handed_off_target(self, operation_id: str, *, origin_workspace_id: str) -> MemoryRoute | None:
        return self.delivery_target(operation_id, origin_workspace_id=origin_workspace_id, handed_off=True)

    def write_receipt(self, actor: str, operation_id: str) -> dict[str, object] | None:
        with closing(self._database.connection()) as database:
            row = database.execute(
                "SELECT receipt_json FROM memory_write_receipts WHERE actor=? AND operation_id=?", (actor, operation_id),
            ).fetchone()
        return json.loads(row[0]) if row is not None else None

    def apply_write(self, actor: str, operation_id: str, input: MemoryMutation) -> dict[str, object]:
        identity = sha256_jcs(input.model_dump(mode="json"))
        with self._write() as database:
            row = database.execute(
                "SELECT actor,input_identity,receipt_json FROM memory_write_receipts WHERE operation_id=?", (operation_id,),
            ).fetchone()
            if row is not None:
                if tuple(row[:2]) != (actor, identity):
                    raise MemoryWriteConflict("该记忆操作已经提交其它发起方或输入")
                return json.loads(row[2])
            if input.action == "create":
                if self._scope != (input.audience or "workspace"):
                    raise MemoryWriteConflict("创建记忆的受众与目标库不一致")
                assert input.text is not None
                entry = self._create(database, input.text)
                memory_id, version = entry.memory_id, entry.version
            else:
                assert input.memory_id is not None and input.expected_version is not None
                memory_id = input.memory_id
                version = self._edit(database, memory_id, input.expected_version, input.text)
            receipt = {"status": "committed", "memory_id": memory_id, "version": version}
            database.execute("INSERT INTO memory_write_receipts VALUES(?,?,?,?)", (
                actor, operation_id, identity, json.dumps(receipt),
            ))
            return receipt

    @staticmethod
    def _receipt(database: Connection, source_id: str) -> MemoryExtractionReceipt:
        row = database.execute(
            "SELECT revision,input_id,policy_id FROM extraction_results WHERE source_id=?", (source_id,),
        ).fetchone()
        return MemoryExtractionReceipt(*row) if row else MemoryExtractionReceipt(0, None, None)

    def extraction_receipt(self, source: MemorySource) -> MemoryExtractionReceipt:
        self._require_workspace(source.workspace_id)
        with closing(self._database.connection()) as database:
            return self._receipt(database, source.identity)

    def history_publication_revision(self, action_id: str) -> str | None:
        with closing(self._database.connection()) as database:
            row = database.execute(
                "SELECT input_revision FROM history_publications WHERE action_id=? AND origin_actor IS NULL",
                (action_id,),
            ).fetchone()
        return row[0] if row else None

    def forwarded_publication_revision(self, actor: str, action_id: str) -> str | None:
        with closing(self._database.connection()) as database:
            row = database.execute(
                "SELECT input_revision FROM history_publications WHERE action_id=? AND origin_actor=?", (action_id, actor),
            ).fetchone()
        return row[0] if row else None

    def publish_history(self, action_id: str, *, workspace_id: str, entries: tuple[HistoryMemory, ...]) -> str:
        self._require_workspace(workspace_id)
        return self._publish(action_id, None, entries)

    def publish_forwarded_history(
        self, actor: str, action_id: str, entries: tuple[HistoryMemoryContribution, ...],
    ) -> str:
        if not actor or any(not isinstance(entry, HistoryMemoryContribution) for entry in entries):
            raise MemoryWriteConflict("跨库发布只接受已认证的发起方和不透明贡献")
        return self._publish(action_id, actor, entries)

    def _publish(
        self, action_id: str, actor: str | None, entries: tuple[HistoryMemory, ...] | tuple[HistoryMemoryContribution, ...],
    ) -> str:
        contributions = {
            (history_contribution_id(action_id, entry.source) if isinstance(entry, HistoryMemory)
             else entry.contribution_id): entry for entry in entries
        }
        if len(contributions) != len(entries):
            raise ValueError("同一次历史发布包含重复来源")
        revision = sha256_jcs([
            asdict(entry) if isinstance(entry, HistoryMemory) else entry.model_dump(mode="json")
            for _, entry in sorted(contributions.items())
        ])
        with self._write() as database:
            previous = database.execute(
                "SELECT input_revision,origin_actor FROM history_publications WHERE action_id=?", (action_id,),
            ).fetchone()
            if previous is not None:
                if tuple(previous) != (revision, actor):
                    raise MemoryWriteConflict("历史记忆动作的发起方、来源或正文已变化")
                return revision
            withdrawn = set()
            for contributor, owner in database.execute(
                "SELECT contribution_id,actor FROM history_withdrawals WHERE action_id=?", (action_id,),
            ):
                if owner != actor:
                    raise MemoryWriteConflict("历史记忆动作已绑定其它撤回发起方")
                withdrawn.add(contributor)
            database.execute(
                "INSERT INTO history_publications(action_id,input_revision,origin_actor) VALUES (?,?,?)",
                (action_id, revision, actor),
            )
            for contributor, entry in contributions.items():
                memory_id = sha256_jcs(["history", action_id, contributor])
                database.execute(
                    "INSERT INTO memory_entries(memory_id,derived_text,source_valid) VALUES(?,?,?)",
                    (memory_id, _memory_text(entry.text), int(contributor not in withdrawn)),
                )
                if isinstance(entry, HistoryMemory):
                    database.execute(
                        "INSERT INTO history_memory_sources"
                        "(memory_id,action_id,gateway_id,workspace_id,session_id,thread_id,connection_id,boundary) "
                        "VALUES (?,?,?,?,?,?,?,?)",
                        (memory_id, action_id, *entry.source.scope, entry.connection_id, entry.boundary),
                    )
        return revision

    def retire_forwarded_publication(self, actor: str, action_id: str, contribution_id: str) -> None:
        with self._write() as database:
            owner = database.execute(
                "SELECT origin_actor FROM history_publications WHERE action_id=? "
                "UNION ALL SELECT actor FROM history_withdrawals WHERE action_id=? LIMIT 1", (action_id, action_id),
            ).fetchone()
            if owner is not None and owner[0] != actor:
                raise MemoryWriteConflict("该派生记忆动作属于其它发起身份或工作区")
            database.execute("INSERT OR IGNORE INTO history_withdrawals VALUES (?,?,?)", (action_id, contribution_id, actor))
            database.execute(
                "UPDATE memory_entries SET source_valid=0 WHERE memory_id=? AND source_valid=1",
                (sha256_jcs(["history", action_id, contribution_id]),),
            )

    def forwarded_withdrawal_receipt(self, actor: str, action_id: str, contribution_id: str) -> bool:
        with closing(self._database.connection()) as database:
            return database.execute(
                "SELECT 1 FROM history_withdrawals WHERE actor=? AND action_id=? AND contribution_id=?",
                (actor, action_id, contribution_id),
            ).fetchone() is not None

    def forwarded_history_routes(self, workspace_id: str) -> tuple[tuple[str, str, str | None], ...]:
        with closing(self._database.connection()) as database:
            return tuple(tuple(row) for row in database.execute(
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
                "SELECT s.action_id,s.gateway_id,s.workspace_id,s.session_id,s.thread_id,s.boundary,r.route_json,s.invalidated,s.withdrawal_pending "
                "FROM history_publication_forwards s JOIN memory_write_routes r ON r.operation_id=s.action_id "
                "WHERE s.origin_workspace_id=? AND s.gateway_id=? AND s.workspace_id=? AND s.connection_id IS ?"
                f"{session_filter} AND (s.action_id,s.source_id)>(?,?) ORDER BY s.action_id,s.source_id LIMIT ?",
                (*values, *after, limit),
            )
            return tuple(ForwardedHistorySource(action_id, MemorySource(gateway, workspace, session, thread),
                                                boundary, MemoryRoute.model_validate_json(route_json), bool(invalidated), bool(pending))
                         for action_id, gateway, workspace, session, thread, boundary, route_json, invalidated, pending in rows)

    def begin_forwarded_withdrawal(self, action_id: str, source: MemorySource) -> bool:
        with self._write(affects_view=False) as database:
            return bool(database.execute(
                "UPDATE history_publication_forwards SET invalidated=1,withdrawal_pending=1 "
                "WHERE action_id=? AND source_id=? AND withdrawal_pending=0", (action_id, source.identity),
            ).rowcount)

    def settle_forwarded_withdrawal(self, action_id: str, source: MemorySource, *, delivered: bool) -> None:
        with self._write(affects_view=False) as database:
            statement = ("DELETE FROM history_publication_forwards" if delivered else
                         "UPDATE history_publication_forwards SET invalidated=1,withdrawal_pending=0")
            database.execute(statement + " WHERE action_id=? AND source_id=?", (action_id, source.identity))

    def remote_history_routes(self, workspace_id: str) -> tuple[tuple[str, str, str | None], ...]:
        self._require_workspace(workspace_id)
        with closing(self._database.connection()) as database:
            rows = database.execute(
                "SELECT DISTINCT s.gateway_id,s.workspace_id,s.connection_id "
                "FROM history_memory_sources s JOIN memory_entries m USING(memory_id) "
                "WHERE (s.workspace_id!=? OR s.connection_id IS NOT NULL) AND m.source_valid=1 AND m.withdrawn=0",
                (workspace_id,),
            )
            return tuple(tuple(row) for row in rows)

    def remote_history_boundaries(
        self, workspace_id: str, gateway_id: str, remote_workspace_id: str, connection_id: str | None,
        *, session_id: str | None, after: str, limit: int,
    ) -> tuple[tuple[str, str, str, str], ...]:
        self._require_workspace(workspace_id)
        session_filter = "AND s.session_id=? " if session_id is not None else ""
        scope = (gateway_id, remote_workspace_id, connection_id, workspace_id)
        if session_id is not None:
            scope += (session_id,)
        with closing(self._database.connection()) as database:
            rows = database.execute(
                "SELECT s.memory_id,s.session_id,s.thread_id,s.boundary FROM history_memory_sources s "
                "JOIN memory_entries m USING(memory_id) WHERE s.gateway_id=? AND s.workspace_id=? AND s.connection_id IS ? "
                "AND (s.workspace_id!=? OR s.connection_id IS NOT NULL) "
                f"AND m.source_valid=1 AND m.withdrawn=0 {session_filter}"
                "AND s.memory_id>? ORDER BY s.memory_id LIMIT ?",
                (*scope, after, limit),
            )
            return tuple(tuple(row) for row in rows)

    def set_history_recheck(self, memory_ids: tuple[str, ...], *, pending: bool) -> None:
        with self._write() as database:
            database.executemany(
                "UPDATE history_memory_sources SET history_recheck_pending=? "
                "WHERE memory_id=? AND (workspace_id!=? OR connection_id IS NOT NULL) AND history_recheck_pending!=?",
                ((pending, memory_id, self.workspace_id, pending) for memory_id in memory_ids),
            )

    def withdraw_history_publications(self, memory_ids: tuple[str, ...]) -> None:
        with self._write() as database:
            database.executemany(
                "UPDATE memory_entries SET source_valid=0 WHERE memory_id=? AND memory_id IN "
                "(SELECT memory_id FROM history_memory_sources WHERE memory_id=? AND (workspace_id!=? OR connection_id IS NOT NULL))",
                ((memory_id, memory_id, self.workspace_id) for memory_id in memory_ids),
            )

    def submit_extraction(
        self, source: MemorySource, *, expected_revision: int, input_id: str, policy_id: str,
        candidates: tuple[DerivedMemory, ...],
    ) -> MemoryExtractionReceipt:
        self._require_workspace(source.workspace_id)
        if len(candidates) > VIEW_LIMIT or len({entry.key for entry in candidates}) != len(candidates):
            raise ValueError("提取结果超出条数预算或包含重复记忆身份")
        source_id = source.identity
        entries = []
        for candidate in candidates:
            if not candidate.key or len(candidate.key.encode()) > 256 or not 1 <= len(candidate.evidence) <= 64:
                raise ValueError("派生记忆必须携带稳定键和有界原文证据")
            entries.append((
                sha256_jcs((source_id, candidate.key)), source_id,
                _memory_text(candidate.text),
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
                "INSERT INTO memory_entries(memory_id,source_id,derived_text,evidence_json) "
                "VALUES(?,?,?,?) ON CONFLICT(memory_id) DO UPDATE SET version=version+1,"
                "derived_text=excluded.derived_text,evidence_json=excluded.evidence_json,"
                "source_valid=1 WHERE source_valid=0 OR derived_text!=excluded.derived_text OR evidence_json!=excluded.evidence_json",
                entries,
            )
        return MemoryExtractionReceipt(revision, input_id, policy_id)

    def begin_local_history_recheck(self, workspace_id: str, session_id: str, thread_id: str) -> bool:
        """原历史变更前，只为已登记的本机来源留下恢复标记。"""
        self._require_workspace(workspace_id)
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

    def local_history_recheck_pending(self, workspace_id: str, session_id: str, thread_id: str) -> bool:
        self._require_workspace(workspace_id)
        scope = (workspace_id, session_id, thread_id)
        with self._database.borrow() as database:
            return database.execute(
                "SELECT 1 FROM extraction_results WHERE workspace_id=? AND session_id=? AND thread_id=? "
                "AND history_recheck_pending=1 UNION ALL SELECT 1 FROM history_memory_sources "
                "WHERE workspace_id=? AND session_id=? AND thread_id=? AND history_recheck_pending=1 "
                "AND connection_id IS NULL LIMIT 1", (*scope, *scope),
            ).fetchone() is not None

    def pending_local_history_rechecks(self, workspace_id: str, *, limit: int) -> tuple[tuple[str, str], ...]:
        self._require_workspace(workspace_id)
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
        self._require_workspace(workspace_id)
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
        self._require_workspace(workspace_id)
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
                database.executemany(
                    "UPDATE memory_entries SET source_valid=0 WHERE memory_id=? AND memory_id IN "
                    f"(SELECT memory_id FROM history_memory_sources WHERE {task_source})",
                    ((memory_id, *scope) for memory_id in invalidated_publications),
                )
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
        self._require_workspace(workspace_id)
        with closing(self._database.connection()) as database:
            return tuple(tuple(row) for row in database.execute(
                "SELECT source.memory_id,source.boundary FROM history_memory_sources source "
                "JOIN memory_entries entry USING(memory_id) WHERE source.workspace_id=? AND source.session_id=? "
                "AND source.thread_id=? AND source.connection_id IS NULL AND source.history_recheck_pending=1 "
                "AND entry.source_valid=1", (workspace_id, session_id, thread_id),
            ))

    def create(self, text: str) -> PublishedMemory:
        with self._write() as database:
            return self._create(database, text)

    @staticmethod
    def _create(database: Connection, text: str) -> PublishedMemory:
        entry = PublishedMemory(create_uuid_hex(), _memory_text(text), 1)
        database.execute("INSERT INTO memory_entries(memory_id,edited_text) VALUES(?,?)", (entry.memory_id, entry.text))
        return entry

    def edit(self, memory_id: str, *, expected_version: int, text: str | None) -> PublishedMemory | None:
        with self._write() as database:
            version = self._edit(database, memory_id, expected_version, text)
            return PublishedMemory(memory_id, text.strip(), version) if text is not None else None

    @staticmethod
    def _edit(database: Connection, memory_id: str, expected_version: int, text: str | None) -> int:
        value = _memory_text(text) if text is not None else None
        result = database.execute(
            "UPDATE memory_entries SET edited_text=COALESCE(?,edited_text),withdrawn=?,version=version+1 "
            f"WHERE memory_id=? AND version=? AND withdrawn=0 AND {_ELIGIBLE}",
            (value, int(value is None), memory_id, expected_version),
        )
        if result.rowcount != 1:
            raise MemoryWriteConflict("记忆不存在、已失效或条目版本已变化，请重新读取并确认")
        return expected_version + 1

    def read(self, memory_id: str) -> PublishedMemory:
        with closing(self._database.connection()) as database:
            row = database.execute(
                "SELECT memory_id,COALESCE(edited_text,derived_text),version FROM memory_entries "
                f"WHERE memory_id=? AND withdrawn=0 AND {_ELIGIBLE}", (memory_id,),
            ).fetchone()
        if row is None:
            raise KeyError("当前受众可见的记忆不存在")
        return PublishedMemory(*row)

    def read_view(self) -> MemoryView:
        with closing(self._database.connection()) as database:
            return self._view(database)

    def personal_import_entries(self, memory_id: str | None = None) -> tuple[tuple[str, str | None, int], ...]:
        """只交付独立手工项。跨库派生项没有本地 source_id，更正后仍保留 derived_text。"""
        if self._scope != "home":
            raise ValueError("只能从个人库导入用户记忆")
        with closing(self._database.connection()) as database:
            return tuple(database.execute(
                "SELECT memory_id, CASE WHEN source_id IS NULL AND derived_text IS NULL "
                "THEN edited_text END, version FROM memory_entries "
                f"WHERE withdrawn=0 AND {_ELIGIBLE}" + (" AND memory_id=?" if memory_id is not None else " ORDER BY memory_id"),
                (memory_id,) if memory_id is not None else (),
            ))

    @staticmethod
    def _view(database: Connection) -> MemoryView:
        entries = []
        size = 0
        for row in database.execute(
            "SELECT memory_id,COALESCE(edited_text,derived_text),version FROM memory_entries "
            f"WHERE withdrawn=0 AND {_ELIGIBLE} ORDER BY memory_id LIMIT ?", (VIEW_LIMIT,),
        ):
            entry = PublishedMemory(*row)
            size += len(entry.text.encode()) + len(entry.memory_id.encode())
            if size > VIEW_BYTES:
                break
            entries.append(entry)
        return MemoryView.from_entries(tuple(entries))
