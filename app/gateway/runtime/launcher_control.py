"""Gateway 通过 Launcher 交付的本机控制通道调用进程 owner。"""

from __future__ import annotations

import asyncio
import json
import sys


async def request_launcher_control(
    address: str, message: dict[str, object], *, timeout_seconds: float = 5,
) -> object:
    async with asyncio.timeout(timeout_seconds):
        reader, writer = await _open_launcher_control(address)
        try:
            writer.write((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
            await writer.drain()
            line = await reader.readline()
            if not line.endswith(b"\n"):
                raise RuntimeError("Launcher 控制连接在完整响应前结束")
            response = json.loads(line)
            if not isinstance(response, dict) or type(response.get("ok")) is not bool:
                raise ValueError("Launcher 控制响应缺少明确结果")
            if not response["ok"]:
                raise RuntimeError(f"Launcher 拒绝操作: {response.get('error')}")
            if "data" not in response:
                raise ValueError("Launcher 控制响应缺少结果")
            return response["data"]
        finally:
            writer.close()
            await writer.wait_closed()


async def _open_launcher_control(address: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    if sys.platform == "win32":
        from asyncio.windows_events import ProactorEventLoop

        if not address.startswith("\\\\.\\pipe\\"):
            raise ValueError("Launcher 控制要求本机命名管道")
        loop = asyncio.get_running_loop()
        if not isinstance(loop, ProactorEventLoop):
            raise RuntimeError("Launcher 命名管道控制需要 Windows Proactor 事件循环")
        reader = asyncio.StreamReader(limit=64 * 1024)
        protocol = asyncio.StreamReaderProtocol(reader)
        transport, _ = await loop.create_pipe_connection(lambda: protocol, address)
        return reader, asyncio.StreamWriter(transport, protocol, reader, loop)
    if not address.startswith("/"):
        raise ValueError("Launcher 控制要求显式绝对 Unix socket 地址")
    return await asyncio.open_unix_connection(address, limit=64 * 1024)
