from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest

from app.agents.policy.custom_tool_spec import resolve_agent_custom_tool_specs
from app.agents.policy.tool_capability import ToolMetadata, metadata_for_custom_tool
from app.services.infrastructure.config.source_uri import config_file_uri
from app.services.infrastructure.config_service import ConfigService
from configs import WORKSPACE_CONFIG_VERSION
from configs.inheritance import ConfigGraph
from configs.inheritance.resolver import ConfigNodeValidationError
from configs.installer import ConfigProfile, install_user_configuration
from configs.runtime import (
    merge_json_objects,
    read_jsonc_object,
    validate_config,
    validate_config_document_payload,
    validate_config_payload,
)


def test_schema_reuse_still_checks_each_candidate_and_schema_change(monkeypatch: pytest.MonkeyPatch) -> None:
    checks = []
    validator = jsonschema.Draft202012Validator
    check = validator.check_schema

    def count(schema):
        checks.append(schema)
        check(schema)

    monkeypatch.setattr(validator, "check_schema", staticmethod(count))
    schema = {"properties": {"port_for_schema_reuse": {"type": "integer"}}}
    validate_config_payload({"port_for_schema_reuse": 42}, schema=schema)
    with pytest.raises(ValueError, match="stage=config"):
        validate_config_payload({"port_for_schema_reuse": "bad"}, schema=schema)
    assert len(checks) == 1
    schema["properties"]["port_for_schema_reuse"]["type"] = "string"
    validate_config_payload({"port_for_schema_reuse": "ok"}, schema=schema)
    schema["properties"]["port_for_schema_reuse"]["type"] = "unknown"
    with pytest.raises(ValueError, match="stage=schema"):
        validate_config_payload({}, schema=schema)
    assert len(checks) == 3


@pytest.fixture(scope="module")
def workspace_schema() -> dict[str, object]:
    return read_jsonc_object(Path.cwd() / "configs/workspace_schema.jsonc")


@pytest.fixture
def workspace_graph(tmp_path: Path, workspace_schema: dict[str, object], profile: ConfigProfile) -> ConfigGraph:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_root = tmp_path / "home/config"
    install_user_configuration(config_root=config_root, profile=profile, workspace_root=workspace)
    entry = workspace / ".bkyd/workspace.jsonc"
    aliases = {
        "builtin:workspace": Path.cwd() / "configs/workspace_inline.jsonc",
        "user:workspace": config_root / "workspace.jsonc",
        "user:workspace_local": config_root / "workspace_local.jsonc",
    }
    names = {path: alias.replace(":", "_") for alias, path in aliases.items()}
    names[entry] = "workspace_root"
    if profile == "development":
        names[config_root / "workspace_dev.jsonc"] = "workspace_dev"
    return ConfigGraph(
        domain="workspace", version=WORKSPACE_CONFIG_VERSION, owner_id="workspace-test", entry=entry, aliases=aliases,
        settings_schema={"$ref": "#/$defs/effectiveSettings", "$defs": workspace_schema["$defs"]},
        options_schema={"$ref": "#/$defs/effectiveOptions", "$defs": workspace_schema["$defs"]},
        source_key=lambda path: names[path],
        source_uri=lambda path: config_file_uri(scope="user", scope_id="local", logical_name=names[path]),
        authorize_source=lambda path: path in names,
    )


@pytest.mark.parametrize("profile", ["default"])
def test_workspace_rejects_gateway_user_data(workspace_graph: ConfigGraph) -> None:
    entry = workspace_graph.entry.path
    document = read_jsonc_object(entry)
    document["settings"] = {"workspace": {"user_data": {"memory": {"enabled": False}}}}
    entry.write_text(json.dumps(document))
    with pytest.raises(ConfigNodeValidationError):
        workspace_graph.resolve_scope()


@pytest.mark.parametrize("profile", ["default", "development"])
def test_workspace_initialization_resolves_the_written_chain_and_all_model_nodes(workspace_graph: ConfigGraph, profile: ConfigProfile) -> None:
    scope = workspace_graph.resolve_scope()
    assert len(scope.chain) == (5 if profile == "development" else 4)
    assert scope.settings["model_options"]["api_mode"]["streaming"] is True
    log_limits = scope.settings["workspace"]["logging"]["llm_requests"]["retention"]
    if profile == "development":
        assert log_limits == {"max_records": 128, "max_bytes": 64 * 1024**2}
    else:
        assert log_limits == {"max_records": 1, "max_bytes": 1024**2}
    providers = scope.settings["workspace"]["llm"]["providers"]
    if profile == "default":
        assert providers == {}
        assert scope.settings["workspace"]["llm"]["model_plans"] == {}
        assert "voice" not in scope.settings["workspace"]
        return
    for provider_id, provider in providers.items():
        workspace_graph.resolve_provider(provider_id)
        for model_id in provider["models"]:
            options = workspace_graph.resolve_model(provider_id, model_id).settings
            assert options["model_options"]["api_mode"]["streaming"] is True
    assert "newapi_deepseek" not in providers
    assert {provider_id: provider["name"] for provider_id, provider in providers.items()} == {
        "backup_1": "Kilo Gateway",
        "backup_2": "OpenRouter",
        "hyf_newapi": "hyf_newapi",
        "backup_4": "Codex（ChatGPT 登录）",
        "DeepSeek-V4.1-Flash": "DeepSeek（内网）",
        "openai": "OpenAI",
    }
    for purpose, model_id, mode, endpoint in (
        ("transcription", "gpt-transcribe", "audio_transcription", "/v1/audio/transcriptions"),
        ("realtime", "gpt-live-1.2", "realtime", "/v1/live/sessions"),
    ):
        assert scope.settings["workspace"]["voice"][purpose]["model"] == {"provider_id": "openai", "model_id": model_id}
        options = workspace_graph.resolve_model("openai", model_id).settings["model_options"]
        assert options["api_key"] == "${OPENAI_API_KEY}"
        assert options["mode"] == mode and options["supported_endpoints"] == (endpoint,)
        assert "protocol" not in options["api_mode"]
    new_api = providers["hyf_newapi"]
    assert list(new_api["models"]) == ["deepseek-flash", "gpt-6-luna"]
    assert all(node["model"] == model_id for model_id, node in new_api["models"].items())
    provider = workspace_graph.resolve_provider("hyf_newapi").settings["model_options"]
    assert provider["api_key"] == "${HYF_API_KEY}"
    luna = workspace_graph.resolve_model("hyf_newapi", "gpt-6-luna").settings["model_options"]
    deepseek = workspace_graph.resolve_model("hyf_newapi", "deepseek-flash").settings["model_options"]
    assert luna["endpoint"] == deepseek["endpoint"]
    assert luna["api_mode"]["protocol"] == "responses"
    assert luna["api_key"] == deepseek["api_key"] == provider["api_key"]
    assert luna["request_options"]["parameters"]["reasoning"]["effort"] == "max"
    assert deepseek["api_mode"]["protocol"] == "chat_completions"
    assert deepseek["request_options"]["parameters"] == {"reasoning_effort": "xhigh"}
    plan = scope.settings["workspace"]["llm"]["model_plans"]["default"]
    assert plan["primary"] == {"provider_id": "hyf_newapi", "model_id": "deepseek-flash"}
    assert plan["primary"] not in plan["fallbacks"]
    assert {"provider_id": "hyf_newapi", "model_id": "gpt-6-luna"} in plan["fallbacks"]
    assert workspace_graph.resolve_provider("DeepSeek-V4.1-Flash").settings["network"]["proxy"]["mode"] == "direct"


@pytest.mark.parametrize("profile", ["default", "development"])
def test_installed_builtin_agents_share_defaults_and_enforce_role_tools(
    tmp_path: Path, profile: ConfigProfile,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_root = tmp_path / "home/config"
    install_user_configuration(config_root=config_root, profile=profile, workspace_root=workspace)
    service = ConfigService(config_dir=config_root, config_path=config_root / "workspace.jsonc", workspace_root=workspace)
    service.validate_workspace_config()

    agents = service.list_agents()
    assert set(agents) == {"default", "coder", "reviewer", "researcher", "memory"}
    assert {agent.get("model_plan_id") for agent in agents.values()} == {"default" if profile == "development" else None}
    if profile == "default":
        with pytest.raises(ValueError, match="尚未配置默认模型方案"):
            service.resolve_agent_model_plan_id(None)
    assert service.get_default_agent_id() == "default"
    assert service.development_test_tools_enabled() == (profile == "development")
    assert {"start_debugging", "connections.manage", "send_channel_message", "create_skill"} <= service.resolve_agent_tool_policy("default").enabled_names
    assert "edit_file" in service.resolve_agent_tool_policy("coder").enabled_names

    local_reads = {"read_file", "glob", "grep", "search_tools"}
    web_tools = {"web_search", "fetch_webpage"}
    for agent_id, expected in (("reviewer", local_reads), ("researcher", local_reads | web_tools)):
        assert service.resolve_agent_tool_policy(agent_id).enabled_names == expected
        resolver = service.get_tool_policy_resolver(agent_id)
        for name in ("write_file", "exec_command", "python_exec", "task", "ask_user_async", "manage_task", "skill_load"):
            policy = resolver.resolve(ToolMetadata(name, "builtin", "default", "default"), execution_override=True)
            assert not policy.execution_enabled and policy.execution_locked, name
        mcp = resolver.resolve(
            ToolMetadata("mcp__new__tool", "mcp", "extension", "mcp:new"),
            execution_override=True,
        )
        assert not mcp.execution_enabled and mcp.execution_locked

    researcher = service.get_tool_policy_resolver("researcher")
    specs = resolve_agent_custom_tool_specs(service.get_agent_tool_config("researcher")["custom"], context="researcher")
    extension_policies = {spec.name: researcher.resolve(metadata_for_custom_tool(spec)) for spec in specs}
    assert {name for name, policy in extension_policies.items() if policy.execution_enabled} == web_tools
    for name in web_tools:
        policy = extension_policies[name]
        assert not policy.model_visibility_locked
        assert not policy.model_visible  # 通过 search_tools 发现，不额外改写固定工具面。


def test_workspace_document_and_flat_payload_require_their_explicit_validation_port(
    workspace_schema: dict[str, object],
) -> None:
    document = read_jsonc_object(Path.cwd() / "configs/workspace_inline.jsonc")
    payload = {**document["settings"]["workspace"], "network": document["settings"]["network"], "config_version": WORKSPACE_CONFIG_VERSION}
    assert validate_config_document_payload(document, schema=workspace_schema) is document
    assert validate_config_payload(payload, schema=workspace_schema) is payload
    with pytest.raises(ValueError, match="配置验证失败"):
        validate_config_payload(document, schema=workspace_schema)
    with pytest.raises(ValueError, match="配置验证失败"):
        validate_config_document_payload(payload, schema=workspace_schema)


@pytest.mark.parametrize(
    ("sources", "message"),
    [
        (
            [{"source_id": "insecure", "url": "http://catalog.example.test/catalog.json"}],
            "绝对 HTTPS URL",
        ),
        (
            [
                {"source_id": " duplicate ", "url": "https://one.example.test/catalog.json"},
                {"source_id": "duplicate", "url": "https://two.example.test/catalog.json"},
            ],
            "source_id 必须唯一",
        ),
    ],
)
def test_workspace_payload_validation_rejects_untrusted_compaction_catalog_sources(
    workspace_schema: dict[str, object],
    sources: list[dict[str, object]],
    message: str,
) -> None:
    document = read_jsonc_object(Path.cwd() / "configs/workspace_inline.jsonc")
    payload = {
        **document["settings"]["workspace"],
        "network": document["settings"]["network"],
        "config_version": WORKSPACE_CONFIG_VERSION,
    }
    payload["runtime"]["compaction"]["catalog"]["trusted_sources"] = sources
    with pytest.raises(ValueError, match=message):
        validate_config_payload(payload, schema=workspace_schema)


def test_connection_options_allow_metadata_to_be_filled_before_final_validation(workspace_schema: dict[str, object]) -> None:
    options = {"endpoint": "https://example.test/v1", "api_key": "", "custom_llm_provider": "openai",
               "api_mode": {"protocol": "chat_completions"}}
    definitions = workspace_schema["$defs"]
    jsonschema.validate(options, {"$ref": "#/$defs/connectionModelOptions", "$defs": definitions})
    final = {"$ref": "#/$defs/resolvedModelOptions", "$defs": definitions}
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(options, final)
    options["api_mode"].update(model_info={}, supports_reasoning={})
    jsonschema.validate(options, final)
    options["request_options"] = {"no_proxy": True}
    with pytest.raises(jsonschema.ValidationError, match="no_proxy"):
        jsonschema.validate(options, final)


def test_workspace_schema_replaces_parameter_objects_and_keeps_header_merge(workspace_schema: dict[str, object]) -> None:
    schema = {"$ref": "#/$defs/effectiveSettings", "$defs": workspace_schema["$defs"]}
    merged = merge_json_objects(
        {"model_options": {"request_options": {"parameters": {"extra_body": {"parent": True, "keep": 1}},
                                               "default_headers": {"X-Parent": "kept"}}}},
        {"model_options": {"request_options": {"parameters": {"extra_body": {"keep": 0}},
                                               "default_headers": {"X-Child": "added"}}}},
        schema=schema,
    )
    assert merged["model_options"]["request_options"] == {
        "parameters": {"extra_body": {"keep": 0}}, "default_headers": {"X-Parent": "kept", "X-Child": "added"},
    }


@pytest.mark.parametrize("native", ["/private/config/secret-marker", r"C:\private\config\secret-marker"])
@pytest.mark.parametrize("case", ["value", "key", "dynamic", "schema", "policy"])
def test_validation_rejects_without_echoing_input_or_schema(
    tmp_path: Path, native: str, case: str,
) -> None:
    schema: dict[str, object] = {"type": "object"}
    config: dict[str, object] = {}
    if case == "value":
        schema["properties"] = {"field": {"type": "integer"}}
        config["field"] = native
    elif case == "key":
        schema["additionalProperties"] = False
        config[native] = "unused"
    elif case == "dynamic":
        schema["additionalProperties"] = {"type": "array", "items": {"type": "integer"}}
        config[native] = [native]
    elif case == "schema":
        schema["type"] = native
    else:
        schema["x-backyard-config-domain"] = "gateway"
        schema["x-backyard-policy-manifest"] = [native]
    schema_path = tmp_path / "schema.jsonc"
    schema_bytes = json.dumps(schema).encode()
    schema_path.write_bytes(schema_bytes)
    before = json.dumps(config)

    with pytest.raises(ValueError, match="配置.*失败") as failure:
        validate_config(config, schema_path=schema_path)

    assert "secret-marker" not in str(failure.value)
    assert str(tmp_path) not in str(failure.value)
    cause = failure.value.__cause__
    assert cause is not None
    assert "secret-marker" in str(cause)
    if case != "policy":
        assert isinstance(cause, (jsonschema.ValidationError, jsonschema.SchemaError))
        assert "rule=" in str(failure.value)
        assert "location=" in str(failure.value)
    assert json.dumps(config) == before
    assert schema_path.read_bytes() == schema_bytes


def test_validation_returns_the_original_valid_config(tmp_path: Path) -> None:
    schema_path = tmp_path / "schema.jsonc"
    schema_path.write_text('{"type":"object","properties":{"field":{"type":"integer"}}}')
    config: dict[str, object] = {"field": 7}
    assert validate_config(config, schema_path=schema_path) is config


@pytest.mark.parametrize("reference_kind", ["fragment", "file"])
def test_unresolved_schema_reference_does_not_echo_reference(tmp_path: Path, reference_kind: str) -> None:
    reference = "#/$defs/secret-marker" if reference_kind == "fragment" else (tmp_path / "secret-marker.json").as_uri()
    schema_path = tmp_path / "schema.jsonc"
    schema_path.write_text(json.dumps({"$ref": reference}))
    with pytest.raises(ValueError, match="stage=schema_reference") as failure:
        validate_config({}, schema_path=schema_path)
    assert "secret-marker" not in str(failure.value)
    assert str(tmp_path) not in str(failure.value)
    assert failure.value.__cause__ is not None
    assert reference in str(failure.value.__cause__)
