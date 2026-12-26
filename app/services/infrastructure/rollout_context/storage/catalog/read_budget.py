"""独占 SQLite 连接上的同步查询预算，临时函数随最外层使用者释放。"""

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from threading import local
from time import monotonic

from app.domain.itemized.identity.item_projection import ItemProjectionIdentity
from app.domain.itemized.identity.tool_call_identity import provider_tool_call_id

_active = local()


def _provider_call_id(model: str, call: str) -> str:
    return provider_tool_call_id(ItemProjectionIdentity(model_call_id=model), call)


@dataclass(slots=True)
class _Limit:
    clock: Callable[[], float]
    deadline: float
    message: str
    tool_ids: bool
    interrupted: str | None = None


@contextmanager
def read_budget(
    connection: sqlite3.Connection, deadline: float, message: str, *,
    clock: Callable[[], float] = monotonic, tool_ids: bool = False,
) -> Iterator[Callable[[], None]]:
    """同线程嵌套共用进度回调；短语句在进入作用域和每次追加查询前检查。"""
    if not hasattr(_active, "connections"):
        _active.connections = {}
    stack: list[_Limit] = _active.connections.setdefault(connection, [])
    outer = not stack
    install_function = tool_ids and not any(entry.tool_ids for entry in stack)
    current = _Limit(clock, deadline, message, tool_ids)
    stack.append(current)

    def expired() -> str | None:
        for limit in stack:
            if limit.clock() >= limit.deadline:
                return limit.message
        return None

    def check() -> None:
        if reason := expired():
            raise TimeoutError(reason)

    def progress() -> int:
        stack[-1].interrupted = expired()
        return int(stack[-1].interrupted is not None)

    registered = False
    try:
        check()
        if outer:
            connection.set_progress_handler(progress, 1000)
        if install_function:
            connection.create_function("catalog_tool_call_id", 2, _provider_call_id, deterministic=True)
            registered = True
        yield check
    except sqlite3.OperationalError as error:
        if current.interrupted is not None and getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT:
            raise TimeoutError(current.interrupted) from error
        raise
    finally:
        stack.pop()
        if outer:
            del _active.connections[connection]
            connection.set_progress_handler(None, 0)
        if registered:
            connection.create_function("catalog_tool_call_id", 2, None)
