"""实际挂载路由和生成索引必须一致，代表性业务效果独立于路由的自我声明。"""

import ast
from pathlib import Path

import pytest
from fastapi import FastAPI

from app.gateway.protocol.proxy import is_realtime_subscription_path
from app.protocol.http_operations import http_operation, lookup_operation
from app.protocol.http_route_index import ROUTES
from scripts.export_http_operations import operation_index


@pytest.mark.parametrize(("method", "path", "expected"), [
    ("POST", "sessions/s/threads/t/history", "read"),
    ("POST", "sessions/s/threads/t/items/inspect", "read"),
    ("POST", "sessions/s/threads/t/status-notices/events", "subscribe"),
    ("POST", "sessions/s/threads/t/status-notices/state", "read"),
    ("PUT", "sessions/s/threads/t/status-notices/acknowledged", "write"),
    ("POST", "sessions/s/threads/t/messages", "write"),
    ("POST", "sessions/s/threads/t/composer-predictions", "write"),
    ("POST", "config/sources/key/model-options", "read"),
    ("POST", "derived-executions", "write"),
    ("POST", "workspace/files/events", "subscribe"),
    ("POST", "workspace/files/references", "read"),
    ("POST", "session-catalog/refresh", "read"),
])
def test_workspace_dispatch_contract(method, path, expected):
    for prefix in ("/api/v1/", "/api/v1/workspaces/w/"):
        contract = lookup_operation(method, prefix + path + "?operation=read")
        assert contract and contract[:2] == ("workspace", expected)
        assert expected == "read" or not contract[2]


@pytest.mark.parametrize(("method", "path", "expected"), [
    ("POST", "channels/snapshot", "read"),
    ("POST", "channels/accounts", "write"),
    ("POST", "channels/events", "subscribe"),
    ("GET", "config/user-data/status", "read"),
    ("GET", "secrets", "read"),
    ("POST", "service-plugins/install-operation", "receipt"),
    ("POST", "service-plugins/install", "write"),
    ("POST", "service-plugins/inventory/events", "subscribe"),
    ("POST", "service-plugins/status", "read"),
    ("POST", "service-plugins/restart", "write"),
])
def test_gateway_dispatch_contract(method, path, expected):
    assert lookup_operation(method, "/api/gateway/" + path)[:2] == ("gateway", expected)


@pytest.mark.parametrize("action", ["read", "receipt", "subscribe", "write"])
def test_new_hidden_post_requires_explicit_contract(action):
    workspace, gateway = FastAPI(), FastAPI()

    @workspace.post("/hidden/{identity}", include_in_schema=False)
    async def handler(identity: str):
        return identity

    with pytest.raises(ValueError, match="缺少 HTTP 派发合同"):
        operation_index(gateway, workspace)
    http_operation("workspace", action)(handler)
    assert operation_index(gateway, workspace)["POST"]["hidden"]["{}"][""] == ("workspace", action, False)
    with pytest.raises(ValueError, match="重复"):
        http_operation("workspace", action)(handler)

    @workspace.post("/hidden/{other}")
    @http_operation("workspace", "write" if action == "read" else "read")
    async def duplicate(other: str):
        return other

    with pytest.raises(ValueError, match="冲突"):
        operation_index(gateway, workspace)


def test_proxy_paths_require_a_registered_destination():
    for path in ("/api/v1/unknown", "/api/v1/session-catalog/unknown", "/api/v1/workspaces/w/session-catalog/unknown"):
        assert lookup_operation("GET", path) is None
    assert lookup_operation("GET", "/api/gateway/service-plugins/pkg/p/services/s/api/anything") == (
        "protocol", "dispatch", False,
    )

def test_every_generated_route_resolves_its_declared_dispatch():
    def walk(method, node, path):
        for segment, value in node.items():
            if segment not in {"", "*"}:
                walk(method, value, path + "/" + ("sample" if segment == "{}" else segment))
                continue
            url = path + ("/sample/file" if segment == "*" else "")
            assert lookup_operation(method, url) == value, (method, url)
            assert is_realtime_subscription_path(method, url) == (value[1] == "subscribe"), (method, url)
            assert not value[2] or value[1] == "read"

    for method, root in ROUTES.items():
        walk(method, root, "")


# 仅登记拥有路由的函数和已定义的专用协议，不按文件整体放行。
_ROUTE_OWNERS = {
    "acquire_route_reference": {
        ("server/workspace_proxy.py", "acquire_route_reference"),
        ("server/workspace_proxy.py", "_proxy_workspace_request"),
        ("server/workspace_proxy.py", "proxy_node_debug_dap"),
        ("routes/workspace_migration.py", "routes"),
    },
    "acquire_remote_gateway_reference": {
        ("server/management_routes.py", "acquire_management_route"),
        ("control/diagnostic_log_transport.py", "read_diagnostic_log_target"),
    },
    "remote_gateway_url": {
        ("runtime/controller.py", "_delegated_probe"),
        ("runtime/controller.py", "_delegated_restart"),
        ("runtime/controller.py", "_delegated_runtime_state"),
    },
    "acquire_management_route": {
        ("server/management_routes.py", "management_gateway_route"),
        ("runtime/user_data_observation.py", "_observe"),
    },
}


def _route_bypasses(path, source):
    if not any(key in source for key in _ROUTE_OWNERS):
        return []
    errors = []

    def visit(node, owner):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            owner = node.name
        if isinstance(node, ast.Attribute) or isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            name = node.attr if isinstance(node, ast.Attribute) else node.id
            if name in _ROUTE_OWNERS and (path, owner) not in _ROUTE_OWNERS[name]:
                errors.append(f"{path}:{node.lineno} {owner} 绕过准入获取 {name}")
        for child in ast.iter_child_nodes(node):
            visit(child, owner)

    visit(ast.parse(source), "")
    return errors


@pytest.mark.parametrize("operation", list(_ROUTE_OWNERS))
def test_business_route_cannot_take_address_or_lease(operation):
    source = f"async def business():\n    get = registry.{operation}\n    return get(key)"
    assert _route_bypasses("routes/business.py", source)


def test_gateway_business_requests_enter_before_acquiring_routes():
    root = Path("app/gateway")
    errors = [
        error for module in ("routes", "control", "server", "runtime")
        for path in (root / module).rglob("*.py")
        for error in _route_bypasses(path.relative_to(root).as_posix(), path.read_text(encoding="utf-8"))
    ]
    assert not errors, errors
