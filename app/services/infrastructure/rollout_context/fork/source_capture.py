"""创建 journal 指定 locator 的 captured marker：完整 typed facts 与定点校验。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from contextlib import closing, nullcontext
from dataclasses import asdict
from pathlib import Path
from stat import S_ISREG

from app.core.filesystem import fsync_directory, fsync_file, native_io_path
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.sqlite_state import load_sql, sqlite_file_uri
from app.domain.itemized.hashing import canonical_json_bytes
from app.domain.session_catalog import (
    ForkCapturedPoint,
    ForkSourceCaptureRecord,
    fork_source_capture_relative_locator,
)
from app.schemas.internal_v2.session_fork_transfer import (
    ForkSourceCaptureDTO,
    is_fork_rollout_body,
)
from app.services.infrastructure.attachment_blob_catalog.blob_identity import (
    digest_for_blob_id,
)
from app.services.infrastructure.attachment_blob_catalog.locator import (
    resolve_captured_attachment,
    resolve_captured_directory_file,
)
from app.services.infrastructure.attachment_blob_catalog.records import (
    ForkAttachmentDirectorySnapshot,
    attachment_snapshot_from_payload,
)
from app.services.infrastructure.rollout_context.fork.source_snapshot import (
    EXPORT_ROLLOUT_SOURCES,
    PREFIX_CONTROL_NAME,
    ForkRolloutSourceSnapshot,
    ForkSnapshotFile,
    ForkSourceSnapshot,
    _file_sha256,
    _tree_manifest,
    sync_capture_files,
)
from app.services.infrastructure.rollout_context.storage.primitives import _storage_io

TRANSFER_INDEX_NAME = "transfer-index.sqlite"

class IncompleteForkSourceCaptureError(RuntimeError):
    """冻结 capture 仍 preparing，普通私有目录尚未发布 captured marker。"""

    code = "fork_source_capture_incomplete"
    owner = "fork_source_capture"

    def __init__(self, record: ForkSourceCaptureRecord) -> None:
        self.capture = record
        super().__init__(
            "fork source capture 未完成: "
            f"operation_id={record.copy_operation_id}, snapshot_id={record.snapshot_id}, "
            f"source={record.source_session_id}/{record.source_thread_id}, "
            f"target={record.target_session_id}/{record.target_thread_id}, "
            "state=preparing，普通私有目录缺少 captured marker"
        )

    def to_detail(self, *, action: str) -> dict[str, object]:
        """跨 HTTP 保留原 owner 的完整 operation/source/target 冻结身份。"""
        return {"owner": self.owner, "code": self.code, "action": action,
                "capture": ForkSourceCaptureDTO.from_record(self.capture).model_dump(mode="json"), "message": str(self)}


def capture_directory(sessions_root: Path, record: ForkSourceCaptureRecord) -> Path:
    """locator 必须逐字匹配 journal 分配的 snapshot identity，正常 resolver 不可见。"""
    if record.snapshot_relative_locator != fork_source_capture_relative_locator(record.snapshot_id):
        raise RuntimeError("fork capture 内部 locator 与预分配 identity 不一致")
    root = sessions_root.parent / "navigation" / "fork-source-captures"
    with _storage_io(root, "fork capture 位置检查失败", "location", artifact="fork_capture"):
        if native_io_path(root).is_symlink():
            raise RuntimeError("fork capture 内部目录是符号链接")
    return root / record.snapshot_id


def publish_captured_snapshot(
    record: ForkSourceCaptureRecord, snapshot: ForkSourceSnapshot, *, export: bool,
) -> str:
    """source guard 内写 marker；所有快照 bytes fsync 后原子 rename 并 fsync 目录。"""
    verify_fork_attachment_files(snapshot, captured_root=snapshot.captured_root)
    payload = {
        "schema": "source-copy-snapshot:v6" if snapshot.rollout.selected_prefix else "source-copy-snapshot:v5",
        "state": "captured",
        "source_point": snapshot.source_point.model_dump(),
        "copy_operation_id": record.copy_operation_id, "preimage_hash": record.preimage_hash,
        "source_snapshot_id": record.snapshot_id, "snapshot_sha256": snapshot.snapshot_sha256,
        "rollout": {
            "source_session_id": snapshot.source_session_id,
            "source_thread_id": snapshot.source_thread_id,
            "files": [asdict(item) for item in snapshot.rollout.files],
            "manifest_sha256": snapshot.rollout.manifest_sha256,
            "control_sha256": snapshot.rollout.control_sha256,
            "source_lifecycle_generation": snapshot.rollout.source_lifecycle_generation,
        },
        "attachments": [item.to_payload() for item in snapshot.attachments],
        "claim_ids": sorted(item.claim_id for item in snapshot.attachments if item.claim_id is not None),
    }
    if snapshot.rollout.selected_prefix:
        payload["rollout"]["prefix_selection"] = snapshot.rollout.prefix_selection
    payload["claim_manifest_sha256"] = hashlib.sha256(canonical_json_bytes(payload["claim_ids"])).hexdigest()
    root = snapshot.captured_root.parent

    with _storage_io(root, "fork capture 发布失败", "publication", artifact="fork_capture"):
        index = native_io_path(root / TRANSFER_INDEX_NAME)
        if export:
            with index.open("xb"):
                pass
        # 此处只遍历当前 operation 已登记的私有快照，不定位或吸收 source 业务目录。
        with (closing(sqlite3.connect(sqlite_file_uri(index), uri=True)) if export else nullcontext()) as connection:
            if connection is not None:
                connection.execute(load_sql(__package__, "migrations/transfer_file_index.sql"))
            ordinal = 0
            pins = native_io_path(snapshot.captured_root / EXPORT_ROLLOUT_SOURCES)
            files_to_sync: list[Path] = []
            directories_to_sync: list[Path] = []
            pending = [index.parent]
            while pending:
                directory = pending.pop()
                children: list[Path] = []
                with os.scandir(directory) as entries:
                    for entry in sorted(entries, key=lambda entry: entry.name) if export else entries:
                        path = directory / entry.name
                        if entry.is_dir(follow_symlinks=False):
                            children.append(path)
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            if entry.is_symlink():
                                raise RuntimeError("fork captured snapshot 含符号链接目录或文件")
                            raise RuntimeError("fork captured snapshot 含非普通文件")
                        if directory == index.parent:
                            # 根目录仅存发布证明。正文位于冻结的 Session 下。
                            if not export or entry.name not in {TRANSFER_INDEX_NAME, TRANSFER_INDEX_NAME + "-journal"}:
                                raise RuntimeError("fork captured snapshot 根目录含未登记文件")
                            continue
                        if path.is_relative_to(pins):
                            continue
                        files_to_sync.append(path)
                        if connection is not None:
                            connection.execute(
                                "INSERT INTO transfer_files VALUES (?,?,?)",
                                (ordinal, path.relative_to(index.parent).as_posix(),
                                 entry.stat(follow_symlinks=False).st_size),
                            )
                            ordinal += 1
                pending.extend(reversed(children))
                # captured.json 的原子替换会同步根目录。
                if directory != index.parent:
                    directories_to_sync.append(directory)
            sync_capture_files(files_to_sync)
            for directory in reversed(directories_to_sync):
                fsync_directory(directory)
            if connection is not None:
                for body in snapshot.rollout.files:
                    if body.sha256 is None and (pins / body.relative_path).is_file():
                        connection.execute("INSERT INTO transfer_files VALUES (?,?,?)", (
                            ordinal, f"{record.source_session_id}/rollout/{body.relative_path}", body.size_bytes,
                        ))
                        ordinal += 1
                connection.executemany(
                    "INSERT INTO transfer_files VALUES (?,?,NULL)",
                    ((ordinal, TRANSFER_INDEX_NAME), (ordinal + 1, "captured.json")),
                )
                connection.commit()
        if export:
            fsync_file(index)
            payload["transfer_index_sha256"] = _file_sha256(index)
        encoded = canonical_json_bytes(payload)
        temporary = root / "captured.preparing"
        with native_io_path(temporary).open("xb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(native_io_path(temporary), native_io_path(root / "captured.json"))
        fsync_directory(root)
        fsync_directory(root.parent)
        return hashlib.sha256(encoded).hexdigest()


def read_captured_snapshot(sessions_root: Path, record: ForkSourceCaptureRecord) -> tuple[ForkSourceSnapshot, str]:
    """恢复只接受完整 captured marker 和全部原 frozen hash，不读取 live source。"""
    root = capture_directory(sessions_root, record)
    with _storage_io(root, "fork capture marker 读取失败", "marker_read", artifact="fork_capture"):
        if native_io_path(root).is_symlink() or not native_io_path(root).is_dir():
            raise RuntimeError("fork source capture 缺少普通 snapshot 目录")
        marker = native_io_path(root / "captured.json")
        if marker.is_symlink():
            raise RuntimeError("fork source capture captured marker 是符号链接")
        if not marker.exists():
            if record.state == "preparing" and record.snapshot_sha256 is None and record.marker_sha256 is None:
                raise IncompleteForkSourceCaptureError(record)
            raise RuntimeError("fork source capture 已冻结 journal 缺少 captured marker")
        if not marker.is_file():
            raise RuntimeError("fork source capture 缺少普通 captured marker")
        encoded = marker.read_bytes()
    marker_hash = hashlib.sha256(encoded).hexdigest()
    raw = json.loads(encoded)
    schema = raw["schema"]
    if canonical_json_bytes(raw) != encoded or schema not in {
        "source-copy-snapshot:v2", "source-copy-snapshot:v3", "source-copy-snapshot:v4",
        "source-copy-snapshot:v5", "source-copy-snapshot:v6",
    } or (
        raw["state"], raw["copy_operation_id"], raw["preimage_hash"], raw["source_snapshot_id"],
    ) != ("captured", record.copy_operation_id, record.preimage_hash, record.snapshot_id):
        raise RuntimeError("fork captured marker identity/preimage 冲突")
    if record.marker_sha256 is not None and record.marker_sha256 != marker_hash:
        raise RuntimeError("fork captured marker hash 与 journal 不一致")
    if index_hash := raw.get("transfer_index_sha256"):
        index = native_io_path(root / TRANSFER_INDEX_NAME)
        with _storage_io(index, "fork capture 文件索引读取失败", "manifest_read", artifact="fork_capture"):
            if index.is_symlink() or not index.is_file() or _file_sha256(index) != index_hash:
                raise RuntimeError("fork captured 文件索引 hash 不一致")
    rollout = raw["rollout"]
    captured_root = root / record.source_session_id
    with _storage_io(captured_root, "fork capture manifest 读取失败", "manifest_read", artifact="fork_capture"):
        manifest_bytes = native_io_path(captured_root / "snapshot-manifest.json").read_bytes()
    if (rollout["source_session_id"], rollout["source_thread_id"]) != (record.source_session_id, record.source_thread_id) or (
        hashlib.sha256(manifest_bytes).hexdigest() != rollout["manifest_sha256"]
    ):
        raise RuntimeError("fork captured rollout manifest/owner 不一致")
    files = tuple(ForkSnapshotFile(**item) for item in rollout["files"])
    if any(file.sha256 is None and (
        schema != "source-copy-snapshot:v6" or not is_fork_rollout_body(file.relative_path)
    ) for file in files):
        raise RuntimeError("fork capture 含非法的无摘要文件")
    current_files = _tree_manifest(captured_root / "rollout", size_only=frozenset(
        file.relative_path for file in files if file.sha256 is None
    ))
    pins = native_io_path(captured_root / EXPORT_ROLLOUT_SOURCES)
    if pins.exists():
        if raw.get("transfer_index_sha256") is None or pins.is_symlink():
            raise RuntimeError("fork captured rollout 源导出文件不合法")
        relative = {file.relative_path: file for file in files if file.sha256 is None}
        exported = tuple(relative[file.relative_path] for file in _tree_manifest(
            pins, size_only=frozenset(relative),
        ))
        current_files = tuple(sorted((*current_files, *exported), key=lambda file: file.relative_path))
    if current_files != files:
        frozen = {item.relative_path: (item.size_bytes, item.sha256) for item in files}
        current = {item.relative_path: (item.size_bytes, item.sha256) for item in current_files}
        changed = {name: {"frozen": frozen.get(name), "current": current.get(name)}
                   for name in sorted(frozen.keys() | current.keys()) if frozen.get(name) != current.get(name)}
        raise RuntimeError(f"fork captured rollout files hash/length 不一致: {changed}")
    prefix = rollout.get("prefix_selection")
    if prefix is not None and json.loads(manifest_bytes)["prefix_selection"] != prefix:
        raise RuntimeError("fork captured prefix selection 与冻结 manifest 不一致")
    physical_owner = prefix.get("physical_owner") if prefix is not None else None
    if physical_owner is not None and (not isinstance(physical_owner, list) or len(physical_owner) != 2
                                       or any(not isinstance(part, str) or not part for part in physical_owner)):
        raise RuntimeError("fork captured prefix 的物理来源身份无效")
    digest = hashlib.sha256()
    with _storage_io(captured_root, "fork capture control 读取失败", "control_read", artifact="fork_capture"):
        if prefix is not None:
            path = native_io_path(captured_root / PREFIX_CONTROL_NAME)
            if path.is_symlink() or not path.is_file():
                raise RuntimeError("fork captured prefix 缺少精确 control 事实")
            encoded_control = path.read_bytes()
            owner = json.loads(encoded_control)
            if (owner["session_id"], owner["thread_id"], owner["state"], owner["generation"]) != (
                record.source_session_id, record.source_thread_id, "active", rollout["source_lifecycle_generation"],
            ) or owner["kind"] not in {"main", "child"} or (owner["kind"] == "child" and owner["publication"] != "published"):
                raise RuntimeError("fork captured prefix control 事实与冻结 owner 不一致")
            digest.update(encoded_control)
        else:
            for name in (CONTROL_DATABASE_NAME, CONTROL_DATABASE_NAME + "-wal", CONTROL_DATABASE_NAME + "-journal"):
                path = native_io_path(captured_root / name)
                if path.exists():
                    info = path.lstat()
                    if not S_ISREG(info.st_mode):
                        raise RuntimeError("fork captured session-control 含非普通文件")
                    digest.update(name.encode())
                    with path.open("rb") as stream:
                        while chunk := stream.read(1024 * 1024):
                            digest.update(chunk)
    if digest.hexdigest() != rollout["control_sha256"]:
        raise RuntimeError("fork captured session-control hash 不一致")
    snapshot = ForkSourceSnapshot(
        rollout=ForkRolloutSourceSnapshot(
            source_session_id=record.source_session_id, source_thread_id=record.source_thread_id,
            captured_root=captured_root, files=files, manifest_bytes=manifest_bytes,
            manifest_sha256=rollout["manifest_sha256"], control_sha256=rollout["control_sha256"],
            source_lifecycle_generation=rollout["source_lifecycle_generation"],
            selected_prefix=prefix is not None,
            seed_checkpoint_id=prefix["seed_checkpoint_id"] if prefix is not None else None,
            physical_owner=(physical_owner[0], physical_owner[1]) if physical_owner is not None else None,
        ),
        attachments=tuple(attachment_snapshot_from_payload(item) for item in raw["attachments"]),
        # 旧格式只消费显式迁移后 journal 的原冻结坐标，不读取 live source。
        source_point=ForkCapturedPoint.model_validate(raw["source_point"]) if schema in {"source-copy-snapshot:v5", "source-copy-snapshot:v6"} else record.captured_point,
    )
    if record.source_point_json is not None and record.captured_point != snapshot.source_point:
        raise RuntimeError("fork captured marker 的 source point 与 journal 不一致")
    # v2 仅保留旧封存载荷的读取，不从 live owner 补造其缺少的冻结文件。
    if raw["schema"] != "source-copy-snapshot:v2":
        verify_fork_attachment_files(snapshot, captured_root=snapshot.captured_root)
    claim_ids = sorted(item.claim_id for item in snapshot.attachments if item.claim_id is not None)
    if claim_ids != raw["claim_ids"] or hashlib.sha256(canonical_json_bytes(claim_ids)).hexdigest() != raw["claim_manifest_sha256"] or (
        snapshot.snapshot_sha256 != raw["snapshot_sha256"] or record.snapshot_sha256 not in {None, snapshot.snapshot_sha256}
    ):
        raise RuntimeError("fork captured snapshot/claim manifest hash 不一致")
    return snapshot, marker_hash


def verify_fork_attachment_files(snapshot: ForkSourceSnapshot, *, captured_root: Path) -> None:
    """复制所需正文纳入原 capture，完整集合与原冻结 digest/length 必须一致。"""
    expected: dict[str, ForkSnapshotFile] = {}
    root = captured_root / "attachment-files"
    with _storage_io(root, "fork capture 附件检查失败", "attachment_inspection", artifact="fork_capture"):
        for attachment in snapshot.attachments:
            if attachment.availability != "available" or attachment.target_action != "copy_snapshot":
                continue
            if isinstance(attachment, ForkAttachmentDirectorySnapshot):
                for file in attachment.files:
                    path = resolve_captured_directory_file(captured_root, attachment.source_attachment_id, file.relative_path)
                    key = path.relative_to(root).as_posix()
                    row = ForkSnapshotFile(key, file.length, file.digest.removeprefix("sha256:"))
                    if key in expected and expected[key] != row:
                        raise RuntimeError("fork 附件目录同一文件对应不同冻结版本")
                    expected[key] = row
                continue
            path = resolve_captured_attachment(captured_root, attachment.blob_id)
            if digest_for_blob_id(attachment.blob_id) != attachment.digest:
                raise RuntimeError("fork 附件冻结身份与 digest 不一致")
            row = ForkSnapshotFile(path.name, attachment.length, attachment.digest.removeprefix("sha256:"))
            if attachment.blob_id in expected and expected[attachment.blob_id] != row:
                raise RuntimeError("fork 附件相同冻结身份对应不同版本")
            expected[attachment.blob_id] = row
        if native_io_path(root).is_symlink() or (native_io_path(root).exists() and not native_io_path(root).is_dir()):
            raise RuntimeError("fork 附件冻结根不是普通目录")
        is_directory = native_io_path(root).is_dir()
    actual = _tree_manifest(root) if is_directory else ()
    if actual != tuple(expected[key] for key in sorted(expected)):
        raise RuntimeError("fork 附件冻结文件集合或 hash/length 不一致；不能回读 live 来源补造")


def remove_captured_snapshot(sessions_root: Path, record: ForkSourceCaptureRecord) -> None:
    root = capture_directory(sessions_root, record)
    with _storage_io(root, "fork capture 清理失败", "cleanup", artifact="fork_capture"):
        if native_io_path(root).is_symlink():
            raise RuntimeError("fork capture 清理拒绝符号链接")
        if native_io_path(root).exists():
            shutil.rmtree(native_io_path(root))
            fsync_directory(root.parent)
