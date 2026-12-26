"""只在目录验收后端记录实际 SQLite 打开，保留启动及后台调用来源。"""

import json
import os
import sys
from pathlib import Path

from tests.support.e2e_control.backend_app import app

__all__ = ["app"]

_trace = Path(os.environ["BACKYARD_DIRECTORY_TRACE"])


def _observe_open(event: str, args: tuple) -> None:
    if event != "sqlite3.connect" or "/rollout/index.sqlite" not in str(args[0]).replace("\\", "/"):
        return
    frame = sys._getframe(1)
    calls = []
    while frame:
        if frame.f_globals.get("__name__", "").startswith("app."):
            calls.append(frame.f_code.co_name)
        frame = frame.f_back
    with _trace.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"path": str(args[0]), "calls": calls}) + "\n")


sys.addaudithook(_observe_open)
