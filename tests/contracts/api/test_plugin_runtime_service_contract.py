"""运行服务省略可选 UI，同时保持既有 wire 字段和结构漂移检查。"""

from __future__ import annotations

import pytest
from backyard.gateway.v2 import service_plugin_pb2
from backyard_plugin_sdk.commands import PluginInstanceStatus
from google.protobuf.descriptor_pb2 import FieldDescriptorProto, FileDescriptorSet
from pydantic.json_schema import JsonSchemaValue

from app.protocol.openapi import assert_gateway_http_schemas
from app.protocol.schema import descriptor_pool_from_set


def test_runtime_service_json_remains_valid_for_existing_wire(gateway_openapi: JsonSchemaValue) -> None:
    for name in ("PluginInstanceStatus", "PluginInstanceView"):
        descriptor = service_plugin_pb2.DESCRIPTOR.message_types_by_name[name]
        service = descriptor.fields_by_name["services"]
        assert service.number == 13
        assert service.message_type.full_name == "backyard.gateway.v2.PluginServiceContribution"
        assert service.message_type.fields_by_name["ui"].has_presence
    status = PluginInstanceStatus.model_validate({
        "gateway_id": "gateway-test", "package_id": "test.package", "package_version": "1.0.0",
        "plugin_id": "probe", "instance_scope": "gateway", "instance_id": "instance-test",
        "management_protocol_version": 1, "extension_contract_version": 1, "status": "ready", "process_id": 123,
        "services": [{"service_id": "echo", "service_type": "terminal", "protocol": "http",
            "ui": {"future_presentation": True}}],
    })
    assert status.model_dump()["services"] == [{"service_id": "echo", "service_type": "terminal", "protocol": "http"}]
    assert_gateway_http_schemas(gateway_openapi)


@pytest.mark.parametrize(("model", "field"), [
    ("PluginServiceDescriptor", "service_id"), ("PluginServiceDescriptor", "protocol"),
    ("PluginServiceContribution", "ui"),
])
def test_service_projection_keeps_runtime_and_manifest_field_checks(
    gateway_openapi: JsonSchemaValue, model: str, field: str,
) -> None:
    gateway_openapi["components"]["schemas"][model]["properties"][field] = {"type": "integer"}
    with pytest.raises(ValueError, match="公开结构与 proto 类型不一致"):
        assert_gateway_http_schemas(gateway_openapi)


def test_service_projection_does_not_hide_new_wire_fields(
    gateway_openapi: JsonSchemaValue, http_descriptor_bundle: FileDescriptorSet,
) -> None:
    message = next(message for file in http_descriptor_bundle.file for message in file.message_type
        if message.name == "PluginServiceContribution")
    message.field.add(name="required_route", number=100, type=FieldDescriptorProto.TYPE_STRING)
    pool = descriptor_pool_from_set(http_descriptor_bundle.SerializeToString())
    with pytest.raises(ValueError, match="required_route"):
        assert_gateway_http_schemas(gateway_openapi, pool)
