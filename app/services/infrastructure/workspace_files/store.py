"""文件 owner 的短 SQLite 事务：目录观察、不可变受理与发布证明。"""

from __future__ import annotations

import base64
import json
import logging
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import RLock
from typing import Annotated, Literal

import portalocker
from pydantic import ValidationError

from app.core.atomic_fs import native_io_path
from app.core.hashing import sha256_hex
from app.core.session_lifecycle_gate import OperationHolderGate
from app.core.sqlite_state import (
    backup_sqlite_for_upgrade,
    load_sql,
    sqlite_file_uri,
    validate_sqlite_path_budget,
)
from app.schemas.internal_v2.session_navigation.operations import (
    validate_operation_id,
)
from app.schemas.internal_v2.workspace_file_operations import (
    WorkspaceDirectoryKeyDTO,
    WorkspaceDirectoryRevisionDTO,
    WorkspaceFileListDTO,
    WorkspaceFileMutationIntentDTO,
    WorkspaceFileOperationReceiptDTO,
)
from app.schemas.internal_v2.workspace_file_transfers import AttachmentUploadReceipt
from app.services.infrastructure.file_transfers.up2k import (
    UPLOAD_LONG_REQUEST_SECONDS,
    upload_chunk_size,
)

logger = logging.getLogger(__name__)

WORKSPACE_FILES_SCHEMA_VERSION: Annotated[
    int, "boxteam.version:workspace.files.sqlite", "boxteam.contract-files:migrations/*.sql",
] = 5
_TRANSFER_ITEM_BYTES = 128 * 1024
_TRANSFER_PAGE_BYTES = 2 * 1024 * 1024
_TRANSFER_INDEXES = ("file_transfers_recent.sql", "file_transfers_actor_recent.sql")


def canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value: object) -> str:
    return sha256_hex(canonical_json(value).encode())


def encode_directory_cursor(directory_key: WorkspaceDirectoryKeyDTO, revision: int, key: tuple[bool, str, str]) -> str:
    raw = json.dumps({"directory_key": directory_key.model_dump(), "revision": revision, "after": key},
                     ensure_ascii=False, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")

def decode_directory_cursor(cursor: str) -> dict:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(padded.encode()).decode()
        value = json.loads(raw)
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("目录分页游标格式错误") from error
    if not isinstance(value, dict) or set(value) != {"directory_key", "revision", "after"}:
        raise ValueError("目录分页游标内容错误")
    key = value["after"]
    if not isinstance(value["revision"], int) or isinstance(value["revision"], bool) or value["revision"] < 1 or not isinstance(key, list) or len(key) != 3 or not isinstance(key[0], bool) or not all(isinstance(item, str) for item in key[1:]):
        raise ValueError("目录分页游标内容错误")
    try:
        WorkspaceDirectoryKeyDTO.model_validate(value["directory_key"])
    except ValidationError as error:
        logger.warning("目录分页游标校验失败: directory_key=%r", value["directory_key"], exc_info=True)
        raise ValueError("目录分页游标内容错误") from error
    value["after"] = tuple(key)
    return value


class WorkspaceFileOperationConflictError(RuntimeError):
    """已接受的原意图、目录版本或路径事实发生冲突。"""


class WorkspaceTransferPublicationDeniedError(WorkspaceFileOperationConflictError):
    """原目标已明确撤销传输主体的发布准入。"""


@dataclass(frozen=True)
class FileOperationRecord:
    operation_id: str
    actor: str
    payload: dict
    state: str
    token: int
    steps: list[dict]
    receipt: WorkspaceFileOperationReceiptDTO


@dataclass(frozen=True)
class AttachmentTransferRecord:
    operation_id: str
    actor: str
    payload: dict
    receipt: AttachmentUploadReceipt

    @property
    def state(self) -> str:
        return self.receipt.state


TransferRecord = FileOperationRecord | AttachmentTransferRecord


class WorkspaceFileStore:
    def __init__(self, workspace: Path, workspace_id: str) -> None:
        self.on_transfer_change: Callable[[str], None] | None = None
        self.on_operation_change: Callable[[tuple[str, str]], None] | None = None
        self.path = workspace / ".boxteam/navigation/workspace-files.sqlite"
        self.workspace_id = workspace_id
        self._lock = RLock()
        identity = f"workspace_id={workspace_id}, artifact=workspace_files, stage=initialize"
        with ExitStack() as construction:
            try:
                validate_sqlite_path_budget(self.path)
                native_io_path(self.path.parent).mkdir(parents=True, exist_ok=True)
                self._db = sqlite3.connect(sqlite_file_uri(self.path), uri=True, isolation_level=None, check_same_thread=False)
                construction.callback(self._db.close)
                self._db.row_factory = sqlite3.Row
                version = self._db.execute("PRAGMA user_version").fetchone()[0]
                fresh = version == 0 and not self._db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone()
                if version == 4:
                    self._upgrade_v4(workspace)
                elif not fresh and version != WORKSPACE_FILES_SCHEMA_VERSION:
                    raise RuntimeError(f"文件导航库 schema 不受支持，原库保留: {identity}, version={version}")
                self._db.execute("PRAGMA journal_mode=WAL")
                self._db.execute("PRAGMA synchronous=FULL")
                if fresh:
                    with self.transaction() as db:
                        db.execute(load_sql(__package__, "migrations/owner.sql"))
                        db.execute(load_sql(__package__, "migrations/owner_seed.sql"), (workspace_id,))
                        # 每个已访问目录只留固定宽度摘要与版本，不存逐文件身份或正文。
                        db.execute(load_sql(__package__, "migrations/directories.sql"))
                        db.execute(load_sql(__package__, "migrations/file_directory_uri.sql"))
                        db.execute(load_sql(__package__, "migrations/operations.sql"))
                        db.execute(load_sql(__package__, "migrations/file_operations_pending.sql"))
                        db.execute(load_sql(__package__, "migrations/file_operations_cleanup.sql"))
                        for asset in _TRANSFER_INDEXES:
                            db.execute(load_sql(__package__, f"migrations/{asset}"))
                        db.execute(f"PRAGMA user_version={WORKSPACE_FILES_SCHEMA_VERSION}")
                self._require_layout()
            except (OSError, sqlite3.Error, RuntimeError) as error:
                logger.exception("文件导航库初始化失败: %s path=%s", identity, self.path)
                if isinstance(error, RuntimeError):
                    raise
                detail = (f"文件导航库初始化失败: {identity}, error={type(error).__name__}, "
                          f"errno={getattr(error, 'errno', None)}, winerror={getattr(error, 'winerror', None)}")
                projected = (type(error)(error.errno, detail, None, getattr(error, "winerror", None))
                             if isinstance(error, OSError) else type(error)(detail))
                for name in ("sqlite_errorcode", "sqlite_errorname"):
                    if hasattr(error, name):
                        setattr(projected, name, getattr(error, name))
                raise projected from error
            construction.pop_all()

    # boxteam.migrations:workspace.files.sqlite:4:5
    def _upgrade_v4(self, workspace: Path) -> None:
        # TODO：0.0.43 工作区使用 v4；该来源退出受支持升级范围后移除此步骤。
        holder = OperationHolderGate(workspace / ".boxteam/sessions", namespace="workspace_files")
        path = holder.lock_for(self.workspace_id).path
        native_io_path(path.parent).mkdir(parents=True, exist_ok=True)
        native_io_path(path).touch(mode=0o600, exist_ok=True)
        try:
            with portalocker.Lock(native_io_path(path), mode="r+b", timeout=0), self.transaction() as db:
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version == WORKSPACE_FILES_SCHEMA_VERSION:
                    return
                if version != 4:
                    raise RuntimeError(f"文件导航库来源版本已改变，原库保留: workspace_id={self.workspace_id}, version={version}")
                self._require_layout("events")
                backup = backup_sqlite_for_upgrade(self.path, version)
                db.execute(load_sql(__package__, "migrations/v4_sqlite_to_v5_sqlite.sql"))
                for asset in _TRANSFER_INDEXES:
                    db.execute(load_sql(__package__, f"migrations/{asset}"))
                if tuple(row[0] for row in db.execute("PRAGMA integrity_check")) != ("ok",):
                    logger.error("文件导航库升级校验失败，原件备份: %s", backup)
                    raise RuntimeError(f"文件导航库升级校验失败: workspace_id={self.workspace_id}")
                db.execute(f"PRAGMA user_version={WORKSPACE_FILES_SCHEMA_VERSION}")
        except portalocker.AlreadyLocked as error:
            raise RuntimeError("文件导航库 v4 仍由旧运行实例持有，须先停止原实例再升级") from error

    def _require_layout(self, *additional_tables: str) -> None:
        tables = {row[0] for row in self._db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"owner", "directories", "operations", *additional_tables}.issubset(tables):
            raise RuntimeError(f"文件导航库缺少权威表，不重建: workspace_id={self.workspace_id}")
        rows = [row[0] for row in self._db.execute("SELECT workspace_id FROM owner")]
        if rows != [self.workspace_id]:
            logger.error("文件导航库原 owner 不一致: path=%s rows=%r", self.path, rows)
            raise RuntimeError(f"文件导航库 workspace owner 不一致: workspace_id={self.workspace_id}")

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.rollback()
                raise
            else:
                self._db.commit()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def observe(self, observations: list[tuple[WorkspaceDirectoryKeyDTO, str, str, bool]],
                *, db: sqlite3.Connection | None = None) -> list[WorkspaceDirectoryRevisionDTO]:
        if db is None:
            with self.transaction() as connection:
                return self.observe(observations, db=connection)
        results = []
        for key, uri, signature, present in observations:
            identity = canonical_json(key.model_dump())
            row = db.execute("SELECT * FROM directories WHERE key=?", (identity,)).fetchone()
            revision = 1 if row is None else int(row["revision"]) + int((row["signature"], bool(row["present"])) != (signature, present))
            if row is not None and row["uri"] != uri:
                raise WorkspaceFileOperationConflictError(f"目录 URI 发生变化: {key.path}")
            db.execute("INSERT INTO directories VALUES (?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET "
                       "revision=excluded.revision,signature=excluded.signature,present=excluded.present",
                       (identity, uri, revision, signature, present))
            results.append(WorkspaceDirectoryRevisionDTO(directory_key=key, directory_revision=revision, exists=present))
        return results

    def cleanup_pending(self) -> tuple[tuple[str, str], ...]:
        with self._lock:
            return tuple((str(row[0]), str(row[1])) for row in self._db.execute(
                "SELECT operation_id,actor FROM operations WHERE domain='directory' AND cleanup_done=0 "
                "AND state NOT IN ('receiving','paused','queued','running') ORDER BY queue_seq"))

    def complete_cleanup(self, record: FileOperationRecord) -> None:
        with self.transaction() as db:
            if db.execute("UPDATE operations SET cleanup_done=1 WHERE operation_id=? AND token=? AND state NOT IN ('receiving','paused','queued','running')",
                          (record.operation_id, record.token)).rowcount != 1:
                raise RuntimeError("文件 operation 暂存回收的原 owner/token 已失效")

    def find_directory_operation(self, operation_id: str) -> FileOperationRecord | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM operations WHERE operation_id=? AND domain='directory'",
                                   (operation_id,)).fetchone()
            return None if row is None else self._decode_directory(row)

    def get(self, operation_id: str, actor: str) -> FileOperationRecord:
        validate_operation_id(operation_id)
        with self._lock:
            row = self._db.execute("SELECT * FROM operations WHERE operation_id=? AND actor=? AND domain='directory'",
                                   (operation_id, actor)).fetchone()
            if row is None:
                raise KeyError(f"文件 operation 不存在: {operation_id}")
            return self._decode_directory(row)

    def _decode_directory(self, row: sqlite3.Row) -> FileOperationRecord:
        operation_id, actor = row["operation_id"], row["actor"]
        payload = json.loads(row["payload"])
        if digest(payload) != row["payload_hash"] or payload["workspace_id"] != self.workspace_id or payload["actor"] != actor or payload["intent"]["client_operation_id"] != operation_id or payload["request_hash"] != row["request_hash"]:
            raise RuntimeError(f"文件 operation 冻结内容损坏: {operation_id}")
        try:
            receipt = WorkspaceFileOperationReceiptDTO.model_validate_json(row["receipt"])
        except ValidationError as error:
            logger.exception("文件 operation 回执校验失败: operation_id=%s path=%s", operation_id, self.path)
            raise ValueError(f"文件 operation 回执格式错误: operation_id={operation_id}") from error
        if (receipt.operation_id, receipt.state, receipt.queue_seq) != (operation_id, row["state"], row["queue_seq"]):
            raise RuntimeError(f"文件 operation 回执与原记录不一致: {operation_id}")
        steps = json.loads(row["steps"])
        if digest(steps) != row["steps_hash"]:
            raise RuntimeError(f"文件 operation 发布证明损坏: {operation_id}")
        token = row["token"]
        if not isinstance(token, int) or token < 0 or (row["state"] == "queued" and token != 0) or (row["state"] == "running" and token == 0):
            raise RuntimeError(f"文件 operation 执行 token 损坏: operation_id={operation_id}, state={row['state']}, token={token!r}")
        return FileOperationRecord(operation_id, actor, payload, str(row["state"]), token, steps, receipt)

    def transfer_actor(self, operation_id: str) -> str:
        validate_operation_id(operation_id)
        with self._lock:
            row = self._db.execute(
                "SELECT actor FROM operations WHERE operation_id=? AND json_type(payload,'$.transfer') IS NOT NULL",
                (operation_id,),
            ).fetchone()
        if row is None:
            raise KeyError(operation_id)
        return str(row[0])

    def get_transfer(self, operation_id: str, actor: str) -> TransferRecord:
        validate_operation_id(operation_id)
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM operations WHERE operation_id=? AND actor=? "
                "AND json_type(payload,'$.transfer') IS NOT NULL", (operation_id, actor),
            ).fetchone()
            if row is None:
                raise KeyError(operation_id)
            return self._decode_transfer(row)

    def _decode_transfer(self, row: sqlite3.Row) -> TransferRecord:
        if row["domain"] == "directory":
            return self._decode_directory(row)
        payload = json.loads(row["payload"])
        receipt = AttachmentUploadReceipt.model_validate_json(row["receipt"])
        operation_id, actor = row["operation_id"], row["actor"]
        if (digest(payload) != row["payload_hash"]
                or (receipt.operation_id, receipt.state, receipt.queue_seq) != (operation_id, row["state"], row["queue_seq"])):
            raise RuntimeError(f"附件传输记录损坏: {operation_id}")
        return AttachmentTransferRecord(operation_id, actor, payload, receipt)

    def replay_attachment_transfer(self, operation_id: str, actor: str, request_hash: str) -> AttachmentUploadReceipt | None:
        with self._lock:
            row = self._db.execute("SELECT actor,request_hash,domain FROM operations WHERE operation_id=?", (operation_id,)).fetchone()
            if row is None:
                return None
            if tuple(row) != (actor, request_hash, "attachment"):
                raise WorkspaceFileOperationConflictError("同 ID 的附件传输意图冲突")
            return self.get_attachment_transfer(operation_id, actor).receipt

    def accept_attachment_transfer(self, operation_id: str, actor: str, request_hash: str, payload: dict,
                                   *, state: Literal["receiving", "processing"] = "receiving") -> AttachmentUploadReceipt:
        with self.transaction() as db:
            previous = self.replay_attachment_transfer(operation_id, actor, request_hash)
            if previous is not None:
                return previous
            row = db.execute("INSERT INTO operations(operation_id,actor,request_hash,payload,payload_hash,state,steps,steps_hash,receipt,domain) "
                             "VALUES (?,?,?,?,?,?,'[]',?,'{}','attachment')",
                             (operation_id, actor, request_hash, canonical_json(payload), digest(payload), state, digest([])))
            receipt = AttachmentUploadReceipt(operation_id=operation_id, state=state, receipt_revision=1,
                                              queue_seq=row.lastrowid)
            db.execute("UPDATE operations SET receipt=? WHERE operation_id=?", (receipt.model_dump_json(), operation_id))
        self._notify_transfer(operation_id)
        return receipt

    def update_attachment_transfer(self, record: AttachmentTransferRecord, receipt: AttachmentUploadReceipt,
                                   payload: dict) -> AttachmentUploadReceipt:
        with self.transaction() as db:
            if db.execute("UPDATE operations SET payload=?,payload_hash=?,state=?,receipt=? "
                          "WHERE operation_id=? AND actor=? AND domain='attachment' AND receipt=?",
                          (canonical_json(payload), digest(payload), receipt.state, receipt.model_dump_json(), record.operation_id,
                           record.actor, record.receipt.model_dump_json())).rowcount != 1:
                raise WorkspaceFileOperationConflictError("附件传输状态已变更")
        self._notify_transfer(record.operation_id)
        return receipt

    def get_attachment_transfer(self, operation_id: str, actor: str) -> AttachmentTransferRecord:
        record = self.get_transfer(operation_id, actor)
        if isinstance(record, FileOperationRecord):
            raise KeyError(operation_id)
        return record

    def attachment_deliveries_pending(self, after: int) -> list[AttachmentTransferRecord]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM operations WHERE domain='attachment' AND state='processing' AND queue_seq>? "
                "ORDER BY queue_seq LIMIT 100", (after,),
            ).fetchall()
        return [self._decode_transfer(row) for row in rows]

    def attachment_transfer_cleanup_pending(self) -> tuple[tuple[str, str], ...]:
        with self._lock:
            return tuple((row[0], row[1]) for row in self._db.execute(
                "SELECT operation_id,actor FROM operations WHERE domain='attachment' AND cleanup_done=0 "
                "AND state IN ('committed','cancelled','rejected') ORDER BY queue_seq LIMIT 100"))

    def complete_attachment_transfer_cleanup(self, operation_id: str) -> None:
        with self.transaction() as db:
            db.execute("UPDATE operations SET cleanup_done=1 WHERE operation_id=? AND domain='attachment' "
                       "AND state IN ('committed','cancelled','rejected')", (operation_id,))

    def replay(self, operation_id: str, actor: str, request_hash: str) -> WorkspaceFileOperationReceiptDTO | None:
        with self._lock:
            row = self._db.execute("SELECT actor,request_hash FROM operations WHERE operation_id=?", (operation_id,)).fetchone()
            if row is None:
                return None
            if (row[0], row[1]) != (actor, request_hash):
                raise WorkspaceFileOperationConflictError(f"同 ID 的文件意图 preimage 冲突: {operation_id}")
            return self.get(operation_id, actor).receipt

    def accept(self, *, actor: str, kind: str, intent: WorkspaceFileMutationIntentDTO,
               request_hash: str, payload: dict, receiving: bool = False) -> WorkspaceFileOperationReceiptDTO:
        with self.transaction() as db:
            original = self.replay(intent.client_operation_id, actor, request_hash)
            if original is not None:
                return original
            for dependency in intent.depends_on:
                try:
                    self.get(dependency, actor)
                except KeyError as error:
                    raise WorkspaceFileOperationConflictError(f"前序文件 operation 尚未受理: {dependency}") from error
            state = "receiving" if receiving else "queued"
            cursor = db.execute("INSERT INTO operations(operation_id,actor,request_hash,payload,payload_hash,state,steps,steps_hash,receipt) "
                                "VALUES (?,?,?,?,?,?,'[]',?,'{}')",
                                (intent.client_operation_id, actor, request_hash, canonical_json(payload), digest(payload), state, digest([])))
            receipt = WorkspaceFileOperationReceiptDTO(
                operation_id=intent.client_operation_id, client_sequence=intent.client_sequence,
                queue_seq=cursor.lastrowid, kind=kind, state=state, receipt_revision=1, effect="none",
                created_path=payload.get("created_path"),
            )
            db.execute("UPDATE operations SET receipt=? WHERE operation_id=?", (receipt.model_dump_json(), intent.client_operation_id))
        self._notify_operation(receipt.operation_id, actor, payload)
        return receipt

    def update_receiving(self, record: FileOperationRecord, *,
                         state: Literal["receiving", "paused", "queued", "cancelled", "rejected"],
                         payload: dict, error_detail: str | None = None,
                         error_code: str | None = None) -> WorkspaceFileOperationReceiptDTO:
        with self.transaction() as db:
            if state == "queued" and payload["transfer"].get("retry_path"):
                tail = int(db.execute("SELECT MAX(queue_seq) FROM operations").fetchone()[0])
                payload = {**payload, "transfer": {**payload["transfer"], "publish_after": tail}}
            receipt = record.receipt.model_copy(update={
                "state": state, "receipt_revision": record.receipt.receipt_revision + 1,
                "error_detail": error_detail, "error_code": error_code,
            })
            if db.execute(
                "UPDATE operations SET payload=?,payload_hash=?,state=?,receipt=? "
                "WHERE operation_id=? AND actor=? AND receipt=? AND state IN ('receiving','paused')",
                (canonical_json(payload), digest(payload), state, receipt.model_dump_json(),
                 record.operation_id, record.actor, record.receipt.model_dump_json()),
            ).rowcount != 1:
                raise WorkspaceFileOperationConflictError("文件接收状态已变更")
        self._notify_operation(record.operation_id, record.actor, payload)
        return receipt

    def retry_receiving(self, record: FileOperationRecord, payload: dict) -> FileOperationRecord:
        with self.transaction() as db:
            receipt = record.receipt.model_copy(update={
                "state": "receiving", "receipt_revision": record.receipt.receipt_revision + 1,
                "error_code": None, "error_detail": None,
            })
            if db.execute(
                "UPDATE operations SET payload=?,payload_hash=?,state='receiving',receipt=?,"
                "token=0,steps='[]',steps_hash=?,cleanup_done=0 "
                "WHERE operation_id=? AND actor=? AND receipt=? AND state='rejected' AND cleanup_done=1",
                (canonical_json(payload), digest(payload), receipt.model_dump_json(), digest([]),
                 record.operation_id, record.actor, record.receipt.model_dump_json()),
            ).rowcount != 1:
                raise WorkspaceFileOperationConflictError("原失败传输的暂存清理尚未完成或任务已变更")
            result = self.get(record.operation_id, record.actor)
        self._notify_operation(record.operation_id, record.actor, payload)
        return result

    @staticmethod
    def transfer_view(payload: dict, receipt: WorkspaceFileOperationReceiptDTO | AttachmentUploadReceipt) -> dict:
        transfer = payload["transfer"]
        progress = transfer["progress"]
        files = []
        for index, item in enumerate(transfer["files"]):
            missing = set(progress.get(str(index), {}).get("missing", item["hashes"]))
            chunk_size = upload_chunk_size(item["size"])
            confirmed = sum(
                min(chunk_size, item["size"] - offset * chunk_size)
                for offset, value in enumerate(item["hashes"]) if value not in missing
            )
            files.append({"path": item["path"], "size": item["size"],
                          "confirmed": item["size"] if transfer.get("source_reference") else confirmed})
        target = ({"session_id": payload["session_id"], "thread_id": payload["thread_id"]}
                  if isinstance(receipt, AttachmentUploadReceipt) else {"directory": payload["target"]})
        return {"receipt": receipt.model_dump(exclude={"snapshots", "directories", "result"}),
                "client_id": transfer["client_id"], **target, "files": files,
                "empty_directories": transfer.get("empty_directories", []),
                "pause_requested": transfer.get("pause_requested", False),
                "resume_after": transfer["pause_requested_at"] + UPLOAD_LONG_REQUEST_SECONDS
                if transfer.get("pause_requested") and "pause_requested_at" in transfer else None,
                "retry_path": transfer.get("retry_path"),
                "original_paths": [item["path"] for item in transfer.get("original_files", transfer["files"])],
                "server_source": transfer.get("server_source")}

    def _notify_transfer(self, operation_id: str) -> None:
        if self.on_transfer_change is not None:
            self.on_transfer_change(operation_id)

    def _notify_operation(self, operation_id: str, actor: str, payload: dict) -> None:
        if self.on_operation_change is not None:
            self.on_operation_change((actor, operation_id))
        if "transfer" in payload:
            self._notify_transfer(operation_id)

    def _transfer_projection(self, row: sqlite3.Row) -> tuple[dict, int]:
        record = self._decode_transfer(row)
        view = self.transfer_view(record.payload, record.receipt)
        size = len(canonical_json(view).encode("utf-8"))
        if size <= _TRANSFER_ITEM_BYTES:
            return view, size
        files = view["files"]
        directories = view["empty_directories"]
        items = view["receipt"].get("items", [])
        title = (files[0]["path"] if files else directories[0] if directories
                 else items[0]["path"] if items else "")
        # 大批次保留行状态及进度。展开后沿原 ID 取得完整明细。
        view["summary"] = {
            "title": title[:256],
            "entry_count": len(files) + len(directories),
            "total": sum(item["size"] for item in files),
            "confirmed": sum(item["confirmed"] for item in files),
        }
        view.update(files=[], empty_directories=[], original_paths=[], retry_path=None)
        if "items" in view["receipt"]:
            view["receipt"]["items"] = []
        if detail := view["receipt"].get("error_detail"):
            view["receipt"]["error_detail"] = detail[:1024]
        return view, len(canonical_json(view).encode("utf-8"))

    def transfer_changes(self, operations: tuple[str, ...]) -> list[tuple[str, dict]] | None:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM operations WHERE operation_id IN (" + ",".join("?" for _ in operations) + ") "
                "AND json_type(payload,'$.transfer') IS NOT NULL ORDER BY queue_seq",
                operations,
            )
            views = []
            size = 0
            for row in rows:
                view, length = self._transfer_projection(row)
                size += length
                if size > _TRANSFER_PAGE_BYTES:
                    return None
                views.append((row["actor"], view))
            return views

    def transfer_snapshot(self, actor: str, before: int | None = None) -> dict:
        where = ["json_type(payload,'$.transfer') IS NOT NULL"]
        parameters: list[int | str] = []
        if actor != "local":
            where.append("actor=?")
            parameters.append(actor)
        if before is not None:
            where.append("queue_seq<?")
            parameters.append(before)
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM operations WHERE " + " AND ".join(where) + " ORDER BY queue_seq DESC LIMIT 101",
                parameters,
            )
            items = []
            size = 0
            for row in rows:
                if len(items) == 100:
                    return {"before": items[-1]["receipt"]["queue_seq"], "items": items}
                view, length = self._transfer_projection(row)
                size += length
                if size > _TRANSFER_PAGE_BYTES and items:
                    return {"before": items[-1]["receipt"]["queue_seq"], "items": items}
                items.append(view)
            return {"before": None, "items": items}

    def expired_transfers(self) -> list[tuple[str, str]]:
        with self._lock:
            return [(row[0], row[1]) for row in self._db.execute(
                "SELECT operation_id,actor FROM operations WHERE state IN ('receiving','paused') "
                "AND json_extract(payload,'$.transfer.expires_at')<=? ORDER BY queue_seq LIMIT 100",
                (int(time.time()),),
            )]

    def pending(self) -> tuple[tuple[str, str], ...]:
        with self._lock:
            return tuple((str(row[0]), str(row[1])) for row in self._db.execute(
                "SELECT operation_id,actor FROM operations WHERE state IN ('queued','running') "
                "ORDER BY COALESCE(json_extract(payload,'$.transfer.publish_after'),queue_seq), "
                "json_extract(payload,'$.transfer.publish_after') IS NOT NULL,queue_seq"))

    def claim(self, record: FileOperationRecord) -> FileOperationRecord:
        with self.transaction() as db:
            receipt = record.receipt.model_copy(update={"state": "running", "receipt_revision": record.receipt.receipt_revision + 1})
            changed = db.execute("UPDATE operations SET state='running',token=token+1,receipt=? "
                                 "WHERE operation_id=? AND token=? AND state IN ('queued','running')",
                                 (receipt.model_dump_json(), record.operation_id, record.token)).rowcount
            if changed != 1:
                raise RuntimeError("文件 operation 领取 token CAS 失败")
            result = self.get(record.operation_id, record.actor)
        self._notify_operation(record.operation_id, record.actor, record.payload)
        return result

    def save_steps(self, record: FileOperationRecord, steps: list[dict]) -> None:
        with self.transaction() as db:
            if db.execute("UPDATE operations SET steps=?,steps_hash=? WHERE operation_id=? AND token=? AND state='running'",
                          (canonical_json(steps), digest(steps), record.operation_id, record.token)).rowcount != 1:
                raise RuntimeError("文件发布证明的原 owner/token 已失效")

    def settle(self, record: FileOperationRecord, *, state: str, effect: str,
               items: list[dict], observations: list[tuple[WorkspaceDirectoryKeyDTO, str, str, bool]],
               snapshots: list[tuple[WorkspaceDirectoryKeyDTO, dict]],
               error_code: str | None = None, error_detail: str | None = None) -> WorkspaceFileOperationReceiptDTO:
        with self.transaction() as db:
            current = self.get(record.operation_id, record.actor)
            if current.token != record.token or current.state not in ("queued", "running"):
                raise RuntimeError("文件 operation terminal 的原 owner/token 已失效")
            directories = self.observe(observations, db=db)
            versions = {value.directory_key: value.directory_revision for value in directories if value.exists}
            listings = []
            for key, snapshot in snapshots:
                after = snapshot["after"]
                revision = versions[key]
                listings.append(WorkspaceFileListDTO(
                    **{name: value for name, value in snapshot.items() if name != "after"},
                    directory_key=key, directory_revision=revision, truncated=after is not None,
                    next_cursor=None if after is None else encode_directory_cursor(key, revision, after),
                ))
            receipt = WorkspaceFileOperationReceiptDTO(
                **{**current.receipt.model_dump(), "state": state, "effect": effect,
                   "receipt_revision": current.receipt.receipt_revision + 1, "items": items,
                   "directories": directories, "snapshots": listings,
                   "error_code": error_code, "error_detail": error_detail},
            )
            db.execute("UPDATE operations SET state=?,receipt=? WHERE operation_id=?",
                       (state, receipt.model_dump_json(), record.operation_id))
        self._notify_operation(record.operation_id, record.actor, record.payload)
        return receipt
