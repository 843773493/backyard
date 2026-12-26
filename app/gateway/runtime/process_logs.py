from __future__ import annotations

import io
import json
import logging
import os
import re
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from threading import RLock
from uuid import uuid4

import portalocker
import psutil
from backyard_plugin_sdk.logging import (
    runtime_log_file_identity,
    runtime_log_path_identity,
)
from backyard_plugin_sdk.logging_contract import (
    RuntimeLogContract,
    load_runtime_log_contract,
)

from app.core.filesystem import (
    atomic_write,
    file_has_open_handles,
    native_io_path,
    open_append_for_security_check,
    open_private_file,
    require_private_file_access,
    restrict_private_path_access,
)
from app.gateway.runtime.process_groups import (
    _capture_posix_group_leader_start_marker,
    _posix_group_is_alive,
)

logger = logging.getLogger(__name__)
_OWNERSHIP_LOCK = RLock()


def runtime_log_id(path: Path) -> str:
    """沿原诊断入口定位日志，不把物理位置作为公开引用。"""
    return f"gateway:file:{path.name}"


@dataclass(frozen=True, slots=True)
class ProcessLogOwnership:
    path: Path
    owner_id: str
    file_identity: tuple[str, str] | None = None

    @property
    def record_path(self) -> Path:
        return self.path.with_name(self.path.name + ".owner.json")

    @contextmanager
    def guard(self) -> Iterator[None]:
        # 短临界区锁文件保持原 inode，不删除锁文件制造另一个锁域。
        guard_path = self.path.with_name(self.path.name + ".owner.lock")
        with _OWNERSHIP_LOCK:
            if guard_path.is_symlink() or self.record_path.is_symlink():
                raise RuntimeError("日志所有权文件不允许是符号链接")
            flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            with os.fdopen(os.open(native_io_path(guard_path), flags, 0o600), "a+b") as stream:
                require_private_file_access(guard_path, descriptor=stream.fileno())
                portalocker.lock(stream, portalocker.LOCK_EX | portalocker.LOCK_NB)
                yield

    def read(self) -> dict[str, object] | None:
        try:
            with open_private_file(self.record_path) as stream:
                payload = json.loads(stream.read().decode("utf-8"))
        except FileNotFoundError:
            return None
        if not isinstance(payload, dict) or payload.get("version") != 1:
            raise RuntimeError("进程日志所有权记录非法")
        return payload

    def writer_is_alive(self) -> bool:
        """调用方持有 guard，核对本路径的原写入者；不把未知归属当作已退出。"""
        previous = self.read()
        if previous is None:
            return False
        if previous.get("path") != str(self.path):
            raise RuntimeError(f"日志所有权路径不匹配: {self.path}")
        return _previous_writer_is_alive(previous)

    def write(self, payload: dict[str, object]) -> None:
        atomic_write(self.record_path, json.dumps(payload, ensure_ascii=False), sync_directory=False)

    def _owned(self) -> dict[str, object]:
        payload = self.read()
        if payload is None or payload.get("owner_id") != self.owner_id:
            raise RuntimeError("进程日志所有权已变化")
        return payload

    def begin_spawn(self) -> None:
        with self.guard():
            payload = self._owned()
            if payload.get("phase") != "controller":
                raise RuntimeError("进程日志不能重复交付子进程")
            self.write({**payload, "phase": "spawning"})

    def bind_process(self, pid: int, *, supervisor_pid: int | None = None) -> None:
        with self.guard():
            payload = self._owned()
            if payload.get("phase") != "spawning":
                raise RuntimeError("进程日志交付阶段不匹配")
            process = psutil.Process(pid)
            marker = _capture_posix_group_leader_start_marker(pid) if os.name == "posix" else None
            if os.name == "posix" and marker is None:
                raise RuntimeError("子进程已退出，无法确认日志写入组")
            process_record = {**payload, "phase": "process", "pid": pid,
                              "created_at": process.create_time(), "group_start_marker": marker}
            if supervisor_pid is not None:
                process_record["supervisor"] = {"pid": supervisor_pid, "created_at": psutil.Process(supervisor_pid).create_time()}
            self.write(process_record)

    def confirm_service_process(
        self, pid: int, created_at: float, *, root_pid: int, root_created_at: float,
    ) -> None:
        """原进程 owner 核实树归属后，原子冻结真实写入者与启动根。"""
        with self.guard():
            payload = self._owned()
            if (payload.get("phase") != "process" or payload.get("pid") != root_pid
                or payload.get("created_at") != root_created_at or "process_tree_root" in payload):
                raise RuntimeError("日志启动根身份已变化，拒绝确认服务写入者")
            self.write({**payload, "pid": pid, "created_at": created_at,
                        "process_tree_root": {"pid": root_pid, "created_at": root_created_at}})

    def process_tree_identity(self, pid: int) -> tuple[int, float, float]:
        """返回已登记的树根 PID、根创建时间和服务写入者创建时间。"""
        with self.guard():
            payload = self._owned()
            if payload.get("phase") != "process" or payload.get("pid") != pid:
                raise RuntimeError("受管进程日志写入者不匹配")
            writer_created_at = payload.get("created_at")
            # 无扩展字段的原记录只表示根与 writer 为同一进程，不推导未知后代。
            root = payload.get("process_tree_root", payload)
            if not isinstance(root, dict):
                raise TypeError("日志进程树根身份记录非法")
            root_pid, root_created_at = root.get("pid"), root.get("created_at")
            if (type(root_pid) is not int or root_pid <= 0
                or (type(root_created_at) is not int and type(root_created_at) is not float)
                or (type(writer_created_at) is not int and type(writer_created_at) is not float)):
                raise RuntimeError("日志进程树身份记录不完整")
            return root_pid, float(root_created_at), float(writer_created_at)

    def supervisor_identity(self) -> psutil.Process | None:
        with self.guard():
            return _process_for_identity(self._owned().get("supervisor"))

    def release(self) -> None:
        """只有原控制器或已核实整个进程组关闭的 owner 才可释放。"""
        with self.guard():
            payload = self.read()
            if payload is None:
                return
            if payload.get("owner_id") != self.owner_id:
                raise RuntimeError("进程日志所有权已变化")
            self.record_path.unlink()

    def discard(self) -> None:
        """构造失败时仍在原 guard 内，仅撤销本次写入。"""
        payload = self.read()
        if payload is not None and payload.get("owner_id") == self.owner_id:
            self.record_path.unlink()


class ProcessLogFile(io.TextIOWrapper):
    def __init__(self, descriptor: int, ownership: ProcessLogOwnership, sink: dict[str, str]):
        self.ownership = ownership
        self.sink = sink
        self.child_started = False
        self.ownership_released = False
        self._constructed = False
        self.descriptor = descriptor
        super().__init__(io.FileIO(descriptor, "a", closefd=False), encoding="utf-8")
        self._constructed = True

    def begin_spawn(self) -> None:
        if sys.platform != "win32":
            portalocker.lock(self.descriptor, portalocker.LOCK_EX | portalocker.LOCK_NB)
        self.ownership.begin_spawn()
        self.child_started = True

    def release_ownership(self) -> None:
        if not self.ownership_released:
            self.ownership.release()
            self.ownership_released = True

    def close(self) -> None:
        if not self._constructed or self.closed:
            return
        try:
            super().close()
        finally:
            os.close(self.descriptor)
        if not self.child_started:
            self.release_ownership()


def _process_for_identity(record: object) -> psutil.Process | None:
    if record is None:
        return None
    if not isinstance(record, dict) or type(record.get("pid")) is not int or not isinstance(record.get("created_at"), (int, float)):
        raise RuntimeError("原生监督器身份记录不完整")
    try:
        process = psutil.Process(record["pid"])
        return process if process.create_time() == record["created_at"] else None
    except psutil.NoSuchProcess:
        return None


def _previous_writer_is_alive(payload: dict[str, object]) -> bool:
    phase = payload.get("phase")
    if phase in {"stream", "spawning"}:
        path = Path(str(payload["path"]))
        if runtime_log_path_identity(path) != (payload.get("device"), payload.get("inode")):
            raise RuntimeError("原日志文件身份已变化，拒绝轮转")
        if sys.platform == "win32":
            return file_has_open_handles(path)
        with path.open("r+b") as probe:
            try:
                portalocker.lock(probe, portalocker.LOCK_EX | portalocker.LOCK_NB)
            except portalocker.exceptions.LockException:
                return True
        return False
    if (supervisor := _process_for_identity(payload.get("supervisor"))) is not None:
        try:
            if supervisor.status() not in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}:
                return True
        except psutil.NoSuchProcess:
            pass
    pid = payload.get("pid")
    created_at = payload.get("created_at")
    if type(pid) is not int or not isinstance(created_at, (int, float)):
        raise RuntimeError("日志写入者身份记录不完整")
    if phase == "process" and os.name == "posix":
        marker = payload.get("group_start_marker")
        if not isinstance(marker, (int, float)):
            raise RuntimeError("日志写入组身份记录不完整")
        return _posix_group_is_alive(pid, marker)
    try:
        process = psutil.Process(pid)
        same_process = process.create_time() == created_at
        alive = same_process and process.status() not in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}
    except psutil.NoSuchProcess:
        alive = False
    if phase == "controller":
        return alive
    if phase != "process":
        raise RuntimeError("日志所有权阶段非法")
    if not alive and sys.platform == "win32":
        # Windows 根退出不代表后代排空；独占打开可核实是否仍有继承句柄。
        return file_has_open_handles(Path(str(payload["path"])))
    return True


def _log_family_snapshot(files: set[Path]) -> dict[Path, tuple[int, int, int, int]]:
    """只取设备、inode、长度和修改时间；读取日志造成的 atime 变化不影响回收。"""
    snapshot = {}
    for file in sorted(files):
        try:
            metadata = file.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(metadata.st_mode):
            raise RuntimeError(f"受管日志必须是普通文件: {file}")
        snapshot[file] = (metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns)
    return snapshot


@dataclass(frozen=True, slots=True)
class ProcessLogStore:
    root: Path
    contract: RuntimeLogContract = field(default_factory=load_runtime_log_contract)

    def path_for(self, role: str, instance: str | int | None = None) -> Path:
        return self.contract.path_for(self.root, role, instance)

    def prune_inactive(self, *, max_bytes: int) -> int:
        """按实例整组回收超预算的旧日志；活动及本轮发生变化的文件保留。"""
        if max_bytes < 0:
            raise ValueError("旧实例日志预算不能小于零")
        groups: dict[Path, set[Path]] = {}
        for role, parts in self.contract.paths.items():
            if "{instance}" not in parts[-1]:
                continue
            directory = self.root.joinpath(*parts[:-1])
            if directory.is_symlink():
                raise RuntimeError(f"日志目录不允许是符号链接: {directory}")
            if not directory.exists():
                continue
            pattern = re.compile(re.escape(parts[-1]).replace(
                r"\{instance\}", r"(?P<instance>[A-Za-z0-9][A-Za-z0-9_-]*)",
            ) + r"(?:\.[1-9][0-9]*)?")
            for entry in directory.iterdir():
                if match := pattern.fullmatch(entry.name):
                    base = self.path_for(role, match["instance"]).absolute()
                    groups.setdefault(base, set()).add(entry.absolute())

        # 未超预算就不读取 owner、不核实进程，也不创建额外的 guard 文件。
        discovered_bytes = 0
        for files in groups.values():
            discovered_bytes += sum(item[2] for item in _log_family_snapshot(files).values())
            if discovered_bytes > max_bytes:
                break
        else:
            return 0

        inactive: list[tuple[int, Path, dict[Path, tuple[int, int, int, int]]]] = []
        total = 0
        for base, files in groups.items():
            files.update({base, *(base.with_name(f"{base.name}.{index}")
                for index in range(1, self.contract.archives + 1))})
            owner = ProcessLogOwnership(base, "")
            try:
                with owner.guard():
                    if owner.writer_is_alive():
                        continue
                    snapshot = _log_family_snapshot(files)
            except portalocker.exceptions.LockException:
                # 原 owner 正在交付或轮转，不与其争抢本轮回收。
                continue
            if snapshot:
                total += sum(item[2] for item in snapshot.values())
                inactive.append((max(item[3] for item in snapshot.values()), base, snapshot))

        removed = 0
        for _, base, snapshot in sorted(inactive, key=lambda item: (item[0], str(item[1]))):
            if total <= max_bytes:
                break
            owner = ProcessLogOwnership(base, "")
            try:
                with owner.guard():
                    if owner.writer_is_alive():
                        continue
                    if _log_family_snapshot(groups[base]) != snapshot:
                        continue
                    # 最后删除归属正文；稳定的 guard inode 不删除，避免制造两个锁域。
                    for file in snapshot:
                        file.unlink()
                        removed += 1
                    owner.record_path.unlink(missing_ok=True)
            except portalocker.exceptions.LockException:
                continue
            finally:
                total -= sum(item[2] for item in snapshot.values())
        return removed

    def open(
        self, role: str, instance: str | int | None = None, *, inherited_stream: bool = False,
    ) -> ProcessLogFile:
        log_path = self.path_for(role, instance)
        file_name = log_path.name
        stage = "create_directory"
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            stage = "directory_permissions"
            restrict_private_path_access(log_path.parent, is_directory=True)
            if log_path.is_symlink():
                logger.error("进程日志文件不允许是符号链接: %s", log_path)
                raise RuntimeError(f"进程日志文件不允许是符号链接: log={file_name}")
            ownership = ProcessLogOwnership(log_path.absolute(), uuid4().hex)
            stage = "ownership"
            with ownership.guard():
                if ownership.writer_is_alive():
                    raise RuntimeError("进程日志仍有活动写入者，拒绝重开或轮转")
                stage = "rotate"
                self._rotate_if_needed(log_path)
                flags = os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
                stage = "open"
                try:
                    descriptor = os.open(native_io_path(log_path), flags | os.O_CREAT | os.O_EXCL, 0o600)
                except FileExistsError:
                    descriptor = open_append_for_security_check(log_path)
                    existing = True
                else:
                    existing = False
                try:
                    if existing:
                        stage = "file_permissions"
                        require_private_file_access(log_path, descriptor=descriptor)
                    device, inode = runtime_log_file_identity(descriptor)
                    sink = {"path": str(ownership.path), "owner_id": ownership.owner_id,
                            "role": role, "source": "gateway", "device": device, "inode": inode}
                    stage = "ownership_record"
                    if inherited_stream:
                        # POSIX 的 flock 随打开描述继承；Windows 直接核对共享文件句柄。
                        if sys.platform != "win32":
                            portalocker.lock(descriptor, portalocker.LOCK_EX | portalocker.LOCK_NB)
                        writer = {"phase": "stream"}
                    else:
                        writer = {"phase": "controller", "pid": os.getpid(),
                                  "created_at": psutil.Process().create_time()}
                    ownership.write({"version": 1, **sink, **writer})
                    return ProcessLogFile(descriptor, ownership, sink)
                except BaseException as error:
                    try:
                        os.close(descriptor)
                        ownership.discard()
                    except (OSError, RuntimeError) as cleanup_error:
                        error.add_note(f"进程日志打开后收尾失败: {cleanup_error!r}")
                    raise
        except OSError as error:
            logger.exception("进程日志访问失败: root=%s log=%s stage=%s", self.root, file_name, stage)
            detail = f"进程日志访问失败: log={file_name}, stage={stage}, error_type={type(error).__name__}"
            winerror = getattr(error, "winerror", None)
            if winerror is not None:
                detail += f", winerror={winerror}"
            raise type(error)(error.errno, detail) from error

    def adopt(self, role: str, instance: str | int | None, proof: dict[str, object]) -> ProcessLogOwnership:
        sink = proof.get("log_sink")
        if not isinstance(sink, dict) or not isinstance(sink.get("owner_id"), str):
            raise TypeError("受管进程缺少已核实的日志去向")
        path = self.path_for(role, instance).absolute()
        ownership = ProcessLogOwnership(path, sink["owner_id"])
        try:
            restrict_private_path_access(path.parent, is_directory=True)
            with ownership.guard():
                payload = ownership._owned()
                if payload.get("phase") != "process" or payload.get("pid") != proof.get("pid"):
                    raise RuntimeError("受管进程日志写入者不匹配")
                for key in ("path", "owner_id", "role", "source", "device", "inode"):
                    if sink.get(key) != payload.get(key):
                        raise RuntimeError(f"受管进程日志去向不匹配: field={key}")
                if sink.get("path") != str(path) or not _previous_writer_is_alive(payload):
                    raise RuntimeError("受管进程日志写入者已变化")
                with open_private_file(path) as stream:
                    identity = runtime_log_file_identity(stream.fileno())
                    if identity != (sink.get("device"), sink.get("inode")):
                        raise RuntimeError("受管进程日志文件已被替换")
        except OSError as error:
            logger.exception("接管进程日志访问失败: role=%s path=%s", role, path)
            raise type(error)(error.errno, f"接管进程日志访问失败: role={role}, stage=adopt") from error
        return ProcessLogOwnership(path, ownership.owner_id, identity)

    def _rotate_if_needed(self, log_path: Path) -> None:
        if not log_path.exists():
            return
        if log_path.stat().st_size < self.contract.max_bytes:
            return
        for index in range(self.contract.archives - 1, 0, -1):
            source = log_path.with_name(f"{log_path.name}.{index}")
            target = log_path.with_name(f"{log_path.name}.{index + 1}")
            if source.is_symlink() or target.is_symlink():
                logger.error("进程日志轮转目标不允许是符号链接: source=%s target=%s", source, target)
                raise RuntimeError(
                    f"进程日志轮转目标不允许是符号链接: source={source.name} target={target.name}"
                )
            if source.exists():
                source.replace(target)
        rotated_path = log_path.with_name(f"{log_path.name}.1")
        if rotated_path.is_symlink():
            logger.error("进程日志轮转目标不允许是符号链接: %s", rotated_path)
            raise RuntimeError(f"进程日志轮转目标不允许是符号链接: log={rotated_path.name}")
        log_path.replace(rotated_path)
