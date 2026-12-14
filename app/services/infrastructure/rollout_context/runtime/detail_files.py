"""详情文件的唯一路径、非跟随读取、排他发布和删除边界。"""

from __future__ import annotations

import logging
import os
import secrets
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path

from app.core.failures import report_failure
from app.core.filesystem import native_io_path
from app.core.session_catalog_resolver import SessionCatalogPathResolver
from app.core.session_catalog_store import SessionCreationRecord
from app.core.sqlite_state import sqlite_file_uri
from app.domain.itemized.identity.detail_ref import DetailRef
from app.services.infrastructure.rollout_context.runtime.detail_manifest import (
    DetailUnavailableError,
    detail_relative_path,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    require_historical_scope,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutReadSnapshot,
)

logger = logging.getLogger(__name__)


class DetailFiles:
    def __init__(self, resolver: SessionCatalogPathResolver) -> None:
        self._resolver = resolver

    @staticmethod
    def _invalid_path(ref: DetailRef, path: Path, reason: str) -> DetailUnavailableError:
        error = DetailUnavailableError(f"{reason}: detail_ref={ref}, stage=path, path={path}")
        error.args = (report_failure(
            error, detail=str(error), diagnostic_logger=logger,
            extra={"detail_path": str(path)},
        ),)
        return error

    @staticmethod
    @contextmanager
    def _path_access(ref: DetailRef, path: Path, *, stage: str = "path") -> Iterator[None]:
        try:
            yield
        except OSError as error:
            facts = f"error={type(error).__name__}, errno={error.errno}"
            winerror = getattr(error, "winerror", None)
            if winerror is not None:
                facts += f", winerror={winerror}"
            detail = (f"assembly detail 路径访问失败: detail_ref={ref}, stage={stage}, "
                      f"path={path}, {facts}, reason={error}")
            raise DetailUnavailableError(report_failure(
                error, detail=detail, diagnostic_logger=logger,
                extra={"detail_path": str(path)},
            )) from error

    def _info(self, ref: DetailRef, path: Path) -> os.stat_result | None:
        with self._path_access(ref, path):
            try:
                info = path.lstat()
            except FileNotFoundError:
                return None
        if stat.S_ISLNK(info.st_mode):
            raise self._invalid_path(ref, path, "detail 路径不能是符号链接")
        return info

    def path(
        self, ref: DetailRef, *, create: bool = False,
        creation_record: SessionCreationRecord | None = None,
        storage_owner: tuple[str, str] | None = None,
        snapshot: RolloutReadSnapshot | None = None,
    ) -> Path | None:
        root = self._resolve_node(
            ref, create=create, creation_record=creation_record,
            storage_owner=storage_owner, snapshot=snapshot,
        )
        return self._path_in_node(ref, root, create=create)

    def _resolve_node(
        self, ref: DetailRef, *, create: bool = False,
        creation_record: SessionCreationRecord | None = None,
        storage_owner: tuple[str, str] | None = None,
        snapshot: RolloutReadSnapshot | None = None,
    ) -> Path:
        owner_session, owner_thread = storage_owner or (ref.session_id, ref.thread_id)
        if snapshot is not None:
            if snapshot.closed:
                raise RuntimeError("rollout read snapshot 已关闭")
            if (snapshot.session_id, snapshot.thread_id) != (owner_session, owner_thread):
                raise ValueError("read snapshot 与 detail 目标 owner 不一致")
            if snapshot.sessions_root != self._resolver.sessions_root:
                raise ValueError("read snapshot 与 detail 工作区不一致")
        if create or creation_record is not None:
            ref.require_owner(owner_session, owner_thread)
        if creation_record is not None and creation_record.session_id != ref.session_id:
            raise ValueError("source-mismatch: detail 与 prepared Session creation owner 不一致")
        if creation_record is not None:
            root = self._resolver.resolve_prepared_thread_node(
                creation_record, ref.thread_id,
            )
        elif snapshot is not None:
            # 借用当前快照已核验的 locator，不为每份正文重复打开 catalog/control。
            # 下方仍逐份核历史授权、文件形态和路径边界；新快照重新解析节点。
            root = snapshot.thread_node
        else:
            root = self._resolver.resolve_thread_node(owner_session, owner_thread)
        if (ref.session_id, ref.thread_id) != (owner_session, owner_thread):
            # 历史授权与物理路径共用一次 locator 解析；有快照时借用同一读取事务。
            # 归属仍逐份核验，不再由 read 和 path 各开连接重复检查。
            with (
                nullcontext(snapshot.connection) if snapshot is not None else closing(
                    sqlite3.connect(sqlite_file_uri(root / "rollout" / "index.sqlite") + "?mode=ro", uri=True)
                )
            ) as connection:
                require_historical_scope(
                    connection, ref.session_id, ref.thread_id,
                    current_owner=(owner_session, owner_thread),
                )
        # locator 与 typed identity 保持原文，只在物理 I/O owner 扩展 Windows 路径。
        return native_io_path(root)

    def _path_in_node(self, ref: DetailRef, root: Path, *, create: bool = False) -> Path | None:
        """消费本次已解析节点，每次仍逐级检查实际文件形态和路径边界。"""
        relative = detail_relative_path(ref)
        root_info = self._info(ref, root)
        if root_info is None or not stat.S_ISDIR(root_info.st_mode):
            raise self._invalid_path(ref, root, "session node 不是安全普通目录")
        current = root
        for component in relative.parts[:-1]:
            current = current / component
            info = self._info(ref, current)
            if info is None:
                if not create:
                    return None
                with self._path_access(ref, current):
                    try:
                        current.mkdir(mode=0o700)
                    except FileExistsError:
                        pass
                info = self._info(ref, current)
            if info is None or not stat.S_ISDIR(info.st_mode):
                raise self._invalid_path(ref, current, "detail 父路径不是安全普通目录")
        target = current / relative.name
        info = self._info(ref, target)
        if info is not None and not stat.S_ISREG(info.st_mode):
            raise self._invalid_path(ref, target, "detail target 不是普通文件")
        with self._path_access(ref, target):
            try:
                # commonpath 不展开深层祖先对象；仍对真实路径做相同的目录归属检查。
                resolved_root = root.resolve(strict=True)
                if Path(os.path.commonpath((target.resolve(strict=False), resolved_root))) != resolved_root:
                    raise ValueError("detail 路径越出 session node")
            except ValueError as error:
                raise self._invalid_path(ref, target, "detail 路径越出 session node") from error
        return target

    def read(
        self, ref: DetailRef, *, session_id: str, thread_id: str,
        snapshot: RolloutReadSnapshot | None = None,
    ) -> bytes:
        """历史 ref 保留原值；只从已授权的当前物理节点读取冻结正文。"""
        target = self.path(ref, storage_owner=(session_id, thread_id), snapshot=snapshot)
        if target is None:
            raise DetailUnavailableError(f"assembly detail 正文缺失: {ref.detail_id}")
        with self._path_access(ref, target, stage="read"):
            descriptor = -1
            try:
                descriptor = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    raise OSError("detail target 不是普通文件")
                with os.fdopen(descriptor, "rb") as stream:
                    descriptor = -1
                    return stream.read()
            finally:
                if descriptor >= 0:
                    os.close(descriptor)

    def publish(
        self, ref: DetailRef, raw: bytes, *, creation_record: SessionCreationRecord | None = None,
    ) -> Path:
        # 同次同步发布只定位一次；写前、link 前和回滚时仍重查实际路径。
        # 不跨调用缓存 locator，下一次发布重新核 catalog/control 与 owner。
        root = self._resolve_node(ref, create=True, creation_record=creation_record)
        target = self._path_in_node(ref, root, create=True)
        if target is None:
            raise DetailUnavailableError("detail 写入目录未创建")
        temporary = target.with_name(f".{target.name}.{secrets.token_hex(8)}.tmp")
        temporary_created = False
        published = False
        with self._path_access(ref, target, stage="publish"):
            try:
                descriptor = os.open(
                    temporary,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                )
                temporary_created = True
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                # link 是排他发布，不能用 replace 覆盖已经存在的 immutable detail。
                self._path_in_node(ref, root)
                os.link(temporary, target, follow_symlinks=False)
                published = True
                temporary.unlink()
                temporary_created = False
            except BaseException:
                # 发布后清理临时 link 失败也不能留下无 record 可追踪的正文。
                if published:
                    self._path_in_node(ref, root)
                    target.unlink()
                raise
            finally:
                if temporary_created:
                    temporary.unlink(missing_ok=True)
        return target

    def remove_paths(
        self, ref: DetailRef, *, storage_owner: tuple[str, str] | None = None,
    ) -> tuple[Path, ...]:
        """删除只使用唯一 typed locator，不扫描任何旁挂位置。"""
        target = self.path(ref, storage_owner=storage_owner)
        return (target,) if target is not None and self._info(ref, target) is not None else ()


__all__ = ["DetailFiles"]
