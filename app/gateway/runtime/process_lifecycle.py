from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import subprocess
import sys
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TextIO

import httpx
from backyard_plugin_sdk.lifecycle import run_cleanup_shielded
from backyard_process_runtime import (
    OwnedProcess,
    open_linux_process_descriptor,
    process_supervisor_path,
    spawn_owned_process,
)

from app.gateway.runtime.process_groups import (
    ProcessStartMarker,
    _capture_posix_group_leader_start_marker,
    _posix_group_is_alive,
    _posix_group_leader_is_alive,
    _wait_until_closed,
)
from app.gateway.runtime.process_logs import ProcessLogFile, ProcessLogOwnership
from app.runtime.windows_process import process_working_directory

if TYPE_CHECKING:
    import psutil

logger = logging.getLogger(__name__)

WindowsProcessStartTimesByPid = dict[int, float]


async def wait_process_exit(pid: int, *, started_by: float | None = None) -> None:
    """等待已持有实例的系统退出通知；取消只释放等待，不终止进程。"""
    def original_process_still_exists() -> bool:
        if started_by is None:
            return True
        import psutil

        try:
            return psutil.Process(pid).create_time() <= started_by
        except psutil.NoSuchProcess:
            return False

    if os.name == "nt":
        import pywintypes
        import win32api
        import win32con
        import win32event

        try:
            process = win32api.OpenProcess(win32con.SYNCHRONIZE, False, pid)
        except pywintypes.error as error:
            if error.winerror == 87:  # 进程已退出，系统不再提供句柄。
                return
            raise
        try:
            original = original_process_still_exists()
            if original:
                cancelled = win32event.CreateEvent(None, True, False, None)
        except BaseException:
            win32api.CloseHandle(process)
            raise
        if not original:
            win32api.CloseHandle(process)
            return
        waiting = asyncio.create_task(asyncio.to_thread(win32event.WaitForMultipleObjects,
            [process, cancelled], False, win32event.INFINITE))
        try:
            await asyncio.shield(waiting)
        finally:
            win32event.SetEvent(cancelled)
            # 保留句柄直至实际等待返回，接管释放时也不会遗留 executor 线程。
            async def release() -> None:
                try:
                    await waiting
                finally:
                    win32api.CloseHandle(cancelled)
                    win32api.CloseHandle(process)

            await run_cleanup_shielded(release)
        return

    import select

    loop = asyncio.get_running_loop()
    exited = loop.create_future()
    queue = None
    descriptor = None
    try:
        if sys.platform == "darwin":
            queue = select.kqueue()
            queue.control([select.kevent(pid, filter=select.KQ_FILTER_PROC,
                flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT, fflags=select.KQ_NOTE_EXIT)], 0)
            descriptor = queue.fileno()
        else:
            descriptor = open_linux_process_descriptor(pid)
        if not original_process_still_exists():
            return
        def complete() -> None:
            if not exited.done():
                exited.set_result(None)

        loop.add_reader(descriptor, complete)
        await exited
    except ProcessLookupError:
        return
    finally:
        if descriptor is not None:
            loop.remove_reader(descriptor)
        if queue is not None:
            queue.close()
        elif descriptor is not None:
            os.close(descriptor)


class LoggedProcessCleanupError(RuntimeError):
    """启动后的回收失败仍携带实际进程和日志句柄，不能仅剩一个 PID。"""

    def __init__(self, process: subprocess.Popen[str] | OwnedProcess, log_file: TextIO):
        super().__init__(f"受管进程启动失败且未完成回收: pid={process.pid}")
        self.process = process
        self.log_file = log_file


def _windows_process_start_time(pid: int) -> float | None:
    import psutil

    try:
        return psutil.Process(pid).create_time()
    except psutil.NoSuchProcess:
        return None
    except psutil.Error as error:
        raise RuntimeError(
            f"读取 Windows 进程创建时间失败: pid={pid}: {error}"
        ) from error


def _capture_windows_process_tree(
    pid: int,
    *,
    expected_root_start_time: float | None,
) -> tuple[float | None, WindowsProcessStartTimesByPid]:
    import psutil

    children_by_parent: dict[int, list[tuple[int, float | None]]] = defaultdict(list)
    root_start_time: float | None = None
    try:
        # 先冻结创建时间，避免旧父子快照配上随后复用 PID 的新进程身份。
        process_infos = [
            process.info
            for process in psutil.process_iter(attrs=["pid", "create_time"])
        ]
        # TODO: psutil 提供公开批量父子关系接口后迁移；当前复用 children() 的快照，
        # 避免 Windows 每读取一个 ppid 都重新枚举整机进程。
        parent_pids = psutil._ppid_map()  # pyright: ignore[reportAttributeAccessIssue]
        for info in process_infos:
            process_pid = info["pid"]
            parent_pid = parent_pids.get(process_pid)
            process_start_time = info["create_time"]
            if process_pid == pid:
                if process_start_time is None:
                    raise RuntimeError(f"无法核实 Windows 受管进程身份: pid={pid}")
                root_start_time = process_start_time
            if process_pid is not None and parent_pid is not None:
                children_by_parent[parent_pid].append((process_pid, process_start_time))
    except psutil.Error as error:
        raise RuntimeError(f"读取 Windows 进程树失败: pid={pid}: {error}") from error

    if (
        expected_root_start_time is not None
        and root_start_time is not None
        and root_start_time != expected_root_start_time
    ):
        raise RuntimeError(f"Windows 受管进程 PID 已被替换: pid={pid}")

    descendant_start_times: WindowsProcessStartTimesByPid = {}
    pending_parents = [pid]
    visited = {pid}
    while pending_parents:
        parent_pid = pending_parents.pop()
        for child_pid, child_start_time in children_by_parent[parent_pid]:
            if child_pid in visited:
                continue
            if child_start_time is None:
                raise RuntimeError(
                    "无法核实 Windows 受管进程树成员身份: "
                    f"pid={child_pid}, parent_pid={parent_pid}"
                )
            visited.add(child_pid)
            pending_parents.append(child_pid)
            descendant_start_times[child_pid] = child_start_time
    return root_start_time, descendant_start_times


def _windows_process_tree_is_alive(
    descendant_start_times: WindowsProcessStartTimesByPid,
) -> bool:
    import psutil

    for pid, expected_start_time in tuple(descendant_start_times.items()):
        try:
            current_start_time = psutil.Process(pid).create_time()
        except psutil.NoSuchProcess:
            descendant_start_times.pop(pid)
            continue
        except psutil.Error as error:
            raise RuntimeError(
                f"核实 Windows 进程树成员失败: pid={pid}: {error}"
            ) from error
        if current_start_time != expected_start_time:
            descendant_start_times.pop(pid)
    return bool(descendant_start_times)


def _verify_windows_service_process(
    root_pid: int, root_start_time: float, pid: int, *,
    expected_service_start_time: float | None = None,
) -> tuple[float, WindowsProcessStartTimesByPid]:
    actual_root_start_time, descendants = _capture_windows_process_tree(
        root_pid, expected_root_start_time=root_start_time,
    )
    if actual_root_start_time != root_start_time:
        raise RuntimeError(f"Windows 受管进程根已退出: pid={root_pid}")
    service_start_time = root_start_time if pid == root_pid else descendants.get(pid)
    if service_start_time is None:
        raise RuntimeError(f"服务进程不属于受管进程树: pid={pid}, root_pid={root_pid}")
    if (expected_service_start_time is not None and service_start_time != expected_service_start_time
        or _windows_process_start_time(pid) != service_start_time
        or _windows_process_start_time(root_pid) != root_start_time):
        raise RuntimeError(f"Windows 服务进程身份在确认期间已变化: pid={pid}, root_pid={root_pid}")
    return service_start_time, descendants


def _terminate_windows_process_tree(
    descendant_start_times: WindowsProcessStartTimesByPid,
    *,
    force: bool,
) -> None:
    import psutil

    for pid, expected_start_time in tuple(descendant_start_times.items()):
        try:
            process = psutil.Process(pid)
            if process.create_time() != expected_start_time:
                descendant_start_times.pop(pid)
                continue
            if force:
                process.kill()
            else:
                process.terminate()
        except psutil.NoSuchProcess:
            descendant_start_times.pop(pid)
        except psutil.Error as error:
            raise RuntimeError(
                f"Windows 子进程终止失败: pid={pid}, force={force}: {error}"
            ) from error


def _windows_process_is_alive(pid: int) -> bool:
    """用系统进程 API 查询 Windows PID，避免周期性启动 tasklist 子进程。"""
    import psutil

    try:
        return psutil.pid_exists(pid)
    except psutil.Error as error:
        raise RuntimeError(f"Windows 进程状态查询失败: pid={pid}: {error}") from error


@dataclass(frozen=True, slots=True)
class ProcessCloseDeadline:
    """调用方已有的单调截止时间。线程排队和原生操作不能重新取得整段等待时间。"""

    graceful: float
    final: float
    accepted: bool

    def remaining(self, *, force: bool = False) -> float:
        now = time.monotonic()
        if now >= self.final:
            raise TimeoutError("进程关闭总期限已到，退出尚未核实")
        return min(5.0, self.final - now) if force else max(0.0, self.graceful - now)


class ManagedProcessHandle(Protocol):
    @property
    def pid(self) -> int: ...

    def is_alive(self) -> bool: ...

    def request_terminate(self) -> None: ...

    def close(self, *, timeout_seconds: float = 8) -> None: ...

    def release_if_exited(self) -> bool: ...

    def detach(self) -> None: ...


def _request_live_service_shutdown(
    request: Callable[[], int], is_service_alive: Callable[[], bool]
) -> int | None:
    if not is_service_alive():
        return None
    try:
        return request()
    except httpx.TransportError:
        # 服务可能在身份检查之后退出，剩余的原进程组仍须由启动 owner 结清。
        if is_service_alive():
            raise
        return None


@dataclass(slots=True)
class ManagedProcess:
    process: subprocess.Popen[str] | OwnedProcess
    log_file: object
    shutdown_request: Callable[[], int] | None = field(default=None, repr=False)
    _shutdown_grace_seconds: int | None = field(default=None, init=False, repr=False)
    close_failure: TimeoutError | None = field(default=None, init=False, repr=False)
    _leader_start_marker: ProcessStartMarker | None = field(
        default=None, init=False, repr=False
    )
    _group_closed: bool = field(default=False, init=False, repr=False)
    _windows_root_start_time: float | None = field(default=None, init=False, repr=False)
    _windows_descendant_start_times: WindowsProcessStartTimesByPid = field(
        default_factory=dict, init=False, repr=False
    )
    _windows_descendants_captured: bool = field(default=False, init=False, repr=False)
    _service_pid: int | None = field(default=None, init=False, repr=False)
    _service_start_time: float | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if os.name == "nt":
            self._windows_root_start_time = _windows_process_start_time(self.process.pid)
        elif not isinstance(self.process, OwnedProcess):
            self._leader_start_marker = _capture_posix_group_leader_start_marker(
                self.process.pid
            )

    @property
    def pid(self) -> int:
        return self._service_pid if self._service_pid is not None else self.process.pid

    def confirm_service_identity(self, pid: int) -> None:
        """健康合同完整通过后，冻结原树中经过 OS 核验的实际服务身份。"""
        if self._service_pid is not None:
            if pid != self._service_pid or not self.is_alive():
                raise RuntimeError("已确认的受管服务进程身份已变化")
            return
        if self.process.poll() is not None:
            raise RuntimeError("受管进程在服务身份确认前已退出")
        service_start_time = None
        if os.name == "nt":
            if self._windows_root_start_time is None:
                raise RuntimeError("Windows 受管进程缺少启动根身份")
            service_start_time, descendants = _verify_windows_service_process(
                self.process.pid, self._windows_root_start_time, pid,
            )
            # 即使后续日志确认失败，原 owner 仍须记住已观察到的后代并负责回收。
            self._windows_descendant_start_times.update(descendants)
            if pid != self.process.pid and isinstance(self.log_file, ProcessLogFile):
                self.log_file.ownership.confirm_service_process(
                    pid, service_start_time, root_pid=self.process.pid,
                    root_created_at=self._windows_root_start_time,
                )
        elif pid != self.process.pid:
            raise RuntimeError("服务进程身份与受管进程根不匹配")
        elif isinstance(self.process, OwnedProcess):
            self._leader_start_marker = _capture_posix_group_leader_start_marker(pid)
            if self._leader_start_marker is None:
                raise RuntimeError("受管服务在身份确认期间已退出")
        self._service_pid, self._service_start_time = pid, service_start_time

    def is_alive(self) -> bool:
        pid = self._service_pid
        if pid is None:
            return self.process.poll() is None
        if pid != self.process.pid:
            assert self._service_start_time is not None
            return _windows_process_tree_is_alive({pid: self._service_start_time})
        if self.process.poll() is not None:
            return False
        if not isinstance(self.process, OwnedProcess):
            return True
        # 监督器负责整组回收。原服务退出后，回收期间也应允许 owner 进入恢复流程。
        if os.name == "nt":
            assert self._service_start_time is not None
            return _windows_process_tree_is_alive({pid: self._service_start_time})
        return _posix_group_leader_is_alive(pid, self._leader_start_marker)

    def request_terminate(self) -> None:
        if not self._close_target_is_alive():
            return
        if self._shutdown_grace_seconds is not None:
            return
        if self.shutdown_request is not None:
            self._shutdown_grace_seconds = _request_live_service_shutdown(
                self.shutdown_request, self.is_alive
            )
            if self._shutdown_grace_seconds is not None:
                return
        try:
            self._terminate_group()
        except ProcessLookupError:
            return

    def close(self, *, timeout_seconds: float = 8, budget: ProcessCloseDeadline | None = None) -> None:
        if budget is not None:
            budget.remaining()  # 原生线程排队期间也可能已经耗尽总期限。
        if budget is not None and budget.accepted:
            # 管理入口已受理，不能再发原生终止信号抢占业务收尾。
            self._shutdown_grace_seconds = 0
        if self.close_failure is not None:
            if self._close_target_is_alive():
                self._kill_group()
                self._wait_closed(budget.remaining(force=True) if budget else timeout_seconds)
            raise self.close_failure
        # 已自行退出时保留实际退出码；未受理而由本次主动发信号的进程另按回收结果处理。
        exited_before_stop = budget is not None and self._service_pid is not None and self.process.poll() is not None
        if self._close_target_is_alive():
            self.request_terminate()
            # Backend 自己决定连接和应用收尾期限；原进程等待预算供它完成原生退出。
            graceful_timeout = budget.remaining() if budget else (self._shutdown_grace_seconds or 0) + timeout_seconds
            try:
                self._wait_closed(graceful_timeout)
            except subprocess.TimeoutExpired as error:
                self.close_failure = TimeoutError(
                    "受管进程组未完成优雅关闭，已进入强制回收: "
                    f"pid={self.process.pid}, timeout_seconds={graceful_timeout}"
                )
                self.close_failure.__cause__ = error
                self._kill_group()
                self._wait_closed(budget.remaining(force=True) if budget else timeout_seconds)
                raise self.close_failure from error
        # 原生信号停止可以按信号退出；已接受应用关闭请求的服务必须报告成功退出。
        if (exited_before_stop or self._shutdown_grace_seconds is not None) and (exit_code := self.process.poll()) != 0:
            service = "Backend" if self.shutdown_request is not None else "插件"
            raise RuntimeError(f"受管 {service} 关闭失败: pid={self.pid}, exit={exit_code}")
        # 关闭失败仍由原 owner 持有进程与日志句柄，避免重试丢失诊断输出。
        self._release_log()

    def release_if_exited(self) -> bool:
        """只回收已退出的整组句柄，不证明上一次应用关闭成功。"""
        if self._close_target_is_alive():
            return False
        self._release_log()
        return True

    def _release_log(self) -> None:
        close = getattr(self.log_file, "close", None)
        if callable(close):
            close()
        if isinstance(self.log_file, ProcessLogFile):
            self.log_file.release_ownership()

    def detach(self) -> None:
        """Gateway 重启时放弃进程所有权，不向独立进程组发送信号。"""
        if isinstance(self.process, OwnedProcess):
            self.process.release_handoff()
        close = getattr(self.log_file, "close", None)
        if callable(close):
            close()

    def _terminate_group(self) -> None:
        if isinstance(self.process, OwnedProcess):
            self.process.terminate()
        elif os.name == "posix":
            os.killpg(self.process.pid, signal.SIGTERM)
        else:
            if self.process.poll() is None:
                self.process.terminate()
            _terminate_windows_process_tree(
                self._windows_descendant_start_times,
                force=False,
            )

    def _kill_group(self) -> None:
        if not self._close_target_is_alive():
            return
        if isinstance(self.process, OwnedProcess):
            self.process.kill()
        elif os.name == "posix":
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                return
        else:
            if self.process.poll() is None:
                self.process.kill()
            _terminate_windows_process_tree(
                self._windows_descendant_start_times,
                force=True,
            )

    def _close_target_is_alive(self) -> bool:
        root_alive = self.process.poll() is None
        if isinstance(self.process, OwnedProcess):
            return root_alive
        if os.name != "posix":
            if not self._windows_descendants_captured:
                root_start_time, descendant_start_times = _capture_windows_process_tree(
                    self.process.pid,
                    expected_root_start_time=self._windows_root_start_time,
                )
                if self._windows_root_start_time is None:
                    self._windows_root_start_time = root_start_time
                self._windows_descendant_start_times.update(descendant_start_times)
                self._windows_descendants_captured = True
            return root_alive or _windows_process_tree_is_alive(
                self._windows_descendant_start_times
            )
        if not self._group_closed:
            self._group_closed = not _posix_group_is_alive(
                self.process.pid, self._leader_start_marker
            )
        return not self._group_closed

    def _wait_closed(self, timeout_seconds: float) -> None:
        if isinstance(self.process, OwnedProcess):
            self.process.wait(timeout=timeout_seconds)
            return
        deadline = time.monotonic() + timeout_seconds
        self.process.wait(timeout=timeout_seconds)
        # 根 wait 与剩余组成员共用原预算；根退出不能代表同组子进程已退出。
        if os.name == "posix" and not _wait_until_closed(
            self._close_target_is_alive, deadline=deadline
        ):
            raise subprocess.TimeoutExpired(
                f"owned process group pid={self.process.pid}", timeout_seconds
            )
        if os.name == "nt" and not _wait_until_closed(
            self._close_target_is_alive, deadline=deadline
        ):
            raise subprocess.TimeoutExpired(
                f"owned process tree pid={self.process.pid}", timeout_seconds
            )


@dataclass(slots=True)
class AdoptedManagedProcess:
    """新 Gateway 通过已验证的健康接口重新接管存活的辅助服务。"""

    # TODO: 接管没有当前进程的原始等待句柄；系统退出可核实，应用关闭结果仍需由原 owner 交付。
    pid: int
    log_ownership: ProcessLogOwnership | None = None
    shutdown_request: Callable[[], int] | None = field(default=None, repr=False)
    _shutdown_grace_seconds: int | None = field(default=None, init=False, repr=False)
    close_failure: TimeoutError | None = field(default=None, init=False, repr=False)
    _leader_start_marker: ProcessStartMarker | None = field(
        default=None, init=False, repr=False
    )
    _group_closed: bool = field(default=False, init=False, repr=False)
    _windows_root_start_time: float | None = field(default=None, init=False, repr=False)
    _windows_descendant_start_times: WindowsProcessStartTimesByPid = field(
        default_factory=dict, init=False, repr=False
    )
    _windows_descendants_captured: bool = field(default=False, init=False, repr=False)
    _windows_root_pid: int = field(default=0, init=False, repr=False)
    _windows_service_start_time: float | None = field(default=None, init=False, repr=False)
    _supervisor: psutil.Process | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.pid <= 0:
            raise ValueError(f"接管进程 PID 必须为正整数: {self.pid}")
        if self.log_ownership is not None:
            self._supervisor = self.log_ownership.supervisor_identity()
        if os.name == "posix":
            self._leader_start_marker = _capture_posix_group_leader_start_marker(
                self.pid
            )
        elif os.name == "nt":
            self._windows_root_pid = self.pid
            if self.log_ownership is None:
                self._windows_root_start_time = _windows_process_start_time(self.pid)
                self._windows_service_start_time = self._windows_root_start_time
            else:
                root_pid, root_start, service_start = self.log_ownership.process_tree_identity(self.pid)
                _, descendants = _verify_windows_service_process(
                    root_pid, root_start, self.pid, expected_service_start_time=service_start,
                )
                self._windows_root_pid, self._windows_root_start_time = root_pid, root_start
                self._windows_service_start_time = service_start
                self._windows_descendant_start_times.update(descendants)

    def is_alive(self) -> bool:
        return self._is_alive()

    def request_terminate(self) -> None:
        if not self._close_target_is_alive():
            return
        if self._shutdown_grace_seconds is not None:
            return
        if self.shutdown_request is not None:
            self._shutdown_grace_seconds = _request_live_service_shutdown(
                self.shutdown_request, self.is_alive
            )
            if self._shutdown_grace_seconds is not None:
                return
        try:
            if os.name == "posix":
                os.killpg(self.pid, signal.SIGTERM)
            else:
                _terminate_windows_process_tree(
                    self._windows_owned_process_start_times(),
                    force=False,
                )
        except ProcessLookupError:
            return

    def close(self, *, timeout_seconds: float = 8, budget: ProcessCloseDeadline | None = None) -> None:
        if budget is not None:
            budget.remaining()  # 原生线程排队期间也可能已经耗尽总期限。
        if budget is not None and budget.accepted:
            self._shutdown_grace_seconds = 0
        if self.close_failure is None:
            self.request_terminate()
            graceful_timeout = budget.remaining() if budget else (self._shutdown_grace_seconds or 0) + timeout_seconds
            deadline = time.monotonic() + graceful_timeout
            if _wait_until_closed(self._close_target_is_alive, deadline=deadline):
                self._release_log()
                return
            self.close_failure = TimeoutError(
                "已接管进程组未完成优雅关闭，已进入强制回收: "
                f"pid={self.pid}, timeout_seconds={graceful_timeout}"
            )
        if self._close_target_is_alive():
            try:
                if os.name == "posix":
                    os.killpg(self.pid, signal.SIGKILL)
                else:
                    _terminate_windows_process_tree(
                        self._windows_owned_process_start_times(),
                        force=True,
                    )
            except ProcessLookupError:
                pass
            deadline = time.monotonic() + (budget.remaining(force=True) if budget else timeout_seconds)
            if not _wait_until_closed(self._close_target_is_alive, deadline=deadline):
                raise RuntimeError(
                    f"已接管进程组强制终止后仍未退出: pid={self.pid}"
                ) from self.close_failure
        # 强制回收不能证明 unload 已完成，后续关闭也不得洗掉这一失败事实。
        raise self.close_failure

    def release_if_exited(self) -> bool:
        if self._close_target_is_alive():
            return False
        self._release_log()
        return True

    def _release_log(self) -> None:
        if self.log_ownership is not None:
            self.log_ownership.release()
            self.log_ownership = None

    def detach(self) -> None:
        return

    def _is_alive(self) -> bool:
        if os.name == "nt":
            if self._windows_service_start_time is not None:
                return _windows_process_tree_is_alive(
                    {self.pid: self._windows_service_start_time}
                )
            return _windows_process_is_alive(self.pid)
        return _posix_group_leader_is_alive(self.pid, self._leader_start_marker)

    def _windows_root_is_alive(self) -> bool:
        if self._windows_root_start_time is not None:
            return _windows_process_tree_is_alive({self._windows_root_pid: self._windows_root_start_time})
        return _windows_process_is_alive(self._windows_root_pid)

    def _windows_owned_process_start_times(self) -> WindowsProcessStartTimesByPid:
        processes = dict(self._windows_descendant_start_times)
        if self._windows_root_start_time is not None:
            processes[self._windows_root_pid] = self._windows_root_start_time
        return processes

    def _close_target_is_alive(self) -> bool:
        if self._supervisor is not None:
            import psutil

            try:
                if self._supervisor.is_running() and self._supervisor.status() != psutil.STATUS_ZOMBIE:
                    return True
            except psutil.NoSuchProcess:
                pass
        if os.name != "posix":
            if not self._windows_descendants_captured:
                root_start_time, descendant_start_times = _capture_windows_process_tree(
                    self._windows_root_pid,
                    expected_root_start_time=self._windows_root_start_time,
                )
                if self._windows_root_start_time is None:
                    self._windows_root_start_time = root_start_time
                self._windows_descendant_start_times.update(descendant_start_times)
                self._windows_descendants_captured = True
            return self._windows_root_is_alive() or _windows_process_tree_is_alive(
                self._windows_descendant_start_times
            )
        if not self._group_closed:
            self._group_closed = not _posix_group_is_alive(
                self.pid, self._leader_start_marker
            )
        return not self._group_closed


def _spawn_logged_process(
    command: list[str],
    *,
    log_file: TextIO,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    detached: bool = False,
    owned_by_gateway: bool = False,
    external_restart: bool = False,
) -> subprocess.Popen[str] | OwnedProcess:
    process = None
    stage = "prepare_log"
    try:
        child_environment = dict(os.environ if env is None else env)
        child_environment.pop("BACKYARD_RUNTIME_LOG_SINK", None)
        child_environment.pop("BACKYARD_GATEWAY_PROCESS_JOB", None)
        child_environment.pop("BACKYARD_LAUNCHER_CONTROL", None)
        if isinstance(log_file, ProcessLogFile):
            if owned_by_gateway:
                # 回执未交付时保留原记录，由继承的 flock 确认能否重开。
                log_file.child_started = True
            else:
                log_file.begin_spawn()
                child_environment["BACKYARD_RUNTIME_LOG_SINK"] = json.dumps(log_file.sink)
        stage = "spawn"
        windows_breakaway = os.name == "nt" and os.environ.get("BACKYARD_GATEWAY_PROCESS_JOB") == "1"
        child_directory = process_working_directory(cwd) if os.name == "nt" else cwd
        if external_restart:
            flags = 0
            if os.name == "nt":
                flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
                if windows_breakaway:
                    flags |= subprocess.CREATE_BREAKAWAY_FROM_JOB
            process = subprocess.Popen(
                command, cwd=child_directory, env=child_environment,
                stdin=subprocess.DEVNULL, stdout=log_file, stderr=log_file,
                text=True, start_new_session=os.name == "posix", creationflags=flags,
            )
        else:
            launcher_control = None if owned_by_gateway else os.environ.get("BACKYARD_LAUNCHER_CONTROL")
            launcher_pid = None if launcher_control is None else json.loads(launcher_control)["pid"]
            process = spawn_owned_process(
                process_supervisor_path(Path.cwd()), command,
                cwd=child_directory, env=child_environment,
                stdin=subprocess.DEVNULL if detached or owned_by_gateway else None,
                stdout=log_file.fileno(), stderr=log_file.fileno(),
                stable_owner_pid=launcher_pid, windows_breakaway=windows_breakaway and launcher_pid is not None,
            )
        stage = "bind_log"
        if isinstance(log_file, ProcessLogFile) and not owned_by_gateway:
            log_file.ownership.bind_process(
                process.pid, supervisor_pid=process.supervisor_pid if isinstance(process, OwnedProcess) else None,
            )
        return process
    except Exception as error:
        # 只记可执行文件和 cwd，不把命令参数或环境中的凭据复制到日志。
        logger.exception("受管进程启动失败: stage=%s executable=%s cwd=%s", stage, command[:1], cwd)
        cleanup_note = None
        try:
            if process is not None:
                ManagedProcess(process=process, log_file=log_file).close()
            else:
                if isinstance(log_file, ProcessLogFile) and not owned_by_gateway:
                    log_file.release_ownership()
                log_file.close()
        except Exception as cleanup_error:
            logger.exception("受管进程启动失败后日志关闭失败")
            if process is not None:
                raise LoggedProcessCleanupError(process, log_file) from ExceptionGroup(
                    "受管进程启动与回收失败", [error, cleanup_error],
                )
            cleanup_note = (
                "受管进程启动失败后日志关闭失败: "
                f"error_type={type(cleanup_error).__name__}"
            )
            if isinstance(cleanup_error, OSError):
                cleanup_note += f", errno={cleanup_error.errno}"
            error.add_note(cleanup_note)
        if not isinstance(error, OSError):
            raise
        detail = f"受管进程启动失败: stage={stage}, error_type={type(error).__name__}"
        winerror = getattr(error, "winerror", None)
        if winerror is not None:
            detail += f", winerror={winerror}"
        public_error = type(error)(error.errno, detail)
        if cleanup_note is not None:
            public_error.add_note(cleanup_note)
        raise public_error from error
