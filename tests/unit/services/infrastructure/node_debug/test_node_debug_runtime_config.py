from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest
from pydantic import ValidationError

from app.core.path_utils import get_user_workspace_config_path
from app.core.resource_uri import resource_display_uri
from app.schemas.internal_v2.node_debug import NodeDebugLaunchProfileDTO
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.external_resource_leases import (
    ExternalResourceLeaseLedger,
)
from app.services.infrastructure.node_debug.service import NodeDebugService
from app.services.infrastructure.node_debug.session.fork import (
    build_workspace_fork_config,
)
from configs.inheritance.resolver import ConfigNodeValidationError
from configs.installer import install_workspace_configuration
from configs.runtime import read_jsonc_object
from tests.support.node_debug_dependencies import (
    node_debug_file_paths,
    permissive_node_debug_session_admission,
)


def _write_workspace_settings(settings: dict) -> None:
    path = get_user_workspace_config_path()
    document = read_jsonc_object(path)
    document["settings"] = {"workspace": settings}
    path.write_text(json.dumps(document), encoding="utf-8")


def _configure_debug(debug: dict) -> None:
    _write_workspace_settings({"runtime": {"debug": debug}})


def test_debug_runtime_config_uses_loopback_dynamic_defaults() -> None:
    service = ConfigService()

    config = service.get_debug_runtime_config()

    assert config["enabled"] is True
    assert config["default_adapter"] == "node_inspector"
    assert config["node"]["inspector_host"] == "127.0.0.1"
    assert config["node"]["inspector_port"] == 0
    assert config["python"]["debugpy_port"] == 0


def test_debug_runtime_config_rejects_public_inspector_host() -> None:
    _configure_debug({"node": {"inspector_host": "0.0.0.0"}})
    service = ConfigService()

    with pytest.raises(ValueError, match="必须是 loopback 地址"):
        service.get_debug_runtime_config()


def test_debug_runtime_config_preserves_target_node_executable(tmp_path: Path) -> None:
    executable = str(tmp_path / "target-node")
    _configure_debug({"node": {"executable": executable}})
    service = ConfigService()

    assert service.get_debug_runtime_config()["node"]["executable"] == executable


def test_debug_runtime_config_reads_launch_profile_and_timeout() -> None:
    _configure_debug({
        "command_timeout_seconds": 4,
        "launch_profiles": {
            "node-test": {
                "adapter": "node_inspector",
                "runtime": "node",
                "program": "fixtures/debug.mjs",
                "working_directory": "fixtures",
                "args": ["--fixture"],
            },
        },
    })
    service = ConfigService()

    config = service.get_debug_runtime_config()

    assert config["command_timeout_seconds"] == 4.0
    assert config["launch_profiles"]["node-test"]["program"] == (
        "fixtures/debug.mjs"
    )
    assert config["launch_profiles"]["node-test"]["args"] == ["--fixture"]


def test_node_debug_capabilities_hide_runtime_endpoints_and_mark_support(
    tmp_path: Path,
) -> None:
    _configure_debug({
        "node": {"inspector_host": "127.0.0.1", "inspector_port": 8217},
        "launch_profiles": {
            "node-test": {
                "adapter": "node_inspector",
                "runtime": "node",
                "program": "fixtures/debug.mjs",
                "working_directory": "fixtures",
                "args": ["--fixture"],
            },
            "python-future": {
                "adapter": "debugpy",
                "runtime": "python",
                "program": "fixtures/debug.py",
                "working_directory": "fixtures",
                "args": [],
            },
        },
    })
    config_service = ConfigService()
    service = NodeDebugService(
        workspace_root=tmp_path,
        file_paths=node_debug_file_paths(tmp_path),
        config_service=config_service,
        session_admission=permissive_node_debug_session_admission(),
        external_resource_leases=ExternalResourceLeaseLedger(),
    )

    capabilities = service.get_capabilities()
    payload = capabilities.model_dump(mode="json")

    assert payload["supported_adapters"] == ["node_inspector"]
    profiles = {item["name"]: item for item in payload["launch_profiles"]}
    assert profiles["node-test"]["supported"] is True
    assert profiles["python-future"]["supported"] is False
    paths = node_debug_file_paths(tmp_path)
    assert profiles["node-test"]["program"] == paths.resolve("fixtures/debug.mjs")[1]
    assert profiles["python-future"]["program"] == paths.resolve("fixtures/debug.py")[1]
    assert profiles["node-test"]["working_directory"] == paths.resolve("fixtures")[1]
    assert "inspector_host" not in payload
    assert "inspector_port" not in payload
    assert "debugpy_port" not in payload


@pytest.mark.parametrize("input_kind", ("relative", "absolute", "uri"))
def test_capability_profiles_project_future_files_without_native_paths(
    tmp_path: Path, input_kind: str,
) -> None:
    paths = node_debug_file_paths(tmp_path)
    expected_program = paths.resolve("future/entry.mjs")[1]
    expected_directory = paths.resolve("future")[1]
    program, directory = {
        "relative": ("future/entry.mjs", "future"),
        "absolute": (str(tmp_path / "future/entry.mjs"), str(tmp_path / "future")),
        "uri": (expected_program, expected_directory),
    }[input_kind]
    _configure_debug({"launch_profiles": {"future": {
        "adapter": "node_inspector", "runtime": "node", "program": program,
        "working_directory": directory, "args": ["--fixture"],
    }}})
    config = ConfigService()
    service = NodeDebugService(
        workspace_root=tmp_path, file_paths=paths, config_service=config,
        session_admission=permissive_node_debug_session_admission(),
        external_resource_leases=ExternalResourceLeaseLedger(),
    )
    payload = service.get_capabilities().model_dump(mode="json")
    profile = next(p for p in payload["launch_profiles"] if p["name"] == "future")
    assert profile["program"] == expected_program
    assert profile["working_directory"] == expected_directory
    assert profile["args"] == ["--fixture"]
    assert str(tmp_path) not in json.dumps(payload)
    assert not (tmp_path / "future").exists()
    # fork 冻结内部配置输入，公开能力独立投影 URI，不把 DTO 当作运行配置。
    frozen = build_workspace_fork_config(tmp_path, config.get_debug_runtime_config())
    assert frozen.launch_profiles["future"].program == program
    assert frozen.launch_profiles["future"].working_directory == directory
    # 能力查询不检查存在性；同一引用到真正启动校验时仍明确失败。
    with pytest.raises(FileNotFoundError, match="调试脚本不存在"):
        service._configuration_factory.resolve_script_path(profile["program"])


@pytest.mark.parametrize("field", ["program", "working_directory"])
@pytest.mark.parametrize("reference", [
    "/private/debug-secret", r"C:\x\debug-secret", r"\\target\x\debug-secret",
    "relative/debug-secret.mjs", "file:///private/debug-secret",
    resource_display_uri(scope="user", scope_id="local", kind="config", tail_segments=("workspace",)),
])
def test_public_launch_profile_rejects_unresolved_references(field: str, reference: str) -> None:
    with pytest.raises(ValidationError) as captured:
        NodeDebugLaunchProfileDTO.model_validate({
            "name": "node-test", "adapter": "node_inspector", "runtime": "node", "supported": True,
            field: reference,
        })
    assert captured.value.errors()[0]["loc"] == (field,)


def test_capability_profile_rejects_foreign_workspace_uri(tmp_path: Path) -> None:
    paths = node_debug_file_paths(tmp_path)
    foreign_uri = resource_display_uri(
        scope="workspace", scope_id="00000000-0000-4000-8000-000000000001",
        kind="files", tail_segments=("root", "entry.mjs"),
    )
    _configure_debug({"launch_profiles": {"foreign": {
        "adapter": "node_inspector", "runtime": "node", "program": foreign_uri,
        "working_directory": "", "args": [],
    }}})
    config = ConfigService()
    service = NodeDebugService(
        workspace_root=tmp_path, file_paths=paths, config_service=config,
        session_admission=permissive_node_debug_session_admission(),
        external_resource_leases=ExternalResourceLeaseLedger(),
    )
    with pytest.raises(ValueError, match="工作区与固定目标不符"):
        service.get_capabilities()


def test_debug_runtime_config_reads_workspace_override(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    _configure_debug({"command_timeout_seconds": 5})
    path = install_workspace_configuration(workspace_root=workspace_root)
    document = read_jsonc_object(path)
    document["settings"] = {"workspace": {"runtime": {"debug": {
        "command_timeout_seconds": 3,
        "node": {"inspector_port": 8217},
    }}}}
    path.write_text(json.dumps(document), encoding="utf-8")
    service = ConfigService(workspace_root=workspace_root)

    config = service.get_debug_runtime_config()

    assert config["command_timeout_seconds"] == 3.0
    assert config["node"]["inspector_port"] == 8217


def test_development_template_contains_the_same_debug_defaults_as_inline() -> None:
    defaults = ConfigService().get_debug_runtime_config()
    get_user_workspace_config_path().write_bytes((Path.cwd() / "configs/workspace_dev.jsonc").read_bytes())
    assert ConfigService().get_debug_runtime_config() == defaults


@pytest.mark.parametrize(
    ("debug", "field_path", "rule"),
    [
        ({"node": {"executable": 42}}, ["node", "executable"], "type"),
        ({"node": {"inspector_port": 65536}}, ["node", "inspector_port"], "maximum"),
        ({"command_timeout_seconds": 0}, ["command_timeout_seconds"], "exclusiveMinimum"),
    ],
)
def test_debug_runtime_config_rejects_invalid_operational_values(
    debug: dict,
    field_path: list[str],
    rule: str,
) -> None:
    _configure_debug(debug)
    service = ConfigService()

    with pytest.raises(ConfigNodeValidationError) as captured:
        service.get_debug_runtime_config()
    issue, = captured.value.issues
    assert issue["path"] == ["workspace", "runtime", "debug", *field_path]
    assert issue["code"] == rule


def test_debug_runtime_schema_rejects_unknown_fields() -> None:
    _configure_debug({"unexpected": True})
    service = ConfigService()

    with pytest.raises(ValueError, match="JSON schema additionalProperties") as failure:
        service.validate_workspace_config()
    assert isinstance(failure.value.__cause__, jsonschema.ValidationError)
    assert "unexpected" in str(failure.value.__cause__)


def test_debug_tools_use_existing_confirmation_and_denylist_policy() -> None:
    _write_workspace_settings({"agents": {"default": {"tools": {
        "denylist": ["evaluate_expression"],
        "confirmation_required": ["evaluate_expression"],
    }}}})
    service = ConfigService()

    policy = service.resolve_agent_tool_policy("default")
    confirmations = service.resolve_agent_confirmation_tool_names("default")

    assert "evaluate_expression" in policy.disabled_names
    assert confirmations == frozenset({"evaluate_expression"})
