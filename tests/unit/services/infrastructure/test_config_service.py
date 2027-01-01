from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from pathlib import Path
from threading import Event
from typing import NoReturn

import httpx
import jsonschema
import pytest
from backyard_plugin_sdk.lifecycle import LifetimeScope
from watchfiles import Change

from app.agents.policy import ToolMetadata
from app.agents.tool_result_text import ToolPolicyDenied
from app.core.config_sources import read_stable_config_file
from app.core.mounted_workspaces import MountedWorkspace
from app.core.path_utils import get_workspace_config_path
from app.core.workspace_identity import load_or_create_workspace_id
from app.schemas.gateway.service_plugin import PluginBinding, PluginBindingUi
from app.schemas.gateway.service_plugin_workspace import WorkspacePluginApplyIdentity
from app.schemas.internal_v2.config import (
    ConfigPendingHealthProofRequest,
    ConfigSourceEditRequest,
    ConfigUpdateRequest,
)
from app.schemas.internal_v2.model_reference import ModelReferenceDTO
from app.services.infrastructure.config import ConfigRestartRequiredError
from app.services.infrastructure.config.contracts import ConfigPublication
from app.services.infrastructure.config.snapshot import ConfigSnapshot
from app.services.infrastructure.config.source_document import parse_source_text
from app.services.infrastructure.config.state import (
    ConfigConflictError,
    ConfigEventCursorGoneError,
)
from app.services.infrastructure.config.watcher import ConfigFileWatcher
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore
from configs import WORKSPACE_CONFIG_VERSION
from configs.installer import (
    install_user_configuration,
    install_workspace_configuration,
)

PRIMARY_MODEL = ModelReferenceDTO(provider_id="primary", model_id="default")
BACKUP_MODEL = ModelReferenceDTO(provider_id="backup", model_id="default")


def _write_workspace_config(tmp_path: Path, config: dict) -> Path:
    install_user_configuration(config_root=tmp_path, profile="default")
    config_path = tmp_path / "workspace.jsonc"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    return config_path


def _initialize_workspace_config(workspace_root: Path) -> Path:
    workspace_root.mkdir(parents=True, exist_ok=True)
    return install_workspace_configuration(workspace_root=workspace_root)


def _base_config() -> dict:
    return {
        "config_version": WORKSPACE_CONFIG_VERSION,
        "extends": "builtin:workspace",
        "settings": {"workspace": {
            "llm": {"providers": {"primary": {
                "config_ref": "#/profiles/primary",
                "models": {"default": {"model": "model-a", "config_ref": "context:provider/primary"}},
            }}, "model_plans": {
                "default": {"name": "默认测试方案", "primary": PRIMARY_MODEL.model_dump(), "fallbacks": []},
            }},
            "mcp": {"supervision": {"sealed_call_timeout_seconds": 1800}, "servers": {}},
            "default_agent": "default",
            "agents": {
                **{name: {"model_plan_id": "default"}
                   for name in ("coder", "reviewer", "researcher")},
                "default": {
                    "name": "Default Agent",
                    "instructions": {"system_prompt": "hello"},
                    "model_plan_id": "default",
                },
            },
        }},
        "profiles": {"primary": {"extends": "context:workspace", "settings": {"model_options": {
                    "endpoint": "https://example.com/v1",
                    "api_key": "${TEST_API_KEY}",
                    "custom_llm_provider": "openai",
                    "api_mode": {
                        "protocol": "chat_completions",
                        "model_info": {
                            "supports_function_calling": True,
                            "supports_reasoning": True,
                        },
                        "supports_reasoning": {"reasoning_content": True},
                    },
        }}}},
    }


def test_plugin_tool_ui_uses_execution_binding_independent_of_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "workspace"
    workspace_config = _initialize_workspace_config(root)
    binding = PluginBinding(package_id="example.tools", plugin_id="tools",
                            package_version="1.0.0", enabled=True, workspace_id=load_or_create_workspace_id(root))
    workspace_config.write_text(json.dumps({
        "config_version": WORKSPACE_CONFIG_VERSION, "extends": "user:workspace_local",
        "settings": {"workspace": {"plugins": {"runtime": {"entries": [binding.model_dump(exclude={"workspace_id"})]}}}},
    }), encoding="utf-8")
    pinned = binding.model_copy(update={"pinned": True})
    declaration = PluginBindingUi.model_validate({"binding": pinned, "services": {
        "mcp": {"tools": {"probe": {"activity": {"running": {"zh-CN": "正在检查"}}}}},
    }})
    with WorkspaceStateStore(workspace_root=root) as store:
        service = ConfigService(
            config_dir=Path.cwd() / "configs", config_path=_write_workspace_config(tmp_path, _base_config()),
            workspace_root=root, workspace_state_store=store,
        )
        service.validate_workspace_config()
        monkeypatch.setattr(store, "list_pending_plugin_entries", lambda **_: pytest.fail("展示声明不应读取待发布候选"))
        service.set_plugin_service_ui([declaration])
        # 固定状态不影响执行身份，版本变化后仍须核对传入绑定和当前配置。
        assert service.get_plugin_tool_ui("probe", binding=binding, service_id="mcp") == declaration.services["mcp"].tools["probe"]
        different_version = binding.model_copy(update={"package_version": "2.0.0"})
        assert service.get_plugin_tool_ui("probe", binding=different_version, service_id="mcp") is None
        service.set_plugin_service_ui([declaration.model_copy(update={"binding": different_version})])
        assert service.get_plugin_tool_ui("probe", binding=different_version, service_id="mcp") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("launched_url", [None, "http://127.0.0.1:18030"])
async def test_plugin_refresh_uses_bound_gateway_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launched_url: str | None, config_gateway,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    if launched_url is None:
        monkeypatch.delenv("BACKYARD_GATEWAY_URL", raising=False)
    else:
        monkeypatch.setenv("BACKYARD_GATEWAY_URL", launched_url)
    config = _base_config()
    configured_url = "http://127.0.0.1:18014"
    config["settings"]["workspace"]["runtime"] = {"gateway": {"connection": {"url": configured_url}}}
    service = ConfigService(
        config_dir=Path.cwd() / "configs", config_path=_write_workspace_config(tmp_path, config),
    )
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"code": 0, "data": {"workspace_id": "12345678-1234-5678-1234-567812345678", "state": "waiting", "service_ui": []}, "request_id": request.headers["X-Request-ID"]})

    config_gateway(service, handle)
    await service.notify_gateway_workspace_plugins(workspace_id="12345678-1234-5678-1234-567812345678", change_id="candidate-test")
    assert len(requests) == 1
    assert str(requests[0].url) == (
        f"{launched_url or configured_url}/api/internal/service-plugins/workspaces/12345678-1234-5678-1234-567812345678/refresh"
    )
    assert requests[0].headers["X-Request-ID"] == "workspace-plugins-candidate-test"


@pytest.mark.parametrize("legacy_logger", [{"level": "info"}, {"level": "verbose"}, {"pretty": False}])
def test_workspace_logger_is_rejected_by_workspace_schema(tmp_path: Path, legacy_logger: dict) -> None:
    config = {**_base_config(), "logger": legacy_logger}
    path = _write_workspace_config(tmp_path, config)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=path)
    with pytest.raises(ValueError, match="配置节点校验失败"):
        service.get_snapshot()


def test_legacy_workspace_layout_is_not_used_as_config_entry(tmp_path: Path) -> None:
    legacy_path = tmp_path / ".bkyd" / "backyard.jsonc"
    legacy_path.parent.mkdir()
    legacy_path.write_text('{"config_version": 1}\n', encoding="utf-8")
    service = ConfigService(
        config_dir=Path.cwd() / "configs",
        workspace_root=tmp_path,
    )

    with pytest.raises(FileNotFoundError, match="声明的配置来源不存在"):
        service.get_snapshot()

    assert legacy_path.is_file()
    assert not (legacy_path.parent / "workspace.jsonc").exists()


def _append_test_event(store: WorkspaceStateStore, event_id: str) -> None:
    store.append_config_event(
        event_id=event_id,
        config_domain="workspace",
        candidate_id=None,
        attempt_id=None,
        apply_id=None,
        idempotency_key=None,
        commit_revision=None,
        active_revision=None,
        pending_revision=None,
        source="test",
        result="unchanged",
    )


def test_config_event_cursor_family_uses_store_state_gate_and_cursor(
    tmp_path: Path,
) -> None:
    """游标族必须逐字转发 store 契约：after 语义、消费者隔离与投递幂等。"""

    store = WorkspaceStateStore(workspace_root=tmp_path / "workspace")
    try:
        service = ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=tmp_path / "workspace.jsonc",
            workspace_root=tmp_path / "workspace",
            workspace_state_store=store,
        )
        storeless = ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=tmp_path / "workspace.jsonc",
            workspace_root=tmp_path / "workspace",
        )
        for index in range(4):
            _append_test_event(store, f"event-{index}")

        assert [event.event_seq for event in service.list_config_events()] == [
            1,
            2,
            3,
            4,
        ]
        # after 必须逐字生效，不能被丢弃或改成 0
        assert [
            event.event_seq for event in service.list_config_events(after=2)
        ] == [3, 4]
        assert [
            event.event_seq
            for event in service.list_config_events(after=2, limit=1)
        ] == [3]
        assert list(service.list_config_events(after=99)) == []

        # 两个消费者独立认领，互不影响
        assert [
            event.event_seq
            for event in service.claim_config_events_for_consumer(
                after=0, consumer_id="consumer-a"
            )
        ] == [1, 2, 3, 4]
        assert [
            event.event_seq
            for event in service.claim_config_events_for_consumer(
                after=0, consumer_id="consumer-b", limit=2
            )
        ] == [1, 2]
        assert list(
            service.claim_config_events_for_consumer(
                after=0, consumer_id="consumer-a"
            )
        ) == []

        # 投递确认必须幂等，重复确认不得改变游标
        first = service.mark_config_event_delivered_for_consumer(
            event_id="event-2", consumer_id="consumer-a"
        )
        repeated = service.mark_config_event_delivered_for_consumer(
            event_id="event-2", consumer_id="consumer-a"
        )
        assert first.event_id == repeated.event_id == "event-2"

        service.ensure_config_event_cursor(after=0)
        service.ensure_config_event_cursor(after=1)
        # 事件被裁剪后，越界游标必须由 store 报 CursorGone，且带 first_available
        connection = store.connection()
        try:
            connection.execute(
                "DELETE FROM config_events WHERE event_seq IN (1, 2)"
            )
        finally:
            connection.close()
        with pytest.raises(ConfigEventCursorGoneError) as gone:
            service.ensure_config_event_cursor(after=1)
        assert gone.value.first_available == 3
        with pytest.raises(ConfigEventCursorGoneError):
            service.list_config_events(after=1)
        assert [
            event.event_seq for event in service.list_config_events(after=2)
        ] == [3, 4]

        assert list(storeless.list_config_events()) == []
        assert (
            list(
                storeless.claim_config_events_for_consumer(
                    after=0, consumer_id="consumer-a"
                )
            )
            == []
        )
        storeless.ensure_config_event_cursor(after=0)
        with pytest.raises(RuntimeError, match="配置事件状态库"):
            storeless.mark_config_event_delivered_for_consumer(
                event_id="event-2", consumer_id="consumer-a"
            )
    finally:
        store.close()


def test_config_accepts_chatgpt_oauth_provider_without_api_key(tmp_path: Path):
    config = _base_config()
    config["settings"]["workspace"]["llm"]["providers"]["backup_4"] = {
        "config_ref": "#/profiles/backup_4",
        "models": {"default": {"model": "gpt-5.6-luna", "config_ref": "context:provider/backup_4"}},
    }
    config["profiles"]["backup_4"] = {"extends": "context:workspace", "settings": {"model_options": {
            "endpoint": "https://chatgpt.com/backend-api/codex",
            "custom_llm_provider": "chatgpt",
            "api_mode": {
                "protocol": "responses",
                "model_info": {
                    "supports_function_calling": True,
                    "supports_reasoning": True,
                },
                "supports_reasoning": {
                    "reasoning_items": {
                        "summary": True,
                        "encrypted_content": True,
                    }
                },
                "replay_policy": {"encrypted_content": "same_source"},
            },
            "auth": {"type": "oauth", "method": "chatgpt"},
    }}}
    config_path = _write_workspace_config(tmp_path, config)

    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)

    service.validate_workspace_config()
    assert service.get_llm_model(ModelReferenceDTO(provider_id="backup_4", model_id="default"))["auth"]["method"] == "chatgpt"


def test_literal_provider_key_is_rejected_before_publishing_workspace_snapshot(
    tmp_path: Path,
) -> None:
    config = _base_config()
    config["profiles"]["primary"]["settings"]["model_options"]["api_key"] = "literal-provider-key"
    config_path = _write_workspace_config(tmp_path, config)
    workspace_root = tmp_path / "workspace"
    _initialize_workspace_config(workspace_root)
    store = WorkspaceStateStore(workspace_root=workspace_root)
    try:
        service = ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=config_path,
            workspace_root=workspace_root,
            workspace_state_store=store,
        )
        with pytest.raises(ValueError, match="配置节点校验失败"):
            service.validate_workspace_config()
        assert store.get_active_config_snapshot("workspace") is None
        assert json.loads(config_path.read_text(encoding="utf-8")) == config
    finally:
        store.close()


def test_provider_secret_resolution_observes_environment_rotation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path = _write_workspace_config(tmp_path, _base_config())
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)

    monkeypatch.setenv("TEST_API_KEY", "first-secret")
    with service.use_llm_credentials({}):
        first = service.get_llm_model(PRIMARY_MODEL)
    monkeypatch.setenv("TEST_API_KEY", "second-secret")
    with service.use_llm_credentials({}):
        second = service.get_llm_model(PRIMARY_MODEL)

    assert first["api_key"] == "first-secret"
    assert second["api_key"] == "second-secret"


def test_source_diagnostics_is_read_only_before_config_initialization(
    tmp_path: Path,
) -> None:
    config_path = _write_workspace_config(tmp_path, _base_config())
    workspace_root = tmp_path / "workspace"
    _initialize_workspace_config(workspace_root)
    store = WorkspaceStateStore(workspace_root=workspace_root)
    try:
        service = ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=config_path,
            workspace_root=workspace_root,
            workspace_state_store=store,
        )

        revision, schema_path, sources = service.get_source_diagnostics()

        assert revision == "uninitialized"
        assert schema_path.is_file()
        assert all(source.presence == "present" for source in sources)
        assert store.get_source_layer("workspace_mutable_override") is None
        assert config_path.with_name("workspace.jsonc.migrated.bak").exists() is False
        assert store.get_active_config_snapshot("workspace") is None
    finally:
        store.close()


@pytest.mark.parametrize(("policy", "seconds"), [
    ({"mode": "event", "poll_interval": None}, None),
    ({"mode": "manual", "poll_interval": None}, None),
    ({"mode": "poll", "poll_interval": "7m"}, 420),
    ({"mode": "event_poll", "poll_interval": "2h"}, 7200),
])
def test_gateway_skill_policy_loads_through_effective_workspace_config(tmp_path: Path, policy: dict, seconds: int | None) -> None:
    config = _base_config()
    config["settings"]["workspace"]["resources"] = {"skill_sources": {"gateway_updates": policy}}
    path = _write_workspace_config(tmp_path, config)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=path)
    actual = service.get_gateway_skill_update_policy()
    assert actual.model_dump() == policy and actual.poll_seconds == seconds


@pytest.mark.parametrize("policy", [
    {"mode": "unknown"}, {"mode": "poll"}, {"mode": "event_poll"},
    {"mode": "event", "poll_interval": "1m"}, {"mode": "manual", "poll_interval": "1h"},
    *({"mode": "poll", "poll_interval": interval} for interval in ["0m", "-1h", "1s", "1.5m", "1", 60]),
    {"mode": "event", "protocol": "unknown"},
])
def test_gateway_skill_policy_rejects_invalid_effective_combinations(tmp_path: Path, policy: dict) -> None:
    config = _base_config()
    config["settings"]["workspace"]["resources"] = {"skill_sources": {"gateway_updates": policy}}
    path = _write_workspace_config(tmp_path, config)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=path)
    with pytest.raises(ValueError):
        service.get_gateway_skill_update_policy()


def test_gateway_skill_update_policy_defaults_to_events_and_reports_current_scope(tmp_path: Path) -> None:
    from app.services.infrastructure.config.policy import workspace_config_policy

    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=_write_workspace_config(tmp_path, _base_config()))
    assert service.get_gateway_skill_update_policy().model_dump() == {"mode": "event", "poll_interval": None}
    decision, = workspace_config_policy().classify(("/resources/skill_sources/gateway_updates/mode",))
    assert not decision.policy_missing and decision.policy == "immediate_read" and decision.activation_scope == "current"


@pytest.mark.usefixtures("bundled_workspace_team")
def test_team_binding_preserves_explicit_disable_and_rejects_fixed_version():
    from app.services.infrastructure.config.workspace_plugins import (
        workspace_plugin_bindings,
    )

    workspace_id = "12345678-1234-5678-1234-567812345678"
    default, = workspace_plugin_bindings({}, workspace_id=workspace_id)
    assert default.enabled and default.package_id == "backyard.team"
    entry = {"package_id": default.package_id, "plugin_id": default.plugin_id,
             "package_version": "@bundled", "enabled": False}
    config = {"plugins": {"runtime": {"entries": [entry]}}}
    explicit, = workspace_plugin_bindings(config, workspace_id=workspace_id)
    assert not explicit.enabled and explicit.package_version == default.package_version
    entry["package_version"] = default.package_version
    with pytest.raises(ValueError, match="@bundled"):
        workspace_plugin_bindings(config, workspace_id=workspace_id)


def test_private_http_sources_load_through_effective_workspace_config(tmp_path: Path) -> None:
    from app.services.infrastructure.config.policy import workspace_config_policy

    sources = [{"id": "private-one", "name": "demo", "priority": 2,
                "fetch": {"protocol": "http", "url": "https://example.test/SKILL.md"},
                "updates": {"mode": "poll", "poll_interval": "7m"}}]
    config = _base_config()
    config["settings"]["workspace"]["resources"] = {"skill_sources": {"sources": sources}}
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=_write_workspace_config(tmp_path, config))
    assert service.get_snapshot().to_dict()["resources"]["skill_sources"]["sources"] == sources
    for path in ("/resources/skill_sources/sources", "/resources/skill_sources/sources/0/fetch/url"):
        decision, = workspace_config_policy().classify((path,))
        assert not decision.policy_missing and decision.policy == "immediate_read" and decision.activation_scope == "current"


@pytest.mark.parametrize("change", [
    {"fetch": {"protocol": "ftp", "url": "https://example.test/SKILL.md"}},
    {"fetch": {"protocol": "http", "url": "https://example.test/#fragment"}},
    {"updates": {"mode": "event"}}, {"updates": {"mode": "poll"}},
    {"updates": {"mode": "manual", "poll_interval": "1h"}}, {"priority": True},
])
def test_private_http_sources_reject_invalid_effective_config(tmp_path: Path, change: dict) -> None:
    source = {"id": "private-one", "name": "demo", "fetch": {"protocol": "http", "url": "https://example.test/SKILL.md"}}
    sources = [{**source, **change}]
    config = _base_config()
    config["settings"]["workspace"]["resources"] = {"skill_sources": {"sources": sources}}
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=_write_workspace_config(tmp_path, config))
    with pytest.raises((ValueError, jsonschema.ValidationError)):
        service.get_snapshot()


def test_private_http_source_ids_are_unique_in_effective_workspace_config(tmp_path: Path) -> None:
    source = {"id": "private-one", "name": "demo", "fetch": {"protocol": "http", "url": "https://example.test/SKILL.md"}}
    config = _base_config()
    config["settings"]["workspace"]["resources"] = {"skill_sources": {"sources": [source, source]}}
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=_write_workspace_config(tmp_path, config))
    with pytest.raises(ValueError, match="id 重复"):
        service.get_snapshot()


def test_config_reads_agent_run_timeout(tmp_path: Path) -> None:
    config = _base_config()
    config["settings"]["workspace"]["runtime"] = {"agent": {"run": {"timeout_seconds": 12.5}}}
    service = ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=_write_workspace_config(tmp_path, config),
    )

    assert service.get_agent_run_timeout_seconds() == 12.5


@pytest.mark.parametrize("grouping", [None, "aggregate", "separate"])
def test_source_message_grouping_uses_workspace_layers(tmp_path: Path, grouping: str | None) -> None:
    config = _base_config()
    if grouping is not None:
        config["settings"]["workspace"]["context"] = {"source_messages": {"grouping": grouping}}
    service = ConfigService(
        config_dir=Path.cwd() / "configs", config_path=_write_workspace_config(tmp_path, config),
    )
    assert service.get_source_message_grouping() == (grouping or "aggregate")
    assert service.get_snapshot().to_dict()["config_version"] == WORKSPACE_CONFIG_VERSION


@pytest.mark.asyncio
async def test_runtime_reads_published_and_job_values_without_decoding_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "runtime-model-key")
    config = _base_config()
    path = _write_workspace_config(tmp_path, config)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=path)
    pinned = service.get_snapshot()
    frozen = service.freeze_model_plan_binding("default", "default")
    config["profiles"]["primary"]["settings"]["model_options"]["endpoint"] = "https://new.example/v1"
    config["settings"]["workspace"].update({
        "context": {"source_messages": {"grouping": "separate"}, "compaction": {"apply_fraction": 0.82},
                    "resource_activation": {"default_boundary": "model_call"}},
        "ui": {"auto_summarize": False},
        "logging": {"llm_requests": {"retention": {"max_records": 5, "max_bytes": 2097152}}},
        "resources": {"skill_sources": {"gateway_updates": {"mode": "manual"}}},
        "runtime": {"session_stop": {"interrupt": {"goal": "pause"}},
                    "browser": {"recording_max_bytes": 500000000},
                    "agent": {"run": {"timeout_seconds": 21}},
                    "gateway": {"connection": {"timeout_seconds": 19}}},
    })
    path.write_text(json.dumps(config), encoding="utf-8")
    with service.use_snapshot(pinned):
        assert await service.reload()
        monkeypatch.setattr(ConfigSnapshot, "to_dict", lambda _: pytest.fail("运行时读取不应解析整份配置"))
        assert service.get_source_message_grouping() == "separate"
        assert service.get_llm_request_log_limits(None) == (5, 2097152)
        assert service.get_session_stop_policy("interrupt").goal == "pause"
        assert service.get_browser_recording_max_bytes() == 500000000
        assert service.get_gateway_skill_update_policy().mode == "manual"
        assert service.get_agent_run_timeout_seconds() == pinned.read_only["runtime"]["agent"]["run"]["timeout_seconds"]
        assert service.get_gateway_connection_timeout_seconds() == pinned.read_only["runtime"]["gateway"]["connection"]["timeout_seconds"]
        assert service.freeze_model_plan_binding("default", "default") == frozen
        assert service.get_compaction_apply_override() is None
        assert service.get_compaction_policy().apply_fraction == 0.90
        assert service.is_automatic_compaction_enabled() is True
    assert service.get_compaction_policy().apply_fraction == 0.82
    assert service.is_automatic_compaction_enabled() is False
    assert service.get_agent_run_timeout_seconds() == 21
    assert service.get_gateway_connection_timeout_seconds() == 19
    current = service.get_snapshot()
    assert current.graph_revision == pinned.graph_revision
    fresh = service.freeze_model_plan_binding("default", "default")
    assert fresh["config_revision"] == current.revision != frozen["config_revision"]
    assert fresh["models"][0]["endpoint"] == "https://new.example/v1"
    restored, credentials = await service.prepare_frozen_model_plan_binding(frozen)
    with service.use_llm_credentials(credentials):
        assert service.expand_llm_model(restored["models"][0])["endpoint"] == "https://example.com/v1"


def test_graph_configuration_reads_only_required_sections(workspace_config_service, monkeypatch):
    service = workspace_config_service
    snapshot = service.get_snapshot()
    monkeypatch.setattr(ConfigSnapshot, "to_dict", lambda _: pytest.fail("工具装配不应解析整份配置"))
    assert service.get_bundled_skill_groups() == snapshot.read_only["resources"]["skill_sources"]["bundled_groups"]
    assert service.development_test_tools_enabled() is False
    agents = service.list_agents()
    agents.clear()
    assert service.list_agents().keys() == snapshot.read_only["agents"].keys()
    service.get_mcp_config()["supervision"].clear()
    assert service.get_mcp_config()["supervision"] == snapshot.read_only["mcp"]["supervision"]
    assert service.get_debug_runtime_config()["enabled"] == snapshot.read_only["runtime"]["debug"]["enabled"]
    assert isinstance(service.get_compaction_trusted_catalog_sources(), tuple)


def test_source_message_grouping_rejects_unknown_mode(tmp_path: Path) -> None:
    config = _base_config()
    config["settings"]["workspace"]["context"] = {"source_messages": {"grouping": "auto"}}
    service = ConfigService(
        config_dir=Path.cwd() / "configs", config_path=_write_workspace_config(tmp_path, config),
    )
    with pytest.raises(ValueError, match="配置节点校验失败"):
        service.validate_workspace_config()


def test_config_rejects_removed_agent_run_mode(tmp_path: Path) -> None:
    config = _base_config()
    config["settings"]["workspace"]["runtime"] = {"agent": {"run": {"mode": "team"}}}
    service = ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=_write_workspace_config(tmp_path, config),
    )

    with pytest.raises(ValueError, match="配置节点校验失败"):
        service.validate_workspace_config()


def test_config_rejects_provider_without_api_key_or_oauth(tmp_path: Path):
    config = _base_config()
    options = config["profiles"]["primary"]["settings"]["model_options"].copy()
    del options["api_key"]
    config["settings"]["workspace"]["llm"]["providers"]["missing_key"] = {
        "config_ref": "#/profiles/missing_key",
        "models": {"default": {"model": "model-a", "config_ref": "context:provider/missing_key"}},
    }
    config["profiles"]["missing_key"] = {"extends": "context:workspace", "settings": {"model_options": options}}
    config_path = _write_workspace_config(tmp_path, config)

    with pytest.raises(ValueError, match="配置节点校验失败") as failure:
        ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=config_path,
        ).validate_workspace_config()
    assert isinstance(failure.value.__cause__, jsonschema.ValidationError)
    assert "api_key" in str(failure.value.__cause__)


def test_tool_policy_resolver_merges_workspace_and_agent_rules(tmp_path: Path):
    config = _base_config()
    config["settings"]["workspace"]["tooling"] = {
        "policy_defaults": {
            "execution_enabled": True,
            "model_visible": True,
        },
        "policy_rules": {
            "by_kind": {"debugging": {"model_visible": False}},
            "by_group": {},
            "by_origin": {},
            "by_tool": {},
        },
        "restrictions": {
            "execution_disabled": [],
            "model_hidden": [],
            "confirmation_required": [],
        },
    }
    config["settings"]["workspace"]["agents"]["default"]["tools"] = {
        "policy": {
            "rules": {
                "by_tool": {"start_debugging": {"model_visible": True}}
            },
            "restrictions": {"execution_disabled": ["tool:blocked_tool"]},
        }
    }
    service = ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=_write_workspace_config(tmp_path, config),
    )

    resolver = service.get_tool_policy_resolver()

    debugging = resolver.resolve(
        ToolMetadata(
            tool_id="start_debugging",
            origin="builtin",
            kind="debugging",
            group_id="debugging",
        )
    )
    blocked = resolver.resolve(
        ToolMetadata(
            tool_id="blocked_tool",
            origin="builtin",
            kind="default",
            group_id="default",
        ),
        execution_override=True,
    )

    assert debugging.model_visible is True
    assert blocked.execution_enabled is False


@pytest.mark.asyncio
async def test_get_public_config_resolves_default_model_from_agent_provider(
    tmp_path: Path,
):
    config_path = _write_workspace_config(tmp_path, _base_config())
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)

    result = await service.get()

    assert result.default_model == "model-a"
    assert result.default_orchestration == "single_agent"
    assert result.max_concurrent_agents == 4
    assert result.metadata["default_agent_id"] == "default"
    # real path 不再对外：metadata 既无 config_path，也无 source_paths；
    # 来源位置只以 source_details[].uri 表达。
    assert "config_path" not in result.metadata
    assert "source_paths" not in result.metadata
    source_details = result.metadata["source_details"]
    assert source_details[0]["uri"].startswith("backyard://inline/")
    assert all(detail["uri"].startswith("backyard://") for detail in source_details[1:])
    assert str(config_path) not in result.model_dump_json()


@pytest.mark.asyncio
async def test_update_public_config_uses_runtime_overrides(tmp_path: Path):
    config = _base_config()
    config["settings"]["workspace"]["ui"] = {
        "default_orchestration": "planner",
        "max_concurrent_agents": 2,
        "allow_shell_tools": False,
        "ignored_paths": ["node_modules"],
        "auto_summarize": False,
    }
    config_path = _write_workspace_config(tmp_path, config)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)

    result = await service.update(
        ConfigUpdateRequest(
            config_layer="runtime_override",
            scope="workspace",
            base_layer_revision=None,
            base_layer_digest=None,
            expected_active_revision=None,
            expected_active_digest=None,
            idempotency_key="runtime-update-uses-overrides",
            default_model="runtime-model",
            allow_shell_tools=True,
            ignored_paths=["dist"],
        )
    )

    assert result.default_model == "runtime-model"
    assert result.default_orchestration == "planner"
    assert result.max_concurrent_agents == 2
    assert result.allow_shell_tools is True
    assert result.ignored_paths == ["dist"]
    assert result.auto_summarize is False
    assert result.metadata["runtime_overrides"] == [
        "allow_shell_tools",
        "default_model",
        "ignored_paths",
    ]


@pytest.mark.asyncio
async def test_update_public_config_null_clears_runtime_override(tmp_path: Path):
    config_path = _write_workspace_config(tmp_path, _base_config())
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)

    await service.update(
        ConfigUpdateRequest(
            config_layer="runtime_override",
            scope="workspace",
            base_layer_revision=None,
            base_layer_digest=None,
            expected_active_revision=None,
            expected_active_digest=None,
            idempotency_key="runtime-update-set",
            default_model="runtime-model",
        )
    )
    result = await service.update(
        ConfigUpdateRequest(
            config_layer="runtime_override",
            scope="workspace",
            base_layer_revision=None,
            base_layer_digest=None,
            expected_active_revision=None,
            expected_active_digest=None,
            idempotency_key="runtime-update-clear",
            default_model=None,
        )
    )

    assert result.default_model == "model-a"
    assert result.metadata["runtime_overrides"] == []


def test_workspace_parent_chain_applies_local_then_workspace_values(
    tmp_path: Path,
) -> None:
    config = _base_config()
    config["settings"]["workspace"]["mcp"]["supervision"]["sealed_call_timeout_seconds"] = 1900
    config_path = _write_workspace_config(tmp_path, config)
    local_path = tmp_path / "workspace_local.jsonc"
    local_path.write_text(json.dumps({
        "config_version": WORKSPACE_CONFIG_VERSION, "extends": "user:workspace",
        "settings": {"workspace": {
            "mcp": {"supervision": {"sealed_call_timeout_seconds": 2000}},
            "agents": {"default": {"name": "Local Agent"}},
        }},
    }), encoding="utf-8")
    workspace_root = tmp_path / "workspace"
    workspace_path = workspace_root / ".bkyd" / "workspace.jsonc"
    _initialize_workspace_config(workspace_root)
    workspace_path.write_text(json.dumps({
        "config_version": WORKSPACE_CONFIG_VERSION, "extends": "user:workspace_local",
        "settings": {"workspace": {"agents": {"default": {"name": "Workspace Agent"}}}},
    }), encoding="utf-8")

    service = ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=config_path,
        workspace_root=workspace_root,
    )

    assert service.get_snapshot().to_dict()["mcp"]["supervision"]["sealed_call_timeout_seconds"] == 2000
    assert service.list_agents()["default"]["name"] == "Workspace Agent"
    assert service.get_snapshot().source_paths == (
        Path("configs/workspace_inline.jsonc").resolve(),
        config_path,
        local_path,
        workspace_path,
    )
    assert [source.layer for source in service.get_source_details()] == [
        "inline",
        "user",
        "user_local",
        "workspace",
    ]

    public_config = service.get_snapshot()
    assert public_config.source_details[2].loaded is True


def test_workspace_config_syncs_reachable_sources_to_sqlite(
    tmp_path: Path,
) -> None:
    config = _base_config()
    config["settings"]["workspace"]["mcp"]["supervision"]["sealed_call_timeout_seconds"] = 1900
    config_path = _write_workspace_config(tmp_path, config)
    local_path = tmp_path / "workspace_local.jsonc"
    local_path.write_text(json.dumps({
        "config_version": WORKSPACE_CONFIG_VERSION, "extends": "user:workspace",
        "settings": {"workspace": {"mcp": {"supervision": {"sealed_call_timeout_seconds": 2000}}}},
    }), encoding="utf-8")
    workspace_root = tmp_path / "workspace"
    workspace_path = workspace_root / ".bkyd" / "workspace.jsonc"
    _initialize_workspace_config(workspace_root)
    workspace_path.write_text(json.dumps({
        "config_version": WORKSPACE_CONFIG_VERSION, "extends": "user:workspace_local",
        "settings": {"workspace": {"agents": {"default": {"name": "Workspace Agent"}}}},
    }), encoding="utf-8")
    store = WorkspaceStateStore(workspace_root=workspace_root)
    try:
        service = ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=config_path,
            workspace_root=workspace_root,
            workspace_state_store=store,
        )

        assert service.get_snapshot().to_dict()["mcp"]["supervision"]["sealed_call_timeout_seconds"] == 2000
        assert service.list_agents()["default"]["name"] == "Workspace Agent"
        assert [source.layer for source in service.get_source_details()] == [
            "inline", "user", "user_local", "workspace",
        ]
        details = service.get_source_details()
        assert details[0].uri.startswith("backyard://inline/")
        for source in details[1:]:
            assert source.uri.startswith("backyard://")
            assert store.get_source_layer(source.source_key) is not None
        assert not list(tmp_path.rglob("*.migrated.bak"))

        service.validate_workspace_config()
        config["settings"]["workspace"]["mcp"]["supervision"]["sealed_call_timeout_seconds"] = 2500
        config_path.write_text(json.dumps(config), encoding="utf-8")
        assert service.get_snapshot().to_dict()["mcp"]["supervision"]["sealed_call_timeout_seconds"] == 2000
    finally:
        store.close()


def test_config_source_layer_consistent_across_read_paths(
    tmp_path: Path,
) -> None:
    """恢复后的来源身份与实际父链来源一致。"""

    config_path = _write_workspace_config(tmp_path, _base_config())
    workspace_root = tmp_path / "workspace"
    _initialize_workspace_config(workspace_root)
    store = WorkspaceStateStore(workspace_root=workspace_root)
    try:
        first = ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=config_path,
            workspace_root=workspace_root,
            workspace_state_store=store,
        )
        first.get_snapshot().to_dict()["mcp"]["supervision"]["sealed_call_timeout_seconds"]
        first.validate_workspace_config()
        assert store.get_active_config_snapshot("workspace") is not None

        # 同一 state store、未初始化的新 service 直接取诊断：命中
        # `get_source_diagnostics` 的 `_persisted_source_details` 分支。
        restored = ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=config_path,
            workspace_root=workspace_root,
            workspace_state_store=store,
        )
        _, _, restored_sources = restored.get_source_diagnostics()

        first_sources = first.get_source_details()
        assert {
            source.source_key: (source.uri, source.layer) for source in restored_sources
        } == {
            source.source_key: (source.uri, source.layer) for source in first_sources
        }
        assert {source.layer for source in restored_sources} == {
            "inline", "user", "user_local", "workspace",
        }
    finally:
        store.close()


@pytest.mark.parametrize(("overridden", "pending_edit", "interruption"), [
    (False, False, None), (True, False, None), (False, True, None), (True, True, None),
    (False, False, "before"), (False, False, "after"),
])
async def test_installed_workspace_refreshes_only_inherited_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overridden: bool, pending_edit: bool,
    interruption: str | None,
) -> None:
    user = _base_config()
    if overridden:
        user["settings"]["workspace"]["runtime"] = {"debug": {"command_timeout_seconds": 17}}
    config_path = _write_workspace_config(tmp_path, user)
    root = tmp_path / "workspace"
    entry = _initialize_workspace_config(root)
    inline = tmp_path / "workspace_inline.jsonc"
    manifest = tmp_path / "runtime-manifest.json"
    monkeypatch.setenv("BACKYARD_DISTRIBUTION", "standalone")
    monkeypatch.setenv("BACKYARD_RUNTIME_MANIFEST", str(manifest))
    current = Path("configs/workspace_inline.jsonc").read_bytes()
    old = parse_source_text(current.decode())
    workspace = old["settings"]["workspace"]
    workspace["runtime"]["debug"]["command_timeout_seconds"] = 17
    if not overridden:
        workspace["resources"]["skill_sources"]["bundled_groups"].remove("backyard-settings")
        tools = workspace["agents"]["default"]["tools"]["custom"]
        tools[:] = [tool for tool in tools if tool.get("tool_id") != "read_settings"]
    inline.write_text(json.dumps(old), encoding="utf-8")
    @asynccontextmanager
    async def start(version: str, *, watch: bool = True):
        manifest.write_text(json.dumps({"distribution": "standalone", "version": version}), encoding="utf-8")
        service = ConfigService(
            config_dir=Path.cwd() / "configs", config_path=config_path, inline_config_path=inline,
            workspace_root=root, workspace_state_store=store,
        )
        try:
            service.prepare_installed_defaults()
            service.validate_workspace_config()
            if watch:
                await service.start_watching()
            yield service
        finally:
            await service.close()

    async def require_restart(*_args) -> NoReturn:
        raise ConfigRestartRequiredError("需要重启工作区后端", changed_sections=("mcp",))

    with closing(WorkspaceStateStore(workspace_root=root)) as store:
        async with start("1.0.23", watch=False) as first:
            assert first.get_snapshot().to_dict()["runtime"]["debug"]["command_timeout_seconds"] == 17
            if pending_edit:
                supervision = user["settings"]["workspace"]["mcp"]["supervision"]
                supervision["sealed_call_timeout_seconds"] = 2000
                config_path.write_text(json.dumps(user), encoding="utf-8")
                with pytest.raises(ConfigRestartRequiredError):
                    await first.reload(candidate_applier=require_restart)
                pending = store.get_pending_config_candidate(config_domain="workspace")
                assert pending.state == "pending_restart"
                supervision["sealed_call_timeout_seconds"] = 2100
                config_path.write_text(json.dumps(user), encoding="utf-8")
        originals = {path: path.read_bytes() for path in (entry, config_path, tmp_path / "workspace_local.jsonc")}
        previous = store.get_active_config_snapshot("workspace")
        before_events = store.list_config_events(config_domain="workspace")
        inline.write_bytes(current)
        if interruption:
            # 在持久化前更换发行来源或在提交后、就绪之前退出，下一次挂载只允许发布一次。
            async with start("1.0.24", watch=False) as interrupted:
                if interruption == "before":
                    inline.write_bytes(current + b"\n")
                    with pytest.raises(RuntimeError, match="解析后发生变化"):
                        await interrupted.start_watching()
                    assert store.get_active_config_snapshot("workspace") == previous
                    inline.write_bytes(current)
                else:
                    async def fail_before_ready() -> NoReturn:
                        raise RuntimeError("测试提交后中断")

                    with monkeypatch.context() as patch:
                        patch.setattr(interrupted, "_refresh_model_metadata", fail_before_ready)
                        with pytest.raises(RuntimeError, match="测试提交后中断"):
                            await interrupted.start_watching()
                    committed = store.get_active_config_snapshot("workspace")
                    assert committed.active_revision > previous.active_revision
            assert store.get_config_apply_claim(config_domain="workspace") is None
        async with start("1.0.24") as second:
            effective = second.get_snapshot().to_dict()
            assert effective["runtime"]["debug"]["command_timeout_seconds"] == (17 if overridden else 10)
            assert effective["mcp"]["supervision"]["sealed_call_timeout_seconds"] == 1800
            assert "backyard-settings" in second.get_bundled_skill_groups()
            assert "read_settings" in {tool.get("tool_id") for tool in effective["agents"]["default"]["tools"]["custom"]}
            active = store.get_active_config_snapshot("workspace")
            if interruption == "after":
                assert active == committed
            assert (active.active_revision == previous.active_revision) is overridden
            assert active.effective_digest == second.get_snapshot().revision
            assert any("standalone-1_0_24" in detail["uri"] for detail in active.source_baseline.values() if detail["layer"] == "inline")
            if pending_edit:
                assert store.get_pending_config_candidate(config_domain="workspace") == pending
                with pytest.raises(ConfigConflictError, match="重新预检"):
                    second.prepare_managed_restart()
        events = store.list_config_events(config_domain="workspace")
        expected = ["apply_failed"] if interruption == "before" else []
        if not overridden:
            expected.append("applied")
        assert [event.result for event in events[len(before_events):]] == expected
        async with start("1.0.24") as third:
            assert third.get_snapshot().revision == active.effective_digest
        assert store.get_active_config_snapshot("workspace") == active
        assert store.list_config_events(config_domain="workspace") == events
        assert all(path.read_bytes() == data for path, data in originals.items())
        if not pending_edit and not overridden and interruption is None:
            inline.write_text(json.dumps(old), encoding="utf-8")
            async with start("1.0.23", watch=False) as rollback:
                assert rollback.get_snapshot().revision == active.effective_digest
                await rollback.start_watching()
                assert rollback.get_snapshot().revision == active.effective_digest
                assert store.list_config_events(config_domain="workspace") == events
            assert store.get_active_config_snapshot("workspace") == active
            inline.write_bytes(current)
            from app.services.infrastructure.config.policy import (
                workspace_config_policy,
            )

            async with start("1.0.24", watch=False) as editor:
                user["settings"]["workspace"]["llm"]["model_plans"]["default"]["name"] = "升级后首次编辑"
                config_path.write_text(json.dumps(user), encoding="utf-8")
                assert await editor.reload()
                event = store.list_config_events(config_domain="workspace")[-1]
                assert event.applied_paths == ("/llm/model_plans/default/name",)
                assert not workspace_config_policy().restart_paths(event.applied_paths)


def test_workspace_config_restarts_from_active_snapshot_after_source_json_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path = _write_workspace_config(tmp_path, _base_config())
    workspace_root = tmp_path / "workspace"
    _initialize_workspace_config(workspace_root)
    store = WorkspaceStateStore(workspace_root=workspace_root)
    try:
        first = ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=config_path,
            workspace_root=workspace_root,
            workspace_state_store=store,
        )
        first.validate_workspace_config()
        assert store.get_active_config_snapshot("workspace") is not None
        assert first.get_snapshot().to_dict()["mcp"]["supervision"]["sealed_call_timeout_seconds"] == 1800
        next_manifest = tmp_path / "next-runtime-manifest.json"
        next_manifest.write_text('{"distribution":"npm","version":"0.0.23"}', encoding="utf-8")
        monkeypatch.setenv("BACKYARD_RUNTIME_MANIFEST", str(next_manifest))
        config_path.write_text("{ this is not valid jsonc", encoding="utf-8")
        second = ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=config_path,
            workspace_root=workspace_root,
            workspace_state_store=store,
        )
        assert second.get_snapshot().to_dict()["mcp"]["supervision"]["sealed_call_timeout_seconds"] == 1800
    finally:
        store.close()


@pytest.mark.parametrize(("invalid_source", "exception"), [
    ("{ this is not valid jsonc", ValueError),
    ("[]", TypeError),
])
def test_cold_start_rejects_invalid_source_without_committed_active_snapshot(
    tmp_path: Path, invalid_source: str, exception: type[Exception],
) -> None:
    config_path = _write_workspace_config(tmp_path, _base_config())
    workspace_root = tmp_path / "workspace"
    _initialize_workspace_config(workspace_root)
    store = WorkspaceStateStore(workspace_root=workspace_root)
    try:
        first = ConfigService(
            config_dir=Path.cwd() / "configs", config_path=config_path,
            workspace_root=workspace_root, workspace_state_store=store,
        )
        # 来源已导入、active 尚未发布，模拟首次启动在两者之间退出。
        assert first.get_snapshot().to_dict()["mcp"]["supervision"]["sealed_call_timeout_seconds"] == 1800
        source = store.get_source_layer("workspace_mutable_override")
        assert source is not None
        assert store.get_active_config_snapshot("workspace") is None
        store.close()
        store = WorkspaceStateStore(workspace_root=workspace_root)
        config_path.write_text(invalid_source, encoding="utf-8")
        recovered = ConfigService(
            config_dir=Path.cwd() / "configs", config_path=config_path,
            workspace_root=workspace_root, workspace_state_store=store,
        )
        for _ in range(2):
            with pytest.raises(exception):
                recovered.get_snapshot().to_dict()["mcp"]["supervision"]["sealed_call_timeout_seconds"]
            unchanged = store.get_source_layer("workspace_mutable_override")
            assert unchanged is not None
            # 既有秘密迁移会刷新更新时间，但不得发布损坏来源的任何业务字段。
            assert unchanged == replace(source, updated_at=unchanged.updated_at)
            assert store.get_active_config_snapshot("workspace") is None
            assert store.get_pending_config_candidate(config_domain="workspace") is None
        # 修复源文件后，原 owner 可以从真实新内容建立唯一 active。
        fixed = _base_config()
        fixed["settings"]["workspace"]["mcp"]["supervision"]["sealed_call_timeout_seconds"] = 2000
        config_path.write_text(json.dumps(fixed), encoding="utf-8")
        recovered.validate_workspace_config()
        assert recovered.get_snapshot().to_dict()["mcp"]["supervision"]["sealed_call_timeout_seconds"] == 2000
        assert store.get_active_config_snapshot("workspace") is not None
        changed = store.get_source_layer("workspace_mutable_override")
        assert changed.layer_revision == source.layer_revision + 1
        assert changed.layer_digest != source.layer_digest
    finally:
        store.close()


@pytest.mark.asyncio
async def test_public_runtime_overrides_restart_from_workspace_sqlite(tmp_path: Path):
    config_path = _write_workspace_config(tmp_path, _base_config())
    workspace_root = tmp_path / "workspace"
    _initialize_workspace_config(workspace_root)
    store = WorkspaceStateStore(workspace_root=workspace_root)
    try:
        first = ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=config_path,
            workspace_root=workspace_root,
            workspace_state_store=store,
        )
        first.validate_workspace_config()
        active = store.get_active_config_snapshot("workspace")
        assert active is not None
        source = store.get_source_layer("workspace_runtime_override")
        assert source is None
        await first.update(
            ConfigUpdateRequest(
                config_layer="runtime_override",
                scope="workspace",
                default_model="runtime-model",
                base_layer_revision=None,
                base_layer_digest=None,
                expected_active_revision=active.active_revision,
                expected_active_digest=active.effective_digest,
                idempotency_key="runtime-sqlite-set",
            )
        )
        second = ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=config_path,
            workspace_root=workspace_root,
            workspace_state_store=store,
        )
        assert (await second.get()).default_model == "runtime-model"
        runtime_source = next(
            source
            for source in second.get_source_details()
            if source.source_key == "workspace_runtime_override"
        )
        assert (runtime_source.layer, runtime_source.precedence) == (
            "runtime_override",
            4,
        )
        assert runtime_source.uri is None
        active = store.get_active_config_snapshot("workspace")
        source = store.get_source_layer("workspace_runtime_override")
        assert active is not None
        assert source is not None
        await second.update(
            ConfigUpdateRequest(
                config_layer="runtime_override",
                scope="workspace",
                default_model=None,
                base_layer_revision=source.layer_revision,
                base_layer_digest=source.layer_digest,
                expected_active_revision=active.active_revision,
                expected_active_digest=active.effective_digest,
                idempotency_key="runtime-sqlite-clear",
            )
        )
        third = ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=config_path,
            workspace_root=workspace_root,
            workspace_state_store=store,
        )
        assert (await third.get()).default_model == "model-a"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_public_runtime_override_rejects_stale_layer_and_active_cas(
    tmp_path: Path,
):
    config_path = _write_workspace_config(tmp_path, _base_config())
    workspace_root = tmp_path / "workspace"
    _initialize_workspace_config(workspace_root)
    store = WorkspaceStateStore(workspace_root=workspace_root)
    try:
        service = ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=config_path,
            workspace_root=workspace_root,
            workspace_state_store=store,
        )
        service.validate_workspace_config()
        active = store.get_active_config_snapshot("workspace")
        assert active is not None
        stale_request = ConfigUpdateRequest(
            config_layer="runtime_override",
            scope="workspace",
            base_layer_revision=None,
            base_layer_digest=None,
            expected_active_revision=active.active_revision,
            expected_active_digest=active.effective_digest,
            idempotency_key="runtime-stale-cas",
            default_model="first-writer",
        )
        await service.update(stale_request)

        with pytest.raises(ConfigConflictError, match="CAS 冲突"):
            await service.update(
                stale_request.model_copy(update={"default_model": "stale-writer"})
            )

        assert (await service.get()).default_model == "first-writer"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_public_runtime_override_replay_is_idempotent(tmp_path: Path):
    config_path = _write_workspace_config(tmp_path, _base_config())
    workspace_root = tmp_path / "workspace"
    _initialize_workspace_config(workspace_root)
    store = WorkspaceStateStore(workspace_root=workspace_root)
    try:
        service = ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=config_path,
            workspace_root=workspace_root,
            workspace_state_store=store,
        )
        service.validate_workspace_config()
        active_before = store.get_active_config_snapshot("workspace")
        assert active_before is not None
        request = ConfigUpdateRequest(
            config_layer="runtime_override",
            scope="workspace",
            base_layer_revision=None,
            base_layer_digest=None,
            expected_active_revision=active_before.active_revision,
            expected_active_digest=active_before.effective_digest,
            idempotency_key="runtime-replay-once",
            default_model="replayed-model",
        )

        await service.update(request)
        active_after = store.get_active_config_snapshot("workspace")
        events_after = store.list_config_events(config_domain="workspace")
        assert active_after is not None
        assert (await service.get()).default_model == "replayed-model"

        await service.update(request)
        active_replayed = store.get_active_config_snapshot("workspace")
        events_replayed = store.list_config_events(config_domain="workspace")

        assert active_replayed is not None
        assert active_replayed.active_revision == active_after.active_revision
        assert active_replayed.effective_digest == active_after.effective_digest
        assert len(events_replayed) == len(events_after)
        assert (await service.get()).default_model == "replayed-model"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_get_public_config_fails_when_default_agent_provider_is_missing(
    tmp_path: Path,
):
    config = _base_config()
    config["settings"]["workspace"]["llm"]["model_plans"]["default"]["primary"] = {"provider_id": "missing", "model_id": "default"}
    config_path = _write_workspace_config(tmp_path, config)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)

    with pytest.raises(
        ValueError, match="source=workspace_mutable_override, field=/llm/model_plans/default/primary, 模型引用在声明来源不可用: missing/default"
    ):
        await service.get()


def test_get_agent_tool_config_reads_custom_tools(tmp_path: Path):
    config = _base_config()
    config["settings"]["workspace"]["agents"]["default"]["tools"] = {
        "denylist": [],
        "confirmation_required": [],
        "custom": [{"tool_id": "test_tool_2"}],
    }
    config_path = _write_workspace_config(tmp_path, config)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)

    result = service.get_agent_tool_config("default")

    assert result["custom"] == [{"tool_id": "test_tool_2"}]


def test_get_agent_tool_config_resolves_all_minus_allowlist(tmp_path: Path):
    config = _base_config()
    config["settings"]["workspace"]["agents"]["default"]["tools"] = {
        "denylist": ["all"],
        "allowlist": ["read_file"],
    }
    config_path = _write_workspace_config(tmp_path, config)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)

    result = service.get_agent_tool_config("default")
    policy = service.resolve_agent_tool_policy("default")

    assert result["allowlist"] == ["read_file"]
    assert result["denylist"] == ["all"]
    assert policy.enabled_names == frozenset({"read_file"})


def test_discovered_mcp_tools_participate_in_policy_and_confirmation(
    tmp_path: Path,
) -> None:
    config = _base_config()
    config["settings"]["workspace"]["agents"]["default"]["tools"] = {
        "denylist": ["extensions"],
        "allowlist": ["mcp__mini__echo"],
        "confirmation_required": ["mcp__mini__echo"],
    }
    config_path = _write_workspace_config(tmp_path, config)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)

    service.set_mcp_tool_names(frozenset({"mcp__mini__echo", "mcp__mini__increment"}))
    policy = service.resolve_agent_tool_policy("default")

    assert "mcp__mini__echo" in policy.enabled_names
    assert "mcp__mini__increment" in policy.disabled_names
    assert service.resolve_agent_confirmation_tool_names("default") == frozenset(
        {"mcp__mini__echo"}
    )


def test_discovered_mcp_tools_reject_unknown_configured_tool(tmp_path: Path) -> None:
    config = _base_config()
    config["settings"]["workspace"]["agents"]["default"]["tools"] = {
        "denylist": ["mcp__missing__tool"],
    }
    config_path = _write_workspace_config(tmp_path, config)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)

    with pytest.raises(ValueError, match="mcp__missing__tool"):
        service.set_mcp_tool_names(frozenset({"mcp__mini__echo"}))


def test_config_loading_fails_on_delegation_dependency_conflict(tmp_path: Path):
    config = _base_config()
    config["settings"]["workspace"]["agents"]["default"]["tools"] = {
        "denylist": ["send_message_to_thread"],
    }
    config_path = _write_workspace_config(tmp_path, config)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)

    with pytest.raises(
        ValueError,
        match="task 依赖 send_message_to_thread",
    ):
        service.list_agents()


def test_extension_selector_can_restore_one_custom_tool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        "app.services.infrastructure.config_service.config_agent_tools.load_custom_tool_factory",
        lambda _factory_path: object(),
    )
    config = _base_config()
    config["settings"]["workspace"]["agents"]["default"]["tools"] = {
        "denylist": ["extensions"],
        "allowlist": ["web_search"],
        "custom": [
            {"name": "web_search", "factory": "example:create_web_search"},
            {"name": "fetch_webpage", "factory": "example:create_fetch_webpage"},
        ],
    }
    config_path = _write_workspace_config(tmp_path, config)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)

    policy = service.resolve_agent_tool_policy("default")

    assert policy.enabled_extension_names == frozenset({"web_search"})
    assert {"list_terminal_sessions", "kill_terminal"} <= policy.disabled_names
    assert {"exec_command", "write_stdin"} <= policy.enabled_names


def test_config_service_normalizes_custom_tool_specs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        "app.services.infrastructure.config_service.config_agent_tools.load_custom_tool_factory",
        lambda _factory_path: object(),
    )
    config = _base_config()
    config["settings"]["workspace"]["agents"]["default"]["tools"] = {
        "custom": [
            {
                "name": "  web_search  ",
                "factory": "  example:create_web_search  ",
                "options": {"region": "cn"},
            }
        ]
    }
    config_path = _write_workspace_config(tmp_path, config)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)

    tool_config = service.get_agent_tool_config("default")

    assert tool_config["custom"] == [
        {
            "name": "web_search",
            "factory": "example:create_web_search",
            "options": {"region": "cn"},
        }
    ]


def test_config_loading_rejects_duplicate_normalized_custom_tool_names(
    tmp_path: Path,
):
    config = _base_config()
    config["settings"]["workspace"]["agents"]["default"]["tools"] = {
        "custom": [
            {"name": "web_search", "factory": "example:create_web_search"},
            {"name": " web_search ", "factory": "example:create_other"},
        ]
    }
    config_path = _write_workspace_config(tmp_path, config)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)

    with pytest.raises(ValueError, match="配置源扩展工具声明无效") as failure:
        service.list_agents()
    assert "重复扩展工具名: web_search" in str(failure.value.__cause__)
    assert str(config_path) not in str(failure.value)


def test_workspace_config_overrides_user_global_config(
    tmp_path: Path,
) -> None:
    global_config = _base_config()
    global_config["settings"]["workspace"]["mcp"]["supervision"]["sealed_call_timeout_seconds"] = 1900
    global_path = tmp_path / "home" / "config" / "workspace.jsonc"
    global_path.parent.mkdir(parents=True)
    install_user_configuration(config_root=global_path.parent, profile="default")
    global_path.write_text(json.dumps(global_config), encoding="utf-8")

    workspace_root = tmp_path / "workspace"
    _initialize_workspace_config(workspace_root)
    workspace_config = workspace_root / ".bkyd" / "workspace.jsonc"
    workspace_config.write_text(json.dumps({
        "config_version": WORKSPACE_CONFIG_VERSION, "extends": "user:workspace_local",
        "settings": {"workspace": {
            "agents": {"default": {"name": "Workspace Override"}},
            "development": {"test_tools": True},
        }},
    }), encoding="utf-8")

    service = ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=global_path,
        workspace_root=workspace_root,
    )

    assert service.list_agents()["default"]["name"] == "Workspace Override"
    assert service.list_agents()["default"]["model_plan_id"] == "default"
    assert service.development_test_tools_enabled() is True






def test_web_fetch_config_needs_no_embedding_options(tmp_path: Path) -> None:
    config = _base_config()
    config["settings"]["workspace"]["agents"]["default"]["tools"] = {
        "custom": [
            {
                "tool_id": "fetch_webpage",
            }
        ]
    }
    config_path = _write_workspace_config(tmp_path, config)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)

    service.validate_workspace_config()


@pytest.mark.asyncio
@pytest.mark.parametrize("credential", ["environment", "gateway"])
async def test_resolve_llm_model_only_prepares_selected_model_secret(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    credential: str, config_gateway,
) -> None:
    from app.schemas.gateway.secrets import ResolvedSecret
    from app.services.infrastructure.gateway_secrets.client import GatewaySecretsClient

    config = _base_config()
    secret_id = "sec_00000000000040008000000000000001"
    config["settings"]["workspace"]["llm"]["providers"]["embedding"] = {
        "config_ref": "#/profiles/embedding",
        "models": {
            "default": {"model": "embedding-model", "config_ref": "#/profiles/embedding_default"},
            "unused": {"model": "unused-model", "config_ref": "#/profiles/embedding_unused"},
        },
    }
    config["profiles"]["embedding"] = {"extends": "context:workspace", "settings": {"model_options": {
            "endpoint": "https://embedding.example.com/v1",
            "api_key": "${EMBEDDING_API_KEY}",
            "custom_llm_provider": "openai",
            "api_mode": {"protocol": "chat_completions",
                         "model_info": {"supports_function_calling": False, "supports_reasoning": False},
                         "supports_reasoning": {}},
    }}}
    config["profiles"]["embedding_default"] = {"extends": "context:provider/embedding", "settings": {"model_options": {
        "api_key": "${EMBEDDING_API_KEY}" if credential == "environment" else "secret:" + secret_id,
    }}}
    config["profiles"]["embedding_unused"] = {"extends": "context:provider/embedding", "settings": {"model_options": {
        "api_key": "${UNUSED_EMBEDDING_API_KEY}",
    }}}
    monkeypatch.delenv("TEST_API_KEY", raising=False)
    monkeypatch.delenv("UNUSED_EMBEDDING_API_KEY", raising=False)
    monkeypatch.setenv("EMBEDDING_API_KEY", "embedding-secret")
    resolved_ids = []

    async def resolve(self, uses):
        resolved_ids.extend(use.id for use in uses)
        return {secret_id: ResolvedSecret(revision=7, value="gateway-embedding-secret")}

    monkeypatch.setattr(GatewaySecretsClient, "resolve", resolve)
    config_path = _write_workspace_config(tmp_path, config)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)
    config_gateway(service, lambda _: pytest.fail("解析装具不得访问网络"))

    reference = ModelReferenceDTO(provider_id="embedding", model_id="default")
    before = service.get_llm_model(reference)
    resolved = await service.resolve_llm_model(reference)
    assert resolved["provider_id"] == "embedding" and resolved["model_id"] == "default"
    assert resolved["api_key"] == ("embedding-secret" if credential == "environment" else "gateway-embedding-secret")
    assert resolved_ids == ([] if credential == "environment" else [secret_id])
    assert service.get_llm_model(reference) == before


def test_model_request_parameters_schema_accepts_raw_completion_parameters(
    tmp_path: Path,
) -> None:
    config = _base_config()
    config["profiles"]["primary"]["settings"]["model_options"]["request_options"] = {
        "parameters": {
            "temperature": 1,
            "max_tokens": None,
            "extra_body": {
                "reasoning": True,
                "extension_limit": 1200,
            },
        }
    }
    config_path = _write_workspace_config(tmp_path, config)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)

    service.validate_workspace_config()


def test_agent_runtime_omits_unspecified_generation_parameters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config_path = _write_workspace_config(tmp_path, _base_config())
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)

    runtime = service.get_agent_runtime_config("default")

    assert "temperature" not in runtime
    assert "top_p" not in runtime
    assert "max_output_tokens" not in runtime
    assert "reasoning_effort" not in runtime
    assert runtime["require_delegated_report"] is False


def test_agent_reasoning_effort_is_part_of_frozen_runtime_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config = _base_config()
    config["settings"]["workspace"]["agents"]["default"]["model"] = {"reasoning_effort": "high"}
    config_path = _write_workspace_config(tmp_path, config)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)

    assert service.get_agent_runtime_config("default")["reasoning_effort"] == "high"


@pytest.fixture
def runtime_provider_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ConfigService:
    monkeypatch.setenv("TEST_API_KEY", "initial-key")
    config = _base_config()
    options = config["profiles"]["primary"]["settings"]["model_options"]
    options["request_options"] = {"default_headers": {"X-Runtime": "original"}}
    config["settings"]["workspace"]["llm"]["providers"]["backup"] = {
        "config_ref": "#/profiles/backup", "models": {"default": {
            "model": "model-b", "config_ref": "context:provider/backup",
        }},
    }
    config["profiles"]["backup"] = {"extends": "context:workspace", "settings": {"model_options": options.copy()}}
    config["settings"]["workspace"]["llm"]["model_plans"]["default"]["fallbacks"] = [BACKUP_MODEL.model_dump()]
    config["settings"]["workspace"]["llm"]["model_plans"]["backup"] = {
        "name": "备用优先", "primary": BACKUP_MODEL.model_dump(), "fallbacks": [PRIMARY_MODEL.model_dump()],
    }
    service = ConfigService(config_dir=Path.cwd() / "configs",
                            config_path=_write_workspace_config(tmp_path, config))
    service.get_revision()
    return service


@pytest.mark.parametrize("preferred", [None, "backup"])
@pytest.mark.parametrize("agent_id", [None, "default"])
def test_runtime_provider_resolution_reuses_snapshot_and_keeps_results_isolated(
    runtime_provider_service: ConfigService, monkeypatch: pytest.MonkeyPatch, preferred: str | None,
    agent_id: str | None,
) -> None:
    service = runtime_provider_service
    decode = ConfigSnapshot.to_dict
    reads = []

    def observe(snapshot):
        reads.append(snapshot.revision)
        return decode(snapshot)

    monkeypatch.setattr(ConfigSnapshot, "to_dict", observe)
    plan_id = preferred or "default"
    first = service.get_agent_runtime_config(agent_id, plan_id)
    assert reads == []
    expected_order = ["backup", "primary"] if preferred else ["primary", "backup"]
    assert [model["provider_id"] for model in first["models"]] == expected_order
    assert all(model["model_id"] == "default" for model in first["models"])
    assert first["system_prompt"] == "hello"
    assert all(model["api_key"] == "${TEST_API_KEY}" for model in first["models"])
    first["models"][0]["request_options"]["default_headers"]["x-runtime"] = "caller mutation"

    # 不缓存展开后的凭据或可变配置；同一 revision 的下一次读取仍反映环境变化。
    monkeypatch.setenv("TEST_API_KEY", "updated-key")
    second = service.get_agent_runtime_config(agent_id, plan_id)
    assert reads == []
    assert [model["provider_id"] for model in second["models"]] == expected_order
    assert all(model["api_key"] == "${TEST_API_KEY}" for model in second["models"])
    assert second["models"][0]["request_options"]["default_headers"]["x-runtime"] == "original"
    with service.use_llm_credentials({}):
        assert all(service.expand_llm_model(model)["api_key"] == "updated-key" for model in second["models"])
        assert service.expand_llm_model(service.get_llm_model(PRIMARY_MODEL))["api_key"] == "updated-key"


def test_model_catalog_warm_reads_do_not_read_sources_or_copy_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    provider_ids = ("primary", *(f"provider-{index}" for index in range(19)))
    model_ids = ("default", *(f"model-{index}" for index in range(9)))
    config["settings"]["workspace"]["llm"]["providers"] = {
        provider_id: {"config_ref": f"#/profiles/{provider_id}", "models": {
            model_id: {"model": "upstream-model", "config_ref": f"context:provider/{provider_id}"}
            for model_id in model_ids
        }} for provider_id in provider_ids
    }
    config["profiles"] = {
        provider_id: {"extends": "context:workspace", "settings": {
            "model_options": config["profiles"]["primary"]["settings"]["model_options"],
        }} for provider_id in provider_ids
    }
    service = ConfigService(config_dir=Path.cwd() / "configs",
                            config_path=_write_workspace_config(tmp_path, config))
    initial = service.list_llm_models()
    assert len(initial) == 200
    with pytest.raises(TypeError):
        service.get_snapshot().read_only["llm"]["providers"]["primary"]["config_ref"] = "#/profiles/changed"

    def forbidden(*_args: object, **_kwargs: object) -> NoReturn:
        pytest.fail("模型暖读不得读取来源或重新物化整份工作区配置")

    monkeypatch.setattr(Path, "read_bytes", forbidden)
    monkeypatch.setattr(Path, "read_text", forbidden)
    monkeypatch.setattr(ConfigSnapshot, "to_dict", forbidden)
    initial[0]["api_mode"]["model_info"]["supports_reasoning"] = False
    for _ in range(20):
        models = service.list_llm_models()
        assert len(models) == 200
        assert all(model["api_mode"]["model_info"]["supports_reasoning"] for model in models)
        assert service.get_llm_model(PRIMARY_MODEL)["model"] == "upstream-model"
        assert service.get_agent_runtime_config()["models"][0]["model"] == "upstream-model"


@pytest.mark.parametrize("agent_id", ["deep_agent", "removed", ""])
def test_agent_identity_is_not_replaced_by_default_or_unrelated_credential_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent_id: str,
) -> None:
    monkeypatch.delenv("UNRELATED_AGENT_PROVIDER_KEY", raising=False)
    config = _base_config()
    config["profiles"]["primary"]["settings"]["model_options"]["api_key"] = "${UNRELATED_AGENT_PROVIDER_KEY}"
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=_write_workspace_config(tmp_path, config))
    assert service.get_default_agent_id() == "default"
    assert service.validate_agent_id(None) == "default"
    for resolve in (service.validate_agent_id, service.get_agent_runtime_config):
        with pytest.raises(ValueError, match=f"agent {agent_id} 不存在"):
            resolve(agent_id)


def test_invalid_config_default_agent_is_not_replaced_by_another_definition(tmp_path: Path) -> None:
    config = _base_config()
    config["settings"]["workspace"]["default_agent"] = "removed"
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=_write_workspace_config(tmp_path, config))
    with pytest.raises(ValueError, match="default_agent 引用了不存在的 Agent: removed"):
        service.get_default_agent_id()


def test_instruction_inputs_use_merged_configuration_without_python_prompt_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config = _base_config()
    instructions = config["settings"]["workspace"]["agents"]["default"]["instructions"]
    instructions["runtime_identity"] = {"description": "我的路径说明"}
    config_path = _write_workspace_config(tmp_path, config)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)
    runtime = service.get_agent_runtime_config("default")
    assert runtime["system_prompt"] == "hello"
    assert runtime["runtime_identity_description"] == "我的路径说明"
    # 实际加载结果缺少指令不能退回另一份隐藏的英文正文。
    damaged = service.get_snapshot().to_dict()
    damaged["agents"]["default"]["instructions"].pop("system_prompt")
    with (
        service.use_snapshot(replace(service.get_snapshot(), canonical_json=json.dumps(damaged))),
        pytest.raises(KeyError, match="system_prompt"),
    ):
        service.get_agent_runtime_config("default")


def test_agent_runtime_can_require_delegated_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config = _base_config()
    config["settings"]["workspace"]["agents"]["default"]["execution"] = {
        "require_delegated_report": True,
    }
    config_path = _write_workspace_config(tmp_path, config)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)

    runtime = service.get_agent_runtime_config("default")

    assert runtime["require_delegated_report"] is True


def test_agent_runtime_preserves_selected_plan_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config = _base_config()
    config["settings"]["workspace"]["llm"]["providers"]["backup"] = {
        "config_ref": "#/profiles/backup", "models": {"default": {
            "model": "model-b", "config_ref": "context:provider/backup",
        }},
    }
    config["profiles"]["backup"] = {"extends": "context:workspace", "settings": {"model_options":
        config["profiles"]["primary"]["settings"]["model_options"].copy()}}
    config["settings"]["workspace"]["llm"]["model_plans"]["default"]["fallbacks"] = [BACKUP_MODEL.model_dump()]
    config["settings"]["workspace"]["llm"]["model_plans"]["backup"] = {
        "name": "备用优先", "primary": BACKUP_MODEL.model_dump(), "fallbacks": [PRIMARY_MODEL.model_dump()],
    }
    config_path = _write_workspace_config(tmp_path, config)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)

    runtime = service.get_agent_runtime_config(
        "default",
        model_plan_id="backup",
    )

    assert [model["provider_id"] for model in runtime["models"]] == [
        "backup",
        "primary",
    ]
    assert service.resolve_agent_model_plan_id("default", "backup") == "backup"

    with pytest.raises(ValueError, match="模型方案不存在"):
        service.get_agent_runtime_config(
            "default",
            model_plan_id="unknown",
        )


def test_workspace_session_defaults_file_guards_reject_corrupt_and_stale_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """会话默认值文件必须校验可解析、是对象且 schema 版本匹配。"""

    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config_path = _write_workspace_config(tmp_path, _base_config())
    workspace_root = tmp_path / "workspace"
    _initialize_workspace_config(workspace_root)
    settings_dir = workspace_root / ".bkyd" / "settings"
    settings_dir.mkdir(parents=True)
    defaults_path = settings_dir / "session_defaults.json"

    def _service() -> ConfigService:
        return ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=config_path,
            workspace_root=workspace_root,
        )

    # 文件不存在时回落静态默认值，不报错
    assert _service().get_workspace_default_agent_id() == "default"

    # schema 版本不匹配必须报错，不得静默接受旧版本
    defaults_path.write_text(
        json.dumps({"schema_version": 999}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="版本非法"):
        _service().get_workspace_default_agent_id()

    # 顶层不是对象必须报错
    defaults_path.write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(TypeError, match="必须是对象"):
        _service().get_workspace_default_agent_id()

    # 非法 JSON 必须原样抛出，不得被吞掉
    defaults_path.write_text("{not json", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        _service().get_workspace_default_agent_id()

    # 模型映射不是对象必须报错
    defaults_path.write_text(
        json.dumps({"schema_version": 3, "model_plan_by_agent": "nope"}),
        encoding="utf-8",
    )
    with pytest.raises(TypeError, match="映射必须是对象"):
        _service().get_workspace_default_model_plan_id("default")

    # 写回必须带 schema_version，且未绑定工作区时明确报错
    defaults_path.write_text(
        json.dumps({"schema_version": 3}), encoding="utf-8"
    )
    _service().set_workspace_default_agent("default")
    persisted = json.loads(defaults_path.read_text(encoding="utf-8"))
    assert persisted["schema_version"] == 3
    assert persisted["default_agent_id"] == "default"

    unbound = ConfigService(
        config_dir=Path.cwd() / "configs", config_path=config_path
    )
    with pytest.raises(RuntimeError, match="未绑定工作区"):
        unbound.set_workspace_default_agent("default")


def test_workspace_session_defaults_are_persisted_without_changing_static_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config = _base_config()
    config["settings"]["workspace"]["llm"]["providers"]["backup"] = {
        "config_ref": "#/profiles/backup", "models": {"default": {
            "model": "model-b", "config_ref": "context:provider/backup",
        }},
    }
    config["profiles"]["backup"] = {"extends": "context:workspace", "settings": {"model_options":
        config["profiles"]["primary"]["settings"]["model_options"].copy()}}
    config["settings"]["workspace"]["llm"]["model_plans"]["default"]["fallbacks"] = [BACKUP_MODEL.model_dump()]
    config["settings"]["workspace"]["llm"]["model_plans"]["backup"] = {
        "name": "备用优先", "primary": BACKUP_MODEL.model_dump(), "fallbacks": [PRIMARY_MODEL.model_dump()],
    }
    config["settings"]["workspace"]["agents"]["coder"] = {
        "name": "Coder",
        "instructions": {"system_prompt": "code"},
        "model_plan_id": "default",
    }
    config_path = _write_workspace_config(tmp_path, config)
    workspace_root = tmp_path / "workspace"
    _initialize_workspace_config(workspace_root)
    service = ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=config_path,
        workspace_root=workspace_root,
    )

    service.set_workspace_default_agent("coder")
    service.set_workspace_default_model_plan("coder", "backup")

    restored = ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=config_path,
        workspace_root=workspace_root,
    )
    assert restored.get_workspace_default_agent_id() == "coder"
    assert restored.get_workspace_default_model_plan_id("coder") == "backup"
    assert restored.get_default_agent_id() == "default"
    assert restored.resolve_agent_model_plan_id("coder") == "default"
    persisted = json.loads(
        (workspace_root / ".bkyd" / "settings" / "session_defaults.json").read_text(
            encoding="utf-8"
        )
    )
    assert persisted == {
        "schema_version": 3,
        "model_plan_by_agent": {"coder": "backup"},
        "default_agent_id": "coder",
    }


def test_provider_request_override_schema_rejects_legacy_extra_body(
    tmp_path: Path,
) -> None:
    config = _base_config()
    config["profiles"]["primary"]["settings"]["model_options"]["request_options"] = {
        "extra_body": {"reasoning": True}
    }
    config_path = _write_workspace_config(tmp_path, config)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)

    with pytest.raises(ValueError, match="配置节点校验失败") as failure:
        service.validate_workspace_config()
    assert isinstance(failure.value.__cause__, jsonschema.ValidationError)
    assert "extra_body" in str(failure.value.__cause__)


def test_workspace_schema_rejects_gateway_section(tmp_path: Path):
    config = _base_config()
    config["gateway"] = {
        "workspaces": [
            {
                "kind": "remote_gateway",
                "name": "remote gateway",
                "host": "127.0.0.1",
                "port": 22222,
                "username": "root",
                "private_key_path": "~/.ssh/backyard_gateway_e2e_ed25519",
                "remote_gateway_port": 8014,
                "activate": False,
            }
        ]
    }
    config_path = _write_workspace_config(tmp_path, config)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)

    with pytest.raises(ValueError, match="配置节点校验失败") as error_info:
        service.validate_workspace_config()

    cause = error_info.value.__cause__
    assert isinstance(cause, jsonschema.ValidationError)
    assert list(cause.absolute_path) == []
    assert cause.validator == "additionalProperties"


@pytest.mark.asyncio
async def test_config_uses_stable_snapshot_until_reload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config = _base_config()
    config_path = _write_workspace_config(tmp_path, config)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)

    original_snapshot = service.get_snapshot()
    original_revision = original_snapshot.revision
    config["settings"]["workspace"]["llm"]["providers"]["primary"]["models"]["default"]["model"] = "model-b"
    config_path.write_text(json.dumps(config), encoding="utf-8")

    assert service.get_llm_model(PRIMARY_MODEL)["model"] == "model-a"
    assert await service.reload() is True
    assert service.get_revision() != original_revision
    assert service.get_llm_model(PRIMARY_MODEL)["model"] == "model-b"
    with service.use_snapshot(original_snapshot):
        assert (await service.get()).default_model == "model-a"


@pytest.mark.asyncio
async def test_reload_ignores_shadowed_lower_priority_change(tmp_path: Path) -> None:
    global_config = _base_config()
    global_path = _write_workspace_config(tmp_path, global_config)
    workspace_root = tmp_path / "workspace"
    workspace_config_path = _initialize_workspace_config(workspace_root)
    workspace_config_path.write_text(json.dumps({
        "config_version": WORKSPACE_CONFIG_VERSION, "extends": "user:workspace_local",
        "settings": {"workspace": {"mcp": {"supervision": {"sealed_call_timeout_seconds": 1900}}}},
    }), encoding="utf-8")
    service = ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=global_path,
        workspace_root=workspace_root,
    )

    original_revision = service.get_revision()
    global_config["settings"]["workspace"]["mcp"]["supervision"]["sealed_call_timeout_seconds"] = 2000
    global_path.write_text(json.dumps(global_config), encoding="utf-8")

    assert await service.reload() is False
    assert service.get_revision() == original_revision


@pytest.mark.asyncio
async def test_same_revision_reload_refreshes_active_source_paths(
    tmp_path: Path,
) -> None:
    global_path = _write_workspace_config(tmp_path, _base_config())
    workspace_root = tmp_path / "workspace"
    workspace_config_path = _initialize_workspace_config(workspace_root)
    service = ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=global_path,
        workspace_root=workspace_root,
    )
    original_revision = service.get_revision()

    workspace_config_path.write_text(json.dumps({
        "config_version": WORKSPACE_CONFIG_VERSION, "extends": "user:workspace", "settings": {},
    }), encoding="utf-8")

    assert await service.reload() is False
    snapshot = service.get_snapshot()
    assert snapshot.revision == original_revision
    assert snapshot.source_paths == (
        Path("configs/workspace_inline.jsonc").resolve(),
        global_path,
        workspace_config_path,
    )


@pytest.mark.asyncio
async def test_reload_workspace_config_deletion_keeps_last_active_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    user_path = _write_workspace_config(tmp_path, _base_config())
    workspace_root = tmp_path / "workspace"
    workspace_config_path = _initialize_workspace_config(workspace_root)
    workspace_config_path.write_text(json.dumps({
        "config_version": WORKSPACE_CONFIG_VERSION, "extends": "user:workspace_local",
        "settings": {"workspace": {"agents": {"default": {
            "instructions": {"system_prompt": "workspace"},
        }}}},
    }), encoding="utf-8")
    service = ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=user_path,
        workspace_root=workspace_root,
    )
    workspace_revision = service.get_revision()

    workspace_config_path.unlink()

    with pytest.raises(FileNotFoundError, match="声明的配置来源不存在"):
        await service.reload()
    assert service.get_revision() == workspace_revision
    assert service.get_agent_runtime_config("default")["system_prompt"] == "workspace"


@pytest.mark.asyncio
async def test_reload_status_keeps_unhealthy_snapshot_base_with_active_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """有 active 记录时，不健康的快照基底必须继续体现在 status 上。"""

    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config_path = _write_workspace_config(tmp_path, _base_config())
    workspace_root = tmp_path / "workspace"
    _initialize_workspace_config(workspace_root)
    store = WorkspaceStateStore(workspace_root=workspace_root)
    try:
        service = ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=config_path,
            workspace_root=workspace_root,
            workspace_state_store=store,
        )
        service.validate_workspace_config()
        healthy_status = service.get_reload_status()
        assert healthy_status.healthy is True
        assert healthy_status.reason is None
        assert healthy_status.state == "active"

        # 让快照基底失败，但状态库仍有 active 记录
        config_path.write_text("{ invalid", encoding="utf-8")
        with pytest.raises(ValueError):
            await service.reload()
        assert store.get_active_config_snapshot("workspace") is not None

        status = service.get_reload_status()
        # active 记录叠加后，基底的失败原因与 healthy=False 都不能被抹掉
        assert status.healthy is False
        assert status.last_error
        assert status.state == "active"
        assert status.active_revision == 1
    finally:
        store.close()


@pytest.mark.asyncio
async def test_invalid_reload_retains_last_valid_snapshot_and_exposes_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config_path = _write_workspace_config(tmp_path, _base_config())
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)
    original_revision = service.get_revision()
    config_path.write_text("{ invalid", encoding="utf-8")

    with pytest.raises(ValueError):
        await service.reload()

    assert service.get_revision() == original_revision
    assert service.get_llm_model(PRIMARY_MODEL)["model"] == "model-a"
    status = service.get_reload_status()
    assert status.healthy is False
    assert status.revision == original_revision
    assert status.last_error
    assert status.reason == "invalid_config"
    assert status.restart_required is False
    public_config = await service.get()
    assert public_config.metadata["reload"]["healthy"] is False
    assert public_config.metadata["reload"]["last_error"] == status.last_error


@pytest.mark.asyncio
async def test_reload_rejects_missing_custom_factory_and_retains_snapshot(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = _base_config()
    config_path = _write_workspace_config(tmp_path, config)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)
    original_revision = service.get_revision()
    config["settings"]["workspace"]["agents"]["default"]["tools"] = {
        "custom": [
            {
                "name": "missing_tool",
                "factory": "missing_package.tools:create_missing_tool",
            }
        ]
    }
    config_path.write_text(json.dumps(config), encoding="utf-8")

    with pytest.raises(ValueError, match="扩展工具预检失败"):
        await service.reload()

    assert service.get_revision() == original_revision
    status = service.get_reload_status()
    assert status.healthy is False
    assert status.last_error.startswith("Workspace 配置热重载失败: stage=invalid_config, error=ValueError")
    assert "扩展工具预检失败" in status.last_error
    assert "missing_package.tools:create_missing_tool" in caplog.text
    rejected = json.loads(config_path.read_text(encoding="utf-8"))
    assert rejected["config_version"] == WORKSPACE_CONFIG_VERSION
    assert rejected["settings"]["workspace"]["agents"]["default"]["tools"]["custom"][0]["factory"] == (
        "missing_package.tools:create_missing_tool"
    )


@pytest.mark.asyncio
async def test_candidate_applier_failure_prevents_snapshot_commit(
    tmp_path: Path,
) -> None:
    config = _base_config()
    config_path = _write_workspace_config(tmp_path, config)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)
    original_revision = service.get_revision()
    config["settings"]["workspace"]["agents"]["default"]["instructions"]["system_prompt"] = "candidate"
    config_path.write_text(json.dumps(config), encoding="utf-8")

    async def reject_candidate(*_args) -> NoReturn:
        raise RuntimeError("候选运行时应用失败")

    with pytest.raises(RuntimeError, match="候选运行时应用失败"):
        await service.reload(candidate_applier=reject_candidate)

    assert service.get_revision() == original_revision
    status = service.get_reload_status()
    assert status.healthy is False
    assert status.reason == "apply_failed"
    assert status.restart_required is False


@pytest.mark.asyncio
@pytest.mark.parametrize("gateway_accepts", [True, False])
async def test_plugin_binding_candidate_is_validated_after_pending_and_before_publication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    gateway_accepts: bool, config_gateway,
) -> None:
    config = _base_config()
    user_config_path = _write_workspace_config(tmp_path, config)
    workspace_root = tmp_path / "workspace"
    _initialize_workspace_config(workspace_root)
    store = WorkspaceStateStore(workspace_root=workspace_root)
    load_or_create_workspace_id(workspace_root)
    service = ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=user_config_path,
        workspace_root=workspace_root,
        workspace_state_store=store,
    )
    service.validate_workspace_config()
    previous_active = store.get_active_config_snapshot("workspace")
    assert previous_active is not None
    workspace_config_path = get_workspace_config_path(workspace_root)
    workspace_config_path.parent.mkdir(parents=True, exist_ok=True)
    workspace_config_path.write_text(json.dumps({
        "config_version": WORKSPACE_CONFIG_VERSION, "extends": "user:workspace_local",
        "settings": {"workspace": {"plugins": {"runtime": {"entries": [{
            "package_id": "sample", "plugin_id": "sample-tool",
            "package_version": "1.0.0", "enabled": True,
        }]}}}},
    }), encoding="utf-8")
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/validate"):
            pending = store.get_pending_config_candidate(config_domain="workspace")
            active = store.get_active_config_snapshot("workspace")
            assert pending is not None
            assert pending.state == "applying"
            assert active is not None
            assert active.active_revision == previous_active.active_revision
            parameters = {"sample": {"sample-tool": {}}}
            assert json.loads(request.content) == {
                "bindings": [
                    {
                        "package_id": "sample",
                        "plugin_id": "sample-tool",
                        "package_version": "1.0.0",
                        "workspace_id": load_or_create_workspace_id(workspace_root),
                        "enabled": True,
                    }
                ],
                "parameters": parameters,
                "delivery": {"values": parameters},
            }
            if not gateway_accepts:
                return httpx.Response(409, json={"detail": "未安装指定 Workspace 插件"})
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": True,
                    "request_id": request.headers["X-Request-ID"],
                },
            )
        assert request.url.path.endswith("/refresh")
        return httpx.Response(
            200,
            json={"data": {"workspace_id": load_or_create_workspace_id(workspace_root), "state": "waiting"}, "request_id": request.headers["X-Request-ID"]},
        )

    config_gateway(service, respond)
    try:
        active = store.get_active_config_snapshot("workspace")
        assert active is not None
        if gateway_accepts:
            assert await service.reload()
            active = store.get_active_config_snapshot("workspace")
            assert active is not None
            assert active.active_revision != previous_active.active_revision
            assert [request.url.path.rsplit("/", 1)[-1] for request in requests] == [
                "validate",
                "refresh",
            ]
        else:
            with pytest.raises(ConfigConflictError, match="Gateway 拒绝"):
                await service.reload()
            pending = store.get_pending_config_candidate(config_domain="workspace")
            active = store.get_active_config_snapshot("workspace")
            assert pending is not None and pending.state == "conflict"
            assert active is not None
            assert active.active_revision == previous_active.active_revision
            assert [request.url.path.rsplit("/", 1)[-1] for request in requests] == [
                "validate",
            ]
    finally:
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("activation_fails", [False, True])
async def test_shadow_resources_activate_with_sqlite_publication_and_rollback_only_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, activation_fails: bool,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config = _base_config()
    path = _write_workspace_config(tmp_path, config)
    _initialize_workspace_config(tmp_path / "workspace")
    store = WorkspaceStateStore(workspace_root=tmp_path / "workspace")
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=path,
                            workspace_root=tmp_path / "workspace", workspace_state_store=store)
    scopes, activated, closed = [], [], []

    async def prepare(candidate, scope):
        scopes.append(scope)
        name = candidate["agents"]["default"]["instructions"]["system_prompt"]
        scope.register(lambda: closed.append(name), label="prepared-source")

        def activate() -> None:
            assert service.get_snapshot().to_dict() == candidate
            assert service._shadow_lifecycle.active.config == candidate
            persisted = store.get_active_config_snapshot("workspace")
            assert persisted is not None and persisted.effective_digest == service.get_revision()
            if len(scopes) == 1:
                assert persisted == initial_active  # bootstrap 只绑定已校验的初始配置。
            activated.append(name)
            if activation_fails and len(scopes) > 1:
                raise RuntimeError("已发布后的激活错误")

        return activate

    async def reject(_previous, _candidate, _scope, _record_side_effect) -> NoReturn:
        raise RuntimeError("拒绝候选")

    try:
        service.validate_workspace_config()
        initial_active = store.get_active_config_snapshot("workspace")
        await service.start_watching(shadow_reconcile=prepare)
        await service.stop_watching()
        initial = activated[0]
        config["settings"]["workspace"]["agents"]["default"]["instructions"]["system_prompt"] = "新的来源策略配置"
        path.write_text(json.dumps(config), encoding="utf-8")
        with pytest.raises(RuntimeError, match="拒绝候选"):
            await service.reload(candidate_applier=reject)
        assert activated == [initial] and closed == ["新的来源策略配置"]
        assert scopes[0].state == "open" and scopes[1].state == "closed"
        if activation_fails:
            with pytest.raises(RuntimeError, match="已发布后的激活错误"):
                await service.reload()
            assert not service.get_reload_status().healthy
            assert scopes[0].state == "open" and closed == ["新的来源策略配置"]
        else:
            assert await service.reload()
            assert closed == ["新的来源策略配置", initial] and scopes[0].state == "closed"
        assert activated == [initial, "新的来源策略配置"]
        assert scopes[2].state == "open"
        persisted = store.get_active_config_snapshot("workspace")
        assert persisted is not None and service.get_revision() == persisted.effective_digest
        assert service._shadow_lifecycle.generation == 2
    finally:
        await service.close()
        store.close()


@pytest.mark.asyncio
async def test_published_reload_keeps_sqlite_cache_and_shadow_consistent_when_old_scope_drain_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config = _base_config()
    path = _write_workspace_config(tmp_path, config)
    workspace = tmp_path / "workspace"
    _initialize_workspace_config(workspace)
    store = WorkspaceStateStore(workspace_root=workspace)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=path,
                            workspace_root=workspace, workspace_state_store=store)
    try:
        service.validate_workspace_config()
        await service.start_watching()
        await service.stop_watching()
        previous = service.get_revision()
        old = service._shadow_lifecycle.active

        def fail_old_release() -> None:
            raise RuntimeError("测试旧来源订阅释放失败")

        old.scope.register(fail_old_release, label="source-policy-release")
        config["settings"]["workspace"]["agents"]["default"]["instructions"]["system_prompt"] = "已提交的新配置"
        path.write_text(json.dumps(config), encoding="utf-8")
        with pytest.raises(ExceptionGroup):
            await service.reload()
        persisted = store.get_active_config_snapshot("workspace")
        assert persisted is not None and persisted.effective_digest != previous
        assert service.get_revision() == persisted.effective_digest
        assert service.get_snapshot().to_dict() == service._shadow_lifecycle.active.config
        assert service._shadow_lifecycle.generation == old.generation + 1
        assert not service.get_reload_status().healthy
    finally:
        try:
            with pytest.raises(ExceptionGroup):
                await service.close()
            assert service._shadow_lifecycle.readiness == "close_failed"
        finally:
            store.close()


@pytest.mark.asyncio
async def test_sqlite_cache_and_shadow_publish_before_claim_cleanup_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config = _base_config()
    path = _write_workspace_config(tmp_path, config)
    workspace = tmp_path / "workspace"
    _initialize_workspace_config(workspace)
    store = WorkspaceStateStore(workspace_root=workspace)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=path,
                            workspace_root=workspace, workspace_state_store=store)
    try:
        service.validate_workspace_config()
        await service.start_watching()
        await service.stop_watching()
        previous = service.get_revision()
        release = store.release_config_apply_claim

        def fail_after_release(**kwargs) -> None:
            release(**kwargs)
            raise RuntimeError("测试 claim 释放后的错误")

        monkeypatch.setattr(store, "release_config_apply_claim", fail_after_release)
        config["settings"]["workspace"]["agents"]["default"]["instructions"]["system_prompt"] = "claim 清理前已发布"
        path.write_text(json.dumps(config), encoding="utf-8")
        with pytest.raises(RuntimeError, match="claim 释放后的错误"):
            await service.reload()
        active = store.get_active_config_snapshot("workspace")
        assert active is not None and active.effective_digest != previous
        assert service.get_revision() == active.effective_digest
        assert service.get_snapshot().to_dict() == service._shadow_lifecycle.active.config
        assert service._shadow_lifecycle.generation == 2
        assert service._shadow_lifecycle.active.scope.state == "open"
        assert not service.get_reload_status().healthy
    finally:
        await service.close()
        store.close()


@pytest.mark.asyncio
async def test_reload_cancelled_during_old_scope_drain_keeps_published_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config = _base_config()
    path = _write_workspace_config(tmp_path, config)
    workspace = tmp_path / "workspace"
    _initialize_workspace_config(workspace)
    store = WorkspaceStateStore(workspace_root=workspace)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=path,
                            workspace_root=workspace, workspace_state_store=store)
    release = asyncio.Event()
    try:
        service.validate_workspace_config()
        await service.start_watching()
        await service.stop_watching()
        previous = service.get_revision()
        old = service._shadow_lifecycle.active

        async def wait_old_release() -> None:
            # 在旧资源真实进入排空后取消等待者，避免把前置候选构建时间当作排空时间。
            task.cancel()
            await release.wait()

        old.scope.register(wait_old_release, label="old-source-drain-barrier")
        config["settings"]["workspace"]["agents"]["default"]["instructions"]["system_prompt"] = "取消前已发布"
        path.write_text(json.dumps(config), encoding="utf-8")
        task = asyncio.create_task(service.reload())
        with pytest.raises(asyncio.CancelledError):
            await task
        assert old.scope.state == "closing"
        active = store.get_active_config_snapshot("workspace")
        assert active is not None and active.effective_digest != previous
        assert service.get_revision() == active.effective_digest
        assert service.get_snapshot().to_dict() == service._shadow_lifecycle.active.config
        assert service._shadow_lifecycle.generation == old.generation + 1
        assert service._shadow_lifecycle.active.scope.state == "open"
    finally:
        release.set()
        await service.close()
        store.close()


@pytest.mark.asyncio
async def test_source_change_during_apply_fails_final_cas_without_active_promotion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config_path = _write_workspace_config(tmp_path, _base_config())
    workspace_root = tmp_path / "workspace"
    _initialize_workspace_config(workspace_root)
    store = WorkspaceStateStore(workspace_root=workspace_root)
    try:
        service = ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=config_path,
            workspace_root=workspace_root,
            workspace_state_store=store,
        )
        service.validate_workspace_config()
        active_before = store.get_active_config_snapshot("workspace")
        assert active_before is not None
        candidate_config = _base_config()
        candidate_config["settings"]["workspace"]["ui"] = {"default_orchestration": "multi_agent"}
        config_path.write_text(json.dumps(candidate_config), encoding="utf-8")

        async def mutate_source_during_apply(*_args: object):
            source = store.get_source_layer("workspace_mutable_override")
            assert source is not None
            store.sync_config_source(
                config_key="workspace_mutable_override",
                uri=None,
                config_version=1,
                presence="present",
                payload={"ui": {"default_orchestration": "single_agent"}},
                layer_digest="concurrent-source-digest",
                expected_layer_revision=source.layer_revision,
                expected_layer_digest=source.layer_digest,
            )
            return lambda: None

        with pytest.raises(ConfigConflictError, match="source .*CAS"):
            await service.reload(candidate_applier=mutate_source_during_apply)

        active_after = store.get_active_config_snapshot("workspace")
        assert active_after is not None
        assert active_after.active_revision == active_before.active_revision
        pending = store.get_pending_config_candidate(config_domain="workspace")
        assert pending is not None
        assert pending.state == "recovery_required"
        journal = store.get_config_apply_journal(apply_id=pending.last_apply_id or "")
        assert journal is not None
        assert journal.state == "recovery_required"
        assert journal.side_effects
        events = store.list_config_events(config_domain="workspace")
        assert events[-1].result == "recovery_required"
        assert events[-1].applied_paths == ()
    finally:
        store.close()


@pytest.mark.asyncio
async def test_file_change_after_parse_is_rejected_before_source_layer_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config_path = _write_workspace_config(tmp_path, _base_config())
    workspace_root = tmp_path / "workspace"
    _initialize_workspace_config(workspace_root)
    store = WorkspaceStateStore(workspace_root=workspace_root)
    try:
        service = ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=config_path,
            workspace_root=workspace_root,
            workspace_state_store=store,
        )
        service.validate_workspace_config()
        source_before = store.get_source_layer("workspace_mutable_override")
        assert source_before is not None

        # 来源原文可能命中已验证的图节点。两条路径都必须在层校验后、提交前复核文件。
        validate = service._validate_source_layer
        mutated = False

        def validate_then_mutate(source, key, layer):
            nonlocal mutated
            validate(source, key, layer)
            if key == "workspace_mutable_override" and not mutated:
                mutated = True
                changed = _base_config()
                changed["settings"]["workspace"]["mcp"]["supervision"]["sealed_call_timeout_seconds"] = 2000
                config_path.write_text(json.dumps(changed), encoding="utf-8")

        monkeypatch.setattr(service, "_validate_source_layer", validate_then_mutate)
        with pytest.raises(RuntimeError, match="解析后发生变化"):
            await service.reload()
        assert mutated

        source_after = store.get_source_layer("workspace_mutable_override")
        assert source_after is not None
        assert source_after.layer_revision == source_before.layer_revision
        assert source_after.layer_digest == source_before.layer_digest
    finally:
        store.close()


@pytest.mark.asyncio
async def test_restart_required_failure_exposes_changed_sections(
    tmp_path: Path,
) -> None:
    config = _base_config()
    config_path = _write_workspace_config(tmp_path, config)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)
    original_revision = service.get_revision()
    config["settings"]["workspace"]["mcp"]["supervision"]["sealed_call_timeout_seconds"] = 2000
    config_path.write_text(json.dumps(config), encoding="utf-8")

    async def require_restart(*_args) -> NoReturn:
        raise ConfigRestartRequiredError(
            "需要重启工作区后端",
            changed_sections=("mcp",),
        )

    with pytest.raises(ConfigRestartRequiredError):
        await service.reload(candidate_applier=require_restart)

    status = service.get_reload_status()
    assert service.get_revision() == original_revision
    assert status.healthy is False
    assert status.restart_required is True
    assert status.reason == "restart_required"
    assert status.changed_sections == ("mcp",)


@pytest.mark.asyncio
async def test_blocked_candidate_keeps_published_model_and_sibling_reads_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config = _base_config()
    path = _write_workspace_config(tmp_path / "first", config)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=path)
    sibling_config = _base_config()
    sibling_config["profiles"]["primary"]["settings"]["model_options"]["endpoint"] = "https://sibling.example/v1"
    sibling = ConfigService(config_dir=Path.cwd() / "configs",
                            config_path=_write_workspace_config(tmp_path / "second", sibling_config))
    previous = service.freeze_model_plan_binding("default", "default")
    other = sibling.freeze_model_plan_binding("default", "default")
    assert previous["models"][0]["endpoint"] != other["models"][0]["endpoint"]
    config["profiles"]["primary"]["settings"]["model_options"]["endpoint"] = "https://candidate.example/v1"
    config["settings"]["workspace"]["context"] = {"source_messages": {"grouping": "separate"}}
    path.write_text(json.dumps(config), encoding="utf-8")
    entered, release = Event(), Event()
    read = service._read_effective_config

    def hold_candidate(**kwargs):
        result = read(**kwargs)
        entered.set()
        if not release.wait(10):
            raise TimeoutError("候选解析阻塞了已发布配置读取")
        return result

    monkeypatch.setattr(service, "_read_effective_config", hold_candidate)
    reload_task = asyncio.create_task(service.reload())
    try:
        assert await asyncio.to_thread(entered.wait, 10)
        assert service.get_source_message_grouping() == "aggregate"
        assert service.freeze_model_plan_binding("default", "default") == previous
        assert sibling.freeze_model_plan_binding("default", "default") == other
        assert not reload_task.done()
    finally:
        release.set()
        await reload_task
    assert service.get_source_message_grouping() == "separate"
    assert service.freeze_model_plan_binding("default", "default")["models"][0]["endpoint"] == "https://candidate.example/v1"
    assert sibling.freeze_model_plan_binding("default", "default") == other


@pytest.mark.asyncio
async def test_pinned_snapshot_survives_await_and_runtime_reload(
    tmp_path: Path,
) -> None:
    config = _base_config()
    config_path = _write_workspace_config(tmp_path, config)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)
    original_snapshot = service.get_snapshot()
    config["settings"]["workspace"]["llm"]["providers"]["primary"]["models"]["default"]["model"] = "model-b"
    config_path.write_text(json.dumps(config), encoding="utf-8")

    with service.use_snapshot(original_snapshot):
        assert await service.reload() is True
        await asyncio.sleep(0)
        assert service.get_revision() == original_snapshot.revision
        assert (await service.get()).default_model == "model-a"

    assert service.get_revision() != original_snapshot.revision
    assert (await service.get()).default_model == "model-b"


@pytest.mark.asyncio
async def test_watcher_detects_workspace_config_edit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config_path = _write_workspace_config(tmp_path, _base_config())
    workspace_root = tmp_path / "workspace"
    workspace_config_path = _initialize_workspace_config(workspace_root)
    service = ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=config_path,
        workspace_root=workspace_root,
    )
    original_revision = service.get_revision()

    await service.start_watching()
    try:
        workspace_config_path.write_text(json.dumps({
            "config_version": WORKSPACE_CONFIG_VERSION, "extends": "user:workspace_local",
            "settings": {"workspace": {"agents": {"default": {
                "instructions": {"system_prompt": "hot"},
            }}}},
        }), encoding="utf-8")
        for _ in range(40):
            if service.get_revision() != original_revision:
                break
            await asyncio.sleep(0.05)
        assert service.get_revision() != original_revision
        assert service.get_agent_runtime_config("default")["system_prompt"] == "hot"
    finally:
        await service.stop_watching()


@pytest.mark.asyncio
async def test_watcher_does_not_create_missing_user_config_directory(
    tmp_path: Path,
) -> None:
    missing_config_path = tmp_path / "missing-user-config" / "workspace.jsonc"
    service = ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=missing_config_path,
    )

    with pytest.raises(FileNotFoundError, match="声明的配置来源不存在"):
        await service.start_watching()

    assert missing_config_path.parent.exists() is False


@pytest.mark.asyncio
async def test_stop_watching_releases_directory_subscription_after_apply_recovery_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config_path = _write_workspace_config(tmp_path, _base_config())
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path)
    observer_closed = asyncio.Event()
    recovery_error = RuntimeError("启动对账读取失败")

    async def watch(*_directories, stop_event, **_options):
        try:
            yield set()
            await stop_event.wait()
        finally:
            observer_closed.set()

    async def recover() -> None:
        raise recovery_error

    monkeypatch.setattr("app.services.infrastructure.config.watcher.awatch", watch)
    await service.start_watching()
    try:
        recovery = service._apply_recovery_task = asyncio.create_task(recover())
        await asyncio.wait({recovery})
        with pytest.raises(RuntimeError) as failure:
            await service.stop_watching()
        assert failure.value is recovery_error
        assert observer_closed.is_set()
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_config_watcher_does_not_recurse_into_runtime_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory = tmp_path / ".bkyd"
    directory.mkdir()
    observed: dict[str, object] = {}

    class WatchLoopStopped(Exception):
        pass

    async def fake_awatch(*paths: Path, **kwargs: object):
        observed["paths"] = paths
        observed.update(kwargs)
        raise WatchLoopStopped
        yield set()  # pragma: no cover

    monkeypatch.setattr(
        "app.services.infrastructure.config.watcher.awatch",
        fake_awatch,
    )
    watcher = ConfigFileWatcher(
        directories=[directory],
        candidate_paths=[directory / "workspace.jsonc"],
        on_change=lambda: asyncio.sleep(0),
    )

    with pytest.raises(WatchLoopStopped):
        await watcher._watch_loop()

    assert observed["paths"] == (directory.resolve(),)
    assert observed["recursive"] is False


def test_config_watcher_only_accepts_exact_candidate_paths(tmp_path: Path) -> None:
    directory = tmp_path / ".bkyd"
    directory.mkdir()
    candidate = directory / "workspace.jsonc"
    watcher = ConfigFileWatcher(
        directories=[directory],
        candidate_paths=[candidate],
        on_change=lambda: asyncio.sleep(0),
    )

    assert watcher._contains_candidate_change(
        {
            (Change.modified, str(candidate)),
            (Change.added, str(directory / ".workspace.jsonc.swp")),
        }
    )
    assert not watcher._contains_candidate_change(
        {
            (Change.added, str(directory / "workspace.jsonc.migrated.bak")),
            (Change.deleted, str(directory / "workspace.jsonc.tmp")),
        }
    )


@pytest.mark.asyncio
async def test_config_watcher_stop_drains_inflight_apply(tmp_path: Path) -> None:
    candidate = tmp_path / "workspace.jsonc"
    candidate.write_text("{}", encoding="utf-8")
    applying, release, settled = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def apply() -> None:
        if candidate.read_text(encoding="utf-8") == "{}":
            return
        applying.set()
        await release.wait()
        settled.set()

    watcher = ConfigFileWatcher(directories=[tmp_path], candidate_paths=[candidate], on_change=apply)
    await watcher.start()
    stopping = None
    try:
        candidate.write_text('{"changed":true}', encoding="utf-8")
        await asyncio.wait_for(applying.wait(), timeout=5)
        stopping = asyncio.create_task(watcher.stop())
        await asyncio.sleep(0)
        assert not stopping.done()
    finally:
        release.set()
        await (stopping if stopping is not None else watcher.stop())
    assert settled.is_set()


@pytest.mark.asyncio
async def test_config_watcher_stop_waits_for_directory_subscription_close(tmp_path, monkeypatch):
    candidate = tmp_path / "workspace.jsonc"
    finalized, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def watch(*_paths, stop_event, **_options):
        try:
            yield set()
            await stop_event.wait()
            yield {(Change.modified, str(candidate))}
        finally:
            finalized.set()
            await release.wait()
            calls.append("closed")

    async def apply():
        calls.append("apply")

    async def stop(watcher):
        await watcher.stop()
        calls.append("stopped")

    monkeypatch.setattr("app.services.infrastructure.config.watcher.awatch", watch)
    watcher = ConfigFileWatcher(directories=[tmp_path], candidate_paths=[candidate], on_change=apply)
    await watcher.start()
    stopping = asyncio.create_task(stop(watcher))
    try:
        await asyncio.wait_for(finalized.wait(), timeout=2)
        await asyncio.sleep(0)
    finally:
        release.set()
        await stopping
    assert calls == ["apply", "closed", "stopped"]


@pytest.mark.asyncio
async def test_sqlite_migrated_source_change_is_imported_on_reload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config_path = _write_workspace_config(tmp_path, _base_config())
    workspace_root = tmp_path / "workspace"
    _initialize_workspace_config(workspace_root)
    store = WorkspaceStateStore(workspace_root=workspace_root)
    try:
        service = ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=config_path,
            workspace_root=workspace_root,
            workspace_state_store=store,
        )
        assert service.get_snapshot().to_dict()["mcp"]["supervision"]["sealed_call_timeout_seconds"] == 1800
        config = _base_config()
        config["settings"]["workspace"]["mcp"]["supervision"]["sealed_call_timeout_seconds"] = 2500
        config_path.write_text(json.dumps(config), encoding="utf-8")

        assert service.get_snapshot().to_dict()["mcp"]["supervision"]["sealed_call_timeout_seconds"] == 1800
        assert await service.reload() is True
        assert service.get_snapshot().to_dict()["mcp"]["supervision"]["sealed_call_timeout_seconds"] == 2500
        source = store.get_source_layer("workspace_mutable_override")
        assert source is not None
        assert source.presence == "present"
        assert source.layer_revision == 2
        assert source.source_generation == 2
    finally:
        store.close()


@pytest.mark.asyncio
async def test_reload_publishes_source_digest_rewritten_at_an_existing_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config_path = _write_workspace_config(tmp_path, _base_config())
    workspace_root = tmp_path / "workspace"
    source_path = _initialize_workspace_config(workspace_root)
    source_key = "workspace_root_mutable_override"
    with WorkspaceStateStore(workspace_root=workspace_root) as store:
        service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path,
                                workspace_root=workspace_root, workspace_state_store=store)
        service.validate_workspace_config()
        original_snapshot = service.get_snapshot()
        original_active = store.get_active_config_snapshot("workspace")
        assert original_active is not None
        original, = store.list_config_source_journal(source_key=source_key)
        converted = json.loads(source_path.read_text())
        source_path.write_text("// 已转换\n" + json.dumps(converted, indent=2) + "\n", encoding="utf-8")
        converted_digest = read_stable_config_file(source_path).digest
        # 复现原离线转换改写物化摘要、保留既有修订和历史事件的状态。
        with closing(store.connection()) as connection, connection:
            connection.execute(
                "UPDATE config_source_layers SET payload_json=?, layer_digest=? WHERE config_key=?",
                (json.dumps(converted), converted_digest, source_key),
            )
            connection.execute(
                "UPDATE config_active_snapshot SET source_baseline_json=? WHERE config_domain='workspace'",
                (json.dumps(original_active.source_baseline, indent=2),),
            )

        assert await service.reload() is False
        assert service.get_snapshot().revision == original_snapshot.revision
        assert service.get_reload_status().healthy
        assert await service.reload() is False
        old, published = store.list_config_source_journal(source_key=source_key)
        assert old == original
        assert published.layer_revision == original.layer_revision + 1
        assert published.source_generation == original.source_generation + 1
        assert (published.previous_digest, published.layer_digest) == (original.layer_digest, converted_digest)
        active = store.get_active_config_snapshot("workspace")
        assert active is not None and active.layer_revisions[source_key] == published.layer_revision
        assert active.active_revision == original_active.active_revision


@pytest.mark.asyncio
async def test_reachable_user_source_deletion_rejects_candidate_and_keeps_active(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config_path = _write_workspace_config(tmp_path, _base_config())
    workspace_root = tmp_path / "workspace"
    _initialize_workspace_config(workspace_root)
    store = WorkspaceStateStore(workspace_root=workspace_root)
    try:
        service = ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=config_path,
            workspace_root=workspace_root,
            workspace_state_store=store,
        )
        service.validate_workspace_config()
        original_revision = service.get_revision()
        source_before = store.get_source_layer("workspace_mutable_override")
        assert source_before is not None
        config_path.unlink()

        with pytest.raises(FileNotFoundError, match="声明的配置来源不存在"):
            await service.reload()
        source = store.get_source_layer("workspace_mutable_override")
        assert source == source_before
        assert service.get_revision() == original_revision
        assert store.get_active_config_snapshot("workspace") is not None
        assert not list(tmp_path.rglob("*.deleted.bak"))
    finally:
        store.close()


@pytest.mark.asyncio
async def test_jsonc_rename_to_temp_rejects_candidate_then_restores_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    user_path = _write_workspace_config(tmp_path, _base_config())
    workspace_root = tmp_path / "workspace"
    workspace_path = _initialize_workspace_config(workspace_root)
    workspace_path.write_text(json.dumps({
        "config_version": WORKSPACE_CONFIG_VERSION, "extends": "user:workspace_local",
        "settings": {"workspace": {"agents": {"default": {
            "instructions": {"system_prompt": "before"},
        }}}},
    }), encoding="utf-8")
    store = WorkspaceStateStore(workspace_root=workspace_root)
    try:
        service = ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=user_path,
            workspace_root=workspace_root,
            workspace_state_store=store,
        )
        original_revision = service.get_revision()
        assert service.get_agent_runtime_config("default")["system_prompt"] == "before"
        temporary_path = workspace_path.with_name("workspace.jsonc.tmp")
        workspace_path.rename(temporary_path)

        with pytest.raises(FileNotFoundError, match="声明的配置来源不存在"):
            await service.reload()
        assert service.get_revision() == original_revision
        active_source = store.get_source_layer("workspace_root_mutable_override")
        assert active_source is not None and active_source.presence == "present"
        assert not list(tmp_path.rglob("*.deleted.bak"))

        temporary_path.write_text(json.dumps({
            "config_version": WORKSPACE_CONFIG_VERSION, "extends": "user:workspace_local",
            "settings": {"workspace": {"agents": {"default": {
                "instructions": {"system_prompt": "after"},
            }}}},
        }), encoding="utf-8")
        temporary_path.rename(workspace_path)
        assert await service.reload() is True
        restored = store.get_source_layer("workspace_root_mutable_override")
        assert restored is not None
        assert restored.presence == "present"
        assert service.get_agent_runtime_config("default")["system_prompt"] == "after"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_source_change_during_apply_without_side_effect_fails_before_promotion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config_path = _write_workspace_config(tmp_path, _base_config())
    workspace_root = tmp_path / "workspace"
    _initialize_workspace_config(workspace_root)
    store = WorkspaceStateStore(workspace_root=workspace_root)
    try:
        service = ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=config_path,
            workspace_root=workspace_root,
            workspace_state_store=store,
        )
        service.validate_workspace_config()
        active_before = store.get_active_config_snapshot("workspace")
        assert active_before is not None
        candidate_config = _base_config()
        candidate_config["settings"]["workspace"]["ui"] = {"default_orchestration": "multi_agent"}
        config_path.write_text(json.dumps(candidate_config), encoding="utf-8")

        original_persist = service._persist_active_snapshot

        def mutate_source_before_promotion(
            snapshot: object,
            **kwargs: object,
        ) -> None:
            source = store.get_source_layer("workspace_mutable_override")
            assert source is not None
            store.sync_config_source(
                config_key="workspace_mutable_override",
                uri=None,
                config_version=1,
                presence="present",
                payload={"ui": {"default_orchestration": "single_agent"}},
                layer_digest="concurrent-source-digest-no-side-effect",
                expected_layer_revision=source.layer_revision,
                expected_layer_digest=source.layer_digest,
            )
            original_persist(snapshot, **kwargs)

        monkeypatch.setattr(
            service,
            "_persist_active_snapshot",
            mutate_source_before_promotion,
        )
        with pytest.raises(ConfigConflictError, match="source .*CAS"):
            await service.reload()

        active_after = store.get_active_config_snapshot("workspace")
        assert active_after is not None
        assert active_after.active_revision == active_before.active_revision
        pending = store.get_pending_config_candidate(config_domain="workspace")
        assert pending is not None
        assert pending.state == "conflict"
        journal = store.get_config_apply_journal(apply_id=pending.last_apply_id or "")
        assert journal is not None
        assert journal.state == "failed"
        assert journal.side_effects == ()
        events = store.list_config_events(config_domain="workspace")
        assert events[-1].result == "conflict"
        assert events[-1].applied_paths == ()
    finally:
        store.close()


def test_config_active_snapshot_is_persisted_redacted_and_restored(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config_path = _write_workspace_config(tmp_path, _base_config())
    workspace_root = tmp_path / "workspace"
    _initialize_workspace_config(workspace_root)
    store = WorkspaceStateStore(workspace_root=workspace_root)
    try:
        service = ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=config_path,
            workspace_root=workspace_root,
            workspace_state_store=store,
        )
        service.validate_workspace_config()
        snapshot = store.get_active_config_snapshot("workspace")
        assert snapshot is not None
        assert any(binding["secret_ref"] == "env:TEST_API_KEY" for binding in snapshot.secret_bindings.values())
        assert "test-key" not in json.dumps(snapshot.payload)
        assert snapshot.effective_digest == service.get_snapshot().revision
        assert snapshot.active_revision == 1
    finally:
        store.close()


@pytest.mark.asyncio
async def test_restart_required_reload_persists_pending_candidate_without_changing_active(
    tmp_path: Path,
) -> None:
    config = _base_config()
    config_path = _write_workspace_config(tmp_path, config)
    workspace_root = tmp_path / "workspace"
    _initialize_workspace_config(workspace_root)
    store = WorkspaceStateStore(workspace_root=workspace_root)
    try:
        service = ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=config_path,
            workspace_root=workspace_root,
            workspace_state_store=store,
        )
        service.validate_workspace_config()
        active_before = store.get_active_config_snapshot("workspace")
        assert active_before is not None
        config["settings"]["workspace"]["mcp"]["supervision"]["sealed_call_timeout_seconds"] = 2000
        config_path.write_text(json.dumps(config), encoding="utf-8")

        async def require_restart(*_args) -> NoReturn:
            raise ConfigRestartRequiredError(
                "需要重启工作区后端",
                changed_sections=("mcp",),
            )

        with pytest.raises(ConfigRestartRequiredError):
            await service.reload(candidate_applier=require_restart)

        active_after = store.get_active_config_snapshot("workspace")
        assert active_after is not None
        assert active_after.active_revision == active_before.active_revision
        pending = store.get_pending_config_candidate(
            config_domain="workspace",
        )
        assert pending is not None
        assert pending.state == "pending_restart"
        assert pending.payload["mcp"]["supervision"]["sealed_call_timeout_seconds"] == 2000
        with closing(store.connection()) as connection:
            persisted = dict(connection.execute("SELECT * FROM config_pending_candidate").fetchone())
        assert "persistence_location" not in persisted
        assert str(store.path) not in json.dumps(persisted)
        events = store.list_config_events(config_domain="workspace")
        assert len(events) == 1
        assert events[0].result == "restart_required"
        assert events[0].activation_scope == "restart_workspace"
        assert events[0].applied_paths == ()
        assert events[0].deferred_paths == events[0].changed_paths
    finally:
        store.close()


@pytest.mark.asyncio
async def test_workspace_pending_restart_resolves_with_matching_proof(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config = _base_config()
    config_path = _write_workspace_config(tmp_path, config)
    workspace_root = tmp_path / "workspace"
    _initialize_workspace_config(workspace_root)
    store = WorkspaceStateStore(workspace_root=workspace_root)
    try:
        service = ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=config_path,
            workspace_root=workspace_root,
            workspace_state_store=store,
        )
        service.validate_workspace_config()
        config["settings"]["workspace"]["mcp"]["supervision"]["sealed_call_timeout_seconds"] = 2000
        config_path.write_text(json.dumps(config), encoding="utf-8")

        async def require_restart(*_args) -> NoReturn:
            raise ConfigRestartRequiredError(
                "需要重启工作区后端",
                changed_sections=("mcp",),
            )

        with pytest.raises(ConfigRestartRequiredError):
            await service.reload(candidate_applier=require_restart)
        pending = store.get_pending_config_candidate(config_domain="workspace")
        assert pending is not None
        assert pending.candidate_ref is not None
        proof = service._pending_restart.build_pending_restart_health_proof(pending)
        original_proof = ConfigPendingHealthProofRequest.model_validate(proof)
        assert not service.managed_restart_committed(candidate_ref=pending.candidate_ref, proof=original_proof)
        claims_during_cleanup = []

        def observe_claim_during_cleanup(_released: object) -> None:
            def can_read_active() -> bool:
                if not service.publication_lock.acquire(timeout=1):
                    return False
                service.publication_lock.release()
                return True

            with ThreadPoolExecutor(max_workers=1) as pool:
                assert pool.submit(can_read_active).result()
            claims_during_cleanup.append(
                store.get_config_apply_claim(config_domain="workspace")
            )

        service._remove_released_plugin_private_inputs = observe_claim_during_cleanup

        service.resolve_pending_restart(
            candidate_ref=pending.candidate_ref,
            health_proof=proof,
        )

        assert len(claims_during_cleanup) == 1
        assert service.managed_restart_committed(candidate_ref=pending.candidate_ref, proof=original_proof)
        assert not service.managed_restart_committed(
            candidate_ref=pending.candidate_ref,
            proof=original_proof.model_copy(update={"generation_id": "other-generation"}),
        )
        assert claims_during_cleanup[0] is not None
        assert store.get_config_apply_claim(config_domain="workspace") is None
        active = store.get_active_config_snapshot("workspace")
        resolved = store.get_pending_config_candidate(config_domain="workspace")
        assert active is not None
        assert resolved is not None
        assert active.effective_digest == resolved.effective_digest
        assert resolved.state == "active"
        assert [event.result for event in store.list_config_events(
            config_domain="workspace"
        )] == ["restart_required", "applied"]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_workspace_recovery_pending_requires_matching_proof_before_resolve(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config = _base_config()
    config_path = _write_workspace_config(tmp_path, config)
    workspace_root = tmp_path / "workspace"
    _initialize_workspace_config(workspace_root)
    store = WorkspaceStateStore(workspace_root=workspace_root)
    try:
        service = ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=config_path,
            workspace_root=workspace_root,
            workspace_state_store=store,
        )
        service.validate_workspace_config()
        config["settings"]["workspace"]["mcp"]["supervision"]["sealed_call_timeout_seconds"] = 2000
        config_path.write_text(json.dumps(config), encoding="utf-8")

        async def require_restart(*_args) -> NoReturn:
            raise ConfigRestartRequiredError(
                "需要重启工作区后端",
                changed_sections=("mcp",),
            )

        with pytest.raises(ConfigRestartRequiredError):
            await service.reload(candidate_applier=require_restart)
        pending = store.get_pending_config_candidate(config_domain="workspace")
        assert pending is not None
        assert pending.candidate_ref is not None
        service.record_pending_restart_failure(
            candidate_ref=pending.candidate_ref,
            error="新 generation 启动失败",
            old_runtime_recovered=False,
        )
        failed = store.get_pending_config_candidate(config_domain="workspace")
        assert failed is not None
        assert failed.state == "recovery_required"

        proof = service._pending_restart.build_pending_restart_health_proof(failed)
        wrong_proof = {**proof, "candidate_digest": "wrong"}
        with pytest.raises(ConfigConflictError, match="health proof"):
            service.resolve_pending_restart(
                candidate_ref=pending.candidate_ref,
                health_proof=wrong_proof,
            )
        assert store.get_pending_config_candidate(
            config_domain="workspace"
        ).state == "recovery_required"

        service.resolve_pending_restart(
            candidate_ref=pending.candidate_ref,
            health_proof=proof,
        )
        active = store.get_active_config_snapshot("workspace")
        resolved = store.get_pending_config_candidate(config_domain="workspace")
        assert active is not None
        assert resolved is not None
        assert active.effective_digest == resolved.effective_digest
        assert resolved.state == "active"
        assert [event.result for event in store.list_config_events(
            config_domain="workspace"
        )] == ["restart_required", "recovery_required", "applied"]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_workspace_pending_discard_requires_active_and_source_baseline(
    tmp_path: Path,
) -> None:
    config = _base_config()
    config_path = _write_workspace_config(tmp_path, config)
    workspace_root = tmp_path / "workspace"
    _initialize_workspace_config(workspace_root)
    store = WorkspaceStateStore(workspace_root=workspace_root)
    try:
        service = ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=config_path,
            workspace_root=workspace_root,
            workspace_state_store=store,
        )
        service.validate_workspace_config()
        config["settings"]["workspace"]["mcp"]["supervision"]["sealed_call_timeout_seconds"] = 2000
        config_path.write_text(json.dumps(config), encoding="utf-8")

        async def require_restart(*_args) -> NoReturn:
            raise ConfigRestartRequiredError(
                "需要重启工作区后端",
                changed_sections=("mcp",),
            )

        with pytest.raises(ConfigRestartRequiredError):
            await service.reload(candidate_applier=require_restart)
        pending = store.get_pending_config_candidate(config_domain="workspace")
        active = store.get_active_config_snapshot("workspace")
        assert pending is not None
        assert active is not None
        assert pending.candidate_ref is not None
        retired_proof = service._pending_restart.build_pending_restart_health_proof(pending)

        with pytest.raises(ConfigConflictError, match="安全 active"):
            service.discard_pending_restart(
                candidate_ref=pending.candidate_ref,
                expected_active_revision=active.active_revision,
                expected_active_digest="stale",
            )
        assert store.get_pending_config_candidate(
            config_domain="workspace"
        ).state == "pending_restart"

        status = service.discard_pending_restart(
            candidate_ref=pending.candidate_ref,
            expected_active_revision=active.active_revision,
            expected_active_digest=active.effective_digest,
        )
        assert status.state == "discarded"
        assert status.reason is None
        discarded = store.get_pending_config_candidate(config_domain="workspace")
        assert discarded is not None
        assert discarded.state == "discarded"
        assert store.list_config_events(config_domain="workspace")[-1].result == (
            "discarded"
        )
        service.discard_pending_restart(
            candidate_ref=pending.candidate_ref,
            expected_active_revision=active.active_revision,
            expected_active_digest=active.effective_digest,
        )
        assert len(store.list_config_events(config_domain="workspace")) == 2

        config["settings"]["workspace"]["mcp"]["supervision"]["sealed_call_timeout_seconds"] = 2100
        config_path.write_text(json.dumps(config), encoding="utf-8")
        with pytest.raises(ConfigRestartRequiredError):
            await service.reload(candidate_applier=require_restart)
        replacement = store.get_pending_config_candidate(config_domain="workspace")
        assert replacement is not None and replacement.candidate_ref != pending.candidate_ref
        with pytest.raises(ConfigConflictError, match="当前不允许启动|只允许 pending_restart"):
            service.resolve_pending_restart(candidate_ref=pending.candidate_ref, health_proof=retired_proof)
        assert store.get_pending_config_candidate(config_domain="workspace") == replacement
        assert store.get_active_config_snapshot("workspace") == active
    finally:
        store.close()


@pytest.mark.asyncio
async def test_workspace_pending_candidate_loader_requires_exact_startup_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config = _base_config()
    config_path = _write_workspace_config(tmp_path, config)
    workspace_root = tmp_path / "workspace"
    _initialize_workspace_config(workspace_root)
    store = WorkspaceStateStore(workspace_root=workspace_root)
    try:
        service = ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=config_path,
            workspace_root=workspace_root,
            workspace_state_store=store,
        )
        service.validate_workspace_config()
        config["settings"]["workspace"]["mcp"]["supervision"]["sealed_call_timeout_seconds"] = 2000
        config_path.write_text(json.dumps(config), encoding="utf-8")

        async def require_restart(*_args) -> NoReturn:
            raise ConfigRestartRequiredError(
                "需要重启工作区后端",
                changed_sections=("mcp",),
            )

        with pytest.raises(ConfigRestartRequiredError):
            await service.reload(candidate_applier=require_restart)

        pending = store.get_pending_config_candidate(config_domain="workspace")
        assert pending is not None
        assert pending.candidate_ref is not None
        assert pending.target_generation is not None
        assert pending.fencing_token is not None
        candidate_ref = pending.candidate_ref
        generation = pending.target_generation
        fencing_token = pending.fencing_token
    finally:
        store.close()

    startup_mount = MountedWorkspace(
        load_or_create_workspace_id(workspace_root), workspace_root.resolve(),
        config_candidate_ref=candidate_ref, config_generation=generation,
        config_fencing_token=fencing_token,
    )
    restored_store = WorkspaceStateStore(workspace_root=workspace_root)
    try:
        restored = ConfigService(
            config_dir=Path.cwd() / "configs",
            config_path=config_path,
            workspace_root=workspace_root,
            workspace_state_store=restored_store,
            startup_mount=startup_mount,
        )
        assert restored.get_snapshot().to_dict()["mcp"]["supervision"]["sealed_call_timeout_seconds"] == 2000
        proof = restored.get_loaded_config_proof()
        assert proof["loaded_source"] == "pending"
        assert proof["candidate_id"] == pending.candidate_id
        assert proof["effective_digest"] == pending.effective_digest
        assert proof["generation_id"] == generation
        assert proof["fencing_token_digest"]
        assert "test-key" not in json.dumps(proof)
    finally:
        restored_store.close()


def test_workspace_pending_candidate_loader_rejects_wrong_generation_or_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _base_config()
    config_path = _write_workspace_config(tmp_path, config)
    workspace_root = tmp_path / "workspace"
    _initialize_workspace_config(workspace_root)
    store = WorkspaceStateStore(workspace_root=workspace_root)
    try:
        candidate_ref = "candidate-ref"
        store.create_pending_config_candidate(
            config_domain="workspace",
            candidate_id="candidate-1",
            idempotency_key="reload-1",
            payload={"config_version": WORKSPACE_CONFIG_VERSION},
            source_baseline={},
            candidate_digest="digest",
            effective_digest="digest",
            target_generation="generation-1",
            fencing_token="fence-1",
            state="candidate_validated",
        )
        store.update_pending_config_candidate_state(
            config_domain="workspace",
            candidate_id="candidate-1",
            expected_state="candidate_validated",
            state="pending_restart",
            candidate_ref=candidate_ref,
        )
    finally:
        store.close()

    startup_mount = MountedWorkspace(
        load_or_create_workspace_id(workspace_root), workspace_root.resolve(),
        config_candidate_ref=candidate_ref, config_generation="generation-2",
        config_fencing_token="fence-1",
    )
    restored_store = WorkspaceStateStore(workspace_root=workspace_root)
    try:
        with pytest.raises(ConfigConflictError, match="target generation"):
            ConfigService(
                config_dir=Path.cwd() / "configs",
                config_path=config_path,
                workspace_root=workspace_root,
                workspace_state_store=restored_store,
                startup_mount=startup_mount,
            ).get_snapshot()
    finally:
        restored_store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "prepare", "cancel", "promotion"])
async def test_candidate_runtime_prepares_under_claim_and_activates_only_at_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str | None,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config = _base_config()
    path = _write_workspace_config(tmp_path, config)
    workspace = tmp_path / "workspace"
    _initialize_workspace_config(workspace)
    store = WorkspaceStateStore(workspace_root=workspace)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=path,
                            workspace_root=workspace, workspace_state_store=store)
    scopes: list[LifetimeScope] = []
    activated: list[str] = []
    closed: list[str] = []
    service.validate_workspace_config()
    previous = service.get_revision()
    config["settings"]["workspace"]["agents"]["default"]["instructions"]["system_prompt"] = "prepared-runtime"
    path.write_text(json.dumps(config), encoding="utf-8")

    async def prepare(_previous, candidate, scope: LifetimeScope, _record_side_effect) -> ConfigPublication:
        pending = store.get_pending_config_candidate(config_domain="workspace")
        assert pending is not None and pending.state == "applying"
        journal = store.get_config_apply_journal(apply_id=pending.last_apply_id or "")
        assert journal is not None and journal.state == "applying"
        assert store.get_config_apply_claim(config_domain="workspace") is not None
        assert service.get_active_snapshot().revision == previous
        assert service.get_revision() == candidate.revision and not activated
        scopes.append(scope)
        scope.register(lambda: closed.append(candidate.revision), label="prepared-runtime")
        if failure == "prepare":
            raise RuntimeError("候选准备失败")
        if failure == "cancel":
            raise asyncio.CancelledError("候选准备取消")

        def activate() -> None:
            persisted = store.get_active_config_snapshot("workspace")
            assert persisted is not None and persisted.effective_digest == candidate.revision
            assert service.get_active_snapshot().revision == candidate.revision
            assert service._shadow_lifecycle.active.scope is scope
            activated.append(candidate.revision)

        return activate

    def reject_promotion(*_args, **_kwargs) -> NoReturn:
        raise ConfigConflictError("候选提交CAS冲突")

    if failure == "promotion":
        monkeypatch.setattr(service, "_persist_active_snapshot", reject_promotion)
    try:
        if failure is None:
            assert await service.reload(candidate_applier=prepare)
            assert activated == [service.get_revision()] and not closed
            assert scopes[0].state == "open"
        else:
            expected = {"prepare": RuntimeError, "cancel": asyncio.CancelledError,
                        "promotion": ConfigConflictError}[failure]
            with pytest.raises(expected):
                await service.reload(candidate_applier=prepare)
            assert service.get_revision() == previous and not activated
            assert len(closed) == 1 and scopes[0].state == "closed"
        assert store.get_config_apply_claim(config_domain="workspace") is None
        pending = store.get_pending_config_candidate(config_domain="workspace")
        assert pending is not None
        assert pending.state == ({None: "active", "prepare": "rejected", "cancel": "rejected",
                                  "promotion": "recovery_required"}[failure])
    finally:
        await service.close()
        store.close()
    assert len(closed) == 1


@pytest.mark.asyncio
async def test_expired_apply_claim_prevents_recording_destructive_intent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config = _base_config()
    path = _write_workspace_config(tmp_path, config)
    workspace = tmp_path / "workspace"
    _initialize_workspace_config(workspace)
    store = WorkspaceStateStore(workspace_root=workspace)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=path,
                            workspace_root=workspace, workspace_state_store=store)
    service.validate_workspace_config()
    previous = service.get_revision()
    config["settings"]["workspace"]["agents"]["default"]["instructions"]["system_prompt"] = "expired-claim"
    path.write_text(json.dumps(config), encoding="utf-8")
    effects: list[str] = []

    async def prepare(_previous, _candidate, _scope, record_side_effect) -> ConfigPublication:
        claim = store.get_config_apply_claim(config_domain="workspace")
        assert claim is not None
        store.renew_config_apply_claim(
            config_domain="workspace", apply_id=claim.apply_id,
            fencing_token=claim.fencing_token, lease_seconds=0.01,
        )
        await asyncio.sleep(0.03)
        record_side_effect({"resource": "mcp_connection", "action": "stop"})
        effects.append("stopped")
        return lambda: None

    try:
        with pytest.raises(ConfigConflictError, match="apply claim 已失效"):
            await service.reload(candidate_applier=prepare)
        assert not effects
        assert service.get_revision() == previous
        pending = store.get_pending_config_candidate(config_domain="workspace")
        assert pending is not None and pending.state == "conflict"
        journal = store.get_config_apply_journal(apply_id=pending.last_apply_id or "")
        assert journal is not None and journal.state == "failed" and not journal.side_effects
        assert store.get_config_apply_claim(config_domain="workspace") is None
    finally:
        await service.close()
        store.close()


@pytest.mark.asyncio
async def test_reader_cannot_observe_sqlite_promotion_before_runtime_activation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    config = _base_config()
    path = _write_workspace_config(tmp_path, config)
    workspace = tmp_path / "workspace"
    _initialize_workspace_config(workspace)
    store = WorkspaceStateStore(workspace_root=workspace)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=path,
                            workspace_root=workspace, workspace_state_store=store)
    service.validate_workspace_config()
    runtime_revision = service.get_revision()
    readers = []
    attempted, observed = Event(), Event()
    original_persist = service._persist_active_snapshot

    def read_runtime() -> tuple[str, str]:
        attempted.set()
        revision = service.get_revision()
        with service.publication_lock:
            current_runtime = runtime_revision
        observed.set()
        return revision, current_runtime

    with ThreadPoolExecutor(max_workers=1) as pool:
        def persist_and_probe(*args, **kwargs):
            receipt = original_persist(*args, **kwargs)
            readers.append(pool.submit(read_runtime))
            assert attempted.wait(1)
            assert not observed.wait(0.05), "配置读取越过了尚未完成的共同发布屏障"
            return receipt

        async def prepare(_previous, candidate, _scope, _record_side_effect) -> ConfigPublication:
            def activate() -> None:
                nonlocal runtime_revision
                runtime_revision = candidate.revision
            return activate

        monkeypatch.setattr(service, "_persist_active_snapshot", persist_and_probe)
        config["settings"]["workspace"]["agents"]["default"]["instructions"]["system_prompt"] = "publication-barrier"
        path.write_text(json.dumps(config), encoding="utf-8")
        try:
            assert await service.reload(candidate_applier=prepare)
            assert readers[0].result(timeout=2) == (service.get_revision(), service.get_revision())
        finally:
            await service.close()
            store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_parameters", [True, False])
async def test_workspace_bound_parameters_are_checked_before_source_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_parameters: bool,
) -> None:
    config_path = _write_workspace_config(tmp_path, _base_config())
    root = tmp_path / "workspace"
    workspace_id = load_or_create_workspace_id(root)
    _initialize_workspace_config(root)
    with WorkspaceStateStore(workspace_root=root) as store:
        service = ConfigService(config_dir=Path.cwd() / "configs", config_path=config_path,
            workspace_root=root, workspace_state_store=store)
        source = get_workspace_config_path(root)
        binding = {"package_id": "proof", "plugin_id": "probe", "package_version": "1.0.0", "enabled": False}
        settings = {"plugins": {"runtime": {"entries": [binding]},
            "configuration": {"values": {"proof": {"probe": {"label": "before"}}}}}}
        payload = {"config_version": WORKSPACE_CONFIG_VERSION, "extends": "user:workspace_local",
            "settings": {"workspace": settings}}
        if not with_parameters:
            del settings["plugins"]["configuration"]
        source.write_text(json.dumps(payload))
        service.validate_workspace_config()
        document = service.get_source_document(source_key="workspace_root_mutable_override", gateway_id="gateway-proof")
        # 值不变也须按新版本校验，不能先把来源写完再拒绝候选。
        binding["package_version"] = "2.0.0"
        async def reject_new_schema(**kwargs) -> None:
            assert kwargs["candidate"].to_dict()["plugins"]["runtime"]["entries"][0]["package_version"] == "2.0.0"
            raise ConfigConflictError("新版本 schema 拒绝参数")
        monkeypatch.setattr(service, "_validate_gateway_workspace_plugin_bindings", reject_new_schema)
        request = ConfigSourceEditRequest(gateway_id="gateway-proof", workspace_id=workspace_id,
            source_key=document.source_key, jsonc=json.dumps(payload), base_file_digest=document.file_digest,
            base_layer_revision=document.layer_revision, base_layer_digest=document.layer_digest,
            expected_active_revision=document.active_revision, expected_active_digest=document.active_digest,
            idempotency_key="parameters-new-version-schema")
        original = source.read_bytes()
        with pytest.raises(ConfigConflictError, match="新版本 schema"):
            await service.save_source_edit(source_key=document.source_key, gateway_id="gateway-proof",
                request=request)
        assert source.read_bytes() == original
        assert service.get_revision() == document.active_digest


@pytest.mark.asyncio
async def test_credential_batch_includes_only_selected_api_and_proxy_references(tmp_path, monkeypatch, config_gateway):
    from app.schemas.gateway.secrets import ResolvedSecret
    from app.services.infrastructure.gateway_secrets.client import GatewaySecretsClient

    key_id, proxy_id = "sec_" + "1" * 32, "sec_" + "2" * 32
    config = _base_config()
    profile = config["profiles"]["primary"]["settings"]
    profile["model_options"]["api_key"] = "secret:" + key_id
    profile["network"] = {"proxy": {
        "mode": "explicit", "url": "http://proxy.example:3128", "auth": {"username": "user", "password": "secret:" + proxy_id},
    }}
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=_write_workspace_config(tmp_path, config))
    config_gateway(service, lambda _: pytest.fail("解析装具不得访问网络"))
    selected = service.get_llm_model(PRIMARY_MODEL)
    batches = []

    async def resolve(_client, references):
        batches.append([reference.id for reference in references])
        assert [ref.binding.purpose for ref in references] == ["model", "proxy"]
        assert [ref.binding.target for ref in references] == [selected["endpoint"], "http://proxy.example:3128"]
        return {reference.id: ResolvedSecret(revision=1, value="value") for reference in references}

    monkeypatch.setattr(GatewaySecretsClient, "resolve", resolve)
    result = await service.prepare_llm_credentials([selected, selected])
    assert list(result) == [key_id, proxy_id] and batches == [[key_id, proxy_id]]


@pytest.mark.asyncio
async def test_frozen_model_plan_keeps_options_across_new_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_API_KEY", "before-rotation")
    original = ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=_write_workspace_config(tmp_path / "original", _base_config()),
    )
    plan = original.freeze_model_plan("default", "default")
    frozen, = plan["models"]
    assert frozen["api_key"] == "env:TEST_API_KEY"
    assert "before-rotation" not in json.dumps(plan)
    assert isinstance(frozen["proxy_environment"], dict)
    changed = _base_config()
    provider = changed["settings"]["workspace"]["llm"]["providers"]["primary"]
    provider["models"]["default"]["model"] = "new-model"
    changed["profiles"]["primary"]["settings"]["model_options"]["endpoint"] = (
        "https://changed.example/v1"
    )
    current = ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=_write_workspace_config(tmp_path / "current", changed),
    )
    monkeypatch.setenv("TEST_API_KEY", "after-rotation")
    assert current.get_llm_model(PRIMARY_MODEL)["model"] == "new-model"
    runtime, credentials = await current.prepare_frozen_model_plan_binding(json.loads(json.dumps(plan)))
    with current.use_llm_credentials(credentials):
        prepared = current.expand_llm_model(runtime["models"][0])
    assert prepared["model"] == "model-a"
    assert prepared["endpoint"] == "https://example.com/v1"
    assert prepared["api_key"] == "after-rotation"
    assert frozen["api_key"] == "env:TEST_API_KEY"


@pytest.fixture
def assisted_settings_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest):
    from app.services.infrastructure.config.source_owner import WorkspaceSourceOwner

    monkeypatch.setenv("TEST_API_KEY", "do-not-expose-this-key")
    config = _base_config()
    workspace = config["settings"]["workspace"]
    workspace["agents"]["default"]["derived_tasks"] = {"session_naming": {
        "suggestion": {"enabled": True}, "automatic": {"enabled": False, "model_plan_id": "default"},
    }}
    workspace["llm"]["model_plans"]["other"] = dict(workspace["llm"]["model_plans"]["default"])
    path = _write_workspace_config(tmp_path, config)
    root = tmp_path / "workspace"
    source = _initialize_workspace_config(root)
    workspace_id = load_or_create_workspace_id(root)
    if hasattr(request, "param"):
        source.write_text(json.dumps({"config_version": WORKSPACE_CONFIG_VERSION, "extends": "user:workspace_local",
                                      "settings": {"workspace": {"plugins": request.param}}}))
    source.write_text("// 保留注释\n" + source.read_text())
    with WorkspaceStateStore(workspace_root=root) as store:
        service = ConfigService(config_dir=Path.cwd() / "configs", config_path=path,
                                workspace_root=root, workspace_state_store=store,
                                source_owner=WorkspaceSourceOwner(path=tmp_path / "workspace-source.sqlite"),
                                source_owner_workspace_id=workspace_id)
        service.validate_workspace_config()
        yield service, source


@pytest.mark.asyncio
async def test_source_edit_reads_allow_loop_progress_and_reject_stale_preview(
    assisted_settings_workspace, monkeypatch: pytest.MonkeyPatch, perf_loop,
) -> None:
    service, source = assisted_settings_workspace
    target = {"source_key": "workspace_root_mutable_override", "gateway_id": "gateway-test"}
    document = service.get_source_document(**target)
    payload = parse_source_text(document.jsonc)
    payload["settings"].setdefault("workspace", {})["ui"] = {"auto_summarize": False}
    request = ConfigSourceEditRequest(
        **target, workspace_id=document.workspace_id, jsonc=json.dumps(payload),
        base_file_digest=document.file_digest, base_layer_revision=document.layer_revision,
        base_layer_digest=document.layer_digest, expected_active_revision=document.active_revision,
        expected_active_digest=document.active_digest, idempotency_key="source-read-progress",
    )
    loop = asyncio.get_running_loop()
    read = service._read_saved_source_view
    reads = []

    def observe_read(**kwargs):
        # 只有事件循环仍可响应，正在回读的线程才会得到放行。
        released = Event()
        loop.call_soon_threadsafe(released.set)
        assert released.wait(2), "读取配置来源阻塞了工作区事件循环"
        reads.append(source.read_bytes())
        return read(**kwargs)

    monkeypatch.setattr(service, "_read_saved_source_view", observe_read)
    original = source.read_bytes()
    preview = await service.preflight_source_edit(**target, request=request)
    assert preview.document.active_digest == document.active_digest
    assert preview.candidate_digest != document.active_digest
    saved = await service.save_source_edit(**target, request=request, expected_candidate_digest=preview.candidate_digest)
    replay = await service.save_source_edit(**target, request=request)
    assert saved.edit == replay.edit and saved.edit.state == "active"
    assert saved.active_digest == replay.active_digest == preview.candidate_digest
    assert reads == [original, source.read_bytes(), source.read_bytes()]
    assert [event.result for event in service.list_config_events()] == ["applied"]

    def concurrent_edit(**kwargs):
        source.write_text("// 外部编辑\n" + source.read_text())
        return observe_read(**kwargs)

    monkeypatch.setattr(service, "_read_saved_source_view", concurrent_edit)
    stale = request.model_copy(update={
        "base_file_digest": saved.file_digest, "base_layer_revision": saved.layer_revision,
        "base_layer_digest": saved.layer_digest, "expected_active_revision": saved.active_revision,
        "expected_active_digest": saved.active_digest, "idempotency_key": "late-preview",
    })
    with pytest.raises(ConfigConflictError, match="CAS"):
        await service.preflight_source_edit(**target, request=stale)
    assert source.read_text().startswith("// 外部编辑")
    assert [event.result for event in service.list_config_events()] == ["applied"]


@pytest.mark.asyncio
async def test_unavailable_bundled_skill_group_rejected_before_source_write(assisted_settings_workspace):
    service, source = assisted_settings_workspace
    document = service.get_source_document(source_key="workspace_root_mutable_override", gateway_id="gateway-test")
    original = source.read_bytes()
    payload = parse_source_text(document.jsonc)
    payload["settings"].setdefault("workspace", {})["resources"] = {
        "skill_sources": {"bundled_groups": ["not-a-bundled-skill"]},
    }
    request = ConfigSourceEditRequest(
        gateway_id=document.gateway_id, workspace_id=document.workspace_id, source_key=document.source_key,
        jsonc=json.dumps(payload), base_file_digest=document.file_digest,
        base_layer_revision=document.layer_revision, base_layer_digest=document.layer_digest,
        expected_active_revision=document.active_revision, expected_active_digest=document.active_digest,
        idempotency_key="missing-bundled-skill",
    )
    for operation in (service.preflight_source_edit, service.save_source_edit):
        with pytest.raises(ValueError, match="not-a-bundled-skill"):
            await operation(source_key=document.source_key, gateway_id=document.gateway_id, request=request)
        assert source.read_bytes() == original


def test_settings_read_reuses_only_unchanged_validated_files(assisted_settings_workspace, monkeypatch):
    from configs.inheritance import resolver

    service, source = assisted_settings_workspace
    parsed = []
    original = resolver.parse_stable_config_file

    def observe(file):
        parsed.append(file.path)
        return original(file)

    monkeypatch.setattr(resolver, "parse_stable_config_file", observe)

    def read():
        return service.get_source_document(source_key="workspace_root_mutable_override", gateway_id="gateway-test")

    previous = read()
    assert not parsed
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=service._config_path,
                            workspace_root=service._workspace_root, workspace_state_store=service._workspace_state_store)
    service.get_snapshot()
    assert read().effective == previous.effective
    assert parsed
    parsed.clear()
    unchanged = service._candidate_source_graph.resolve_scope()
    assert read().source_effective == previous.source_effective
    assert not parsed
    assert service._candidate_source_graph.resolve_scope() is unchanged
    payload = parse_source_text(previous.jsonc)
    payload["settings"]["workspace"] = {"agents": {"default": {"name": "尚未发布"}}}
    source.write_text(json.dumps(payload, ensure_ascii=False))
    changed = read()
    assert parsed == [source.resolve()]
    assert changed.effective == previous.effective
    assert changed.source_effective["agents"]["default"]["name"] == "尚未发布"
    assert changed.file_digest != previous.file_digest
    monkeypatch.setattr(
        "app.services.infrastructure.config_service.config_source_edit.redact_source_text",
        lambda *_args, **_kwargs: pytest.fail("设置查询不应组装配置编辑器正文"),
    )
    store = service._workspace_state_store
    monkeypatch.setattr(store, "get_source_layer", lambda *_args, **_kwargs: pytest.fail("只读查询不加载编辑层正文"))
    read_active = store.get_active_config_snapshot
    active_reads = []

    def observe_active(domain):
        active_reads.append(domain)
        return read_active(domain)

    monkeypatch.setattr(store, "get_active_config_snapshot", observe_active)
    values = service.get_source_document(source_key=changed.source_key, gateway_id=changed.gateway_id, values_only=True)
    assert active_reads == ["workspace"]
    fields = set(type(values).model_fields)
    assert not fields.intersection({"jsonc", "json_schema", "layers", "nodes", "source_baseline"})
    assert values.model_dump() == changed.model_dump(include=fields)
    assert parsed == [source.resolve()]
    # 脱敏后的可变文档归调用方，不能把修改传回发布态或下一次保存态查询。
    values.effective["agents"]["default"]["name"] = "仅读取方可见"
    values.source_effective["agents"]["default"]["name"] = "仅读取方可见"
    # 子文件保持原样，已保存的父级改动也必须使继承值和有效性检查同时失效。
    parent = service._config_path
    parent_doc = parse_source_text(parent.read_text())
    plan = parent_doc["settings"]["workspace"]["llm"]["model_plans"]["default"]
    plan["name"] = "父级变更"
    parent.write_text(json.dumps(parent_doc))
    inherited = service.get_source_document(source_key=changed.source_key, gateway_id=changed.gateway_id, values_only=True)
    assert inherited.source_effective["agents"]["default"]["name"] == "尚未发布"
    assert inherited.source_inherited["llm"]["model_plans"]["default"]["name"] == "父级变更"
    assert inherited.effective == previous.effective
    assert parsed == [source.resolve(), parent.resolve()]
    plan["name"] = 1
    parent.write_text(json.dumps(parent_doc))
    with pytest.raises(resolver.ConfigNodeValidationError):
        service.get_source_document(source_key=changed.source_key, gateway_id=changed.gateway_id, values_only=True)
    source.unlink()
    with pytest.raises(FileNotFoundError):
        read()


@pytest.mark.asyncio
async def test_derived_task_preview_inherits_without_pinning_or_accepting_stale_defaults(assisted_settings_workspace):
    from app.services.infrastructure.config.assisted_settings import (
        WORKSPACE_SOURCE,
        SettingsChange,
        apply_settings,
        preview_settings,
        query_settings,
    )

    service, source = assisted_settings_workspace
    service.set_workspace_default_model_plan("default", "other")
    doc = service.get_source_document(source_key=WORKSPACE_SOURCE, gateway_id="gateway-test")
    idle_fields = query_settings(doc, "default", domain="task", identity="idle")["items"][0]["fields"]
    assert set(idle_fields) == {"enabled", "model_plan_id", "quiet_after", "trigger"}
    tasks = ("session_naming/suggestion", "session_naming/automatic", "composer_predictions", "context_compaction/idle")
    change = SettingsChange(fields={f"/agents/default/derived_tasks/{path}/enabled": True for path in tasks})
    original = source.read_bytes()
    preview = await preview_settings(service, doc, "default", change, "inherit")
    # automatic 在父层指定了 default，其余三项才应跟随工作区覆盖。
    assert {item["task"]: item["model_plan_id"] for item in preview.details["outbound_impacts"]} == {
        "automatic": "default", "suggestion": "other", "composer_predictions": "other", "idle": "other",
    }
    service.set_workspace_default_model_plan("default", None)
    with pytest.raises(ConfigConflictError, match="工作区默认方案"):
        await apply_settings(service, doc, "default", preview, "inherit")
    assert source.read_bytes() == original
    change = SettingsChange(fields={**change.fields, "/agents/default/model_plan_id": "other"})
    preview = await preview_settings(service, doc, "default", change, "new-default")
    idle = next(item for item in preview.details["outbound_impacts"] if item.get("task") == "idle")
    assert idle["model_plan_id"] == "other"
    await apply_settings(service, doc, "default", preview, "new-default")
    saved = parse_source_text(source.read_text())["settings"]["workspace"]["agents"]["default"]["derived_tasks"]
    assert saved["context_compaction"]["idle"] == {"enabled": True}
    policy = service.get_agent_derived_tasks("default").idle_compaction
    assert policy.model.enabled and policy.model.model_plan_id is None
    assert service.freeze_model_plan("default", policy.model.model_plan_id)["model_plan_id"] == "other"


@pytest.mark.asyncio
async def test_assisted_settings_source_edit_and_restore(assisted_settings_workspace) -> None:
    from app.services.infrastructure.config.assisted_settings import (
        WORKSPACE_SOURCE,
        SettingsChange,
        apply_settings,
        preview_settings,
        query_settings,
    )

    service, source = assisted_settings_workspace

    def read():
        return service.get_source_document(source_key=WORKSPACE_SOURCE, gateway_id="gateway-test")

    original = source.read_bytes()
    doc = read()
    options = query_settings(doc, "default", domain="model_plan", query="默认测试方案")
    assert [item["id"] for item in options["items"]] == ["default", "other"]
    assert query_settings(doc, "default", domain="model_plan", limit=1)["next_offset"] == 1
    assert "do-not-expose" not in json.dumps(query_settings(doc, "default", domain="provider", identity="primary"))
    with pytest.raises(ValueError, match="稳定 ID"):
        query_settings(doc, "default", domain="model", identity="missing/default")
    change = SettingsChange(fields={"/agents/default/derived_tasks/session_naming/automatic/enabled": True, "/agents/default/derived_tasks/session_naming/automatic/model_plan_id": "default"})
    with pytest.raises(ValueError, match="不可写"):
        await preview_settings(service, doc.model_copy(update={"writable": False}), "default", change, "read-only")
    with pytest.raises(ValueError):
        await preview_settings(service, doc, "default", SettingsChange(fields={"/agents/default/derived_tasks/session_naming/automatic/model_plan_id": "missing"}), "invalid")
    preview = await preview_settings(service, doc, "default", change, "preview")
    assert "https://example.com/v1" in preview.details["outbound"]
    assert source.read_bytes() == original and "do-not-expose" not in repr(preview)
    # 设置工具在授予权限的快照中执行。提交回执与只读查询应同时反映新发布的值。
    pinned = service.get_active_snapshot()
    with service.use_snapshot(pinned):
        saved = await apply_settings(service, read(), "default", preview, "preview")
        values = service.get_source_document(source_key=WORKSPACE_SOURCE, gateway_id="gateway-test", values_only=True)
        assert service.get_snapshot() is pinned
        assert saved.active_digest == values.active_digest == service.get_active_snapshot().revision != pinned.revision
        for document in (saved, values):
            task = query_settings(document, "default", domain="task", identity="automatic")
            assert task["items"][0]["effective"]["enabled"] is True
    assert saved.edit.state == "active" and saved.edit.source_saved
    assert source.read_text().startswith("// 保留注释")
    naming = service.get_agent_derived_tasks("default").session_naming
    assert naming.automatic.enabled and naming.suggestion.enabled
    clear = SettingsChange(remove=["/agents/default/derived_tasks/session_naming/automatic/enabled"])
    preview = await preview_settings(service, read(), "default", clear, "clear")
    assert '/enabled": false' in preview.details["effective_diff"]
    enabled_path = "agents/default/derived_tasks/session_naming/automatic/enabled"
    assert preview.details["source_changes"]["before"][enabled_path] is True
    assert enabled_path not in preview.details["source_changes"]["after"]
    assert preview.details["effective_changes"]["before"][enabled_path] is True
    assert preview.details["effective_changes"]["after"][enabled_path] is False
    assert preview.details["source_changes"]["inherited_origins"][f"/{enabled_path}"]
    source.write_text("// 其他客户端\n" + source.read_text())
    with pytest.raises(ConfigConflictError):
        await apply_settings(service, read(), "default", preview, "clear")
    assert source.read_text().startswith("// 其他客户端")
    with pytest.raises(ConfigConflictError):
        await preview_settings(service, read(), "default", clear, "before-reload")
    await service.reload()
    preview = await preview_settings(service, read(), "default", clear, "retry")
    saved = await apply_settings(service, read(), "default", preview, "retry")
    naming = service.get_agent_derived_tasks("default").session_naming
    assert saved.edit.state == "active" and saved.edit.source_saved
    assert not naming.automatic.enabled and naming.automatic.model_plan_id == "default"
    assert naming.suggestion.enabled and "// 其他客户端" in source.read_text()


@pytest.fixture
def settings_call_context(assisted_settings_workspace):
    from unittest.mock import MagicMock

    from app.abstractions.tool_selection import ToolSelectionSnapshot
    from app.agents.tools.settings import SettingsSession
    from app.core.execution_admission_context import execution_admission_scope
    from app.core.execution_identity import (
        reset_current_gateway_id,
        set_current_gateway_id,
    )
    from app.core.session_thread_context import session_thread_owner_scope
    from app.domain.itemized.execution_admission import ExecutionAdmission
    from app.domain.itemized.mutation_intents import MutationIntentOwner

    service, source = assisted_settings_workspace
    context = MagicMock()
    context.selection.snapshot.return_value = ToolSelectionSnapshot("default", {}, {})
    context.settings_session = SettingsSession(service, "default", context.selection)
    owner = MutationIntentOwner("session", "thread")
    admission = ExecutionAdmission("session", "thread", "execution", "job", "id", "turn", "turn-id")
    token = set_current_gateway_id("gateway_" + "a" * 32)
    try:
        with session_thread_owner_scope(owner, langgraph_thread_id="thread"), execution_admission_scope(
            admission, langgraph_thread_id="thread",
        ):
            yield service, source, context, admission
    finally:
        reset_current_gateway_id(token)


@pytest.mark.asyncio
async def test_assisted_settings_shared_provider_proxy_round_trip(settings_call_context):
    from app.agents.tools import settings

    service, project, context, _ = settings_call_context
    search = settings.create_search_settings_tool(context)
    read = settings.create_read_settings_tool(context)
    preview = settings.create_preview_settings_tool(context)
    apply = settings.create_apply_settings_tool(context)
    original = project.read_bytes()
    target = {"gateway_id": "gateway_" + "a" * 32, "workspace_id": service.get_active_snapshot().graph.owner_id,
              "source_key": "workspace_local_mutable_override"}
    profile = _base_config()["profiles"]["primary"]
    profile["settings"]["model_options"]["api_key"] = ""
    profile["settings"]["network"] = {"proxy": {"mode": "explicit", "url": "http://localhost:3128"}}
    create = await preview.ainvoke({"target": target, "fields": {
        "/profiles/connection": profile,
        "/profiles/custom": {"extends": "context:provider/sample", "settings": {
            "network": {"proxy": {"mode": "direct"}}}},
        "/llm/providers/sample": {"name": "Codex", "config_ref": "#/profiles/connection", "models": {
            "first": {"model": "gpt-4o-mini", "config_ref": "context:provider/sample"},
            "second": {"model": "gpt-4o", "config_ref": "#/profiles/custom"}}},
    }})
    assert "preview_id" in create, create
    assert (await apply.ainvoke({"preview_id": create["preview_id"]}))["saved"]
    found = await search.ainvoke({"domain": "provider", "query": "codex"})
    action = found["items"][0]["next_action"]
    details = await read.ainvoke(action["arguments"])
    page = await read.ainvoke({**action["arguments"], "limit": 1})
    assert page["next_models_offset"] == 1
    rest = await read.ainvoke({**action["arguments"], "offset": page["next_models_offset"]})
    assert page["models"] + rest["models"] == details["models"] and rest["next_models_offset"] is None
    assert details["connection"]["endpoint"] == "https://example.com/v1"
    assert details["connection"]["network"]["proxy"]["url"] == "http://localhost:3128"
    assert details["model_count"] == 2
    first, second = details["models"]
    assert first["uses_provider_proxy"] and first["proxy"] == {"mode": "explicit", "url": "http://localhost:3128"}
    assert not second["uses_provider_proxy"] and second["proxy"] == {"mode": "direct"}
    assert "TEST_API_KEY" not in str(details)
    proxy = details["connection"]["proxy"]
    assert proxy["target"] == target
    assert proxy["workspace_usage"] == {"total": 3, "truncated": False, "items": {
        "/llm/providers/sample": "uses_proxy", "/llm/providers/sample/models/first": "uses_proxy",
        "/llm/providers/sample/models/second": "overridden",
    }}
    assert "auth" not in proxy["children"] and details["connection"]["shared"]
    assert proxy["variants"]["explicit"]["required"] == ["mode", "url"]
    query = {"domain": "field", "target": proxy["target"], "identity": proxy["path"]}
    field = (await read.ainvoke(query))["items"][0]
    assert field["edit"] == "children" and not field["writable"]
    assert field["effective"] == field["local"] and field["origins"][0]["source_key"] == target["source_key"]
    assert (await read.ainvoke({**query, "identity": proxy["path"] + "/auth/username"}))["reason"] == "invalid_setting"
    assert (await preview.ainvoke({"target": target, "fields": {proxy["path"]: {"mode": "direct"}}}))["reason"] == "invalid_setting"
    url = field["children"]["url"]
    invalid = await preview.ainvoke({"target": target, "fields": {url: "127.0.0.1:10809"}})
    assert invalid["reason"] == "invalid_setting" and "HTTP" in invalid["message"]
    address = "http://127.0.0.1:10809"
    change = await preview.ainvoke({"target": target, "fields": {url: address}})
    prefix = "llm/providers/sample"
    suffix = "/options/network/proxy/url"
    after = {prefix + suffix: address, prefix + "/models/first" + suffix: address}
    assert change["effective_changes"]["after"] == after
    assert set(change["effective_changes"]["before"].values()) == {"http://localhost:3128"}
    assert change["profile_impacts"]["/" + prefix + "/models/second" + suffix] == "overridden"
    saved = await apply.ainvoke({"preview_id": change["preview_id"]})
    assert saved["state"] == "active" and saved["effective"] == after
    assert saved["source_key"] == target["source_key"] and project.read_bytes() == original
    assert saved["fanout"]["coverage"] == "observed_only"
    assert saved["fanout"]["workspaces"] == [{"workspace_id": target["workspace_id"], "status": "applied", "result": "applied"}]
    replay = await apply.ainvoke({"preview_id": change["preview_id"]})
    assert replay["operation_id"] == saved["operation_id"] and replay["source_key"] == saved["source_key"]
    assert replay["state"] == "active" and replay["fanout"] == saved["fanout"]
    assert (await read.ainvoke(action["arguments"]))["reason"] == "source_baseline_conflict"
    updated = await read.ainvoke({**query, "identity": url, "revision": saved["read_revisions"]["field"]})
    assert updated["items"][0]["effective"] == address
    model = await read.ainvoke({"domain": "model", "identity": "sample/second"})
    assert model["connection"]["network"]["proxy"]["mode"] == "direct"
    assert model["connection"]["inherited_network"]["proxy"]["url"] == address
    children = model["connection"]["proxy"]["children"]
    switch = await preview.ainvoke({"target": target, "fields": {children["mode"]: "explicit", children["url"]: address}})
    assert switch["effective_changes"]["after"] == {
        prefix + "/models/second" + suffix: address, prefix + "/models/second/options/network/proxy/mode": "explicit"}
    assert (await apply.ainvoke({"preview_id": switch["preview_id"]}))["state"] == "active"
    first, second = (await read.ainvoke({"domain": "provider", "identity": "sample"}))["models"]
    assert first["proxy"] == second["proxy"]
    assert first["uses_provider_proxy"] and not second["uses_provider_proxy"]
    assert model["connection"]["test_action"]["arguments"]["model_action"]["model_id"] == "second"
    primary = await read.ainvoke({"domain": "provider", "identity": "primary"})
    assert primary["connection"]["network"]["proxy"]["mode"] == "environment"
    options = await read.ainvoke({"domain": "field", "identity": "/profiles/primary/settings/model_options",
                                 "target": primary["connection"]["proxy"]["target"]})
    assert options["items"][0]["effective"]["endpoint"] == "https://example.com/v1"
    assert all(secret not in str((options, primary)) for secret in ("TEST_API_KEY", "do-not-expose-this-key", "api_key"))
    wrong_layer = await read.ainvoke({"domain": "field", "identity": url})
    assert wrong_layer["items"][0]["used_by"] == [] and "effective" not in wrong_layer["items"][0]


@pytest.mark.asyncio
async def test_assisted_settings_rechecks_user_tool_selection(settings_call_context) -> None:
    from app.abstractions.tool_selection import ToolSelectionSnapshot
    from app.agents.tools.settings import (
        create_read_settings_tool,
        create_search_settings_tool,
    )

    _, _, context, _ = settings_call_context
    read = create_read_settings_tool(context)
    arguments = {"domain": "task", "identity": "automatic"}
    context.selection.snapshot.return_value = ToolSelectionSnapshot("default", {"read_settings": False}, {})
    tasks = await create_search_settings_tool(context).ainvoke({"domain": "task"})
    assert tasks["items"] and all("next_action" not in item and "effective" not in item for item in tasks["items"])
    with pytest.raises(ToolPolicyDenied):
        await read.ainvoke(arguments)
    context.selection.snapshot.return_value = ToolSelectionSnapshot("default", {"read_settings": True}, {})
    assert (await read.ainvoke(arguments))["items"][0]["id"] == "automatic"


@pytest.mark.asyncio
async def test_assisted_settings_read_ignores_draft_revision_for_regular_query(settings_call_context) -> None:
    from app.agents.tools.settings import create_read_settings_tool

    _, _, context, _ = settings_call_context
    result = await create_read_settings_tool(context).ainvoke({
        "domain": "task", "identity": "automatic", "draft_revision": 1,
    })
    assert result["items"][0]["id"] == "automatic"


def test_assisted_settings_skill_fields_resolve_in_current_schema() -> None:
    import re

    from app.services.infrastructure.config.assisted_settings import (
        SettingsChange,
        field_edits,
    )
    from app.services.infrastructure.config.setting_fields import (
        field_root,
        field_schema,
        parts,
    )
    from configs.runtime import read_jsonc_object

    schema = read_jsonc_object(Path.cwd() / "configs/workspace_schema.jsonc")
    for name in ("backyard-settings", "agent-management", "model-management"):
        text = (Path.cwd() / "resources/skills" / name / "SKILL.md").read_text(encoding="utf-8")
        for block in re.findall(r"```json\n(.*?)\n```", text, re.DOTALL):
            example = json.loads(block)
            args = example["arguments"]
            if example["tool_name"] == "preview_settings":
                assert field_edits(SettingsChange.model_validate(args), schema, "workspace")
            if args.get("domain") == "field":
                field_schema(field_root(schema, "workspace"), parts(args["identity"]))


@pytest.mark.asyncio
async def test_assisted_settings_preview_is_bound_and_consumed(settings_call_context, monkeypatch) -> None:
    from types import SimpleNamespace

    from app.agents.tools import settings
    from app.agents.tools.extension_invocation import (
        create_extension_catalog_resolver_from_tools,
        create_extension_tool_invoker_tool,
    )
    from app.core.execution_admission_context import execution_admission_scope
    from app.core.session_thread_context import session_thread_owner_scope
    from app.domain.itemized.mutation_intents import MutationIntentOwner

    service, source, context, admission = settings_call_context
    original = source.read_bytes()
    preview = settings.create_preview_settings_tool(context)
    apply = settings.create_apply_settings_tool(context)
    tools = [preview, apply, settings.create_read_settings_tool(context), settings.create_search_settings_tool(context)]
    disabled = set()
    envelope = create_extension_tool_invoker_tool(
        tools, is_tool_execution_enabled=lambda tool: tool.name not in disabled,
        catalog_binding_resolver=create_extension_catalog_resolver_from_tools(tools),
    )

    async def invoke(name: str, **arguments):
        return await envelope.ainvoke({"tool_name": name, "arguments": arguments})

    intent = {"fields": {"/agents/default/derived_tasks/session_naming/automatic/enabled": True, "/agents/default/derived_tasks/session_naming/automatic/model_plan_id": "default"}}
    result = await invoke("search_settings", query="自动命名")
    assert result["items"][0]["id"].endswith("/automatic"), result
    assert (await invoke("search_settings", query="automatic"))["items"][0]["id"].endswith("/automatic")
    tasks = await invoke("search_settings", domain="task", query="session_naming")
    automatic, suggestion = tasks["items"]
    assert [automatic["id"], suggestion["id"]] == ["automatic", "suggestion"]
    assert automatic["children"]["enabled"] in intent["fields"]
    assert suggestion["children"]["enabled"] == "/agents/default/derived_tasks/session_naming/suggestion/enabled"
    assert "suggestion" in (await invoke("read_settings", domain="task", identity="session_naming"))["message"]
    current = await invoke("read_settings", **automatic["next_action"]["arguments"])
    assert current["items"][0]["effective"] == {"enabled": False, "model_plan_id": "default"}
    result = await invoke("preview_settings", **intent)
    arguments = {"preview_id": result["preview_id"]}
    with execution_admission_scope(replace(admission, execution_id="other"), langgraph_thread_id="thread"):
        assert (await apply.ainvoke(arguments))["reason"] == "preview_invalid"
    with (
        session_thread_owner_scope(MutationIntentOwner("other", "thread"), langgraph_thread_id="thread"),
        execution_admission_scope(replace(admission, session_id="other"), langgraph_thread_id="thread"),
    ):
        assert (await apply.ainvoke(arguments))["reason"] == "preview_invalid"
    with execution_admission_scope(replace(admission, execution_origin="internal", turn_id=None), langgraph_thread_id="thread"):
        assert (await apply.ainvoke(arguments))["reason"] == "preview_invalid"
    with monkeypatch.context() as patch:
        patch.setattr(service, "resolve_agent_tool_policy", lambda _: SimpleNamespace(enabled_extension_names={"apply_settings"}))
        with pytest.raises(ToolPolicyDenied):
            await apply.ainvoke(arguments)
    assert (await apply.ainvoke(arguments))["reason"] == "preview_invalid"
    old = await invoke("preview_settings", **intent)
    arguments = {"preview_id": (await invoke("preview_settings", **intent))["preview_id"]}
    assert (await apply.ainvoke({"preview_id": old["preview_id"]}))["reason"] == "preview_invalid"
    assert source.read_bytes() == original
    calls = []
    save = service.save_source_edit

    async def lose_response(**kwargs):
        calls.append(await save(**kwargs))
        raise TimeoutError("response lost")

    monkeypatch.setattr(service, "save_source_edit", lose_response)
    disabled.add("apply_settings")
    assert "禁用" in (await invoke("apply_settings", **arguments)).content
    assert not calls
    disabled.clear()
    receipt = await invoke("apply_settings", **arguments)
    assert receipt["state"] == "active" and receipt["saved"]
    refreshed = await invoke("read_settings", **{**automatic["next_action"]["arguments"],
                                                  "revision": receipt["read_revisions"]["object"]})
    assert refreshed["items"][0]["effective"]["enabled"] is True
    context.settings_session = settings.SettingsSession(service, "default", context.selection)
    assert await apply.ainvoke(arguments) == receipt and len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["approve", "reject"])
async def test_assisted_settings_explicit_review_shows_bound_preview(settings_call_context, monkeypatch, decision):
    from unittest.mock import MagicMock

    from langchain_core.messages import AIMessage

    from app.agents import tool_confirmation_middleware as review
    from app.agents.tools import settings

    _, source, context, _ = settings_call_context
    original = source.read_bytes()
    preview = await settings.create_preview_settings_tool(context).ainvoke({"fields": {"/agents/default/derived_tasks/session_naming/automatic/enabled": True}})
    arguments = {"preview_id": preview["preview_id"]}
    state = {"messages": [AIMessage(content="", response_metadata={"model_call_id": "settings-review"}, tool_calls=[{
        "name": "invoke_extension_tool", "args": {"tool_name": "apply_settings", "arguments": arguments},
        "id": "apply", "type": "tool_call",
    }])]}
    interrupt = MagicMock(return_value={"decisions": [{"type": decision}]})
    monkeypatch.setattr(review, "interrupt", interrupt)
    middleware = review.ToolConfirmationMiddleware(
        frozenset({"apply_settings"}), review_descriptions={"apply_settings": context.settings_session.review},
    )
    result = await middleware.aafter_model(state, MagicMock())
    assert interrupt.call_args.args[0]["review_configs"][0]["allowed_decisions"] == ["approve", "reject"]
    action, = interrupt.call_args.args[0]["action_requests"]
    assert action["name"] == "apply_settings" and action["args"] == arguments
    assert json.loads(action["description"])["effective_diff"] == preview["effective_diff"]
    assert source.read_bytes() == original
    if decision == "reject":
        message, = result["messages"]
        assert message.tool_call_id == "apply"
        assert result["tool_approval_notice"]["model_call_id"] == "settings-review"
    else:
        assert not result.get("messages")
        assert (await settings.create_apply_settings_tool(context).ainvoke(arguments))["saved"]


@pytest.mark.asyncio
async def test_assisted_settings_related_definitions_are_atomic(assisted_settings_workspace) -> None:
    from app.services.infrastructure.config.assisted_settings import (
        WORKSPACE_SOURCE,
        SettingsChange,
        apply_settings,
        preview_settings,
    )

    service, source = assisted_settings_workspace
    doc = service.get_source_document(source_key=WORKSPACE_SOURCE, gateway_id="gateway-test")
    before = source.read_bytes()
    payload = {"fields": {
        "/profiles/secondary": {"extends": "context:workspace", "settings": {"model_options": {
            "api_key": "", "endpoint": "https://example.test/v1", "custom_llm_provider": "openai", "api_mode": {"protocol": "chat_completions"},
        }}},
        "/llm/providers/second": {"name": "本地", "config_ref": "#/profiles/secondary", "models": {
            "small": {"model": "gpt-4o-mini", "config_ref": "context:provider/second"}}},
        "/llm/model_plans/routine": {"name": "日常", "primary": {"provider_id": "second", "model_id": "small"}},
        "/llm/model_plans/complex": {"name": "推理", "primary": PRIMARY_MODEL.model_dump()},
        "/agents/writer/name": "写作", "/agents/writer/instructions/system_prompt": "按用户指定的语种写作",
        "/agents/writer/model_plan_id": "complex",
        **{f"/agents/writer/derived_tasks/{task}": {"enabled": True, "model_plan_id": "routine"}
           for task in ("session_naming/automatic", "context_compaction/idle", "composer_predictions")},
    }}
    change = SettingsChange.model_validate(payload)
    preview = await preview_settings(service, doc, "default", change, "together")
    assert "https://example.test/v1" in preview.details["outbound"]
    assert "输入草稿" in preview.details["outbound"] and "会话历史" in preview.details["outbound"]
    assert preview.details["target_info"] == {"gateway_id": doc.gateway_id, "workspace_id": doc.workspace_id}
    assert preview.details["source_info"]["source_key"] == WORKSPACE_SOURCE
    assert preview.details["source_changes"]["after"] and preview.details["effective_changes"]["after"]
    assert preview.details["outbound_impacts"] and preview.details["activation_conditions"]["current_execution_unchanged"]
    assert all(isinstance(item["verified"], bool) for item in preview.details["outbound_impacts"])
    assert any(item.get("authorization") == "unbound" for item in preview.details["outbound_impacts"])
    unbound = next(item for item in preview.details["outbound_impacts"] if item.get("authorization") == "unbound")
    assert unbound["verified"] is True and unbound["tested"] is False
    assert "按用户指定的语种写作" not in json.dumps(preview.details, ensure_ascii=False)
    assert source.read_bytes() == before
    with pytest.raises(ValueError):
        invalid = SettingsChange.model_validate({**payload, "models": []})
        await preview_settings(service, doc, "default", invalid, "invalid")
    assert source.read_bytes() == before
    for blocked in ({"agents": {"default": {"tools": {"allowlist": []}}}}, {"mcp": {"servers": {}}},
                    {"providers": {"primary": {"name": "冒用", "api_key": "secret"}}}):
        with pytest.raises(ValueError):
            SettingsChange.model_validate(blocked)
    saved = await apply_settings(service, doc, "default", preview, "together")
    assert saved.edit.state == "active" and service.resolve_agent_model_plan_id("writer") == "complex"
    tasks = service.get_agent_derived_tasks("writer")
    assert tasks.composer_predictions.model_plan_id == "routine"
    assert tasks.idle_compaction.model.model_plan_id == "routine"
    assert tasks.session_naming.automatic.model_plan_id == "routine"
    frozen = service.freeze_model_plan_binding("writer", "routine")
    runtime, credentials = await service.prepare_frozen_model_plan_binding(json.loads(json.dumps(frozen)))
    assert not credentials and runtime["models"][0]["provider_id"] == "second"

    # 共享层需在原设置入口单独处理，不得将已确认的工作区意图改投到共享来源。
    shared = service.get_source_document(source_key="workspace_mutable_override", gateway_id="gateway-test")
    with pytest.raises(ValueError, match="不可写"):
        await preview_settings(service, shared, "default", change, "other-source")
    local = service.get_source_document(source_key=WORKSPACE_SOURCE, gateway_id="gateway-test")
    edit = SettingsChange(fields={
        "/llm/providers/second/name": "工作区服务", "/llm/providers/second/models/small/name": "工作区模型",
        "/llm/model_plans/routine/name": "工作区方案", "/agents/writer/instructions/system_prompt": "简短回答",
        "/agents/writer/model_plan_id": "routine",
    })
    preview = await preview_settings(service, local, "default", edit, "edit")
    updated = await apply_settings(service, local, "default", preview, "edit")
    assert updated.edit.state == "active" and service.resolve_agent_model_plan_id("writer") == "routine"
    assert updated.effective["agents"]["writer"]["instructions"]["system_prompt"] == "简短回答"
    assert updated.effective["llm"]["providers"]["second"]["models"]["small"]["name"] == "工作区模型"
    assert updated.effective["llm"]["model_plans"]["routine"]["name"] == "工作区方案"
    assert service.get_source_document(source_key=shared.source_key, gateway_id="gateway-test").jsonc == shared.jsonc


@pytest.mark.asyncio
async def test_assisted_settings_draft_batches_page_undo_and_finalize(settings_call_context) -> None:
    from types import SimpleNamespace

    from app.agents.tools.settings import (
        create_apply_settings_tool,
        create_preview_settings_tool,
        create_read_settings_tool,
    )
    from app.core.execution_admission_context import execution_admission_scope
    from app.core.session_thread_context import session_thread_owner_scope
    from app.domain.itemized.execution_admission import ExecutionAdmission
    from app.domain.itemized.mutation_intents import MutationIntentOwner

    _, source, context, _ = settings_call_context
    context.invocation_context.thread_binding = SimpleNamespace(session_id="session", thread_id="thread")
    tool = create_preview_settings_tool(context)
    first = await tool.ainvoke({"draft_action": "stage", "draft_change": {
        "fields": {"/llm/model_plans/default/name": "草稿日常"},
    }})
    assert first["revision"] == 1 and source.read_text().find("草稿日常") < 0
    appended = await tool.ainvoke({"draft_action": "stage", "draft_id": first["draft_id"],
        "draft_revision": first["revision"], "draft_change": {
            "fields": {"/llm/model_plans/other/name": "草稿备用"},
        }})
    assert appended["revision"] == 2 and appended["field_count"] == 2
    replaced = await tool.ainvoke({"draft_action": "replace", "draft_id": appended["draft_id"],
        "draft_revision": appended["revision"], "draft_change": {
            "fields": {"/llm/model_plans/other/name": "覆盖后的方案"},
        }})
    assert replaced["revision"] == 3 and replaced["field_count"] == 2
    page = await create_read_settings_tool(context).ainvoke({"domain": "draft", "identity": appended["draft_id"],
        "draft_revision": replaced["revision"], "offset": 0, "limit": 1})
    assert page["total"] == 2 and page["next_offset"] == 1
    page = await create_read_settings_tool(context).ainvoke({"domain": "draft", "identity": appended["draft_id"],
        "draft_revision": replaced["revision"], "offset": 1, "limit": 1})
    assert page["items"][0]["value"] == "覆盖后的方案"
    rejected = await tool.ainvoke({"draft_action": "undo", "draft_id": appended["draft_id"],
        "draft_revision": 1, "field_path": "/llm/model_plans/default/name"})
    assert rejected["reason"] == "draft_revision_conflict"
    oversized_batch = await tool.ainvoke({"draft_action": "replace", "draft_id": appended["draft_id"],
        "draft_revision": replaced["revision"], "draft_change": {"fields": {f"/llm/providers/primary/models/too-many-{index}/model": "candidate" for index in range(13)}}})
    assert oversized_batch["reason"] == "draft_batch_limit"
    undone = await tool.ainvoke({"draft_action": "undo", "draft_id": appended["draft_id"],
        "draft_revision": replaced["revision"], "field_path": "/llm/model_plans/default/name"})
    assert undone["revision"] == 4 and undone["field_count"] == 1
    admission = ExecutionAdmission("session", "thread", "next-execution", "job", "id", "turn", "turn-next")
    with session_thread_owner_scope(MutationIntentOwner("session", "thread"), langgraph_thread_id="thread"), \
            execution_admission_scope(admission, langgraph_thread_id="thread"):
        preview = await tool.ainvoke({"draft_action": "finalize", "draft_id": undone["draft_id"],
            "draft_revision": undone["revision"]})
        result = await create_apply_settings_tool(context).ainvoke({"preview_id": preview["preview_id"]})
    assert preview["preview_id"] and "effective_diff" in preview and result["saved"]
    assert source.read_text().find("覆盖后的方案") >= 0
    fresh = await tool.ainvoke({"draft_action": "stage", "draft_change": {
        "fields": {"/llm/model_plans/default/name": "待丢弃"},
    }})
    discarded = await tool.ainvoke({"draft_action": "discard", "draft_id": fresh["draft_id"],
        "draft_revision": fresh["revision"]})
    assert discarded["state"] == "discarded" and context.settings_session.draft is None


@pytest.mark.asyncio
async def test_assisted_settings_draft_isolated_from_fork_and_new_runtime(settings_call_context) -> None:
    from copy import copy
    from types import SimpleNamespace

    from app.agents.tools.settings import (
        SettingsSession,
        create_preview_settings_tool,
        create_read_settings_tool,
    )

    _, _, context, _ = settings_call_context
    context.invocation_context.thread_binding = SimpleNamespace(session_id="session", thread_id="thread")
    staged = await create_preview_settings_tool(context).ainvoke({
        "draft_action": "stage", "draft_change": {"fields": {"/llm/model_plans/default/name": "仅当前运行时"}},
    })
    fork_context = copy(context)
    fork_context.invocation_context = copy(context.invocation_context)
    fork_context.settings_session = SettingsSession(context.settings_session.service, "default", context.selection)
    fork_context.invocation_context.thread_binding = SimpleNamespace(session_id="session", thread_id="fork-thread")
    read = create_read_settings_tool(fork_context)
    missing = await read.ainvoke({"domain": "draft", "identity": staged["draft_id"],
                                 "draft_revision": staged["revision"]})
    assert missing["reason"] == "draft_revision_conflict"
    assert context.settings_session.draft is not None
    assert fork_context.settings_session.draft is None

    restarted_context = copy(context)
    restarted_context.invocation_context = copy(context.invocation_context)
    restarted_context.settings_session = SettingsSession(context.settings_session.service, "default", context.selection)
    restarted = await create_read_settings_tool(restarted_context).ainvoke({
        "domain": "draft", "identity": staged["draft_id"], "draft_revision": staged["revision"],
    })
    assert restarted["reason"] == "draft_revision_conflict"
    assert restarted_context.settings_session.draft is None


@pytest.mark.asyncio
async def test_assisted_settings_draft_previews_and_commits_fifty_models_once(settings_call_context) -> None:
    from types import SimpleNamespace

    from app.agents.tools.settings import (
        create_apply_settings_tool,
        create_preview_settings_tool,
        create_read_settings_tool,
    )

    service, source, context, _ = settings_call_context
    context.invocation_context.thread_binding = SimpleNamespace(session_id="session", thread_id="thread")
    preview_tool = create_preview_settings_tool(context)
    read_tool = create_read_settings_tool(context)
    oversized = await preview_tool.ainvoke({"draft_action": "stage", "draft_change": {"fields": {f"/llm/providers/primary/models/oversized-{index}/model": "candidate" for index in range(50)}}})
    assert oversized["reason"] == "draft_batch_limit" and context.settings_session.draft is None
    original = source.read_bytes()
    first = await preview_tool.ainvoke({"draft_action": "stage", "draft_change": {"fields": {
        "/llm/model_plans/default/primary": {"provider_id": "primary", "model_id": "draft-49"},
    }}})
    draft_id, revision = first["draft_id"], first["revision"]
    assert first["missing_references"] == ["model/primary/draft-49"]
    missing = await preview_tool.ainvoke({"draft_action": "finalize", "draft_id": draft_id, "draft_revision": revision})
    assert missing["reason"] == "missing_reference" and "preview_id" not in missing
    for batch in range(5):
        change = {"fields": {f"/llm/providers/primary/models/draft-{index:02}": {
            "model": f"model-{index:02}", "config_ref": "context:provider/primary"}
            for index in range(batch * 12, min(50, (batch + 1) * 12))}}
        staged = await preview_tool.ainvoke({"draft_action": "stage", "draft_change": change,
            "draft_id": draft_id, "draft_revision": revision})
        assert staged["missing_references"] == (["model/primary/draft-49"] if batch < 4 else [])
        draft_id, revision = staged["draft_id"], staged["revision"]
    pages = []
    offset = 0
    while True:
        page = await read_tool.ainvoke({"domain": "draft", "identity": draft_id,
            "draft_revision": revision, "offset": offset, "limit": 50})
        pages.extend(page["items"])
        if page["next_offset"] is None:
            break
        offset = page["next_offset"]
    assert len([item for item in pages if "/models/draft-" in item["path"]]) == 50
    assert source.read_bytes() == original
    preview = await preview_tool.ainvoke({"draft_action": "finalize", "draft_id": draft_id,
        "draft_revision": revision})
    assert source.read_bytes() == original and preview.get("preview_id"), preview
    applied = await create_apply_settings_tool(context).ainvoke({"preview_id": preview["preview_id"]})
    assert applied["saved"]
    assert len(service.get_active_snapshot().to_dict()["llm"]["providers"]["primary"]["models"]) == 51


@pytest.mark.asyncio
async def test_assisted_settings_rejects_structured_preview_over_32k(settings_call_context) -> None:
    from app.services.infrastructure.config.assisted_settings import (
        SettingsChange,
        preview_settings,
    )

    service, source, _, _ = settings_call_context
    document = service.get_source_document(source_key="workspace_root_mutable_override",
                                           gateway_id="gateway_" + "a" * 32)
    before = source.read_bytes()
    change = SettingsChange(fields={f"/llm/providers/primary/models/large-{index:02}": {
        "model": "x" * 200, "config_ref": "context:provider/primary"}
        for index in range(100)})
    with pytest.raises(ValueError, match="展示范围"):
        await preview_settings(service, document, "default", change, "large-structured-preview")
    assert source.read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["unknown", "pending_restart"])
async def test_assisted_settings_unconfirmed_commit_is_never_replayed(settings_call_context, monkeypatch, state):
    from app.agents.tools import settings

    service, source, context, _ = settings_call_context
    original = source.read_bytes()
    calls = []

    async def require_restart(*_args):
        calls.append("pending_restart")
        raise ConfigRestartRequiredError("restart required", changed_sections=("agents",))

    async def lost(**_kwargs):
        calls.append("unknown")
        raise TimeoutError("unknown")

    if state == "unknown":
        monkeypatch.setattr(service, "save_source_edit", lost)
    else:
        monkeypatch.setattr(service, "_candidate_applier", require_restart)
    result = await settings.create_preview_settings_tool(context).ainvoke({"fields": {"/agents/default/derived_tasks/session_naming/automatic/enabled": True}})
    arguments = {"preview_id": result["preview_id"]}
    tool = settings.create_apply_settings_tool(context)
    receipt = await tool.ainvoke(arguments)
    assert receipt["state"] == state
    if state == "unknown":
        assert (await tool.ainvoke(arguments))["reason"] == "preview_invalid" and source.read_bytes() == original
    else:
        assert receipt["restart_required"] and receipt["saved"]
        assert await tool.ainvoke(arguments) == receipt and source.read_bytes() != original
    assert calls == [state]


@pytest.mark.asyncio
async def test_assisted_settings_connection_loss_after_commit_keeps_original_receipt(settings_call_context, monkeypatch):
    from app.agents.tools import settings

    service, _, context, _ = settings_call_context
    original = service.save_source_edit
    committed = []

    async def lost(**kwargs):
        saved = await original(**kwargs)
        committed.append(saved.edit.idempotency_key)
        raise httpx.ReadError("写入已完成后丢失应答")

    monkeypatch.setattr(service, "save_source_edit", lost)
    preview = await settings.create_preview_settings_tool(context).ainvoke({"fields": {"/agents/default/derived_tasks/session_naming/automatic/enabled": True}})
    args = {"preview_id": preview["preview_id"]}
    tool = settings.create_apply_settings_tool(context)
    receipt = await tool.ainvoke(args)
    assert receipt["saved"] and receipt["state"] == "active"
    assert await tool.ainvoke(args) == receipt
    assert committed == [receipt["operation_id"]]


@pytest.mark.asyncio
async def test_assisted_settings_draft_returns_pending_restart_receipt(settings_call_context, monkeypatch):
    from types import SimpleNamespace

    from app.agents.tools import settings
    from app.core.execution_admission_context import execution_admission_scope
    from app.core.session_thread_context import session_thread_owner_scope
    from app.domain.itemized.execution_admission import ExecutionAdmission
    from app.domain.itemized.mutation_intents import MutationIntentOwner

    service, source, context, _ = settings_call_context
    context.invocation_context.thread_binding = SimpleNamespace(session_id="session", thread_id="thread")
    admission = ExecutionAdmission("session", "thread", "draft-restart", "job", "id", "turn", "turn-draft-restart")
    original = source.read_bytes()
    calls = []

    async def require_restart(*_args):
        calls.append("pending_restart")
        raise ConfigRestartRequiredError("restart required", changed_sections=("agents",))

    monkeypatch.setattr(service, "_candidate_applier", require_restart)
    preview_tool = settings.create_preview_settings_tool(context)
    apply_tool = settings.create_apply_settings_tool(context)
    owner = MutationIntentOwner("session", "thread")
    with session_thread_owner_scope(owner, langgraph_thread_id="thread"), \
            execution_admission_scope(admission, langgraph_thread_id="thread"):
        draft = await preview_tool.ainvoke({"draft_action": "stage", "draft_change": {
            "fields": {"/agents/default/derived_tasks/session_naming/automatic/enabled": True},
        }})
        preview = await preview_tool.ainvoke({"draft_action": "finalize", "draft_id": draft["draft_id"],
                                              "draft_revision": draft["revision"]})
        assert source.read_bytes() == original
        receipt = await apply_tool.ainvoke({"preview_id": preview["preview_id"]})
        repeated = await apply_tool.ainvoke({"preview_id": preview["preview_id"]})

    assert receipt == repeated
    assert receipt["state"] == "pending_restart" and receipt["saved"] and receipt["restart_required"]
    assert source.read_bytes() != original
    assert calls == ["pending_restart"]


@pytest.mark.asyncio
async def test_assisted_draft_preview_matches_source_page_preflight_candidate(settings_call_context):
    from app.services.infrastructure.config.assisted_settings import (
        SettingsChange,
        _draft,
        preview_settings,
    )

    service, _, _, _ = settings_call_context
    target = {"source_key": "workspace_root_mutable_override", "gateway_id": "gateway-test"}
    document = service.get_source_document(**target)
    change = SettingsChange(fields={"/agents/default/derived_tasks/session_naming/automatic/enabled": True})
    preview = await preview_settings(service, document, "default", change, "draft-preflight-parity")
    request, _, _, _ = _draft(document, change, "draft-preflight-parity", None)

    page_preflight = await service.preflight_source_edit(**target, request=request)

    assert page_preflight.candidate_digest == preview.candidate_digest
    assert "/agents/default/derived_tasks/session_naming/automatic/enabled" in page_preflight.changed_paths
    assert preview.details["effective_changes"]["after"][
        "agents/default/derived_tasks/session_naming/automatic/enabled"
    ] is True


@pytest.mark.asyncio
async def test_assisted_settings_diagnostics_only_bound_metering(settings_call_context, tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta
    from unittest.mock import Mock

    import httpx
    from pydantic import ValidationError

    from app.agents.tools.extension_invocation import (
        create_extension_catalog_resolver_from_tools,
        create_extension_tool_invoker_tool,
    )
    from app.agents.tools.settings import SettingsSession, create_read_settings_tool
    from app.core.execution_identity import (
        reset_current_gateway_id,
        set_current_gateway_id,
    )
    from app.core.failures import mark_provider_failure
    from app.runtime.provider_errors import ProviderStreamFailure
    from app.services.infrastructure.llm_request_log_reader import LLMRequestLogReader
    from app.services.infrastructure.provider_usage.capture import (
        UsageTarget,
        capture,
        observe_response,
    )
    from app.services.infrastructure.provider_usage.models import UsageDimensions
    from app.services.infrastructure.provider_usage.store import UsageStore

    service, _, context, admission = settings_call_context
    binding = context.invocation_context.thread_binding
    binding.session_id, binding.thread_id = admission.session_id, admission.thread_id
    store = UsageStore(tmp_path, "workspace", "gateway_" + "a" * 32)
    try:
        context.settings_session = SettingsSession(service, "default", context.selection, store.diagnostics)
        tool = create_read_settings_tool(context)
        target = UsageTarget(Mock(), UsageDimensions(
            model="sensitive-model", provider_source="sensitive-source", provider_id="primary",
            credential_ref="sensitive-ref", purpose="agent",
        ), "default", "openai")
        with capture(target) as call, call.sending():
            call.sent("example.test")
            observe_response(httpx.Response(429, stream=httpx.ByteStream(b"sensitive-error")))
        failed = target.service.submit.call_args.args[0]
        assert failed.error_kind == "transient"
        with pytest.raises(ProviderStreamFailure), capture(target) as call:
            call.sent("example.test")
            raise mark_provider_failure(ProviderStreamFailure({"code": "context_length_exceeded"}))
        assert target.service.submit.call_args.args[0].error_kind == "context"
        now = datetime.now(UTC)
        start = now - timedelta(minutes=10)
        success = failed.model_copy(update={
            "attempt_id": "b"*32, "started_at": start.isoformat(), "status": "succeeded", "error_kind": None,
            "quantities": {"input_tokens": 42, "cache_read_tokens": 0, "sensitive-key": 2},
        })
        other = failed.model_copy(update={"attempt_id": "c"*32, "thread_id": "other"})
        store.commit([failed, success, other, failed.model_copy(update={"session_id": "other", "attempt_id": "d"*32})])
        monkeypatch.setattr(LLMRequestLogReader, "_directory", Mock(side_effect=AssertionError("读取了原始日志")))
        monkeypatch.setattr(service, "get_source_document", Mock(side_effect=AssertionError("读取了设置正文")))
        request = {"domain": "diagnostics", "identity": "recent"}
        envelope = create_extension_tool_invoker_tool(
            [tool], catalog_binding_resolver=create_extension_catalog_resolver_from_tools([tool]),
        )
        result = await envelope.ainvoke({"tool_name": "read_settings", "arguments": request})
        assert "sensitive" not in repr(result)
        error, ok = result["items"]
        assert error["status"] == "failed" and error["error_kind"] == "transient"
        assert error["quantities"]["cache_read_tokens"] is None
        assert ok["quantities"]["cache_read_tokens"] == 0 and ok["quantities"]["input_tokens"] == 42
        assert (await tool.ainvoke(dict(request, identity=failed.attempt_id)))["items"] == [error]
        assert not (await tool.ainvoke(dict(request, identity=other.attempt_id)))["items"]
        assert (await tool.ainvoke(dict(request, start=start.isoformat(), end=failed.started_at)))["items"] == [ok]
        for delta in (-31, -2, 1):
            assert "时间范围" in (await tool.ainvoke(dict(request, start=(now + timedelta(days=delta)).isoformat())))["message"]
        with pytest.raises(ValidationError):
            await tool.ainvoke(dict(request, thread_id="other"))
        store.commit([success.model_copy(update={"attempt_id": f"{i:032x}"}) for i in range(21)])
        page = await tool.ainvoke(request)
        assert len(page["items"]) == 20 and page["more"]
        token = set_current_gateway_id("gateway_" + "b" * 32)
        try:
            assert "没有匹配" in (await tool.ainvoke(request))["message"]
        finally:
            reset_current_gateway_id(token)
        context.invocation_context.thread_binding = None
        assert "无法访问" in (await tool.ainvoke(request))["message"]
        monkeypatch.setattr(service, "resolve_agent_tool_policy", Mock(return_value=Mock(enabled_extension_names=())))
        with pytest.raises(ToolPolicyDenied):
            await tool.ainvoke(request)
    finally:
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("assisted_settings_workspace", [{
    "runtime": {"entries": [
        {"package_id": "proof", "package_version": "1.0.0", "plugin_id": "probe", "enabled": True},
        {"package_id": "off", "package_version": "1.0.0", "plugin_id": "probe", "enabled": False},
    ]},
    "configuration": {"values": {"proof": {"probe": {
        "count": 2, "quiet": True, "hidden": 4321, "command": "do-not-expose",
    }}}},
}], indirect=True)
async def test_assisted_settings_bound_plugin_fields(settings_call_context, monkeypatch, config_gateway):
    from types import SimpleNamespace

    from app.agents.tools import settings
    from app.services.infrastructure.config.assisted_settings import SettingsChange

    service, source, context, _ = settings_call_context
    original = source.read_bytes()
    schema = {"type": "object", "additionalProperties": False, "properties": {
        "count": {"type": "integer", "minimum": 1},
        "quiet": {"type": "boolean", "readOnly": True},
        "hidden": {"type": "integer", "writeOnly": True},
        "command": {"type": "string"},
        "env": {"type": "object"},
        "unset": {"type": "boolean"},
    }}
    calls = []

    def respond(request):
        operation = request.url.path.rsplit("/", 1)[-1]
        calls.append(operation)
        payload = json.loads(request.content)
        if operation == "schemas":
            binding, = payload
            assert binding["package_id"] == "proof" and binding["enabled"]
            data = {"gateway_id": "gateway_" + "a" * 32, "workspace_id": binding["workspace_id"],
                    "plugins": [{"binding": binding, "package_digest": "a" * 64, "configuration_schema": schema}]}
        elif operation == "validate":
            assert payload["parameters"]["proof"]["probe"]["count"] == 3
            data = True
        else:
            assert operation == "refresh"
            data = {"workspace_id": payload["bindings"][0]["workspace_id"], "state": "waiting"}
        return httpx.Response(200, json={"code": 0, "data": data, "request_id": request.headers["X-Request-ID"]})

    config_gateway(service, respond)
    plugin_binding = SimpleNamespace(package_id="proof", package_version="1.0.0", plugin_id="probe",
                                     workspace_id=service._source_owner_workspace_id, enabled=True)
    plugin_package = SimpleNamespace(manifest=SimpleNamespace(package_id="proof", version="1.0.0", name="Proof", target=None,
        plugins=[SimpleNamespace(id="probe", name="Probe", instance_scope="workspace", contributes=SimpleNamespace(services=[], configuration=schema))]),
        bundled_state=None, installation_id="installed-proof")

    class Management:
        async def inventory(self, _target):
            return SimpleNamespace(packages=[plugin_package], sources=SimpleNamespace(entries=[]),
                                   runtime_catalog=SimpleNamespace(items=[]))

        async def status(self, _target):
            return SimpleNamespace(plugins=[], configured_bindings=[plugin_binding])

    monkeypatch.setattr(context.settings_session, "_plugin_client", lambda: Management())
    search = settings.create_search_settings_tool(context)
    read = settings.create_read_settings_tool(context)
    preview = settings.create_preview_settings_tool(context)
    apply = settings.create_apply_settings_tool(context)
    identity = "proof/1.0.0/probe"
    found = await search.ainvoke({"domain": "plugin", "query": "count"})
    item, = found["items"]
    assert item["id"] == identity and set(item["settings"]["fields"]) == {"count", "quiet", "unset"}
    assert not item["settings"]["fields"]["quiet"]["writable"]
    current = await read.ainvoke({"domain": "plugin", "identity": identity})
    assert current["items"][0]["settings"]["effective"] == {"count": 2, "quiet": True}
    assert "4321" not in json.dumps(current) and "do-not-expose" not in json.dumps(current)
    assert calls == ["schemas", "schemas"]
    change = {"identity": identity, "field": "count", "value": 3}
    for field in ("quiet", "hidden", "command", "env", "absent"):
        assert (await preview.ainvoke({"plugin": {**change, "field": field}}))["reason"] == "source_baseline_conflict"
    assert (await preview.ainvoke({"plugin": {**change, "value": {"hidden": 42}}}))["reason"] == "invalid_setting"
    with pytest.raises(ValueError):
        SettingsChange(plugin=change, fields={"/agents/default/derived_tasks/session_naming/automatic/enabled": True})
    with monkeypatch.context() as patch:
        granted = {"read_settings", "search_settings", "preview_settings"}
        patch.setattr(service, "resolve_agent_tool_policy", lambda _: SimpleNamespace(enabled_extension_names=granted))
        listed = await search.ainvoke({"domain": "plugin"})
        assert listed["items"][0]["settings"]["writable_source"] is None
        granted.remove("read_settings")
        with pytest.raises(ToolPolicyDenied):
            await search.ainvoke({"domain": "plugin"})
        with pytest.raises(ToolPolicyDenied):
            await preview.ainvoke({"plugin": change})
    for revoked in (True, False):
        result = await preview.ainvoke({"plugin": change})
        assert identity in result["scope"] and "4321" not in json.dumps(result)
        arguments = {"preview_id": result["preview_id"]}
        if revoked:
            schema["properties"]["count"]["readOnly"] = True
            assert (await apply.ainvoke(arguments))["reason"] == "source_baseline_conflict"
            assert source.read_bytes() == original
            del schema["properties"]["count"]["readOnly"]
        else:
            assert (await apply.ainvoke(arguments))["saved"]
    assert "do-not-expose" in source.read_text() and "4321" in source.read_text()
    assert (await read.ainvoke({"domain": "plugin", "identity": identity}))["items"][0]["settings"]["saved"]["count"] == 3


@pytest.mark.asyncio
async def test_assisted_plugin_search_reads_inventory_and_runtime(settings_call_context, monkeypatch):
    from types import SimpleNamespace

    from app.agents.tools import settings

    _, _, context, _ = settings_call_context
    service = SimpleNamespace(service_id="events", service_type="http", protocol="ndjson",
                              observations=[SimpleNamespace(id="changes", query=["state"])])
    manifest_plugin = SimpleNamespace(id="probe", name="Probe", instance_scope="workspace", contributes=SimpleNamespace(services=[service]))
    package = SimpleNamespace(manifest=SimpleNamespace(package_id="proof", version="1.0.0", name="Proof",
                                                       target=SimpleNamespace(model_dump=lambda **_: {"os": "linux"}),
                                                       plugins=[manifest_plugin]), bundled_state="current",
                              installation_id="install-proof")
    source = SimpleNamespace(source_id="stable", protocol_version=1, base_url="https://plugins.example", enabled=True)

    class Management:
        async def inventory(self, _target):
            return SimpleNamespace(packages=[package], sources=SimpleNamespace(entries=[source]),
                                   runtime_catalog=SimpleNamespace(items=[]))

        async def status(self, _target):
            return SimpleNamespace(plugins=[], configured_bindings=[])

    monkeypatch.setattr(context.settings_session, "_plugin_client", lambda: Management())
    result = await settings.create_search_settings_tool(context).ainvoke({"domain": "plugin", "query": "probe"})
    item, = result["items"]
    assert item["id"] == "proof/1.0.0/probe" and item["installed"]
    assert item["bindings"] == [] and result["gateway_id"] == "gateway_" + "a" * 32
    assert item["instance_scope"] == "workspace" and item["target"] == {"os": "linux"}
    assert item["services"] == [{"service_id": "events", "service_type": "http", "protocol": "ndjson",
                                  "observations": [{"id": "changes", "query": ["state"]}]}]
    assert item["available_sources"] == [{"source_id": "stable", "protocol_version": 1,
                                          "base_url": "https://plugins.example", "enabled": True}]


@pytest.mark.asyncio
async def test_assisted_plugin_install_preview_displays_exact_source(settings_call_context, monkeypatch):
    from types import SimpleNamespace

    from app.schemas.gateway.plugin_installation import PluginSourceArtifact
    from app.services.infrastructure.config.assisted_plugins import PluginAction

    _, _, context, _ = settings_call_context
    artifact = PluginSourceArtifact(package_id="proof", package_version="1.0.0", digest="sha256:" + "a" * 64,
                                    url="https://plugins.example/proof.zip", filename="proof.zip")
    package = SimpleNamespace(manifest=SimpleNamespace(package_id="proof", version="1.0.0",
        plugins=[SimpleNamespace(id="probe", instance_scope="workspace")]))

    class Management:
        async def inventory(self, _target):
            return SimpleNamespace(gateway_id=_target.gateway_id, packages=[package], sources=SimpleNamespace(entries=[SimpleNamespace(
                source_id="stable", enabled=True, base_url="https://plugins.example")]))

        async def source_catalog(self, _target, *_args):
            return SimpleNamespace(catalog_revision="catalog-7", items=[artifact])

    monkeypatch.setattr(context.settings_session, "_plugin_client", lambda: Management())
    action = PluginAction(action="install", identity="proof/1.0.0/probe", source_id="stable",
        source_base_url="https://plugins.example", source_query="proof", source_cursor="page-2",
        catalog_revision="catalog-7", artifact=artifact)
    preview = await context.settings_session._prepare_plugin_action(action, "gateway_" + "a" * 32, "operation-7")
    assert preview.details["install_source"] == {"kind": "source", "source_id": "stable",
        "base_url": "https://plugins.example", "query": "proof", "cursor": "page-2",
        "catalog_revision": "catalog-7", "artifact": artifact.model_dump(mode="json")}


@pytest.mark.asyncio
@pytest.mark.parametrize(("scope", "workspace_id", "expected_plugin", "expected_workspace"), [
    ("gateway", None, "gateway-probe", None),
    ("workspace", "workspace-a", "workspace-probe", "workspace-a"),
    ("template", None, "workspace-probe", None),
])
async def test_assisted_plugin_catalog_keeps_target_scope_and_runtime_identity(
    settings_call_context, monkeypatch, scope, workspace_id, expected_plugin, expected_workspace,
):
    from types import SimpleNamespace

    from app.agents.tools.settings import SettingsTarget

    _, _, context, _ = settings_call_context
    # 一份安装包可以同时贡献 Gateway 和工作区插件，安装身份属于整个包版本。
    packages = [SimpleNamespace(manifest=SimpleNamespace(package_id="proof", version="1.0.0", name="Proof",
        target=None, plugins=[SimpleNamespace(id=f"{scope}-probe", name=f"{scope} Probe",
            instance_scope=scope, contributes=SimpleNamespace(services=[])) for scope in ("gateway", "workspace")]),
        bundled_state=None, installation_id="proof-install")]
    gateway_binding = SimpleNamespace(package_id="proof", package_version="1.0.0", plugin_id="gateway-probe",
                                      workspace_id=None, enabled=True)
    workspace_binding = SimpleNamespace(package_id="proof", package_version="1.0.0", plugin_id="workspace-probe",
                                        workspace_id="workspace-a", enabled=True)
    gateway_slot = SimpleNamespace(binding=gateway_binding, state="ready", declarative=False, revision="r-gateway",
                                   instance=SimpleNamespace(instance_id="instance-gateway"), attempt_id=None,
                                   workspace_config_revision=None, workspace_attempt_id=None)
    workspace_slot = SimpleNamespace(binding=workspace_binding, state="sleeping", declarative=False, revision="r-workspace",
                                     instance=None, attempt_id="attempt-workspace", workspace_instance_id=None,
                                     workspace_config_revision=None, workspace_attempt_id=None)
    calls = []

    class Management:
        async def inventory(self, target):
            calls.append(("inventory", target.gateway_id, target.gateway_connection_id))
            return SimpleNamespace(packages=packages, sources=SimpleNamespace(entries=[]),
                                   runtime_catalog=SimpleNamespace(items=[]))

        async def status(self, target):
            calls.append(("status", target.gateway_id, target.gateway_connection_id))
            return SimpleNamespace(plugins=[gateway_slot, workspace_slot],
                                   configured_bindings=[gateway_binding, workspace_binding])

    monkeypatch.setattr(context.settings_session, "_plugin_client", lambda: Management())
    target = SettingsTarget(gateway_id="gateway-target", gateway_connection_id="connection-target",
                            workspace_id=workspace_id, scope=scope)
    result = await context.settings_session._plugin_catalog(target, "", None, 0, 10)
    item, = result["items"]
    assert item["plugin_id"] == expected_plugin and result["scope"] == scope
    assert result["gateway_id"] == "gateway-target" and result["workspace_id"] == workspace_id
    assert calls == [("inventory", "gateway-target", "connection-target"),
                     ("status", "gateway-target", "connection-target")]
    if scope == "template":
        assert item["bindings"] == []
    else:
        binding, = item["bindings"]
        assert binding["workspace_id"] == expected_workspace
        assert binding["status"] == ("ready" if scope == "gateway" else "sleeping")
        assert binding["revision"] == ("r-gateway" if scope == "gateway" else "r-workspace")


@pytest.mark.asyncio
async def test_assisted_plugin_uninstall_and_restart_preview_freeze_owner_evidence(settings_call_context, monkeypatch):
    from types import SimpleNamespace

    from app.services.infrastructure.config.assisted_plugins import PluginAction

    _, _, context, _ = settings_call_context
    plugin = SimpleNamespace(id="probe", instance_scope="workspace")
    package = SimpleNamespace(manifest=SimpleNamespace(package_id="proof", version="1.0.0", plugins=[plugin]),
                              installation_id="installation-4")
    binding = SimpleNamespace(package_id="proof", package_version="1.0.0", plugin_id="probe",
                              workspace_id="workspace-a", enabled=True)
    slot = SimpleNamespace(binding=binding, revision="revision-9", state="failed", instance=None, declarative=False,
                           attempt_id="attempt-9", workspace_instance_id=None, workspace_attempt_id="attempt-9")

    class Management:
        async def inventory(self, _target):
            return SimpleNamespace(packages=[package], sources=SimpleNamespace(entries=[]))

        async def preflight_uninstall(self, request):
            assert request.installation_id == "installation-4"
            assert request.operation_id == "operation-uninstall"

        async def status(self, _target):
            return SimpleNamespace(plugins=[slot])

    monkeypatch.setattr(context.settings_session, "_plugin_client", lambda: Management())
    uninstall = PluginAction(action="uninstall", identity="proof/1.0.0/probe", installation_id="installation-4")
    prepared_uninstall = await context.settings_session._prepare_plugin_action(
        uninstall, "gateway_" + "a" * 32, "operation-uninstall")
    assert prepared_uninstall.details["installation_id"] == "installation-4"
    with pytest.raises(ValueError, match="安装实例已变化"):
        await context.settings_session._prepare_plugin_action(
            uninstall.model_copy(update={"installation_id": "replaced-installation"}),
            "gateway_" + "a" * 32, "operation-uninstall-stale")

    restart = PluginAction(action="restart", identity="proof/1.0.0/probe", workspace_id="workspace-a",
        revision="revision-9", expected_attempt_id="attempt-9")
    prepared_restart = await context.settings_session._prepare_plugin_action(
        restart, "gateway_" + "a" * 32, "operation-restart")
    assert prepared_restart.details["state"] == "failed"
    assert prepared_restart.details["attempt_id"] == "attempt-9"
    with pytest.raises(ValueError, match="身份已变化"):
        await context.settings_session._prepare_plugin_action(
            restart.model_copy(update={"expected_attempt_id": "replacement-attempt"}),
            "gateway_" + "a" * 32, "operation-restart-stale")


@pytest.mark.asyncio
@pytest.mark.parametrize("assisted_settings_workspace", [{"runtime": {"entries": [
    {"package_id": "proof", "package_version": "1.0.0", "plugin_id": "probe", "enabled": True},
]}}], indirect=True)
async def test_assisted_plugin_binding_action_uses_one_config_preview(settings_call_context, monkeypatch):
    from types import SimpleNamespace

    from app.services.infrastructure.config.assisted_plugins import PluginAction
    from app.services.infrastructure.config.assisted_settings import (
        SettingsChange,
        _draft,
    )

    service, source, context, _ = settings_call_context
    manifest_plugin = SimpleNamespace(id="probe", name="Probe", instance_scope="workspace")
    package = SimpleNamespace(manifest=SimpleNamespace(package_id="proof", version="1.0.0", name="Proof",
                                                       plugins=[manifest_plugin]), bundled_state=None,
                              installation_id="install-proof")

    class Management:
        async def status(self, _target):
            return SimpleNamespace(plugins=[])

        async def inventory(self, _target):
            return SimpleNamespace(packages=[package])

    monkeypatch.setattr(context.settings_session, "_plugin_client", lambda: Management())
    document = service.get_source_document(source_key="workspace_root_mutable_override",
                                           gateway_id="gateway_" + "a" * 32)

    async def read_document(_target, _source_key=None):
        return document, document.source_key

    async def preflight(_target, _path, _call, _model, _payload=None):
        from app.services.infrastructure.config.source_document import parse_source_text
        return SimpleNamespace(changed_paths=["/plugins/runtime/entries"], candidate_digest="candidate-proof",
                               candidate=parse_source_text(_payload.jsonc)["settings"]["workspace"])

    monkeypatch.setattr(context.settings_session, "_read_scope_document", read_document)
    monkeypatch.setattr(context.settings_session, "_owner_request", preflight)
    action = PluginAction(action="disable", identity="proof/1.0.0/probe")
    admission = context.settings_session
    operation = "settings-action-operation"
    prepared = await admission._config_plugin_preview(action, "gateway_" + "a" * 32, operation)
    assert prepared.details["candidate_digest"] == "candidate-proof"
    with pytest.raises(ValueError, match="插件管理动作由插件设置入口预检"):
        _draft(document, SettingsChange(plugin_action=action), operation, None)
    assert source.read_text().count('"enabled": true') == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["discover", "test"])
async def test_assisted_settings_probe_consumes_one_preview(settings_call_context, monkeypatch, action):
    from types import SimpleNamespace

    import httpx

    from app.agents.tools import settings
    from app.services.infrastructure.config_service import config_llm_probe as probes

    _, source, context, _ = settings_call_context
    original = source.read_bytes()
    calls = []
    marker = "do-not-expose-this-key"

    class Model:
        async def astream(self, prompt):
            calls.append(prompt)
            yield SimpleNamespace(text="ok " + marker, usage_metadata=None)

        async def aclose(self):
            pass

    async def send(_client, request, **_kwargs):
        assert request.headers["Authorization"] == "Bearer " + marker
        calls.append(str(request.url))
        return httpx.Response(200, json={"data": [{"id": "model-a"}]}, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    monkeypatch.setattr(probes, "build_model_from_provider", lambda *_args, **_kwargs: Model())
    target = {"action": action, "provider_id": "primary"}
    if action == "test":
        target["model_id"] = "default"
    preview = await settings.create_preview_settings_tool(context).ainvoke({"model_action": target})
    assert "https://example.com/v1/" in preview["outbound"] and "费用" in preview["activation"]
    assert marker not in str(preview)
    args = {"preview_id": preview["preview_id"]}
    tool = settings.create_apply_settings_tool(context)
    assert not calls
    receipt = await tool.ainvoke(args)
    assert marker not in str(receipt) and receipt["observed_at"]
    assert receipt["state"] == ("complete" if action == "discover" else "passed")
    assert (await tool.ainvoke(args))["reason"] == "preview_invalid"
    assert calls == ["https://example.com/v1/models" if action == "discover" else probes.MODEL_TEST_PROMPT]
    assert source.read_bytes() == original


@pytest.mark.asyncio
@pytest.mark.parametrize("oauth", [False, True])
async def test_assisted_settings_credential_requires_owner(settings_call_context, oauth):
    from app.agents.tools import settings
    from app.services.infrastructure.config.llm_catalog import CHATGPT_TEMPLATE

    _, source, context, _ = settings_call_context
    apply = settings.create_apply_settings_tool(context)
    preview = settings.create_preview_settings_tool(context)
    connection = {"endpoint": "https://example.test/v1", "custom_llm_provider": "openai",
                  "api_mode": {"protocol": "chat_completions"}}
    change = {"fields": {
        "/profiles/secondary": {"extends": "context:workspace", "settings": {"model_options": connection}},
        "/llm/providers/second": {"name": "模型测试", "config_ref": "#/profiles/secondary", "models": {}},
    }}
    if oauth:
        endpoint, protocol = CHATGPT_TEMPLATE
        connection.update(custom_llm_provider="chatgpt", api_mode={"protocol": protocol, "streaming": True},
                          auth={"type": "oauth", "method": "chatgpt"})
        assert (await preview.ainvoke(change))["reason"] == "invalid_setting"
        connection["endpoint"] = endpoint
    else:
        connection["api_key"] = ""
    created = await preview.ainvoke(change)
    assert (await apply.ainvoke({"preview_id": created["preview_id"]}))["saved"]
    before = source.read_bytes()
    action = {"model_action": {"action": "credential", "provider_id": "second"}}
    intent = await preview.ainvoke(action)
    args = {"preview_id": intent["preview_id"]}
    result = await apply.ainvoke(args)
    assert result["state"] == "user_action_required" and not result["verified"]
    assert ("codex login" if oauth else "设置 API 密钥") in result["entry"]
    assert "reference" not in result and "saved" not in result
    assert (await apply.ainvoke(args))["reason"] == "preview_invalid"
    assert source.read_bytes() == before


@pytest.mark.asyncio
async def test_assisted_settings_probe_rejects_changed_source(settings_call_context, monkeypatch):
    from app.agents.tools import settings

    service, source, context, _ = settings_call_context
    preview = await settings.create_preview_settings_tool(context).ainvoke({
        "model_action": {"action": "discover", "provider_id": "primary"},
    })
    args = {"preview_id": preview["preview_id"]}
    source.write_text(source.read_text() + "\n// 来源基线变化")
    monkeypatch.setattr(service, "discover_llm_models", lambda *_a, **_kw: pytest.fail("过期预览不能发起发现请求"))
    assert (await settings.create_apply_settings_tool(context).ainvoke(args))["reason"] == "source_baseline_conflict"


@pytest.mark.parametrize("proof", ["matched", "old_attempt", "missing", "old_request", "lost_and_failed_query"])
async def test_plugin_preparation_only_settles_rejection_for_original_identity(tmp_path, config_gateway, proof):
    root = tmp_path / "workspace"
    _initialize_workspace_config(root)
    binding = PluginBinding(package_id="probe.tools", plugin_id="probe", package_version="1.0.0",
                            workspace_id=load_or_create_workspace_id(root), enabled=True)
    service = ConfigService(config_dir=Path.cwd() / "configs", config_path=_write_workspace_config(tmp_path, _base_config()),
                            workspace_root=root)
    operation = WorkspacePluginApplyIdentity(
        binding=binding, apply_id="apply", attempt_id="attempt", candidate_id="candidate", candidate_revision="rev",
    )
    effects, paths = [], []

    def reply(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path.rsplit("/", 1)[1])
        if proof == "lost_and_failed_query":
            raise httpx.ReadError("lost", request=request)
        item = operation.model_dump(mode="json")
        if proof == "old_attempt":
            item["attempt_id"] = "stale"
        detail = {"code": "workspace_plugin_candidate_rejected", "operation": item, "message": "拒绝"}
        return httpx.Response(409, headers={"X-Request-ID": "old" if proof == "old_request" else request.headers["X-Request-ID"]},
                              json={"detail": "conflict" if proof == "missing" else detail})

    config_gateway(service, reply)
    with pytest.raises(ConfigConflictError if proof == "matched" else httpx.HTTPError):
        await service._apply_gateway_workspace_plugin_candidate(
            operation=operation, fencing_token="test-token", parameters={}, gateway_id=None, record=effects.append,
        )
    assert paths == (["apply-candidate", "candidate-receipt"] if proof == "lost_and_failed_query" else ["apply-candidate"])
    assert [effect["action"] for effect in effects] == (
        ["candidate-start-intent", "candidate-rejected"] if proof == "matched" else ["candidate-start-intent"]
    )


@pytest.mark.asyncio
async def test_assisted_field_reference_and_page_stay_with_original_source(settings_call_context):
    from app.agents.tools.settings import (
        create_read_settings_tool,
        create_search_settings_tool,
    )
    from app.services.infrastructure.config.setting_fields import search_source_fields

    service, source, context, _ = settings_call_context
    search, read = create_search_settings_tool(context), create_read_settings_tool(context)
    first = await search.ainvoke({"query": "automatic", "limit": 1})
    assert first["state"] == "partial" and first["sources"]["gateway"]["state"] == "unavailable"
    row, = first["items"]
    read_args = row["next_action"]["arguments"]
    target = read_args["target"]
    original = service.get_source_document(gateway_id=target["gateway_id"], source_key=target["source_key"])
    page = search_source_fields(original, "automatic", offset=0, limit=2)
    assert row["id"] == page.items[0].id and page.revision == read_args["revision"]
    assert (await read.ainvoke(read_args))["items"][0]["id"] == row["id"]
    more = first["sources"]["workspace"]["next_action"]["arguments"]
    second = await search.ainvoke(more)
    assert set(second["sources"]) == {"workspace"} and second["items"][0]["id"] == page.items[1].id
    source.write_text("// 文件基线变化\n" + source.read_text())
    for tool, args in ((read, read_args), (search, more)):
        assert (await tool.ainvoke(args))["reason"] == "source_baseline_conflict"


@pytest.mark.asyncio
async def test_assisted_context_requires_original_model_call_and_distinguishes_workspace_defaults(settings_call_context):
    from app.agents.tools.settings import create_read_settings_tool
    from app.core.job_context import (
        reset_current_model_plan_binding,
        set_current_model_plan_binding,
    )

    service, _, context, _ = settings_call_context
    service.set_workspace_default_agent("coder")
    service.set_workspace_default_model_plan("default", "other")
    service.set_workspace_default_model_plan("coder", "other")
    read = create_read_settings_tool(context)
    arguments = {"domain": "context", "identity": "current"}
    assert (await read.ainvoke(arguments))["actual_model"] is None
    token = set_current_model_plan_binding({
        "model_plan_id": "temporary", "config_revision": service.get_snapshot().revision,
        "models": [{"provider_id": "unavailable", "model_id": "preferred", "api_key": "never-return"},
                   {"provider_id": "primary", "model_id": "default"}],
    })
    try:
        context.settings_session.bind_issuing_model("issued", ("primary", "default"))
        context.invocation_context.require_model_call_id.return_value = "issued"
        result = await read.ainvoke(arguments)
        assert result["source"] == {"default_agent": "default", "agent_id": "default", "model_plan_id": "default"}
        assert result["workspace_overrides"] == {"default_agent": "coder", "agent_id": "default", "model_plan_id": "other"}
        assert result["thread"]["model_plan_id"] == "temporary"
        assert result["thread"]["primary"] == {"provider_id": "unavailable", "model_id": "preferred"}
        action = result["actual_model"]["next_action"]
        assert action["tool"] == "read_settings" and action["arguments"]["identity"] == "primary/default"
        details = await read.ainvoke(action["arguments"])
        assert details["model_info"]["supports_function_calling"] is True
        assert details["model_origins"] and "never-return" not in str(result) and "TEST_API_KEY" not in str(details)
        service.set_workspace_default_agent(None)
        changed = await read.ainvoke({**arguments, "identity": "coder"})
        assert changed["workspace_overrides"] == {"default_agent": None, "agent_id": "coder", "model_plan_id": "other"}
        assert changed["thread"] == result["thread"]
        context.invocation_context.require_model_call_id.return_value = "older"
        assert (await read.ainvoke(arguments))["actual_model"] is None
        assert (await read.ainvoke({**arguments, "target": {"gateway_id": "another"}}))["state"] == "rejected"
    finally:
        reset_current_model_plan_binding(token)
