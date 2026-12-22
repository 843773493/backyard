from __future__ import annotations

import json

import pytest
from backyard_plugin_sdk.commands import (
    PluginCommandCancelDTO,
    PluginCommandContribution,
    PluginCommandDescriptor,
    PluginCommandEventDTO,
    PluginCommandRegistrationsDTO,
    PluginShutdownDTO,
    plugin_command_router,
)
from pydantic import ValidationError


@pytest.fixture
def command() -> dict[str, object]:
    return {"id": "inspect", "handler": "inspect", "arguments_schema": {"type": "object"},
        "result_schema": {"type": "object"}}


def test_runtime_commands_consume_execution_fields_and_manifest_stays_strict(command):
    declaration = {**command, "title": "Inspect", "category": "Tools", "future_optional": {"icon": "inspect"}}
    assert PluginCommandDescriptor.model_validate(declaration).model_dump() == command
    with pytest.raises(ValidationError, match="Extra inputs"):
        PluginCommandContribution.model_validate(declaration)
    with pytest.raises(ValidationError):
        PluginCommandContribution.model_validate(command)


@pytest.mark.parametrize("change", [{"id": ""}, {"handler": ""}, {"handler": 42},
    {"arguments_schema": []}, {"result_schema": None}])
def test_runtime_commands_still_validate_execution_contract(command, change):
    with pytest.raises(ValidationError):
        PluginCommandDescriptor.model_validate({**command, **change})


def test_runtime_router_rejects_duplicate_command_ids(command, monkeypatch):
    monkeypatch.setenv("BACKYARD_PLUGIN_INSTANCE", json.dumps({
        "gateway_id": "gateway-test", "package_id": "test.package", "package_version": "1.0.0",
        "plugin_id": "probe", "instance_scope": "gateway", "instance_id": "instance-test",
        "management_protocol_version": 1, "extension_contract_version": 1, "services": [],
    }))
    monkeypatch.setenv("BACKYARD_PLUGIN_COMMANDS", json.dumps([command, command]))
    monkeypatch.setenv("BACKYARD_PLUGIN_PARAMETERS", "{}")

    async def inspect(arguments, context):
        return arguments

    async def shutdown():
        pass

    with pytest.raises(ValueError, match="运行命令标识不得重复"):
        plugin_command_router({"inspect": inspect}, shutdown=shutdown)


@pytest.mark.parametrize(("model", "payload", "invalid"), [
    (PluginCommandRegistrationsDTO, {"instance_id": "instance", "commands": [{"command_id": "inspect",
        "handler": "inspect", "registration_id": "registration", "future_optional": True}]},
        {"instance_id": 123}),
    (PluginShutdownDTO, {"instance_id": "instance", "process_id": 123, "accepted": True},
        {"accepted": "false"}),
    (PluginCommandCancelDTO, {"instance_id": "instance", "call_id": "call", "accepted": True},
        {"accepted": "false"}),
    (PluginCommandEventDTO, {"instance_id": "instance", "registration_id": "registration", "command_id": "inspect",
        "call_id": "call", "request_id": "request", "sequence": 1, "kind": "started"}, {"kind": "unknown"}),
])
def test_runtime_receipts_ignore_extensions_but_reject_wrong_known_types(model, payload, invalid):
    receipt = model.model_validate({**payload, "future_optional": True})
    assert "future_optional" not in receipt.model_dump()
    if "commands" in payload:
        assert receipt.model_dump()["commands"] == [{"command_id": "inspect", "handler": "inspect",
            "registration_id": "registration"}]
    with pytest.raises(ValidationError):
        model.model_validate({**payload, **invalid})
