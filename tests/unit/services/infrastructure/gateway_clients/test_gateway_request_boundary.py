"""只检查产品 Gateway 寻址与本机授权。第三方 HTTP 和专用协议保留独立传输。"""

import ast
from pathlib import Path

import pytest

# 例外按协议方法登记，同文件新增普通请求仍须走 GatewayRequests。
_PROTOCOLS = {
    "gateway_client_common.py": {"__init__", "resolve_gateway_url", "request", "headers"},
    "config_service/config_runtime_accessors.py": {"get_gateway_connection_url"},
    "gateway_channel_client.py": {"_binding_frames"},
    "gateway_session_context_client.py": {"history_evidence_changes"},
    "gateway_search/client.py": {"search"},
    "gateway_plugin_transport.py": {"observe"},
    "node_debug/process/plugin_runtime.py": {"connect"},
    "mcp/session_runtime.py": {"handle_async_request", "production_mcp_session_factory"},
    "resource_platform/sources/personal_sources.py": {"observe", "bind", "current"},
    "resource_platform/sources/gateway_skill_sources.py": {"reconcile", "_wait_for_publication"},
    "workspace_files/paths.py": {"_request"},
    "workspace_files/sending.py": {"client"},
    "workspace_files/receiving.py": {"_authorize_publication"},
}
_MARKERS = ("X-Local-Token", "BACKYARD_GATEWAY_URL", "get_gateway_local_token",
            "get_gateway_connection_url", "resolve_gateway_url", "/api/gateway/", "/api/internal/service-plugins/")


def _bypasses(path: Path, source: str) -> list[str]:
    if not any(marker in source for marker in _MARKERS):
        return []
    exempt = _PROTOCOLS.get(str(path).removeprefix("app/services/infrastructure/"), set())
    result = []
    for fn in ast.walk(ast.parse(source)):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or fn.name in exempt:
            continue
        nodes = list(ast.walk(fn))
        strings = {node.value for node in nodes if isinstance(node, ast.Constant) and isinstance(node.value, str)}
        calls = [node.func for node in nodes if isinstance(node, ast.Call)]
        names = {node.attr if isinstance(node, ast.Attribute) else node.id
                 for node in calls if isinstance(node, (ast.Name, ast.Attribute))}
        direct = strings.intersection(_MARKERS[:2]) or names.intersection(_MARKERS[2:5])
        raw_http = any(value.startswith(_MARKERS[5:]) for value in strings) and (
            names.intersection({"post", "put", "patch", "delete", "stream", "AsyncClient", "Client"})
            or any(isinstance(node, ast.Attribute) and node.attr in {"get", "request"}
                   and ast.unparse(node.value).endswith(("client", "httpx", "requests.client")) for node in calls)
        )
        if direct or raw_http:
            result.append(f"{path}:{fn.lineno} {fn.name}")
    return result


@pytest.mark.parametrize("path, expression, rejected", [
    ("ordinary.py", 'await owner.requests.request(GatewayCall.GET, "/api/gateway/list")', False),
    ("ordinary.py", 'await client.get("https://provider.invalid/models")', False),
    ("ordinary.py", 'await client.get("/api/gateway/list")', True),
    ("ordinary.py", 'await owner.requests.client.request("POST", "/api/gateway/write")', True),
    ("ordinary.py", 'headers = {"X-Local-Token": credential}', True),
    ("ordinary.py", 'url = config.get_gateway_connection_url()', True),
    ("gateway_search/client.py", 'url = config.get_gateway_connection_url()', True),
])
def test_gateway_boundary_examples(path, expression, rejected):
    assert bool(_bypasses(Path("app/services/infrastructure") / path, f"async def business():\n    {expression}")) is rejected


def test_workspace_products_use_registered_gateway_entrypoints():
    errors = [error for root in ("services", "agents", "runtime", "tool_testing")
              for path in (Path("app") / root).rglob("*.py")
              for error in _bypasses(path, path.read_text(encoding="utf-8"))]
    assert not errors, errors
