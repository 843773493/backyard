"""从两个实际装配的应用生成同一份 HTTP 操作索引，包含不公开的路由和别名。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import get_args

from fastapi import FastAPI
from fastapi.routing import APIRoute

from app.protocol.http_operations import Action, Target


def operation_index(gateway: FastAPI, workspace: FastAPI) -> dict:
    routes: dict = {}
    for app, owner in ((gateway, "gateway"), (workspace, "workspace")):
        for route in app.routes:
            if not isinstance(route, APIRoute):
                continue
            declaration = getattr(route.endpoint, "__http_operation__", None) or (
                route.openapi_extra or {}
            ).get("x-backyard-operation")
            if not declaration or declaration[0] not in get_args(Target) or declaration[1] not in get_args(Action):
                raise ValueError(f"缺少 HTTP 派发合同: {route.path} {route.endpoint.__module__}.{route.name}")
            target, action, *options = declaration
            if target == "owner":
                target = owner
            if target != "rpc" and (target in {"protocol", "proxy"}) != (action == "dispatch"):
                raise ValueError(f"专用协议声明冲突: {route.path}")
            if options and (len(options) != 1 or type(options[0]) is not bool or options[0] and action != "read"):
                raise ValueError(f"无效的 HTTP 补读声明: {route.path}")
            if target == "proxy":
                # 透明代理必须命中最终 owner 的具体路由，通配路径本身不能授予派发资格。
                if owner != "gateway" or not route.path.endswith(":path}"):
                    raise ValueError(f"无效的透明代理: {route.path}")
                continue
            for method in sorted(route.methods):
                node = routes.setdefault(method, {})
                key = ""
                for part in route.path.strip("/").split("/"):
                    if part.endswith(":path}"):
                        key = "*"
                        break
                    node = node.setdefault("{}" if part.startswith("{") else part, {})
                operation = (target, action, *options) if options else (target, action, False)
                if node.setdefault(key, operation) != operation:
                    raise ValueError(f"重复路由的派发合同冲突: {method} {route.path} {node[key]} {operation}")
    return routes


def export_operations(gateway: FastAPI, workspace: FastAPI, root: Path, *, check: bool) -> None:
    routes = operation_index(gateway, workspace)
    note = "由 bun run gen:openapi 生成，请修改所属路由的 http_operation。"
    outputs = {
        "app/protocol/http_route_index.py": f"# {note}\nROUTES = {routes!r}\n",
        "src/shared/httpRouteIndex.js": f"// {note}\nexport const routes = " + json.dumps(
            routes, ensure_ascii=False, separators=(",", ":")
        ) + ";\n",
    }
    for relative, content in outputs.items():
        path = root / relative
        if check:
            if not path.exists() or path.read_text(encoding="utf-8") != content:
                raise ValueError(f"HTTP 派发合同已过期: {relative}，请运行 bun run gen:openapi")
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
