from __future__ import annotations

from pathlib import Path
from uuid import UUID

import pytest

from app.services.infrastructure.config.policy import (
    ConfigPolicyRegistry,
    ConfigPolicyRule,
    gateway_config_policy,
    validate_policy_manifest,
    workspace_config_policy,
)
from app.services.infrastructure.config.state import changed_json_paths, new_config_id
from configs.runtime import read_jsonc_object


def test_config_record_id_preserves_prefix_and_uses_uuidv7():
    prefix, payload = new_config_id("gateway_generation").rsplit("_", 1)
    assert prefix == "gateway_generation"
    assert len(payload) == 32 and UUID(hex=payload).version == 7


def test_config_policy_prefers_longest_explicit_path_and_marks_missing_defaults():
    registry = ConfigPolicyRegistry(
        domain="workspace",
        default_policy="restart_workspace",
        rules=(
            ConfigPolicyRule("/runtime/**", "next_job", "next_job"),
            ConfigPolicyRule(
                "/runtime/agent/run/timeout_seconds",
                "next_session",
                "next_session",
            ),
        ),
    )
    decisions = registry.classify(
        (
            "/runtime/agent/run/timeout_seconds",
            "/unknown/value",
        )
    )
    assert decisions[0].policy == "next_session"
    assert decisions[0].policy_missing is False
    assert decisions[1].policy == "restart_workspace"
    assert decisions[1].policy_missing is True


def test_builtin_policies_cover_workspace_and_gateway_restart_boundaries():
    assert workspace_config_policy().restart_paths(("/mcp/tools",)) == ("/mcp/tools",)
    assert workspace_config_policy().restart_paths(("/llm/providers",)) == ()
    assert workspace_config_policy().activation_scope_for(
        ("/llm/providers",)
    ) == "next_job"
    assert workspace_config_policy().activation_scope_for(
        ("/runtime/gateway/connection/url",)
    ) == "next_job"
    assert gateway_config_policy().restart_paths(("/workspaces/0/host",)) == (
        "/workspaces/0/host",
    )
    assert gateway_config_policy().restart_paths(("/logging/runtime/level",)) == ()


def test_agent_directory_edits_publish_without_workspace_restart():
    registry = workspace_config_policy()
    paths = ("/agents/reviewer", "/agents/reviewer/name", "/agents/reviewer/tools/enabled")
    assert registry.restart_paths(paths) == ()
    assert registry.activation_scope_for(paths) == "next_job"
    assert registry.activation_scope_for(("/default_agent",)) == "next_session"


@pytest.mark.parametrize("remove", [False, True])
def test_browser_object_changes_use_field_policy_without_admitting_unknown_fields(remove):
    policy = workspace_config_policy()
    previous = {"runtime": {}}
    current = {"runtime": {"browser": {"recording_max_bytes": 1_000_000}}}
    if remove:
        previous, current = current, previous
    paths = policy.changed_paths(previous, current)
    assert paths == ("/runtime/browser/recording_max_bytes",)
    assert not policy.restart_paths(paths)
    assert policy.activation_scope_for(paths) == "current"

    with_unknown = {"runtime": {"browser": {"recording_max_bytes": 1_000_000, "unknown": False}}}
    assert policy.restart_paths(policy.changed_paths({"runtime": {}}, with_unknown)) == (
        "/runtime/browser/unknown",
    )
    with_explicit = {"runtime": {"compaction": {"catalog": {"trusted_sources": {"/example": {}}}}}}
    assert policy.restart_paths(policy.changed_paths({"runtime": {}}, with_explicit)) == (
        "/runtime/compaction/catalog/trusted_sources",
    )


def test_activation_scope_exposes_mixed_and_restart_candidate_boundaries():
    assert workspace_config_policy().activation_scope_for(
        ("/runtime/agent/run/timeout_seconds",)
    ) == "next_job"
    assert gateway_config_policy().activation_scope_for(
        ("/logging/runtime/level", "/features/session_catalog/enabled")
    ) == "mixed"
    assert workspace_config_policy().activation_scope_for(
        ("/ui/theme", "/logger")
    ) == "restart_workspace"


@pytest.mark.parametrize("path", [
    "/context/resource_activation",
    "/context/resource_activation/default_boundary",
    "/context/resource_activation/overrides",
    "/context/resource_activation/overrides/workspace_agents",
])
def test_resource_activation_changes_publish_for_next_job_without_workspace_restart(path):
    registry = workspace_config_policy()
    decision, = registry.classify((path,))
    assert decision.policy == "next_job" and decision.activation_scope == "next_job"
    assert not decision.policy_missing
    assert registry.restart_paths((path,)) == ()
    # 此规则仅发布候选；执行层仍按原Turn冻结，不扩大到其它context配置。
    unknown, = registry.classify(("/context/unknown",))
    assert unknown.policy == "restart_workspace" and unknown.policy_missing


def test_changed_json_paths_uses_declared_array_identity_or_array_root():
    previous = {"workspaces": [{"connection_id": "a", "host": "old"}]}
    current = {"workspaces": [{"connection_id": "a", "host": "new"}]}
    assert changed_json_paths(previous, current) == ("/workspaces",)
    assert changed_json_paths(
        previous,
        current,
        array_identity_keys=gateway_config_policy().array_identity_keys(),
    ) == ("/workspaces/a/host",)
    assert changed_json_paths(
        {"workspaces": [{"connection_id": "a"}, {"connection_id": "b"}]},
        {"workspaces": [{"connection_id": "b"}, {"connection_id": "a"}]},
        array_identity_keys=gateway_config_policy().array_identity_keys(),
    ) == ("/workspaces",)
    assert gateway_config_policy().restart_paths(("/workspaces",)) == ("/workspaces",)
    assert gateway_config_policy().array_identity_keys() == {
        "/workspaces": "connection_id"
    }


def test_changed_json_paths_escapes_slashes_and_tildes_in_member_names():
    previous = {"values": {"ROOT/~": "before"}}
    current = {"values": {"ROOT/~": "after"}}
    assert changed_json_paths(previous, current) == ("/values/ROOT~1~0",)


def test_config_policy_rejects_duplicate_patterns():
    with pytest.raises(ValueError, match="重复登记"):
        ConfigPolicyRegistry(
            domain="gateway",
            default_policy="restart_gateway",
            rules=(
                ConfigPolicyRule("/ui/*", "immediate_read", "current"),
                ConfigPolicyRule("/ui/*", "next_job", "next_job"),
            ),
        )


def test_schema_policy_manifests_match_runtime_policy_registries():
    for schema_path, registry in (
        ("configs/workspace_schema.jsonc", workspace_config_policy()),
        ("configs/gateway_schema.jsonc", gateway_config_policy()),
    ):
        schema = read_jsonc_object(Path(schema_path))
        validate_policy_manifest(schema, registry)


def test_schema_policy_manifest_rejects_drift():
    schema = read_jsonc_object(Path("configs/gateway_schema.jsonc"))
    manifest = schema["x-backyard-policy-manifest"]
    assert isinstance(manifest, list)
    manifest[0] = {**manifest[0], "policy": "next_job"}
    with pytest.raises(ValueError, match="策略表不一致"):
        validate_policy_manifest(schema, gateway_config_policy())


def test_single_level_policy_does_not_admit_unknown_server_fields():
    single = ConfigPolicyRule("/mcp/servers/*", "immediate_read", "current")
    assert single.matches("/mcp/servers/alpha")
    assert not single.matches("/mcp/servers/alpha/unknown")
    recursive = ConfigPolicyRule("/agents/*/instructions/**", "next_job", "next_job")
    assert recursive.matches("/agents/coder/instructions/system/path")
    assert not recursive.matches("/agents/coder/tools/system/path")


@pytest.mark.parametrize("field", [
    "enabled", "transport", "service", "service/gateway_id", "service/workspace_id",
    "service/package_id", "service/package_version", "service/plugin_id", "service/service_id",
    "url", "headers", "headers/Authorization",
])
def test_supported_mcp_connection_changes_use_declared_hot_policy(field):
    path = f"/mcp/servers/alpha/{field}"
    decision, = workspace_config_policy().classify((path,))
    assert decision.policy == "immediate_read" and decision.activation_scope == "current"
    assert not decision.policy_missing


@pytest.mark.parametrize("path", [
    "/mcp/servers/alpha/unknown", "/mcp/servers/alpha/auth",
    "/mcp/servers/alpha/url/nested", "/mcp/servers/alpha/transport/nested",
])
def test_unverified_mcp_paths_keep_restart_classification(path):
    registry = workspace_config_policy()
    decision, = registry.classify((path,))
    assert decision.policy == "restart_workspace" and decision.policy_missing
    assert registry.activation_scope_for(("/mcp/servers/alpha/url", path)) == "restart_workspace"


def test_mcp_supervision_timeout_is_declared_restart_configuration():
    decision, = workspace_config_policy().classify(("/mcp/supervision/sealed_call_timeout_seconds",))
    assert decision.policy == "restart_workspace" and not decision.policy_missing


def test_mcp_server_add_remove_uses_the_real_diff_without_recursive_admission():
    before = {"mcp": {"servers": {"alpha": {"transport": "streamable_http", "url": "https://old.example/mcp"}}}}
    after = {"mcp": {"servers": {"beta": {"transport": "streamable_http", "url": "https://new.example/mcp"}}}}
    policy = workspace_config_policy()
    paths = policy.changed_paths(before, after)
    assert paths == ("/mcp/servers/alpha", "/mcp/servers/beta")
    assert policy.restart_paths(paths) == ()


def test_recursive_policy_cannot_hide_unmatched_levels():
    with pytest.raises(ValueError, match="只能位于末尾"):
        ConfigPolicyRegistry(domain="workspace", default_policy="restart_workspace", rules=(
            ConfigPolicyRule("/mcp/**/url", "immediate_read", "current"),
        ))


def _unreviewed_definition_fields(schema: dict) -> list[str]:
    """发布检查用真实导出规则核对固定字段，动态键沿值 Schema 递归。"""
    from jsonpointer import resolve_pointer

    from app.services.infrastructure.config.definition_sync import (
        _AGENT,
        _API_MODE,
        _PORTABLE_PARAMETERS,
    )

    reviewed = {f"agent.{key}".rstrip("."): fields for key, fields in _AGENT.items()}
    reviewed.update({f"options.api_mode.{key}".rstrip("."): fields for key, fields in _API_MODE.items()})
    # config_ref 在目标重建。认证、请求头、文件和工具工厂仅在本机使用。
    reviewed.update({
        "providers.*": {"name", "config_ref", "models"},
        "providers.*.models.*": {"name", "model", "config_ref"},
        "options": {"endpoint", "custom_llm_provider", "api_mode", "request_options", "mode", "supported_endpoints",
                    "api_key", "auth", "auth_header"},
        "options.request_options": {"parameters", "default_headers"},
        "options.request_options.parameters": _PORTABLE_PARAMETERS,
        "plans.*": {"name", "primary", "fallbacks"},
    })
    for member in ("plans.*.primary", "plans.*.fallbacks"):
        reviewed[member] = {"provider_id", "model_id", "request_options"}
        reviewed[member + ".request_options"] = {"parameters"}
        reviewed[member + ".request_options.parameters"] = _PORTABLE_PARAMETERS
    local = {"agent.instructions.system_prompt_file", "agent.instructions.runtime_identity.description_file",
             "agent.tools.custom.name", "agent.tools.custom.factory", "agent.tools.custom.options",
             "options.auth", "options.auth_header", "options.api_key", "options.request_options.default_headers"}
    missing = set()

    def visit(node: dict, path: str) -> None:
        if "$ref" in node:
            visit(resolve_pointer(schema, node["$ref"].removeprefix("#")), path)
        for key, child in node.get("properties", {}).items():
            field = f"{path}.{key}"
            if field in local:
                continue
            if key not in reviewed.get(path, set()) or child.get("writeOnly"):
                missing.add(field)
            visit(child, field)
        if isinstance(node.get("items"), dict):
            visit(node["items"], path)
        for union in ("oneOf", "anyOf", "allOf"):
            for branch in node.get(union, []):
                visit(branch, path)
        dynamic = node.get("additionalProperties")
        if isinstance(dynamic, dict):
            visit(dynamic, path + ".*")

    definitions = schema["$defs"]
    llm = definitions["workspaceSettings"]["properties"]["llm"]["properties"]
    visit(definitions["agentConfig"], "agent")
    visit(definitions["modelOptions"], "options")
    visit(llm["providers"], "providers")
    visit(llm["model_plans"], "plans")
    return sorted(missing)


def test_release_review_covers_nested_portable_fields_and_reports_unclassified_path():
    schema = read_jsonc_object(Path("configs/workspace_schema.jsonc"))
    assert _unreviewed_definition_fields(schema) == []
    model_info = schema["$defs"]["modelOptions"]["properties"]["api_mode"]["properties"]["model_info"]
    model_info["properties"]["future_private_field"] = {"type": "string"}
    assert _unreviewed_definition_fields(schema) == ["options.api_mode.model_info.future_private_field"]
