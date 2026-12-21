from __future__ import annotations

from backyard.common.v1 import service_lifecycle_pb2
from backyard.gateway.v2 import health_pb2

from app.schemas.gateway.diagnostics import GatewayHealthDTO


def gateway_health_to_proto(
    value: GatewayHealthDTO,
) -> health_pb2.GatewayHealth:
    status = health_pb2.GatewayHealth(
        gateway_id=value.gateway_id,
        status=service_lifecycle_pb2.SERVICE_STATUS_READY
        if value.status == "ok"
        else service_lifecycle_pb2.SERVICE_STATUS_UNSPECIFIED,
        process_id=value.process_id,
        development_restart_available=value.development_restart_available,
    )
    if value.active_workspace is not None:
        status.active_workspace.gateway_id = value.active_workspace.gateway_id
        status.active_workspace.workspace_id = value.active_workspace.workspace_id
    return status
