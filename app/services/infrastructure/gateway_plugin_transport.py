"""Workspace 到 Gateway 的产品插件寻址与请求身份。"""

from __future__ import annotations

from urllib.parse import quote

from backyard_plugin_sdk.request_context import get_current_request_id
from httpx import Headers

from app.core.gateway_credentials import get_gateway_local_token
from app.schemas.gateway.service_plugin import PluginBinding, PluginServiceReference


def plugin_http_path(binding: PluginBinding, path: str, *, service_id: str = "http") -> str:
    package_id, plugin_id = (quote(value, safe="") for value in (binding.package_id, binding.plugin_id))
    return f"/api/gateway/service-plugins/{package_id}/{plugin_id}/services/{service_id}{path}"


def plugin_query(binding: PluginBinding) -> list[tuple[str, str]]:
    assert binding.workspace_id is not None
    return [("package_version", binding.package_version), ("workspace_id", binding.workspace_id)]


def plugin_headers(binding: PluginBinding, *, streaming: bool = False) -> dict[str, str]:
    assert binding.workspace_id is not None
    headers = {
        "X-Local-Token": get_gateway_local_token(),
        "X-Backyard-Workspace-Id": binding.workspace_id,
        "X-Backyard-Resource-Owner": f"workspace-{binding.plugin_id}",
        **({"accept": "application/x-ndjson"} if streaming else {"content-type": "application/json"}),
    }
    if request_id := get_current_request_id():
        headers["X-Request-ID"] = request_id
    return headers


def plugin_reply_service(
    binding: PluginBinding, headers: Headers, *, service_id: str,
) -> PluginServiceReference:
    instance_id = headers.get("X-Backyard-Plugin-Instance-Id")
    gateway_id = headers.get("X-Backyard-Plugin-Gateway-Id")
    target_gateway = headers.get("X-Backyard-Target-Gateway-Id")
    if not instance_id or not gateway_id or target_gateway and target_gateway != gateway_id:
        raise ValueError("Gateway 插件回执缺少有效原实例身份")
    return PluginServiceReference(
        gateway_id=gateway_id, package_id=binding.package_id, package_version=binding.package_version,
        plugin_id=binding.plugin_id, instance_id=instance_id, service_id=service_id, workspace_id=binding.workspace_id,
    )
