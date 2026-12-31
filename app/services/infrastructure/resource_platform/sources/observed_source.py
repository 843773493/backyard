"""不可变 observed source 合同:descriptor、owner 私有可重建 handle、

ObservedSourceRevision、内置文件 StableSourceReader 与有界 SourceReconciler。

OpenSpec add-context-injection-lifecycle 3.2/3.3:来源观察、稳定快照与语义
发布的统一底层。文件来源使用允许根/no-follow/普通文件、前后 signature、
双读同 hash、最多三次 attempt、固定 byte 上限、严格 UTF-8 与完整原始
byte hash。失败保留上一份 valid revision 并显式 unavailable。

本模块是 sources 域 owner:CSM、middleware、skill_load 与 model-call
preparation 不得直接调用 reader,只消费 Registry published revision。
"""

from __future__ import annotations

import errno
import hashlib
import os
import stat as stat_module
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeVar

from app.core.resource_uri import ResourceUriGrammarError, parse_resource_uri
from app.domain.itemized.hashing import canonical_json_bytes

# 固定阈值:与历史 workspace_file_resources 常量保持一致,调用方不可覆盖。
MAX_STABLE_READ_BYTES = 512 * 1024
STABLE_READ_ATTEMPTS = 3
_SOURCE_REJECTION_ATTRIBUTE = "_backyard_source_rejection"
_SourceError = TypeVar("_SourceError", bound=Exception)

_SOURCE_KINDS = frozenset({"file"})
_REVISION_KINDS = frozenset({"file_byte_hash", "file_absence"})
_REASON_CODES = frozenset(
    {
        "outside_allowed_root",
        "symlink_rejected",
        "not_regular_file",
        "oversize",
        "invalid_utf8",
        "missing",
        "unstable_read",
        "read_failed",
    }
)


class StableSourceReadError(RuntimeError):
    """稳定读取失败的显式错误;reason_code 是闭合集合。"""

    def __init__(self, reason_code: str, message: str) -> None:
        if reason_code not in _REASON_CODES:
            raise ValueError(f"未知 StableSourceReadError reason_code: {reason_code}")
        super().__init__(message)
        self.reason_code = reason_code


def mark_source_rejection(error: _SourceError) -> _SourceError:
    """在拒绝产生处标记公开说明，保留原异常实例、类别和原因链。"""
    setattr(error, _SOURCE_REJECTION_ATTRIBUTE, True)
    return error


def is_source_rejection(error: BaseException) -> bool:
    """只接受来源 owner 的显式拒绝或已有闭合协议错误，不按原文猜测。"""
    return isinstance(error, (StableSourceReadError, ResourceUriGrammarError)) or getattr(error, _SOURCE_REJECTION_ATTRIBUTE, False) is True


@dataclass(frozen=True, slots=True)
class ObservedSourceDescriptor:
    """owner scope 内登记来源的不可变描述;不携带 locator。"""

    source_id: str
    source_kind: str
    display_uri: str
    entry_identity: str

    def __post_init__(self) -> None:
        for field_name in ("source_id", "entry_identity"):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value:
                raise ValueError(
                    f"ObservedSourceDescriptor.{field_name} 必须是非空字符串"
                )
        if self.source_kind not in _SOURCE_KINDS:
            raise ValueError(
                f"未知 ObservedSourceDescriptor.source_kind: {self.source_kind}"
            )
        parse_resource_uri(self.display_uri)


@dataclass(frozen=True, slots=True)
class ObservedSourceHandle:
    """实际 owner 私有的可重建读取句柄;不进入 CSM/middleware/工具结果。

    文件来源携带 file_path 与 allowed_root(均为绝对路径字符串);
    entry_identity 是持久 catalog entry identity,进程重启后由 owner
    据此重建同一 handle。
    """

    descriptor: ObservedSourceDescriptor
    file_path: str | None = None
    allowed_root: str | None = None
    allow_missing: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.allow_missing, bool):
            raise TypeError("ObservedSourceHandle.allow_missing 必须是 bool")
        if not isinstance(self.descriptor, ObservedSourceDescriptor):
            raise TypeError(
            "ObservedSourceHandle.descriptor 必须是 ObservedSourceDescriptor"
        )
        for field_name in ("file_path", "allowed_root"):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not Path(value).is_absolute():
                raise ValueError(
                f"文件来源 handle.{field_name} 必须是绝对路径字符串"
            )
        # 可选文件只绑定固定位置，缺失和拒绝由 reader 发布。必需文件在建立绑定时就核验目标。
        path = Path(self.file_path or "")
        if not self.allow_missing:
            path = path.resolve()
        if ".." in path.parts or not path.is_relative_to(self.allowed_root or ""):
            raise StableSourceReadError(
                "outside_allowed_root",
                f"来源路径越过允许根目录: uri={self.descriptor.display_uri}",
            )


@dataclass(frozen=True, slots=True)
class ObservedSourceRevision:
    """一次稳定观察发布的不可变来源 revision。

    文件来源 revision 是完整原始 byte 的 sha256。available=False 时保留
    上一份 valid revision(retained_revision)并携带显式 reason_code
    诊断,不得冒充新版本。
    """

    source_id: str
    revision: str
    revision_kind: str
    content: str
    byte_length: int
    available: bool = True
    error: str | None = None
    error_code: str | None = None
    retained_revision: str | None = None
    exists: bool = True
    # 只用于首次读取到监听就绪之间的复核，不作为内容版本或持久身份。
    file_stamp: tuple[int, ...] | None = field(default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.source_id, str) or not self.source_id:
            raise ValueError("ObservedSourceRevision.source_id 必须是非空字符串")
        if self.revision_kind not in _REVISION_KINDS:
            raise ValueError(
            f"未知 ObservedSourceRevision.revision_kind: {self.revision_kind}"
        )
        if not isinstance(self.revision, str):
            raise TypeError("ObservedSourceRevision.revision 必须是字符串")
        if (
            not isinstance(self.byte_length, int)
            or isinstance(self.byte_length, bool)
            or self.byte_length < 0
        ):
            raise ValueError("ObservedSourceRevision.byte_length 必须是非负整数")
        if not isinstance(self.exists, bool):
            raise TypeError("ObservedSourceRevision.exists 必须是 bool")
        if self.available and not self.exists and (
            self.revision_kind != "file_absence" or self.content or self.byte_length
        ):
            raise ValueError("缺失的可选文件必须发布显式 absence revision，不能伪造文件正文")
        if self.available:
            if not self.revision or self.error is not None or self.retained_revision is not None:
                raise ValueError(
                "available revision 必须有 revision 且不得携带错误/保留字段"
            )
            if len(self.content.encode("utf-8")) != self.byte_length:
                raise ValueError(
                "available revision 的 byte_length 与 UTF-8 内容长度不一致"
            )
            return
        if self.error is None or self.error_code not in _REASON_CODES:
            raise ValueError("unavailable revision 必须携带显式 reason_code 诊断")
        if self.retained_revision is not None and not self.retained_revision:
            raise ValueError("retained_revision 必须是非空字符串或 None")


def _file_stamp(metadata: os.stat_result) -> tuple[int, ...]:
    return (metadata.st_dev, metadata.st_ino, metadata.st_mode, metadata.st_size,
            metadata.st_mtime_ns, metadata.st_ctime_ns)


class StableSourceReader:
    """内置文件来源的稳定读取协议。

    每次读取:允许根校验、最终组件 no-follow(lstat + O_NOFOLLOW + 句柄核验)、
    普通文件校验、固定 byte 上限;最多三次 attempt,每次 attempt 内做
    前后 fstat signature 比对与同 fd 双读 hash 比对;严格 UTF-8 解码;
    revision 为完整原始 byte 的 sha256。任何失败抛出带 reason_code 的
    StableSourceReadError,由 Reconciler 保留上一份 valid revision。
    """

    def read(
        self, handle: ObservedSourceHandle, *, before_watch: ObservedSourceRevision | None = None,
    ) -> ObservedSourceRevision:
        file_path = Path(handle.file_path or "")
        uri = handle.descriptor.display_uri
        allowed_root = Path(handle.allowed_root or "")
        open_flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_BINARY", 0)
        )
        try:
            # 断链仍须核对其指向，不能将越界的父目录伪装为可选文件缺失。
            if not Path(os.path.realpath(file_path.parent)).is_relative_to(allowed_root):
                raise StableSourceReadError("outside_allowed_root", f"来源路径越过允许根目录: uri={uri}")
            entry = file_path.lstat()
            if stat_module.S_ISLNK(entry.st_mode) or (
                getattr(entry, "st_file_attributes", 0) & stat_module.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise StableSourceReadError("symlink_rejected", f"来源路径是符号链接或重解析点，拒绝跟随: uri={uri}")
            if not stat_module.S_ISREG(entry.st_mode):
                raise StableSourceReadError("not_regular_file", f"来源不是普通文件: uri={uri}")
            fd = os.open(file_path, open_flags)
        except FileNotFoundError as error:
            if handle.allow_missing:
                # 缺失是可选来源的真实观察状态；与存在但为空的 byte revision 分离。
                return ObservedSourceRevision(
                    source_id=handle.descriptor.source_id,
                    revision="sha256:" + hashlib.sha256(canonical_json_bytes({
                        "source_id":handle.descriptor.source_id, "presence":"absent",
                    })).hexdigest(),
                    revision_kind="file_absence", content="", byte_length=0, exists=False,
                )
            raise StableSourceReadError(
            "missing", f"来源文件不存在: uri={uri}"
            ) from error
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise StableSourceReadError(
                "symlink_rejected",
                f"打开时检测到符号链接(O_NOFOLLOW): uri={uri}",
                ) from error
            raise StableSourceReadError(
                "read_failed",
                f"来源文件打开失败: uri={uri}, error={type(error).__name__}, errno={error.errno}",
            ) from error
        try:
            st_first = os.fstat(fd)
            # Windows 无 O_NOFOLLOW，POSIX 也可能替换中间目录。读取前核对实际打开的对象。
            if not os.path.samestat(entry, st_first) or not Path(
                os.path.realpath(file_path.parent, strict=True)
            ).is_relative_to(allowed_root):
                raise StableSourceReadError("unstable_read", f"打开时来源路径发生变化: uri={uri}")
            if st_first.st_size > MAX_STABLE_READ_BYTES:
                raise StableSourceReadError(
                "oversize",
                f"来源文件 {st_first.st_size} 字节超过固定上限 {MAX_STABLE_READ_BYTES}: uri={uri}",
                )
            if before_watch is not None and before_watch.file_stamp == _file_stamp(st_first):
                return before_watch
            last_error: StableSourceReadError | None = None
            for _attempt in range(STABLE_READ_ATTEMPTS):
                first = self._read_all(fd, st_first.st_size)
                st_between = os.fstat(fd)
                second = self._read_all(fd, st_between.st_size)
                st_after = os.fstat(fd)
                stamp = _file_stamp(st_after)
                if not _file_stamp(st_first) == _file_stamp(st_between) == stamp:
                    last_error = StableSourceReadError(
                    "unstable_read",
                    f"来源文件在读取期间持续变化: uri={uri}",
                    )
                    continue
                if first != second:
                    last_error = StableSourceReadError(
                    "unstable_read", f"双读内容不一致: uri={uri}"
                    )
                    continue
                try:
                    content = first.decode("utf-8")
                except UnicodeDecodeError as error:
                    raise StableSourceReadError(
                    "invalid_utf8", f"来源文件不是有效 UTF-8: uri={uri}"
                    ) from error
                digest = hashlib.sha256(first).hexdigest()
                return ObservedSourceRevision(
                source_id=handle.descriptor.source_id,
                revision=f"sha256:{digest}",
                revision_kind="file_byte_hash",
                content=content,
                byte_length=len(first),
                file_stamp=stamp,
                )
            assert last_error is not None
            raise last_error
        except OSError as error:
            raise StableSourceReadError(
                "read_failed",
                f"来源文件读取失败: uri={uri}, error={type(error).__name__}, errno={error.errno}",
            ) from error
        finally:
            os.close(fd)

    @staticmethod
    def _read_all(fd: int, size: int) -> bytes:
        chunks: list[bytes] = []
        offset = 0
        os.lseek(fd, 0, os.SEEK_SET)
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
            offset += len(chunk)
            if offset > size:
            # 读取超过 signature 声明的大小:留给 signature 比对判定不稳定。
                break
        return b"".join(chunks)


class SourceReconciler:
    """已知来源的有界 reconcile:发布不可变 ObservedSourceRevision。

    - reconcile/reconcile_all 只处理已登记 handle,不扫描目录;
    - 文件失败时保留上一份 valid revision 并标记 unavailable。
    """

    def __init__(
        self,
        *,
        handles: Mapping[str, ObservedSourceHandle] | None = None,
        notify: Callable[[ObservedSourceRevision], None] | None = None,
    ) -> None:
        self._reader = StableSourceReader()
        self._handles: dict[str, ObservedSourceHandle] = dict(handles or {})
        self._revisions: dict[str, ObservedSourceRevision] = {}
        self._notify = notify

    def bind_handle(self, handle: ObservedSourceHandle) -> None:
        """登记或重绑来源 handle(重启重建入口);重复绑定同一 identity 幂等。"""
        source_id = handle.descriptor.source_id
        existing = self._handles.get(source_id)
        if existing is not None and existing != handle:
            raise mark_source_rejection(ValueError(f"来源 handle 绑定冲突: source_id={source_id}"))
        self._handles[source_id] = handle

    def reconcile(self, source_id: str, *, watch_ready: bool = False) -> ObservedSourceRevision:
        handle = self._handles.get(source_id)
        if handle is None:
            raise KeyError(f"来源尚未登记: source_id={source_id}")
        try:
            if watch_ready:
                revision = self._reader.read(handle, before_watch=self._revisions.get(source_id))
            else:
                revision = self._reader.read(handle)
        except StableSourceReadError as error:
            revision = self._retain_previous(source_id, error)
        self._store_and_notify(revision)
        return revision

    def reconcile_all(self) -> tuple[ObservedSourceRevision, ...]:
        """对全部已登记来源做一次有界 reconcile(不扫描、不递归)。"""
        return tuple(self.reconcile(source_id) for source_id in tuple(self._handles))

    def observed_revision(self, source_id: str) -> ObservedSourceRevision:
        revision = self._revisions.get(source_id)
        if revision is None:
            raise KeyError(f"来源尚未完成首次 reconcile: source_id={source_id}")
        return revision

    def _retain_previous(
        self,
        source_id: str,
        error: StableSourceReadError,
    ) -> ObservedSourceRevision:
        previous = self._revisions.get(source_id)
        previous_valid = previous is not None and (
            previous.available or previous.retained_revision is not None
        )
        retained = previous.revision if previous_valid else None
        return ObservedSourceRevision(
        source_id=source_id,
        revision=retained or "",
        revision_kind=previous.revision_kind if previous_valid else "file_byte_hash",
        content=previous.content if previous_valid else "",
        byte_length=previous.byte_length if previous_valid else 0,
        available=False,
        error=f"{error.reason_code}: {error}",
        error_code=error.reason_code,
        retained_revision=retained,
        exists=error.reason_code != "missing",
        )

    def _store_and_notify(self, revision: ObservedSourceRevision) -> None:
        previous = self._revisions.get(revision.source_id)
        self._revisions[revision.source_id] = revision
        if self._notify is None:
            return
        if previous is not None and (previous.revision, previous.available) == (
        revision.revision,
        revision.available,
        ):
            return
        self._notify(revision)


__all__ = [
    "MAX_STABLE_READ_BYTES",
    "STABLE_READ_ATTEMPTS",
    "ObservedSourceDescriptor",
    "ObservedSourceHandle",
    "ObservedSourceRevision",
    "SourceReconciler",
    "StableSourceReadError",
    "StableSourceReader",
    "is_source_rejection",
    "mark_source_rejection",
]
