from __future__ import annotations

import re

from backyard.gateway.v2 import proxy_pb2

# 实时接入与上游连接池选择共用同一登记，新增订阅不能挤占普通 API 的连接额度。
_STREAM_PATHS = {
    "GET": re.compile(r"(?:/api/v1/(?:workspaces/[^/]+/)?(?:sessions/client-actions/events|session-catalog/(?:events/stream|snapshot/events)|resources/events|persistent-tasks/events|mcp/events|config/events/stream|jobs/control/events|workspace/files/transfers/events|debug/node/(?:events|configuration-events|summary-events)|sessions/(?:history/evidence/events|[^/]+/(?:traces/stream|control/events|resources/events|threads/[^/]+/(?:questions|history|compaction|transcript)/events)))|/api/gateway/(?:config/events/stream|config/user-data/events|diagnostics/(?:logs|resources|history)/stream|management/gateways/events|maintenance/installation-update/events|workspaces/events|provider-usage/events|port-forwards/events))"),
    "POST": re.compile(r"(?:/api/v1/(?:workspaces/[^/]+/)?(?:workspace/files/events|sessions/[^/]+/threads/[^/]+/status-notices/events)|/api/gateway/(?:service-plugins/(?:status|commands|configuration-schemas|inventory)|channels)/events)"),
}
_PLUGIN_OBSERVATION_STREAM = re.compile(
    r"/api/gateway/service-plugins/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/services/[A-Za-z0-9._-]+"
    r"/observations/[a-z][a-z0-9_-]{0,63}/events",
)
_FINITE_TURN_REPLAY_PATH = re.compile(
    r"/api/v1/(?:workspaces/[^/]+/)?sessions/[^/]+/turns/[^/]+/message-stream",
)


def is_plugin_observation_stream(method: str, path: str) -> bool:
    return method == "GET" and _PLUGIN_OBSERVATION_STREAM.fullmatch(path) is not None


def is_realtime_subscription_path(method: str, path: str) -> bool:
    pattern = _STREAM_PATHS.get(method)
    return (pattern is not None and pattern.fullmatch(path) is not None) or is_plugin_observation_stream(method, path)


def is_proxied_event_stream_path(method: str, path: str) -> bool:
    return is_realtime_subscription_path(method, path) or (
        method == "GET" and _FINITE_TURN_REPLAY_PATH.fullmatch(path) is not None
    )


def proxy_target_to_proto(
    *,
    gateway_id: str,
    workspace_id: str,
    service: str,
    path: str,
) -> proxy_pb2.ProxyTarget:
    if not gateway_id:
        raise ValueError("Gateway ProxyTarget 缺少 gateway_id")
    if not workspace_id:
        raise ValueError("Gateway ProxyTarget 缺少 workspace_id")
    if not service:
        raise ValueError("Gateway ProxyTarget 缺少 service")
    if not path.startswith("/"):
        raise ValueError(f"Gateway ProxyTarget path 必须以 / 开头: {path}")
    return proxy_pb2.ProxyTarget(
        gateway_id=gateway_id,
        workspace_id=workspace_id,
        service=service,
        path=path,
    )
