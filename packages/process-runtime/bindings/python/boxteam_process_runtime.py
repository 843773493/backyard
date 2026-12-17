"""通过原生运行时持有实际命令和它的进程组。"""

from __future__ import annotations

import errno
import os
import selectors
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, BinaryIO

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


def process_supervisor_path(runtime_root: Path) -> Path:
    executable = "supervise.exe" if sys.platform == "win32" else "supervise"
    return runtime_root / "out/native/process-runtime" / executable


def bounded_command_args(runtime_root: Path) -> list[str]:
    # 工作区及命令的 PYTHONPATH 不能覆盖产品监督器模块。
    return [sys.executable, "-I", str(Path(__file__).resolve()), "--runtime-root", str(runtime_root)]


def open_linux_process_descriptor(pid: int) -> int:
    import ctypes

    # 发行 Python 以旧版 glibc 构建，不一定导出 os.pidfd_open。
    syscall = ctypes.CDLL(None, use_errno=True).syscall
    syscall.argtypes = [ctypes.c_long, ctypes.c_int, ctypes.c_uint]
    syscall.restype = ctypes.c_long
    descriptor = syscall(434, pid, 0)
    if descriptor < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return descriptor


class ProcessExitUnconfirmedError(RuntimeError):
    """监督器退出，原进程组的退出尚未得到确认。"""


class OwnedProcess:
    def __init__(
        self, pid: int, runtime: subprocess.Popen[bytes], owner: int, receipt: int, buffered: bytes,
        *, transferable: bool,
    ) -> None:
        self.pid = pid
        self.stdin = runtime.stdin
        self.stdout = runtime.stdout
        self.stderr = runtime.stderr
        self._runtime = runtime
        self.supervisor_pid = runtime.pid
        self._transferable = transferable
        self._owner: int | None = owner
        self._receipt: int | None = receipt
        self._buffered = buffered
        self._reaped = False
        self.memory_limit_reached = False
        self._lock = Lock()

    def poll(self) -> int | None:
        status = self._runtime.poll()
        if status is not None:
            self._confirm_exit(status)
        return status

    def wait(self, *, timeout: float | None = None) -> int:
        status = self._runtime.wait(timeout=timeout)
        self._confirm_exit(status)
        return status

    def capture(self, *, timeout: float, stdin: bytes | None = None) -> tuple[int, bytes, bytes]:
        if self.stdout is None and self.stderr is None:
            raise ValueError("收集进程输出至少需要一条输出管道")
        try:
            stdout, stderr = self._runtime.communicate(input=stdin, timeout=timeout)
        except BaseException as error:
            self._finish_capture_failure(error)
            if isinstance(error, subprocess.TimeoutExpired) and sys.platform == "win32" and self._reaped:
                # Windows 的 communicate 在超时时尚未收集读取线程的数据。
                error.output, error.stderr = self._runtime.communicate()
            for stream in (self.stdin, self.stdout, self.stderr):
                if stream is not None:
                    stream.close()
            raise
        return self.wait(), stdout or b"", stderr or b""

    def capture_stdout(self, *, limit: int, deadline: float) -> tuple[int, bytes]:
        """在同一截止时间内收集单路管道，达到上限立即收尾。"""
        if self.stdout is None or self.stderr is not None:
            raise ValueError("有界输出收集需要唯一 stdout 管道")
        output = bytearray()
        try:
            with self.stdout:
                while chunk := _read_pipe(self.stdout.fileno(), min(65536, limit + 1 - len(output)), deadline):
                    output.extend(chunk)
                    if len(output) > limit:
                        raise ValueError(f"命令输出超出大小限制: limit={limit}")
            return self.wait(timeout=max(0, deadline - time.monotonic())), bytes(output)
        except BaseException as error:
            self._finish_capture_failure(error)
            raise

    def _finish_capture_failure(self, error: BaseException) -> None:
        try:
            self.close_owner()
            self.wait(timeout=3)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as cleanup_error:
            error.add_note(f"原生进程输出收集失败后的退出未确认: {cleanup_error}")

    def _confirm_exit(self, status: int) -> None:
        self.close_owner()
        with self._lock:
            if self._receipt is not None:
                try:
                    # 监督器已退出，命令及后代不持有回执写端。
                    message = self._buffered + os.read(self._receipt, 64)
                    self.memory_limit_reached = message == b"closed memory\n"
                    self._reaped = self.memory_limit_reached or message == b"closed\n"
                finally:
                    os.close(self._receipt)
                    self._receipt = None
            if not self._reaped:
                raise ProcessExitUnconfirmedError(f"原生监督器未确认进程组退出: pid={self.pid}, supervisor_exit={status}")

    def terminate(self) -> None:
        self._request(b"T")

    def kill(self) -> None:
        self._request(b"K")

    def _request(self, operation: bytes) -> None:
        with self._lock:
            if self._owner is None:
                return
            try:
                os.write(self._owner, operation)
            except BrokenPipeError:
                # 监督器已开始退出；由 wait 交付实际结果。
                pass

    def close_owner(self) -> None:
        with self._lock:
            if self._owner is not None:
                os.close(self._owner)
                self._owner = None

    def release_handoff(self) -> None:
        """释放当前控制端。监督器继续跟随已绑定的稳定服务 owner。"""
        if not self._transferable:
            raise RuntimeError("当前进程没有可跨代的稳定 owner")
        self._request(b"D")
        self.close_owner()
        with self._lock:
            if self._receipt is not None:
                os.close(self._receipt)
                self._receipt = None


def _read_pipe(descriptor: int, size: int, deadline: float) -> bytes:
    if sys.platform != "win32":
        with selectors.DefaultSelector() as ready:
            ready.register(descriptor, selectors.EVENT_READ)
            if ready.select(max(0, deadline - time.monotonic())):
                return os.read(descriptor, size)
    else:
        import msvcrt

        import pywintypes
        import win32pipe

        handle = msvcrt.get_osfhandle(descriptor)
        while time.monotonic() < deadline:
            try:
                _, available, _ = win32pipe.PeekNamedPipe(handle, 0)
            except pywintypes.error as error:
                if error.winerror == 109:  # ERROR_BROKEN_PIPE
                    return b""
                raise
            if available:
                return os.read(descriptor, min(size, available))
            time.sleep(0.01)
    raise TimeoutError("等待原生进程管道超时")


def spawn_owned_process(
    executable: Path,
    command: Sequence[str],
    *,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    stdin: int | BinaryIO | None = None,
    stdout: int | BinaryIO | None = None,
    stderr: int | BinaryIO | None = None,
    startup_timeout: float = 10,
    memory_limit_kb: int | None = None,
    require_process_tree: bool = False,
    stable_owner_pid: int | None = None,
    windows_breakaway: bool = False,
) -> OwnedProcess:
    if not command:
        raise ValueError("受管进程命令不能为空")
    if memory_limit_kb is not None and memory_limit_kb <= 0:
        raise ValueError("受管进程内存上限必须为正数")
    if windows_breakaway and (sys.platform != "win32" or stable_owner_pid is None):
        raise ValueError("只有绑定稳定 owner 的 Windows 服务可以脱离当前 Job")
    if stable_owner_pid is not None and (memory_limit_kb is not None or require_process_tree):
        raise ValueError("稳定服务不使用单次命令的限额选项")
    limit = [] if memory_limit_kb is None else ["--memory-limit-kb", str(memory_limit_kb)]
    isolation = ["--require-process-tree"] if require_process_tree else []
    owner = startup = None
    runtime = None
    try:
        with ExitStack() as descriptors:
            stable = []
            inherited = []
            if stable_owner_pid is not None:
                import psutil

                # 只接受实际启动祖先，校验与打开内核等待对象前后使用同一实例。
                ancestor = next((parent for parent in psutil.Process().parents() if parent.pid == stable_owner_pid), None)
                if ancestor is None:
                    raise ProcessLookupError(f"稳定 owner 不是当前进程的启动祖先: pid={stable_owner_pid}")
                if sys.platform == "win32":
                    import win32api
                    import win32con

                    handle = win32api.OpenProcess(win32con.SYNCHRONIZE, False, stable_owner_pid)
                    descriptors.callback(handle.Close)
                    inherited.append(int(handle))
                    stable = ["--stable-owner", f"h{int(handle)}"]
                elif sys.platform == "linux":
                    descriptor = open_linux_process_descriptor(stable_owner_pid)
                    descriptors.callback(os.close, descriptor)
                    inherited.append(descriptor)
                    stable = ["--stable-owner", str(descriptor)]
                else:
                    created_us = round(ancestor.create_time() * 1_000_000)
                    stable = ["--stable-owner", str(stable_owner_pid), str(created_us)]
                if not ancestor.is_running():
                    raise ProcessLookupError(f"稳定 owner 在绑定时已退出: pid={stable_owner_pid}")
            reader, owner = os.pipe()
            descriptors.callback(os.close, reader)
            startup, receipt = os.pipe()
            try:
                if sys.platform == "win32":
                    import msvcrt

                    handles = [msvcrt.get_osfhandle(fd) for fd in (reader, receipt)]
                    for handle in (*handles, *inherited):
                        os.set_handle_inheritable(handle, True)
                    startup_info = subprocess.STARTUPINFO(lpAttributeList={"handle_list": handles + inherited})
                    flags = subprocess.CREATE_NO_WINDOW
                    if windows_breakaway:
                        flags |= subprocess.CREATE_BREAKAWAY_FROM_JOB
                    runtime = subprocess.Popen(
                        [str(executable), *(f"h{handle}" for handle in handles), *stable, *isolation, *limit, "--", *command],
                        cwd=cwd, env=env, stdin=stdin, stdout=stdout, stderr=stderr,
                        startupinfo=startup_info, creationflags=flags,
                    )
                else:
                    runtime = subprocess.Popen(
                        [str(executable), str(reader), str(receipt), *stable, *isolation, *limit, "--", *command],
                        cwd=cwd, env=env, stdin=stdin, stdout=stdout, stderr=stderr,
                        start_new_session=True, pass_fds=(reader, receipt, *inherited),
                    )
            finally:
                os.close(receipt)
            try:
                response = _read_pipe(startup, 64, time.monotonic() + startup_timeout)
            except TimeoutError as error:
                raise TimeoutError("原生进程启动回执超时") from error
        line, separator, buffered = response.partition(b"\n")
        status, _, value = line.partition(b" ")
        if status == b"error":
            error = int(value)
            if sys.platform == "win32":
                raise OSError(0, "Windows 原生进程启动失败", command[0], error)
            if require_process_tree and error in {errno.ENOTSUP, errno.EOPNOTSUPP}:
                raise OSError(error, "当前目标不支持约束可脱离进程组的后代", command[0])
            raise OSError(error, os.strerror(error), command[0])
        if status != b"ok" or not value.isdigit() or int(value) <= 0 or not separator:
            raise RuntimeError("原生运行时未交付进程身份")
        return OwnedProcess(int(value), runtime, owner, startup, buffered, transferable=stable_owner_pid is not None)
    except BaseException as error:
        if owner is not None:
            os.close(owner)
        if startup is not None:
            os.close(startup)
        if runtime is not None:
            try:
                runtime.wait(timeout=startup_timeout)
            except subprocess.TimeoutExpired as cleanup_error:
                error.add_note(f"原生进程启动失败后的退出等待超时: {cleanup_error}")
            finally:
                for stream in (runtime.stdin, runtime.stdout, runtime.stderr):
                    if stream is not None:
                        stream.close()
        raise


def run_bounded_command(
    runtime_root: Path, command: Sequence[str], *, memory_limit_kb: int | None,
    timeout_seconds: float, cancel_file: Path | None = None, timeout_marker: Path | None = None,
) -> int:
    """命令沿调用者标准流运行，由原生监督器约束资源及退出。"""
    import signal

    if timeout_seconds <= 0:
        raise ValueError("受管命令执行期限必须为正数")
    deadline = time.monotonic() + timeout_seconds
    interrupted = False

    def request_stop(_signum: int, _frame: object) -> None:
        nonlocal interrupted
        interrupted = True

    with ExitStack() as callbacks:
        for signum in (signal.SIGINT, signal.SIGTERM):
            callbacks.callback(signal.signal, signum, signal.signal(signum, request_stop))
        if cancel_file is not None and cancel_file.exists():
            return 130
        child = spawn_owned_process(
            process_supervisor_path(runtime_root), command,
            stdin=0, stdout=1, stderr=2, memory_limit_kb=memory_limit_kb,
        )
        try:
            while (code := child.poll()) is None:
                if interrupted or (cancel_file is not None and cancel_file.exists()):
                    return 130
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if timeout_marker is None:
                        print("命令超过执行期限", file=sys.stderr, flush=True)
                    else:
                        timeout_marker.touch()
                    return 124
                try:
                    code = child.wait(timeout=min(remaining, 0.02 if cancel_file is not None else 0.05))
                except subprocess.TimeoutExpired:
                    continue
                break
            if child.memory_limit_reached:
                print("Windows 受管进程树内存超限", file=sys.stderr, flush=True)
            return code
        finally:
            child.close_owner()
            child.wait(timeout=20)


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--runtime-root", type=Path, required=True)
    parser.add_argument("--memory-limit-kb", type=int)
    parser.add_argument("--timeout-seconds", type=float, required=True)
    parser.add_argument("--cancel-file", type=Path)
    parser.add_argument("--timeout-marker", type=Path)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    options = parser.parse_args()
    command = options.command[1:] if options.command[:1] == ["--"] else options.command
    try:
        return run_bounded_command(
            options.runtime_root, command, memory_limit_kb=options.memory_limit_kb,
            timeout_seconds=options.timeout_seconds, cancel_file=options.cancel_file,
            timeout_marker=options.timeout_marker,
        )
    except OSError as error:
        print(f"命令启动或监督失败: {type(error).__name__}, errno={error.errno}", file=sys.stderr, flush=True)
        return 125


if __name__ == "__main__":
    raise SystemExit(main())
