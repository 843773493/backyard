from __future__ import annotations

import pytest
from backyard_plugin_sdk.commands import (
    PluginInstanceStatus,
    PluginRuntimeIdentity,
    PluginServiceContribution,
)
from pydantic import ValidationError


@pytest.fixture
def runtime_identity() -> dict[str, object]:
    return {"gateway_id": "gateway-test", "package_id": "test.package", "package_version": "1.0.0",
        "plugin_id": "probe", "instance_scope": "gateway", "instance_id": "instance-test",
        "management_protocol_version": 1, "extension_contract_version": 1,
        "services": [{"service_id": "echo", "service_type": "terminal", "protocol": "http"}]}


def test_runtime_accepts_optional_extensions_without_publishing_them(runtime_identity):
    service, = runtime_identity["services"]
    runtime_identity["services"] = [{**service, "ui": {"future_presentation": True}, "future_optional": 42}]
    runtime_identity["future_optional"] = {"hint": "optional"}
    identity = PluginRuntimeIdentity.model_validate(runtime_identity)
    assert identity.model_dump()["services"] == [service]
    assert "future_optional" not in identity.model_dump()
    receipt = PluginInstanceStatus.model_validate({**identity.model_dump(), "status": "ready", "process_id": 123})
    assert receipt.model_dump()["services"] == [service]
    with pytest.raises(ValidationError, match="Extra inputs"):
        PluginServiceContribution.model_validate({**service, "future_optional": 42})


@pytest.mark.parametrize("change", [
    {"gateway_id": ""}, {"management_protocol_version": 2}, {"workspace_id": "unexpected"},
    {"services": [{"service_id": "echo", "service_type": "terminal", "protocol": "dap"}]},
    {"services": [{"service_id": "echo", "service_type": "future", "protocol": "http"}]},
    {"services": [{"service_id": "echo", "service_type": "terminal", "protocol": 42}]},
    {"services": [{"service_id": "echo", "service_type": "terminal", "protocol": "http"}] * 2},
])
def test_runtime_still_rejects_invalid_identity_and_service_contract(runtime_identity, change):
    with pytest.raises(ValidationError):
        PluginRuntimeIdentity.model_validate({**runtime_identity, **change})
