from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import sqlite3
from collections.abc import Callable, Iterator
from collections.abc import Set as AbstractSet
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from threading import RLock
from time import monotonic, time_ns
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.exceptions import NotFoundError
from app.core.failures import report_failure
from app.core.filesystem import native_io_path
from app.core.path_utils import get_session_path_resolver
from app.core.session_catalog_resolver import SessionCatalogPathResolver
from app.core.sqlite_state import SQLiteStateDatabase, load_sql, sqlite_file_uri
from app.schemas.internal_v2.llm_request_log import (
    LLMRequestLogLimit,
    LLMRequestLogLocationDTO,
    LLMRequestLogMatchDTO,
    LLMRequestLogRecordDTO,
    LLMRequestLogReferenceDTO,
    LLMRequestLogSummaryDTO,
    LLMRequestLogSummaryPageDTO,
)
from app.services.infrastructure.llm_request_logs.migrations.v0_json_to_v1_sqlite import (
    FLAT_BACKUP,
    FLAT_INDEX,
    LEGACY_FILE,
    MAX_DEV_FILES,
    import_dev_batch,
)
from app.services.infrastructure.llm_request_logs.pending import (
    LogCandidate,
    PendingLogs,
)
from app.services.mapping.tool_diagnostics import log_tool_diagnostics

MAX_LOG_RECORD_BYTES = 1024 * 1024
MAX_SEARCH_BYTES = 8 * 1024 * 1024
MAX_SEARCH_RECORDS = 128
logger = logging.getLogger(__name__)
_RETIRE_BATCH = 16
_INDEX_FILE = "index.sqlite"
_PREPARING_INDEX = ".index-preparing.sqlite"
_PREPARING_FILES = {_PREPARING_INDEX, _PREPARING_INDEX + "-wal", _PREPARING_INDEX + "-shm"}
_LOCKS = tuple(RLock() for _ in range(64))
_MIGRATIONS: Annotated[
    tuple[str, ...], "backyard.version:llm_request_logs.sqlite",
    "backyard.contract-files:llm_request_logs/migrations/*.sql",
] = ("llm_request_logs/migrations/001_request_logs.sql",)


class LLMRequestLogError(ValueError):
    """原日志 owner 的续点／引用拒绝；不依赖提示文字判断原因。"""

    def __init__(self, code: Literal["invalid_request_log_cursor", "stale_request_log_cursor", "stale_request_log_reference"],
                 reason: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.reason = reason

    def detail(self) -> dict[str, str]:
        return {"owner": "llm_request_log", "code": self.code, "reason": self.reason, "message": str(self)}

    @property
    def cursor_rejected(self) -> bool:
        return self.code != "stale_request_log_reference"


class LLMRequestLogSearchPosition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    directory_revision: str
    sequence: int = Field(ge=1, le=2**63 - 1)
    offset: int = Field(default=0, ge=0)
    content_version: str | None = None


@dataclass
class LLMRequestLogSearchBudget:
    check: Callable[[], None]
    deadline: float = field(default_factory=lambda: monotonic() + 1.0)
    scanned_records: int = 0
    scanned_bytes: int = 0

    def limited_reason(self) -> LLMRequestLogLimit | None:
        self.check()
        if monotonic() >= self.deadline:
            return "deadline"
        if self.scanned_records >= MAX_SEARCH_RECORDS:
            return "scan_limit"
        return None


@dataclass
class LLMRequestLogSearchPage:
    items: list[LLMRequestLogMatchDTO]
    position: LLMRequestLogSearchPosition | None = None
    complete: bool = True
    limited_reason: LLMRequestLogLimit | None = None


class LLMRequestLogUnavailable(RuntimeError):
    """原始诊断数据暂不能发布，不能将它视作空目录。"""

    def detail(self) -> dict[str, str]:
        return {"owner": "llm_request_log", "code": "request_log_unavailable", "message": str(self)}


class _LegacyIndexPreparing(LLMRequestLogUnavailable):
    pass


class _UnverifiedLogSource(LLMRequestLogUnavailable):
    pass

class _SummaryCursor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    gateway_id: str
    workspace_id: str
    session_id: str
    generation: str
    upper: int = Field(ge=1, le=2**63 - 1)
    before: int = Field(ge=1, le=2**63 - 1)


class LLMRequestLogReader:
    """Session 请求日志正文发布、组内留存和诊断读取的唯一 owner。"""

    def __init__(
        self,
        sessions_dir: Path,
        *,
        path_resolver: SessionCatalogPathResolver | None = None,
        limits: Callable[[str | None], tuple[int, int]] | None = None,
    ) -> None:
        self._path_resolver = path_resolver or get_session_path_resolver(sessions_dir)
        self._limits = limits
        self.pending = PendingLogs(self._publish)

    def limits(self, purpose: str) -> tuple[int, int]:
        if self._limits is None:
            raise RuntimeError("请求日志写入未装配所属 Workspace 的活动额度")
        return self._limits(purpose)

    def _publish(self, item: LogCandidate) -> None:
        records, size = self.limits(item.purpose)
        if not records or item.encode is None:
            if not records:
                self._settle_disabled(*item.group)
            return
        body = item.encode(min(size, MAX_LOG_RECORD_BYTES))
        self.append(*item.group, item.job_id, body, logged_at=item.logged_at,
                    model_call_ids=item.model_call_ids, message_ids=item.message_ids)

    def _directory(self, session_id: str) -> Path:
        return self._path_resolver.resolve_session_node_for_runtime(session_id) / "logs" / "llm_requests"

    def _index_exists(self, directory: Path, session_id: str) -> bool:
        if native_io_path(directory / _INDEX_FILE).is_file():
            return True
        with _LOCKS[hash(directory) % len(_LOCKS)]:
            if native_io_path(directory / _INDEX_FILE).is_file():
                return True
            return self._prepare_index(directory, session_id)

    def _prepare_index(self, directory: Path, session_id: str) -> bool:
        candidates = []
        flat = {FLAT_INDEX, FLAT_BACKUP}
        try:
            for path in native_io_path(directory).iterdir():
                if path.name in _PREPARING_FILES:
                    continue
                if path.is_symlink() or not path.is_file():
                    raise ValueError("旧诊断目录含非普通文件")
                if path.name in flat:
                    continue
                if len(candidates) == MAX_DEV_FILES or not LEGACY_FILE.fullmatch(path.name):
                    raise ValueError("旧诊断目录不符合固定 dev 来源的文件合同")
                candidates.append(path)
        except FileNotFoundError:
            return False
        except ValueError as error:
            raise _UnverifiedLogSource(
                "Session 请求日志目录无法识别旧版来源，原件已保留"
            ) from error
        if not candidates and not any(native_io_path(directory / name).exists() for name in flat):
            return False
        try:
            with self._prepare_database(directory) as db:
                completed = import_dev_batch(
                    db, directory=native_io_path(directory), session_id=session_id,
                    files=sorted(candidates), read=self._read_bytes, decode=self._decode_log,
                    record_limit=MAX_LOG_RECORD_BYTES,
                )
        except (TypeError, ValueError) as error:
            raise _UnverifiedLogSource(f"旧版请求日志无法核验，原件已保留: {error}") from error
        if not completed:
            raise _LegacyIndexPreparing("旧版请求日志索引正在准备，请刷新重试")
        original = native_io_path(directory / FLAT_INDEX)
        if original.exists():
            original.rename(native_io_path(directory / FLAT_BACKUP))
        self._publish_prepared_index(directory)
        return True

    @contextmanager
    def _prepare_database(self, directory: Path) -> Iterator[sqlite3.Connection]:
        migrations = tuple(load_sql(__package__, resource) for resource in _MIGRATIONS)
        with (SQLiteStateDatabase(path=directory / _PREPARING_INDEX, schema_version=len(migrations),
                                  migrations=migrations, allow_shared_processes=True) as database,
              closing(database.connection()) as connection):
            connection.isolation_level = "IMMEDIATE"
            yield connection

    @staticmethod
    def _publish_prepared_index(directory: Path) -> None:
        if any(native_io_path(directory / name).exists() for name in _PREPARING_FILES - {_PREPARING_INDEX}):
            raise LLMRequestLogUnavailable("请求日志索引仍有未结算的初始化文件，稍后重试")
        native_io_path(directory / _PREPARING_INDEX).replace(native_io_path(directory / _INDEX_FILE))

    @contextmanager
    def _read_index(self, directory: Path, session_id: str) -> Iterator[sqlite3.Connection | None]:
        if not self._index_exists(directory, session_id):
            yield None
            return
        with closing(sqlite3.connect(sqlite_file_uri(directory / _INDEX_FILE) + "?mode=ro", uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("BEGIN")
            self._metadata(connection)
            yield connection

    @staticmethod
    def _metadata(connection: sqlite3.Connection) -> sqlite3.Row:
        version = connection.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
        row = connection.execute("SELECT * FROM metadata WHERE singleton=1").fetchone()
        if version != len(_MIGRATIONS) or row is None:
            raise LLMRequestLogUnavailable("Session 请求日志索引版本不受支持或缺少元数据，原文件保留")
        return row

    @contextmanager
    def _write_index(self, directory: Path, session_id: str, *, create: bool) -> Iterator[sqlite3.Connection | None]:
        migrations = tuple(load_sql(__package__, resource) for resource in _MIGRATIONS)
        if not self._index_exists(directory, session_id):
            if not create:
                yield None
                return
            # 首次初始化先写私有数据库。只有 SQLite 已提交结构并关闭 WAL 才发布；
            # 中断后可以继续初始化，名称未知的旧正文仍由 _index_exists 拒绝。
            with self._prepare_database(directory):
                pass
            self._publish_prepared_index(directory)
        with SQLiteStateDatabase(
            path=directory / _INDEX_FILE, schema_version=len(migrations),
            migrations=migrations, require_current=True, allow_shared_processes=True,
        ) as database, closing(database.connection()) as connection:
            connection.isolation_level = "IMMEDIATE"
            self._metadata(connection)
            yield connection

    def _settle_disabled(self, session_id: str, thread_id: str, purpose: str) -> None:
        directory = self._directory(session_id)
        with _LOCKS[hash(directory) % len(_LOCKS)], self._write_index(directory, session_id, create=False) as db:
            if db is not None and (limits := self.limits(purpose))[0] == 0:
                self._rotate(db, directory, (thread_id, purpose), limits)

    def _rotate(self, db: sqlite3.Connection, directory: Path, key: tuple[str, str], maximum: tuple[int, int]) -> bool:
        with db:
            existing = db.execute(
                "UPDATE log_groups SET pending_records=?, pending_bytes=? WHERE thread_id=? AND purpose=?",
                (*maximum, *key),
            ).rowcount
        return existing > 0 and self._settle_group(db, directory, key, maximum)

    def append(
        self,
        session_id: str,
        thread_id: str,
        purpose: str,
        job_id: str,
        body: bytes | None,
        *,
        logged_at: int,
        model_call_ids: AbstractSet[str],
        message_ids: AbstractSet[str],
    ) -> bool:
        """结算一次诊断写入。返回是否仍有本次触发的物理清理。"""
        directory = self._directory(session_id)
        key = thread_id, purpose
        with _LOCKS[hash(directory) % len(_LOCKS)], self._write_index(directory, session_id, create=True) as db:
            assert db is not None
            maximum = self.limits(purpose)
            if maximum[0] == 0:
                return self._rotate(db, directory, key, maximum)
            pending_stage = db.execute(
                "SELECT 1 FROM records WHERE thread_id=? AND purpose=? AND state='staging'", key,
            ).fetchone()
            oversized = body is None or len(body) > min(maximum[1], MAX_LOG_RECORD_BYTES)
            if pending_stage is not None or oversized:
                pending = self._rotate(db, directory, key, maximum)
                if oversized:
                    raise LLMRequestLogUnavailable("请求日志超过该用途的字节额度或单条读取上限，已跳过")
                if pending:
                    raise LLMRequestLogUnavailable("该用途仍有未结算的日志清理，未写入新的诊断记录")
            with db:
                ns = max(time_ns(), int(self._metadata(db)["last_file_ns"]) + 1)
                name = f"{ns}.json"
                db.execute("UPDATE metadata SET last_file_ns=? WHERE singleton=1", (ns,))
                db.execute(
                    """INSERT INTO log_groups(thread_id, purpose, pending_records, pending_bytes) VALUES (?, ?, ?, ?)
                       ON CONFLICT(thread_id, purpose) DO UPDATE SET
                       pending_records=excluded.pending_records, pending_bytes=excluded.pending_bytes""",
                    (*key, *maximum),
                )
                sequence = db.execute(
                    """INSERT INTO records(file_name, recorded_at, logged_at, size_bytes, content_version,
                       thread_id, purpose, job_id, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'staging')""",
                    (name, ns // 1_000_000, logged_at, len(body), hashlib.sha256(body).hexdigest(), thread_id, purpose, job_id),
                ).lastrowid
                db.executemany(
                    "INSERT INTO locations(sequence, thread_id, kind, identity) VALUES (?, ?, ?, ?)",
                    ((sequence, thread_id, kind, identity)
                     for kind, ids in (("model_call", model_call_ids), ("message", message_ids))
                     for identity in ids),
                )
            # SQLite 的 staging 行已登记该文件，读入口仅承认可见行。
            # 崩溃留下的部分文件由同一行定位和核验，不需要枚举临时文件。
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            if os.name == "nt":
                flags |= os.O_BINARY
            fd = os.open(native_io_path(directory / name), flags, 0o600)
            with os.fdopen(fd, "wb") as file:
                file.write(body)
            # 文件写入时允许配置热更新，发布前按当前额度结算。
            current = self.limits(purpose)
            if current != maximum:
                with db:
                    db.execute("UPDATE log_groups SET pending_records=?, pending_bytes=? WHERE thread_id=? AND purpose=?",
                               (*current, *key))
            pending = self._settle_group(db, directory, key, current, written_sequence=sequence)
            if len(body) > current[1]:
                raise LLMRequestLogUnavailable("写入期间请求日志字节额度已降低，未发布")
            if pending:
                logger.info("请求日志等待分批清理: session=%s thread=%s purpose=%s", session_id, thread_id, purpose)
            return pending

    def recover_session(self, session_id: str) -> None:
        directory = self._directory(session_id)
        if not native_io_path(directory / _INDEX_FILE).is_file():
            # 首次诊断访问才触发旧目录接入，维护任务只接续已开始的准备。
            if not native_io_path(directory / _PREPARING_INDEX).is_file():
                return
            try:
                if not self._index_exists(directory, session_id):
                    return
            except _LegacyIndexPreparing:
                return
        lock = _LOCKS[hash(directory) % len(_LOCKS)]
        with lock, self._read_index(directory, session_id) as db:
            assert db is not None
            pending = db.execute(
                """SELECT thread_id, purpose FROM log_groups
                   WHERE pending_records IS NOT NULL ORDER BY recovery_order, thread_id, purpose LIMIT ?""",
                (_RETIRE_BATCH,),
            ).fetchall()
        for group in pending:
            key = group["thread_id"], group["purpose"]
            try:
                with lock, self._write_index(directory, session_id, create=False) as db:
                    if db is None:
                        return
                    current = db.execute(
                        "SELECT pending_records, pending_bytes FROM log_groups WHERE thread_id=? AND purpose=?", key,
                    ).fetchone()
                    if current is not None and current["pending_records"] is not None:
                        # 先移到待清理队尾。某组文件长期被占用时，后面的组仍能结算。
                        with db:
                            db.execute(
                                """UPDATE log_groups SET recovery_order=(
                                       SELECT MAX(recovery_order)+1 FROM log_groups WHERE pending_records IS NOT NULL
                                   ) WHERE thread_id=? AND purpose=?""", key,
                            )
                        self._settle_group(db, directory, key, tuple(current))
            except (OSError, sqlite3.Error, LLMRequestLogUnavailable) as error:
                report_failure(error, detail=f"请求日志轮转恢复失败: session={session_id} thread={key[0]} purpose={key[1]}",
                               diagnostic_logger=logger)

    @staticmethod
    def _unlink_retired(db: sqlite3.Connection, directory: Path, key: tuple[str, str]) -> int:
        """只清理已提交退役的文件。由调用方提交索引删除，回滚后按原记录重入。"""
        rows = db.execute(
            """SELECT sequence, file_name FROM records
               WHERE thread_id=? AND purpose=? AND state='retired'
               ORDER BY sequence LIMIT ?""", (*key, _RETIRE_BATCH),
        ).fetchall()
        for row in rows:
            native_io_path(directory / row["file_name"]).unlink(missing_ok=True)
        if rows:
            db.executemany("DELETE FROM records WHERE sequence=?", ((row["sequence"],) for row in rows))
        return len(rows)

    @staticmethod
    def _retire(db: sqlite3.Connection, rows: list[tuple[int]]) -> None:
        if rows:
            with db:
                db.executemany("UPDATE records SET state='retired' WHERE sequence=?", rows)
                db.executemany("DELETE FROM locations WHERE sequence=?", rows)
                db.execute("UPDATE metadata SET revision=revision+1 WHERE singleton=1")

    def _settle_group(
        self, db: sqlite3.Connection, directory: Path, key: tuple[str, str], maximum: tuple[int, int],
        *, written_sequence: int | None = None,
    ) -> bool:
        with db:
            if self._unlink_retired(db, directory, key) == _RETIRE_BATCH:
                return True
        stage = db.execute(
            """SELECT sequence, file_name, size_bytes, content_version FROM records
               WHERE thread_id=? AND purpose=? AND state='staging'""", key,
        ).fetchone()
        if stage is not None:
            valid = maximum[0] > 0 and stage["size_bytes"] <= min(maximum[1], MAX_LOG_RECORD_BYTES)
            if valid and stage["sequence"] != written_sequence:
                try:
                    raw = self._read_bytes(directory / stage["file_name"], MAX_LOG_RECORD_BYTES)
                    valid = len(raw) == stage["size_bytes"] and hashlib.sha256(raw).hexdigest() == stage["content_version"]
                except (FileNotFoundError, LLMRequestLogError):
                    valid = False
                if not valid:
                    logger.warning("请求日志未完成写入，已丢弃诊断候选: %s", directory / stage["file_name"])
            if not valid:
                self._retire(db, [(stage["sequence"],)])
                with db:
                    self._unlink_retired(db, directory, key)
                stage = None
        count, total = db.execute(
            "SELECT kept_records, kept_bytes FROM log_groups WHERE thread_id=? AND purpose=?", key,
        ).fetchone()
        if stage is not None:
            count += 1
            total += stage["size_bytes"]
        retired: list[tuple[int]] = []
        if count > maximum[0] or total > maximum[1]:
            for row in db.execute(
                """SELECT sequence, size_bytes FROM records
                   WHERE thread_id=? AND purpose=? AND state='visible'
                   ORDER BY sequence LIMIT ?""", (*key, _RETIRE_BATCH),
            ):
                retired.append((row["sequence"],))
                count -= 1
                total -= row["size_bytes"]
                if count <= maximum[0] and total <= maximum[1]:
                    break
            self._retire(db, retired)
        with db:
            # 物理删除成功后，旧记录清除与新记录发布共用一次提交。
            if retired:
                self._unlink_retired(db, directory, key)
            if count > maximum[0] or total > maximum[1]:
                return True
            db.execute(
                """UPDATE log_groups SET pending_records=NULL, pending_bytes=NULL, recovery_order=0
                   WHERE thread_id=? AND purpose=?""", key,
            )
            if stage is not None:
                db.execute("UPDATE metadata SET revision=revision+1 WHERE singleton=1")
                db.execute(
                    """UPDATE records SET state='visible',
                       published_revision=(SELECT revision FROM metadata WHERE singleton=1) WHERE sequence=?""",
                    (stage["sequence"],),
                )
        return False

    def delete_thread(self, session_id: str, thread_id: str) -> None:
        self.pending.discard_for_delete(session_id, thread_id)
        directory = self._directory(session_id)
        while not native_io_path(directory / _INDEX_FILE).is_file():
            try:
                if not self._index_exists(directory, session_id):
                    return
            except _LegacyIndexPreparing:
                continue
            except _UnverifiedLogSource:
                # 未确认的旧目录保留到 Session 删除。
                return
        lock = _LOCKS[hash(directory) % len(_LOCKS)]
        while True:
            with lock, self._write_index(directory, session_id, create=False) as db:
                if db is None:
                    return
                group = db.execute(
                    "SELECT purpose FROM records WHERE thread_id=? LIMIT 1", (thread_id,),
                ).fetchone()
                if group is None:
                    with db:
                        db.execute("DELETE FROM log_groups WHERE thread_id=?", (thread_id,))
                    return
                key = thread_id, group["purpose"]
                rows = db.execute(
                    """SELECT sequence FROM records WHERE thread_id=? AND purpose=? AND state!='retired'
                       ORDER BY sequence LIMIT ?""", (*key, _RETIRE_BATCH),
                )
                self._retire(db, [(row["sequence"],) for row in rows])
                with db:
                    self._unlink_retired(db, directory, key)

    def list_session_log_summaries(
        self, session_id: str, *, gateway_id: str, workspace_id: str,
        cursor: str | None = None, limit: int = 128,
    ) -> LLMRequestLogSummaryPageDTO:
        if cursor is not None:
            try:
                state = _SummaryCursor.model_validate_json(base64.b64decode(
                    cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True,
                ))
            except (ValueError, ValidationError) as error:
                raise LLMRequestLogError("invalid_request_log_cursor", "malformed", "请求日志摘要续点无效") from error
            if (state.gateway_id, state.workspace_id, state.session_id) != (gateway_id, workspace_id, session_id):
                raise LLMRequestLogError("invalid_request_log_cursor", "owner_mismatch", "摘要续点不属于当前 Session")
        else:
            state = None
        with self._read_index(self._directory(session_id), session_id) as db:
            if db is None:
                if state is not None:
                    raise LLMRequestLogError("stale_request_log_cursor", "directory_deleted", "日志索引已删除")
                return LLMRequestLogSummaryPageDTO(items=[])
            metadata = self._metadata(db)
            generation = metadata["generation"]
            if state is not None and state.generation != generation:
                raise LLMRequestLogError("stale_request_log_cursor", "directory_changed", "日志索引已替换，请刷新列表")
            if state is not None and state.upper > metadata["revision"]:
                raise LLMRequestLogError("invalid_request_log_cursor", "position_out_of_bounds", "摘要续点位置越界")
            if state is None:
                # 已保留的 staging 记录后来发布时也必须排除，因此首屏以发布序号而非文件序号取界。
                upper = int(metadata["revision"])
                before = 2**63 - 1
            else:
                upper, before = state.upper, state.before
            # 先按记录时间有界取行，再过滤首屏后发布的候选。续点沿已检查的行推进。
            rows = db.execute(
                """SELECT sequence, published_revision, file_name, recorded_at, size_bytes FROM records
                   WHERE state='visible' AND sequence<? ORDER BY sequence DESC LIMIT ?""",
                (before, limit + 1),
            ).fetchall()
        next_cursor = None
        if len(rows) > limit:
            payload = _SummaryCursor(
                gateway_id=gateway_id, workspace_id=workspace_id, session_id=session_id,
                generation=generation, upper=upper, before=rows[limit - 1]["sequence"],
            )
            next_cursor = base64.urlsafe_b64encode(payload.model_dump_json().encode()).decode().rstrip("=")
        return LLMRequestLogSummaryPageDTO(items=[
            LLMRequestLogSummaryDTO(session_id=session_id, file_name=row["file_name"],
                                    recorded_at=row["recorded_at"], size_bytes=row["size_bytes"])
            for row in rows[:limit] if row["published_revision"] <= upper
        ], next_cursor=next_cursor)

    def _visible_record(self, directory: Path, session_id: str, file_name: str) -> sqlite3.Row | None:
        with self._read_index(directory, session_id) as db:
            return None if db is None else db.execute(
                "SELECT * FROM records WHERE file_name=? AND state='visible'", (file_name,),
            ).fetchone()

    def read_session_log(self, session_id: str, file_name: str) -> LLMRequestLogRecordDTO:
        directory = self._directory(session_id)
        path = directory / file_name
        with _LOCKS[hash(directory) % len(_LOCKS)]:
            row = self._visible_record(directory, session_id, file_name)
            if row is None:
                raise NotFoundError(f"LLM 请求日志不存在或已被裁剪: {file_name}")
            try:
                raw = self._read_bytes(path, MAX_LOG_RECORD_BYTES)
            except FileNotFoundError as error:
                raise NotFoundError(f"LLM 请求日志文件已不存在: {file_name}") from error
            if hashlib.sha256(raw).hexdigest() != row["content_version"]:
                raise LLMRequestLogError("stale_request_log_reference", "record_changed", "请求日志正文已变化")
        return self._decode_log(raw, path, session_id, diagnostics=True)

    def find_item_request(
        self, session_id: str, *, model_call_id: str | None, message_id: str | None,
        job_id: str | None, thread_id: str | None = None,
    ) -> LLMRequestLogMatchDTO:
        if thread_id is None or not (model_call_id or message_id):
            raise NotFoundError("此 Item 没有可核验的 Thread 与请求来源")
        directory = self._directory(session_id)
        with self._read_index(directory, session_id) as db:
            for kind, identity in (("model_call", model_call_id), ("message", message_id)):
                if db is None or identity is None:
                    continue
                row = db.execute(
                    """SELECT records.* FROM locations JOIN records USING (sequence)
                       WHERE locations.thread_id=? AND kind=? AND identity=? AND state='visible'
                       AND (? IS NULL OR job_id=?) ORDER BY sequence DESC LIMIT 1""",
                    (thread_id, kind, identity, job_id, job_id),
                ).fetchone()
                if row is not None and native_io_path(directory / row["file_name"]).is_file():
                    return LLMRequestLogMatchDTO(
                        reference=LLMRequestLogReferenceDTO(
                            session_id=session_id, file_name=row["file_name"], content_version=row["content_version"],
                            start_codepoint=0, end_codepoint=1,
                        ),
                        timestamp=row["logged_at"], preview="", preview_start_codepoint=0,
                    )
        raise NotFoundError("所属请求日志未保留或缺少精确来源身份")

    def search_session_logs(
        self, session_id: str, query: str, *, limit: int,
        position: LLMRequestLogSearchPosition | None, budget: LLMRequestLogSearchBudget,
    ) -> LLMRequestLogSearchPage:
        directory = self._directory(session_id)
        with self._read_index(directory, session_id) as db:
            if db is None:
                if position is not None:
                    raise LLMRequestLogError("stale_request_log_cursor", "directory_deleted", "请求日志目录已删除，请重新查询")
                return LLMRequestLogSearchPage([])
            meta = self._metadata(db)
            revision = f"{meta['generation']}:{meta['revision']}"
            if position is not None and position.directory_revision != revision:
                raise LLMRequestLogError("stale_request_log_cursor", "directory_changed", "请求日志已更新或裁剪，请重新查询")
            rows = db.execute(
                """SELECT sequence, file_name, size_bytes, content_version FROM records
                   WHERE state='visible' AND sequence>=? ORDER BY sequence LIMIT ?""",
                (position.sequence if position else 1, MAX_SEARCH_RECORDS - budget.scanned_records + 1),
            ).fetchall()
        page = self._scan_records(directory, session_id, revision, query, rows, limit, position, budget)
        with self._read_index(directory, session_id) as db:
            latest = self._metadata(db) if db is not None else None
            if latest is None or f"{latest['generation']}:{latest['revision']}" != revision:
                raise LLMRequestLogError("stale_request_log_cursor", "directory_changed", "请求日志在查询期间已变化")
        return page

    def _scan_records(
        self, directory: Path, session_id: str, revision: str, query: str, rows: list[sqlite3.Row], limit: int,
        position: LLMRequestLogSearchPosition | None, budget: LLMRequestLogSearchBudget,
    ) -> LLMRequestLogSearchPage:
        if position is not None and (not rows or rows[0]["sequence"] != position.sequence):
            raise LLMRequestLogError("invalid_request_log_cursor", "position_out_of_bounds", "请求日志 cursor 记录位置越界")
        items: list[LLMRequestLogMatchDTO] = []
        for index, row in enumerate(rows):
            offset = position.offset if position is not None and index == 0 else 0
            next_position = LLMRequestLogSearchPosition(
                directory_revision=revision, sequence=row["sequence"], offset=offset,
                content_version=position.content_version if position and offset else None,
            )
            reason = budget.limited_reason()
            if reason or len(items) >= limit:
                return LLMRequestLogSearchPage(items, next_position, False, reason or "result_limit")
            if row["size_bytes"] > MAX_LOG_RECORD_BYTES:
                return LLMRequestLogSearchPage(items, complete=False, limited_reason="item_size_limit")
            if row["size_bytes"] > MAX_SEARCH_BYTES - budget.scanned_bytes:
                return LLMRequestLogSearchPage(items, next_position, False, "byte_limit")
            name = row["file_name"]
            with _LOCKS[hash(directory) % len(_LOCKS)]:
                # 只锁定本次正文读取，返回前统一复核索引版本。
                try:
                    raw = self._read_bytes(directory / name, min(MAX_LOG_RECORD_BYTES, MAX_SEARCH_BYTES - budget.scanned_bytes))
                except FileNotFoundError as error:
                    raise LLMRequestLogError("stale_request_log_cursor", "record_deleted", "请求日志在查询期间被删除") from error
            budget.scanned_bytes += len(raw)
            budget.scanned_records += 1
            version = hashlib.sha256(raw).hexdigest()
            if version != row["content_version"] or (offset and next_position.content_version != version):
                raise LLMRequestLogError("stale_request_log_cursor", "record_changed", "请求日志正文已变化")
            record = self._decode_log(raw, directory / name, session_id)
            text = self._search_text(record)
            if offset > len(text):
                raise LLMRequestLogError("invalid_request_log_cursor", "position_out_of_bounds", "请求日志 cursor 正文位置越界")
            while (start := text.find(query, offset)) >= 0:
                end = start + len(query)
                preview_start = max(0, start - 80)
                items.append(LLMRequestLogMatchDTO(
                    reference=LLMRequestLogReferenceDTO(session_id=session_id, file_name=name, content_version=version,
                                                       start_codepoint=start, end_codepoint=end),
                    timestamp=record.timestamp, preview=text[preview_start:min(len(text), end + 80)],
                    preview_start_codepoint=preview_start,
                ))
                offset = end
                reason = budget.limited_reason()
                if len(items) >= limit or reason:
                    if text.find(query, offset) >= 0:
                        next_position = next_position.model_copy(update={"offset": offset, "content_version": version})
                    elif index + 1 < len(rows):
                        next_position = LLMRequestLogSearchPosition(directory_revision=revision,
                                                                    sequence=rows[index + 1]["sequence"])
                    else:
                        return LLMRequestLogSearchPage(items)
                    return LLMRequestLogSearchPage(items, next_position, False, "result_limit" if len(items) >= limit else reason)
        return LLMRequestLogSearchPage(items)

    def locate(self, reference: LLMRequestLogReferenceDTO) -> LLMRequestLogLocationDTO:
        directory = self._directory(reference.session_id)
        path = directory / reference.file_name
        with _LOCKS[hash(directory) % len(_LOCKS)]:
            try:
                if self._visible_record(directory, reference.session_id, reference.file_name) is None:
                    raise FileNotFoundError(reference.file_name)
                raw = self._read_bytes(path, MAX_LOG_RECORD_BYTES)
            except FileNotFoundError as error:
                raise LLMRequestLogError("stale_request_log_reference", "record_deleted", "命中的请求日志已删除或被留存策略裁剪") from error
        if hashlib.sha256(raw).hexdigest() != reference.content_version:
            raise LLMRequestLogError("stale_request_log_reference", "record_changed", "命中的请求日志已变化")
        record = self._decode_log(raw, path, reference.session_id, diagnostics=True)
        text = self._search_text(record)
        if reference.end_codepoint > len(text):
            raise LLMRequestLogError("stale_request_log_reference", "position_out_of_bounds", "请求日志命中位置已失效")
        return LLMRequestLogLocationDTO(reference=reference, record=record, text=text)

    @staticmethod
    def _search_text(record: LLMRequestLogRecordDTO) -> str:
        return json.dumps({"request": record.request, "response": record.response, "upstream": record.upstream},
                          ensure_ascii=False, indent=2)

    @staticmethod
    def _read_bytes(path: Path, max_bytes: int) -> bytes:
        with native_io_path(path).open("rb") as handle:
            raw = handle.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise LLMRequestLogError("stale_request_log_reference", "record_size_limit", "LLM 请求日志超出本次读取字节上限，无法核验原版本")
        return raw

    def _decode_log(self, raw_bytes: bytes, log_file: Path, session_id: str, *, diagnostics: bool = False) -> LLMRequestLogRecordDTO:
        raw = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(raw, dict):
            raise TypeError(f"LLM 请求日志不是 JSON object: {log_file}")
        timestamp = raw.get("timestamp")
        if not isinstance(timestamp, int) or isinstance(timestamp, bool):
            raise TypeError(f"LLM 请求日志 timestamp 必须是 epoch 毫秒整数: {log_file}")
        request = self._record_field(raw, "request", log_file)
        response = self._record_field(raw, "response", log_file)
        upstream = raw.get("upstream")
        if upstream is None:
            upstream = {"attempts": []}
        if not isinstance(upstream, dict):
            raise TypeError(f"LLM 请求日志 upstream 必须是 object: {log_file}")
        raw_session_id = raw.get("session_id")
        if raw_session_id is not None and raw_session_id != session_id:
            raise ValueError(f"LLM 请求日志 Session 归属不一致: {log_file}")
        raw_job_id = raw.get("job_id")
        return LLMRequestLogRecordDTO(
            session_id=session_id, job_id=raw_job_id if isinstance(raw_job_id, str) else None,
            timestamp=timestamp, file_name=log_file.name, request=request, response=response, upstream=upstream,
            tool_diagnostics=log_tool_diagnostics(request, response) if diagnostics else None,
        )

    def _record_field(self, raw: dict[str, Any], field_name: str, log_file: Path) -> dict[str, Any]:
        value = raw.get(field_name)
        if not isinstance(value, dict):
            raise TypeError(f"LLM 请求日志缺少 {field_name} object: {log_file}")
        return value
