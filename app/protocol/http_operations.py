"""HTTP 路由声明派发语义。代理只加载生成索引，不加载另一进程的 FastAPI 应用。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal, TypeVar

Target = Literal["workspace", "gateway", "local", "rpc", "protocol", "proxy", "owner"]
Action = Literal["read", "receipt", "subscribe", "write", "dispatch"]


F = TypeVar("F", bound=Callable)


def http_operation(target: Target, action: Action, *, reread: bool = False) -> Callable[[F], F]:
    def declare(handler: F) -> F:
        if hasattr(handler, "__http_operation__"):
            raise ValueError(f"重复的 HTTP 派发声明: {handler.__qualname__}")
        if reread and action != "read":
            raise ValueError("只有有限查询可声明补读")
        handler.__http_operation__ = (target, action, reread)
        return handler

    return declare


def lookup_operation(method: str, path: str) -> tuple[str, str, bool] | None:
    from app.protocol.http_route_index import ROUTES

    node = ROUTES.get(method)
    for segment in path.partition("?")[0].strip("/").split("/"):
        if node is None:
            return None
        child = node.get(segment, node.get("{}"))
        if child is None:
            return node.get("*")
        node = child
    return node.get("") if node is not None else None
