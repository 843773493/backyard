from __future__ import annotations

import _sqlite3
import ctypes
import os
import re
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from importlib.resources import files
from pathlib import Path
from typing import BinaryIO, Final, Self
from urllib.parse import quote
from uuid import uuid4

import portalocker

from app.core.config_migration_guard import require_settled_config_migration
from app.core.failures import failure_detail
from app.core.filesystem import fsync_directory, fsync_file, native_io_path

SQLITE_BUSY_TIMEOUT_MS: Final = 5000


@contextmanager
def sqlite_transaction(
    connection: sqlite3.Connection,
    *,
    begin: Callable[[], object],
    isolate_connection: Callable[[BaseException], None],
) -> Iterator[sqlite3.Connection]:
    """在原 owner 持锁期间结算一次事务；开启失败时外层事务仍归原调用者。"""
    begin()
    try:
        yield connection
        connection.execute("COMMIT")
    except BaseException as error:
        try:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
        except BaseException as rollback_error:  # noqa: BLE001 — 回滚失败也要隔离连接并保留首错。
            error.add_note(f"SQLite 事务回滚失败: {rollback_error!r}")
            try:
                isolate_connection(rollback_error)
            except BaseException as close_error:  # noqa: BLE001 — 关闭次错附于事务首错。
                error.add_note(f"SQLite 连接关闭失败: {close_error!r}")
        raise


@lru_cache
def load_sql(package: str, resource: str) -> str:
    """复用随进程版本固定的 SQL 资产，首次读取失败直接报错。"""
    return files(package).joinpath(resource).read_text(encoding="utf-8")


def backup_sqlite_for_upgrade(path: Path, version: int) -> Path:
    """调用方持写事务期间，备份原库及已提交的 WAL。"""
    backup = path.with_name(f"{path.name}.v{version}-{uuid4().hex}.bak")
    native_io_path(backup).touch(mode=0o600, exist_ok=False)
    with (closing(sqlite3.connect(sqlite_file_uri(path) + "?mode=ro", uri=True)) as source,
          closing(sqlite3.connect(sqlite_file_uri(backup), uri=True)) as target):
        source.backup(target)
    fsync_file(backup)
    fsync_directory(backup.parent)
    return backup


def _execute_migration_sql(connection: sqlite3.Connection, script: str) -> None:
    # executescript 会隐式提交；使用 SQLite 自身的语句边界识别保留外层事务。
    pending: list[str] = []
    for character in script:
        pending.append(character)
        if character == ";" and sqlite3.complete_statement("".join(pending)):
            connection.execute("".join(pending))
            pending.clear()
    if remainder := "".join(pending).strip():
        connection.execute(remainder)


class _SQLiteVFSHeader(ctypes.Structure):
    """SQLite VFS 稳定头部；读取 mxPathname 所需的最小 ABI 前缀。"""

    _fields_ = [
        ("iVersion", ctypes.c_int),
        ("szOsFile", ctypes.c_int),
        ("mxPathname", ctypes.c_int),
    ]


def _sqlite_runtime_failure(
    path: object, reason: str, stage: str, error: BaseException,
) -> str:
    """原生位置和日志次错留原原因，全部调用方使用同一诊断出口。"""
    note = f"SQLite 运行时位置: {path}"
    if note not in getattr(error, "__notes__", ()):
        error.add_note(note)
    label = f"{reason}: artifact=sqlite_runtime, sqlite_version={sqlite3.sqlite_version}"
    if isinstance(error, sqlite3.Error) and hasattr(error, "sqlite_errorname"):
        label += f", sqlite_errorname={error.sqlite_errorname}"
    return failure_detail(error, stage=stage, label=label, include_reason=False)


@contextmanager
def _sqlite_access(path: Path, stage: str) -> Iterator[None]:
    """只在原生访问点分离公开事实与原异常，不包装已核定的规则拒绝。"""
    try:
        yield
    except (OSError, sqlite3.Error) as error:
        detail = _sqlite_runtime_failure(path, "SQLite 原生访问失败", stage, error)
        if isinstance(error, OSError):
            winerror = getattr(error, "winerror", None)
            if winerror is not None:
                raise type(error)(error.errno, detail, None, winerror) from error
            raise type(error)(error.errno, detail) from error
        projected = type(error)(detail)
        for name in ("sqlite_errorcode", "sqlite_errorname"):
            if hasattr(error, name):
                setattr(projected, name, getattr(error, name))
        raise projected from error


def sqlite_vfs_max_pathname() -> int:
    """返回当前 Python SQLite 默认 VFS 的路径上限，能力不可用时明确报错。"""
    extension_path = getattr(_sqlite3, "__file__", None)
    if _sqlite3.__spec__ is not None and _sqlite3.__spec__.origin == "built-in":
        # standalone Python 隐藏了静态 SQLite 符号；扩展通过当前连接提供的
        # SQLite API 查询同一 VFS，不能加载系统中另一份 SQLite 代替它。
        probe = files("app.core").joinpath("sqlite_vfs_probe.so")
        try:
            with closing(sqlite3.connect(":memory:")) as connection:
                connection.enable_load_extension(True)
                try:
                    connection.load_extension(str(probe))
                finally:
                    connection.enable_load_extension(False)
                return int(connection.execute("SELECT backyard_vfs_max_pathname()").fetchone()[0])
        except sqlite3.Error as error:
            projected = type(error)(_sqlite_runtime_failure(probe, "当前 SQLite 原生 VFS 探针失败", "vfs_probe", error))
            for name in ("sqlite_errorcode", "sqlite_errorname"):
                if hasattr(error, name):
                    setattr(projected, name, getattr(error, name))
            raise projected from error
    if not isinstance(extension_path, str) or not extension_path:
        reason = "无法定位当前 Python SQLite 扩展，不能读取默认 VFS mxPathname"
        error = RuntimeError(reason)
        raise RuntimeError(_sqlite_runtime_failure(
            extension_path, reason, "vfs_extension", error,
        )) from error
    try:
        if os.name == "nt":
            # CPython 的 Windows 扩展从已加载的 sqlite3.dll 导入符号；
            # 不从 PATH 搜索并加载另一份 SQLite，否则会查询错误的 VFS 注册表。
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            get_module = kernel.GetModuleHandleW
            get_module.argtypes = [ctypes.c_wchar_p]
            get_module.restype = ctypes.c_void_p
            handle = get_module("sqlite3.dll")
            if not handle:
                raise ctypes.WinError(ctypes.get_last_error())
            native_sqlite = ctypes.CDLL("sqlite3.dll", handle=handle)
        else:
            native_sqlite = ctypes.CDLL(extension_path)
    except OSError as error:
        raise RuntimeError(_sqlite_runtime_failure(
            extension_path, "无法加载当前 Python SQLite 扩展以读取默认 VFS mxPathname", "vfs_extension", error,
        )) from error
    try:
        find_vfs = native_sqlite.sqlite3_vfs_find
    except AttributeError as error:
        raise RuntimeError(_sqlite_runtime_failure(
            extension_path, "当前 Python SQLite 未导出 sqlite3_vfs_find，不能读取默认 VFS mxPathname", "vfs_symbol", error,
        )) from error
    find_vfs.argtypes = [ctypes.c_char_p]
    find_vfs.restype = ctypes.POINTER(_SQLiteVFSHeader)
    header = find_vfs(None)
    if not header:
        reason = "当前 Python SQLite 未注册默认 VFS，不能校验数据库路径"
        error = RuntimeError(reason)
        raise RuntimeError(_sqlite_runtime_failure(
            extension_path, reason, "vfs_header", error,
        )) from error
    value = header.contents
    if value.iVersion < 1 or value.szOsFile < 0 or value.mxPathname < 1:
        reason = (
            "当前 Python SQLite 默认 VFS 头部字段非法，不能校验数据库路径: "
            f"iVersion={value.iVersion}, szOsFile={value.szOsFile}, mxPathname={value.mxPathname}"
        )
        error = RuntimeError(reason)
        raise RuntimeError(_sqlite_runtime_failure(
            extension_path, reason, "vfs_header", error,
        )) from error
    return value.mxPathname


def sqlite_file_uri(database_path: Path) -> str:
    """编码实际交给 VFS 的原生路径；查询参数由连接 owner 显式附加。"""
    # Windows 扩展路径必须作为 URI 路径编码，不能由 as_uri 把 ? 当作 authority。
    return "file:" + quote(str(native_io_path(database_path.absolute())), safe="/:")


def validate_sqlite_path_budget(database_path: Path) -> None:
    """校验 SQLite 主库及 rollback/WAL sidecar 的绝对 UTF-8 路径预算。"""
    if not isinstance(database_path, Path):
        raise TypeError("database_path 必须是 Path")
    try:
        absolute_path = database_path.expanduser().resolve()
    except OSError as error:
        detail = _sqlite_runtime_failure(database_path, "SQLite 数据库路径解析失败", "path_resolve", error)
        winerror = getattr(error, "winerror", None)
        if winerror is not None:
            raise type(error)(error.errno, detail, None, winerror) from error
        raise type(error)(error.errno, detail) from error
    except RuntimeError as error:
        raise RuntimeError(_sqlite_runtime_failure(
            database_path, "SQLite 数据库路径解析失败", "path_resolve", error,
        )) from error
    validate_resolved_sqlite_path_budget(absolute_path)


def validate_resolved_sqlite_path_budget(resolved: Path) -> None:
    """已完成路径解析的连接直接检查同一个 VFS 路径，避免重复遍历父目录。"""
    if not resolved.is_absolute():
        raise ValueError("SQLite 路径必须已解析为绝对路径")
    absolute_path = native_io_path(resolved)
    maximum = sqlite_vfs_max_pathname()
    for suffix in ("", "-journal", "-wal", "-shm"):
        candidate = f"{absolute_path}{suffix}"
        path_bytes = len(candidate.encode("utf-8"))
        if path_bytes > maximum:
            reason = (
                "SQLite 绝对路径超出当前默认 VFS 预算: "
                f"component={suffix or 'main'}, bytes={path_bytes}, mxPathname={maximum}"
            )
            error = ValueError(reason)
            raise ValueError(_sqlite_runtime_failure(
                candidate, reason, "path_budget", error,
            )) from error

# 迁移文本里的建表/删表语句；用于把「已登记应用的迁移」绑定到它应建出的表。
_CREATE_TABLE_PATTERN: Final = re.compile(
    r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z_][A-Za-z0-9_]*)",
    re.IGNORECASE,
)
_DROP_TABLE_PATTERN: Final = re.compile(
    r"DROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?([A-Za-z_][A-Za-z0-9_]*)",
    re.IGNORECASE,
)


def _required_tables(
    migrations: tuple[Migration, ...],
    current: int,
) -> tuple[str, ...]:
    """返回已登记应用的迁移理应留在库中的表。

    只统计第 ``1..current`` 号迁移建出、且未被后续迁移删除的表；后续版本
    建的表由各自的迁移负责，不在此要求。
    """
    created: list[str] = []
    dropped: set[str] = set()
    for migration in migrations[:current]:
        if not isinstance(migration, str):
            continue
        created.extend(_CREATE_TABLE_PATTERN.findall(migration))
        dropped.update(_DROP_TABLE_PATTERN.findall(migration))
    required: list[str] = []
    required_table_names: set[str] = set()
    for table in created:
        if table in dropped or table in required_table_names:
            continue
        required.append(table)
        required_table_names.add(table)
    return tuple(required)


def utc_now_text() -> str:
    return datetime.now(UTC).isoformat()


# 一次迁移可以是一条 DDL/迁移 SQL 文本，也可以是需要过程化判定（读旧表、
# 校验一致性、按行重建）的 Python 回调；二者都在同一事务内与 schema_migrations
# 登记一起提交。回调只接收一个连接，不接收其它上下文。
Migration = str | Callable[[sqlite3.Connection], None]


@dataclass(frozen=True, slots=True)
class SQLiteDiagnostics:
    path: str
    schema_version: int
    applied_migrations: tuple[int, ...]
    journal_mode: str
    owner_process_id: int


class SQLiteProcessOwnership:
    """限制一个本地状态库只由一个应用进程持有。"""

    def __init__(self, database_path: Path) -> None:
        self._lock_path = database_path.with_name(f".{database_path.name}.lock")
        self._lock_handle: BinaryIO | None = None
        self._locked = False

    @contextmanager
    def _io(self, stage: str) -> Iterator[None]:
        """原生锁错误保留类型与错误码，完整位置只写入诊断。"""
        try:
            yield
        except portalocker.AlreadyLocked as error:
            raise RuntimeError(_sqlite_runtime_failure(
                self._lock_path, "SQLite 状态库已被另一个进程占用", stage, error,
            )) from error
        except (OSError, portalocker.LockException) as error:
            detail = _sqlite_runtime_failure(
                self._lock_path, "SQLite 进程所有权锁 I/O 失败", stage, error,
            )
            if isinstance(error, OSError):
                winerror = getattr(error, "winerror", None)
                if winerror is not None:
                    raise type(error)(error.errno, detail, None, winerror) from error
                raise type(error)(error.errno, detail) from error
            raise type(error)(detail) from error

    def acquire(self) -> None:
        with self._io("ownership_open"):
            native_io_path(self._lock_path.parent).mkdir(parents=True, exist_ok=True)
            handle = native_io_path(self._lock_path).open("a+b")
        try:
            with self._io("ownership_acquire"):
                handle.seek(0, os.SEEK_END)
                if handle.tell() == 0:
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                portalocker.lock(
                    handle, portalocker.LOCK_EX | portalocker.LOCK_NB
                )
        except BaseException:
            with self._io("ownership_close"):
                handle.close()
            raise
        self._lock_handle = handle
        self._locked = True

    def release(self) -> None:
        handle = self._lock_handle
        if handle is None:
            return
        try:
            if self._locked:
                with self._io("ownership_release"):
                    portalocker.unlock(handle)
                self._locked = False
        finally:
            try:
                with self._io("ownership_close"):
                    handle.close()
            finally:
                # 原生关闭可能在释放前失败，原 owner 必须保留句柄供显式重试；
                # 已成功解锁则不再解锁，避免 Windows 拒绝重复释放。
                if handle.closed:
                    self._lock_handle = None
                    self._locked = False


class IdleSQLiteConnection:
    """只留一个已结束事务的连接。并行调用独占各自的连接，归还时不排队。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._closed = False
        self._idle: tuple[Path, int, int, sqlite3.Connection] | None = None

    @contextmanager
    def borrow(
        self, path: Path, connect: Callable[[], sqlite3.Connection],
        release: Callable[[sqlite3.Connection], None] = sqlite3.Connection.close,
    ) -> Iterator[sqlite3.Connection]:
        info = native_io_path(path).stat()
        identity = path, info.st_dev, info.st_ino
        with self._lock:
            idle, self._idle = self._idle, None
        if idle is not None and idle[:3] != identity:
            release(idle[3])
            idle = None
        connection = idle[3] if idle else connect()
        try:
            yield connection
        except BaseException:
            release(connection)
            raise
        with self._lock:
            if info.st_ino and not self._closed and self._idle is None and not connection.in_transaction:
                self._idle = (*identity, connection)
                return
        release(connection)

    def close(self, release: Callable[[sqlite3.Connection], None] = sqlite3.Connection.close) -> None:
        with self._lock:
            self._closed = True
            idle, self._idle = self._idle, None
        if idle is not None:
            release(idle[3])


class SQLiteStateDatabase:
    """提供带迁移、WAL、外键和诊断的本地 SQLite 基础设施。"""

    def __init__(
        self,
        *,
        path: Path,
        schema_version: int,
        migrations: tuple[Migration, ...],
        allow_shared_processes: bool = False,
        require_current: bool = False,
        minimum_version: int = 0,
        validate_source: Callable[[sqlite3.Connection, int], None] | None = None,
    ) -> None:
        if schema_version != len(migrations):
            raise ValueError("SQLite schema_version 必须等于迁移数量")
        self.path = path.expanduser().resolve()
        self._schema_version = schema_version
        self._migrations = migrations
        self._ownership = SQLiteProcessOwnership(self.path)
        self._allow_shared_processes = allow_shared_processes
        self._closed = False
        self._idle = IdleSQLiteConnection()
        validate_sqlite_path_budget(self.path)
        with _sqlite_access(self.path, "database_directory"):
            native_io_path(self.path.parent).mkdir(parents=True, exist_ok=True)
        # 构造期任一步骤失败都必须归还进程所有权锁：异常对象会连同
        # traceback 一起被调用方长期持有，锁 fd 若随之存活，调用方重试
        # 同一路径时只会看到「已被另一个进程占用」，真实迁移错误被掩盖。
        acquired = False
        try:
            if not self._allow_shared_processes:
                self._ownership.acquire()
                acquired = True
            # 离线发布使用同一 owner 锁；启动必须在取得锁后核对迁移屏障。
            require_settled_config_migration(self.path)
            if require_current:
                self._check_current_schema()
            else:
                self._initialize(minimum_version, validate_source)
        except BaseException:
            if acquired:
                self._ownership.release()
            raise

    def _connect(self, *, read_only: bool = False) -> sqlite3.Connection:
        if self._closed:
            error = RuntimeError("SQLite 状态库已关闭")
            raise RuntimeError(_sqlite_runtime_failure(self.path, "SQLite 状态库已关闭", "connection", error)) from error
        with _sqlite_access(self.path, "connection_open"):
            connection = sqlite3.connect(
                sqlite_file_uri(self.path) + ("?mode=ro" if read_only else ""), uri=True,
                timeout=SQLITE_BUSY_TIMEOUT_MS / 1000,
                isolation_level=None,
                check_same_thread=False,
            )
        # 成功交付才转移所有权；准备、诊断或取消失败均关闭本次未发布连接。
        with ExitStack() as pending:
            pending.callback(self._close_connection, connection)
            with _sqlite_access(self.path, "connection_prepare"):
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA foreign_keys = ON")
                connection.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
                if read_only:
                    pending.pop_all()
                    return connection
                journal_mode = str(connection.execute("PRAGMA journal_mode = WAL").fetchone()[0])
            if journal_mode.lower() != "wal":
                pending.close()
                reason = f"SQLite 无法启用 WAL: journal_mode={journal_mode}"
                error = RuntimeError(reason)
                raise RuntimeError(_sqlite_runtime_failure(
                    self.path, reason, "journal_mode", error,
                )) from error
            with _sqlite_access(self.path, "connection_prepare"):
                connection.execute("PRAGMA synchronous = NORMAL")
            pending.pop_all()
            return connection

    def _close_connection(self, connection: sqlite3.Connection) -> None:
        """本 owner 回收的连接共用同一原生关闭与诊断边界。"""
        # TODO：原生关闭在释放前失败时，需由原 owner 保留句柄并提供显式重试；当前拒绝不证明释放。
        with _sqlite_access(self.path, "connection_close"):
            connection.close()

    def _check_current_schema(self) -> None:
        with closing(self._connect(read_only=True)) as connection:
            connection.execute("BEGIN")
            if self.read_registered_schema_version(connection, path=self.path, target=self._schema_version) != self._schema_version:
                raise RuntimeError(f"维护要求 SQLite 已处于当前结构，保留原件: {self.path}")
            self.require_migrated_tables(connection, self._schema_version, path=self.path, migrations=self._migrations)

    @classmethod
    def preview_upgrade(
        cls, path: Path, migrations: tuple[Migration, ...], *,
        validate_source: Callable[[sqlite3.Connection, int], None] | None = None,
    ) -> int | None:
        """用原 owner 的账本和结构规则预检，不创建、迁移或修复数据库。"""
        if not path.exists():
            return None
        with closing(sqlite3.connect(sqlite_file_uri(path) + "?mode=ro", uri=True)) as connection:
            connection.execute("BEGIN")
            current = cls.read_registered_schema_version(connection, path=path, target=len(migrations))
            cls.require_migrated_tables(connection, current, path=path, migrations=migrations)
            if current < len(migrations) and validate_source is not None:
                validate_source(connection, current)
        return current if current < len(migrations) else None

    @staticmethod
    def read_registered_schema_version(connection: sqlite3.Connection, *, path: Path, target: int) -> int:
        ledger = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone()
        applied = tuple(row[0] for row in connection.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        )) if ledger else ()
        if not applied and connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' AND name!='schema_migrations' LIMIT 1"
        ).fetchone():
            reason, stage = "SQLite 迁移来源未知，现有对象没有已登记版本，原件保留", "migration_ledger"
        elif any(type(version) is not int or version < 1 for version in applied):
            reason, stage = f"SQLite 迁移账本版本未知: applied={applied}", "migration_ledger"
        else:
            current = applied[-1] if applied else 0
            if current > target:
                reason = f"SQLite 迁移账本版本未知，schema 版本高于当前程序支持范围: current={current}, supported={target}"
                stage = "schema_version"
            elif applied != tuple(range(1, current + 1)):
                missing = tuple(sorted(set(range(1, current + 1)) - set(applied)))
                reason, stage = f"SQLite 迁移账本被外部改写，缺少已声明应用的版本: applied={applied}, missing={missing}", "migration_ledger"
            else:
                return current
        error = RuntimeError(reason)
        raise RuntimeError(_sqlite_runtime_failure(path, reason, stage, error)) from error

    def _initialize(
        self, minimum_version: int, validate_source: Callable[[sqlite3.Connection, int], None] | None,
    ) -> None:
        def require_version(current: int) -> None:
            if current < minimum_version:
                reason = f"SQLite 低于已发布版本，保留原件: current={current}, minimum={minimum_version}"
                error = RuntimeError(reason)
                raise RuntimeError(_sqlite_runtime_failure(self.path, reason, "schema_version", error)) from error

        if not self.path.exists():
            require_version(0)
        else:
            # 来源版本错误须在修改 journal mode 或建立迁移账本前被拒绝。
            with closing(self._connect(read_only=True)) as source, _sqlite_access(self.path, "initialize"):
                source.execute("BEGIN")
                current = self.read_registered_schema_version(source, path=self.path, target=self._schema_version)
                require_version(current)
                self.require_migrated_tables(source, current, path=self.path, migrations=self._migrations)
        connection = self._connect()
        try:
            with _sqlite_access(self.path, "initialize"):
                connection.execute("BEGIN IMMEDIATE")
                current = self.read_registered_schema_version(connection, path=self.path, target=self._schema_version)
                require_version(current)
                connection.execute(load_sql(__package__, "sqlite_state.sql"))
                if current:
                    self.require_migrated_tables(connection, current, path=self.path, migrations=self._migrations)
                # 在写事务内复核预检依赖的业务事实，避免两次打开之间的写入被迁移覆盖。
                if validate_source is not None:
                    validate_source(connection, current)
                if current == self._schema_version:
                    connection.commit()
                    return
                if current and self._allow_shared_processes:
                    raise RuntimeError("SQLite 旧结构不能在新旧服务共享运行时升级；请沿 Launcher 正常停止并重启服务")
                try:
                    backup = backup_sqlite_for_upgrade(self.path, current) if current else None
                    for version, migration in enumerate(self._migrations, start=1):
                        if version <= current:
                            continue
                        if isinstance(migration, str):
                            _execute_migration_sql(connection, migration)
                        else:
                            migration(connection)
                        connection.execute(
                            "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                            (version, utc_now_text()),
                        )
                    self.require_migrated_tables(connection, self._schema_version, path=self.path, migrations=self._migrations)
                    if backup is not None:
                        integrity = tuple(row[0] for row in connection.execute("PRAGMA integrity_check"))
                        foreign_keys = connection.execute("PRAGMA foreign_key_check").fetchall()
                        if integrity != ("ok",) or foreign_keys:
                            raise RuntimeError(
                                f"SQLite 升级校验失败，服务不开放写入；原件: {backup}; "
                                f"integrity={integrity}, foreign_keys={foreign_keys}"
                            )
                    connection.commit()
                except BaseException:
                    connection.rollback()
                    raise
        finally:
            self._close_connection(connection)

    @staticmethod
    def require_migrated_tables(
        connection: sqlite3.Connection,
        current: int, *, path: Path, migrations: tuple[Migration, ...],
    ) -> None:
        """校验已登记迁移建出的表确实存在；缺表说明库被外部改写。

        绝不允许以“健康”姿态打开一个缺表的库：由于缺号迁移的建表语句会被
        ``version <= current`` 跳过，表会永久缺失，直到首次真实查询才以
        ``no such table`` 失败。缺表一律响亮失败并列出缺失表名。
        """
        required = _required_tables(migrations, current)
        if not required:
            return
        present = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        missing = [table for table in required if table not in present]
        if missing:
            reason = (
                "SQLite 迁移账本声明的表缺失，拒绝以缺表状态打开（库被"
                f"外部改写）: current={current}, missing={missing}"
            )
            error = RuntimeError(reason)
            raise RuntimeError(_sqlite_runtime_failure(
                path, reason, "migration_tables", error,
            )) from error

    def connection(self) -> sqlite3.Connection:
        return self._connect()

    def borrow(self) -> AbstractContextManager[sqlite3.Connection]:
        return self._idle.borrow(self.path, self._connect, self._close_connection)

    def diagnostics(self) -> SQLiteDiagnostics:
        connection = self._connect()
        try:
            with _sqlite_access(self.path, "diagnostics"):
                rows = connection.execute(
                    "SELECT version FROM schema_migrations ORDER BY version"
                ).fetchall()
                journal_mode = str(connection.execute("PRAGMA journal_mode").fetchone()[0])
                versions = tuple(int(row[0]) for row in rows)
                return SQLiteDiagnostics(
                    path=str(self.path),
                    schema_version=versions[-1] if versions else 0,
                    applied_migrations=versions,
                    journal_mode=journal_mode,
                    owner_process_id=os.getpid(),
                )
        finally:
            self._close_connection(connection)

    def close(self) -> None:
        self._closed = True
        try:
            self._idle.close(self._close_connection)
        finally:
            self._ownership.release()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
