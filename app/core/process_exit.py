"""等待 Gateway 或 Backend 所有的本机进程退出，不改变进程归属。"""

import asyncio
import os
import sys

from backyard_plugin_sdk.lifecycle import run_cleanup_shielded
from backyard_process_runtime import open_linux_process_descriptor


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
