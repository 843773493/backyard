"""只在隔离的源 Gateway 入口阻塞分片，实际传输、认证和收尾仍由产品处理。"""

import asyncio
import os
from pathlib import Path

from starlette.types import Receive, Scope, Send

from app.gateway.main import app as gateway


async def app(scope: Scope, receive: Receive, send: Send) -> None:
    if scope["type"] == "http" and scope["path"].endswith("/chunk"):
        home = Path(os.environ["BACKYARD_HOME"])
        gate = home / "hold-upload"
        if gate.exists():
            (home / "blocked-upload").write_text(scope["path"], encoding="utf-8")
            async with asyncio.timeout(60):
                while gate.exists():
                    await asyncio.sleep(0.02)
    await gateway(scope, receive, send)
