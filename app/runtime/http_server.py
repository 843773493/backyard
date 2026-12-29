"""受管 HTTP 进程唯一入口；支持 listener-ready 启动回调与原应用关闭前钩子。"""

from __future__ import annotations

import argparse
import asyncio
import gc
import os
import socket
import sys
import threading
from collections.abc import Awaitable, Callable, Coroutine
from types import FrameType
from typing import Any, cast

import uvicorn


class ManagedHTTPServer(uvicorn.Server):
    def __init__(
        self, config: uvicorn.Config, *, shutdown_on_stdin_eof: bool = False, freeze_imports: bool = False,
    ) -> None:
        super().__init__(config)
        self.shutdown_on_stdin_eof = shutdown_on_stdin_eof
        self.stopped_before_startup = False
        self.http_startup_error: BaseException | None = None
        self.http_startup_task: asyncio.Task[None] | None = None
        self._shutdown_wakeup: asyncio.Event | None = None
        self._freeze_imports = freeze_imports

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        # 应用导入是同步的，先交付期间已由 stdin 观察线程排入的退出回调。
        if self.shutdown_on_stdin_eof:
            await asyncio.sleep(0)
        # Uvicorn 在加载应用前已接管信号；已收到退出请求时无需进入 lifespan。
        if self.should_exit:
            self.stopped_before_startup = True
            return
        if self._freeze_imports:
            # 路由、模型类型和 SDK 已导入，但应用 lifespan 还没创建工作区和会话。
            # 只把这批进程常驻对象移出循环扫描，运行中的各代仍按正常策略回收。
            gc.collect()
            gc.freeze()
            self._freeze_imports = False
        # 原 ASGI lifespan state 会由 Uvicorn 交给各请求，不另建服务注册或进程 owner。
        self.lifespan.state["request_process_shutdown"] = self.request_process_shutdown
        self.lifespan.state["process_shutdown_http_drain_seconds"] = self.config.timeout_graceful_shutdown
        await super().startup(sockets=sockets)
        if not self.started or self.should_exit:
            return
        after_http_startup = cast(
            Callable[[], Coroutine[Any, Any, None]] | None,
            self.lifespan.state.get("after_http_startup"),
        )
        if after_http_startup is not None:
            self.http_startup_task = asyncio.create_task(after_http_startup())
            self.http_startup_task.add_done_callback(self._record_http_startup_result)

    def _record_http_startup_result(self, task: asyncio.Task[object]) -> None:
        try:
            task.result()
        except BaseException as error:  # noqa: BLE001 - 交由同一 Uvicorn shutdown 路径关闭 listener/lifespan。
            self.http_startup_error = error
            self._request_exit()

    def _raise_http_startup_error(self) -> None:
        if self.http_startup_error is not None:
            self.started = False
            raise RuntimeError("HTTP listener 启动后初始化失败") from self.http_startup_error

    async def request_process_shutdown(self) -> None:
        self._request_exit()

    def _request_exit(self) -> None:
        self.should_exit = True
        if self._shutdown_wakeup is not None:
            self._shutdown_wakeup.set()

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        # 保留 Uvicorn 的信号记录和第二次 Ctrl+C 强制退出语义。
        super().handle_exit(sig, frame)
        self._request_exit()

    async def main_loop(self) -> None:
        # 日期头及 Uvicorn 的计数/通知仍走原 tick；退出请求直接唤醒，不等下个 tick。
        # 未限制请求数时只有每秒的日期头与通知需要更新。
        tick_step = 1 if self.config.limit_max_requests is not None else 10
        self._shutdown_wakeup = wakeup = asyncio.Event()
        counter = 0
        try:
            while not self.should_exit and not await self.on_tick(counter):
                try:
                    async with asyncio.timeout(tick_step / 10):
                        await wakeup.wait()
                except TimeoutError:
                    counter = (counter + tick_step) % 864000
        finally:
            self._shutdown_wakeup = None

    async def serve(self, sockets: list[socket.socket] | None = None) -> None:
        if not self.shutdown_on_stdin_eof:
            await super().serve(sockets=sockets)
            self._raise_http_startup_error()
            return
        loop = asyncio.get_running_loop()
        completed = threading.Event()
        dispatch = threading.Lock()
        failures: list[OSError] = []
        descriptor = os.dup(sys.stdin.fileno())

        def request_shutdown(error: OSError | None) -> None:
            if completed.is_set():
                return
            if error is not None:
                failures.append(error)
            self._request_exit()

        def watch_launcher() -> None:
            failure = None
            try:
                if sys.platform == "win32":
                    from app.runtime.windows_ipc import wait_for_pipe_eof
                    wait_for_pipe_eof(descriptor, completed)
                else:
                    while os.read(descriptor, 4096):
                        pass
            except OSError as error:
                failure = error
            finally:
                os.close(descriptor)
            with dispatch:
                if not completed.is_set():
                    loop.call_soon_threadsafe(request_shutdown, failure)

        # 普通 stdin 不接入 Proactor；daemon 避免信号退出时等待阻塞的 executor。
        threading.Thread(target=watch_launcher, name="managed-http-stdin", daemon=True).start()
        try:
            await super().serve(sockets=sockets)
        finally:
            with dispatch:
                completed.set()
        if failures:
            raise failures[0]
        self._raise_http_startup_error()

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        failures: list[BaseException] = []
        try:
            if self.started:
                before_shutdown = cast(
                    Callable[[], Awaitable[None]] | None,
                    self.lifespan.state.get("before_http_shutdown"),
                )
                if before_shutdown is not None:
                    await before_shutdown()
        except BaseException as error:  # noqa: BLE001 - 领域关闭取消也不能跳过 HTTP 收尾。
            failures.append(error)
        try:
            if self.http_startup_task is not None and not self.http_startup_task.done():
                await asyncio.shield(asyncio.gather(self.http_startup_task, return_exceptions=True))
        except BaseException as error:  # noqa: BLE001 - 保留等待中的取消，仍关闭 listener/lifespan。
            failures.append(error)
        # 领域清理失败仍须关闭监听、排空连接并结束 ASGI lifespan；不能遗留半关闭的服务。
        try:
            await super().shutdown(sockets=sockets)
        except BaseException as error:  # noqa: BLE001 - 与前置阶段的失败一并上报。
            failures.append(error)
        if failures and self.http_startup_error is not None:
            # 关闭本身抛错时，serve() 无法走正常返回后的启动错误检查。
            failures.insert(0, self.http_startup_error)
        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise BaseExceptionGroup("HTTP 服务生命周期的多个阶段失败", failures)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--log-level",
        choices=("critical", "error", "warning", "info", "debug", "trace"),
        default="info",
    )
    parser.add_argument("--timeout-graceful-shutdown", type=int)
    parser.add_argument("--shutdown-on-stdin-eof", action="store_true")
    parser.add_argument("--reload", action="store_true")
    args = parser.parse_args()
    config = uvicorn.Config(
        args.app,
        host=args.host,
        port=args.port,
        log_level=args.log_level,
        timeout_graceful_shutdown=args.timeout_graceful_shutdown,
        reload=args.reload,
        lifespan="on",
    )
    # 仅独立服务进程拥有解释器。嵌入其它宿主时不改动宿主的 GC。
    server = ManagedHTTPServer(config, shutdown_on_stdin_eof=args.shutdown_on_stdin_eof, freeze_imports=True)
    if args.reload:
        from uvicorn.supervisors import ChangeReload

        sockets = [config.bind_socket()]
        ChangeReload(config, target=server.run, sockets=sockets).run()
        return
    server.run()
    if not (server.started or server.stopped_before_startup) or server.lifespan.shutdown_failed:
        raise SystemExit(3)


if __name__ == "__main__":
    main()
