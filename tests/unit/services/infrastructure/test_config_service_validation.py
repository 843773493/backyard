from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest

import app.services.infrastructure.config_service.config_source_layers as source_layers
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore
from configs.inheritance.resolver import ConfigNodeValidationError
from configs.installer import (
    install_user_configuration,
    install_workspace_configuration,
)
from configs.runtime import read_jsonc_object
from tests.support.workspaces import write_model_fixture_inline


@pytest.fixture
def validation_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    inline = write_model_fixture_inline(tmp_path / "workspace_inline.jsonc")
    schema = tmp_path / "workspace_schema.jsonc"
    schema.write_bytes(Path("configs/workspace_schema.jsonc").read_bytes())
    install_user_configuration(config_root=tmp_path, profile="default")
    monkeypatch.setattr(source_layers, "get_user_workspace_schema_path", lambda: tmp_path / "absent.jsonc")
    return inline, schema, tmp_path


def _service_with_model_api_mode(
    validation_files,
    *,
    provider_api_mode: dict[str, object],
    model_settings: dict[str, object] | None = None,
) -> ConfigService:
    inline, _schema, directory = validation_files
    config = read_jsonc_object(inline)
    options = config["profiles"]["provider.primary"]["settings"]["model_options"]
    options["api_mode"] = provider_api_mode
    if model_settings is not None:
        config["profiles"]["model.primary.default"] = {
            "extends": "context:provider/primary", "settings": {"model_options": model_settings},
        }
        config["settings"]["workspace"]["llm"]["providers"]["primary"]["models"]["default"]["config_ref"] = "#/profiles/model.primary.default"
    inline.write_text(json.dumps(config), encoding="utf-8")
    return ConfigService(
        config_dir=directory,
        inline_config_path=inline,
        config_path=directory / "workspace.jsonc",
    )


@pytest.mark.parametrize("stored", [False, True])
@pytest.mark.parametrize("schema_reference", ["user_schema.jsonc", "missing.jsonc", "https://example.test/schema"])
def test_candidate_preserves_source_schema_precedence(
    validation_files,
    stored: bool,
    schema_reference: str,
) -> None:
    inline, schema, directory = validation_files
    user_schema = directory / "user_schema.jsonc"
    user_schema.write_bytes(schema.read_bytes())
    user = directory / "workspace.jsonc"
    user_text = json.dumps({
        "$schema": schema_reference, "config_version": 7,
        "extends": "builtin:workspace", "settings": {},
    })
    user.write_text(user_text)
    # 子节点的 schema 引用不取代当前 Workspace owner 的 schema 选择。
    (directory / "workspace_local.jsonc").write_text(json.dumps({
        "$schema": "local_schema.jsonc", "config_version": 7,
        "extends": "user:workspace", "settings": {},
    }))
    (directory / "local_schema.jsonc").write_text(json.dumps({"not": {}}))
    root = directory / "workspace"
    root.mkdir()
    install_workspace_configuration(workspace_root=root)
    store = WorkspaceStateStore(workspace_root=root) if stored else None
    try:
        service = ConfigService(
            config_dir=directory,
            inline_config_path=inline,
            config_path=user,
            workspace_root=root,
            workspace_state_store=store,
        )
        snapshot = service.get_snapshot()
        expected = user_schema if not stored and schema_reference == user_schema.name else schema
        assert snapshot.schema_path == expected
    finally:
        if store is not None:
            store.close()


def test_missing_schema_reports_resolution_failure_without_native_paths(validation_files) -> None:
    inline, schema, directory = validation_files
    schema.unlink()
    service = ConfigService(config_dir=directory, inline_config_path=inline,
        config_path=directory / "workspace.jsonc")
    with pytest.raises(FileNotFoundError, match="Workspace 配置 schema 不存在") as failure:
        service.get_snapshot()
    assert str(directory) not in str(failure.value)
    assert isinstance(failure.value.__cause__, FileNotFoundError)
    assert str(schema) in str(failure.value.__cause__)


@pytest.fixture
def derived_task_config(validation_files):
    inline, _schema, directory = validation_files
    user = directory / "workspace.jsonc"

    def configure(tasks, *, user_override=None):
        defaults = read_jsonc_object(inline)
        defaults["settings"]["workspace"]["agents"]["default"]["derived_tasks"] = tasks
        inline.write_text(json.dumps(defaults))
        if user_override is not None:
            source = read_jsonc_object(user)
            source["settings"]["workspace"] = user_override
            user.write_text(json.dumps(source))
        return ConfigService(config_dir=directory, inline_config_path=inline, config_path=user)

    return configure


def test_derived_authorization_requires_unbroken_retained_events_after_reopen(validation_files) -> None:
    inline, _, directory = validation_files
    root = directory / "workspace"
    root.mkdir()
    install_workspace_configuration(workspace_root=root)
    path = (("agents", "default", "derived_tasks", "composer_predictions"),)
    store = WorkspaceStateStore(workspace_root=root)
    try:
        service = ConfigService(config_dir=directory, inline_config_path=inline, config_path=directory / "workspace.jsonc",
                                workspace_root=root, workspace_state_store=store)
        cursor = service.derived_authorization_cursor()
        assert cursor == 0
        for event_id, pointer in (("revoke", "/agents/default/derived_tasks/composer_predictions/enabled"),
                                  ("unrelated", "/ui/ignored_paths")):
            store.append_config_event(
                event_id=event_id, config_domain="workspace", candidate_id=None, attempt_id=None, apply_id=None,
                idempotency_key=None, commit_revision=None, active_revision=None, pending_revision=None, source="test",
                result="applied", changed_paths=(pointer,), applied_paths=(pointer,),
            )
        assert not service.derived_authorization_continuous(cursor, path)
        assert service.derived_authorization_continuous(cursor + 1, path)
        with store.connection() as connection:
            connection.execute("UPDATE config_events SET occurred_at='2000-01-01' WHERE event_id='revoke'")
        assert store.prune_config_events(config_domain="workspace") == 1
    finally:
        store.close()

    store = WorkspaceStateStore(workspace_root=root)
    try:
        restarted = ConfigService(config_dir=directory, inline_config_path=inline, config_path=directory / "workspace.jsonc",
                                  workspace_root=root, workspace_state_store=store)
        assert store.config_event_high_water() == 2
        assert not restarted.derived_authorization_continuous(cursor, path)
        assert restarted.derived_authorization_continuous(cursor + 1, path)
    finally:
        store.close()


def test_derived_task_definitions_cover_schema() -> None:
    from app.services.infrastructure.config.derived_tasks import DERIVED_TASKS

    definitions = read_jsonc_object(Path("configs/workspace_schema.jsonc"))["$defs"]

    def tasks(node, path=()):
        if "$ref" in node:
            node = definitions[node["$ref"].split("/")[-1]]
        fields = node.get("properties", {})
        if "model_plan_id" in fields:
            assert fields["enabled"]["default"] is False
            yield path, set(fields)
        else:
            for key, child in fields.items():
                yield from tasks(child, (*path, key))

    assert dict(tasks(definitions["agentDerivedTasks"])) == {
        task.path: set(task.fields) for task in DERIVED_TASKS.values()
    }


def test_agent_derived_tasks_inherit_each_field_and_keep_agent_identity(derived_task_config) -> None:
    service = derived_task_config({
        "session_naming": {
            "suggestion": {"enabled": True},
            "automatic": {"enabled": True, "model_plan_id": "default"},
        },
        "context_compaction": {
            "idle": {
                "enabled": True,
                "model_plan_id": "default",
                "quiet_after": "01:02:03",
                "trigger": "at_deadline",
            },
        },
    }, user_override={
        "agents": {"default": {"derived_tasks": {"session_naming": {"automatic": {"enabled": False}}}}},
    })
    service.validate_workspace_config()
    tasks = service.get_agent_derived_tasks("default")
    assert tasks.session_naming.suggestion.enabled
    assert tasks.session_naming.suggestion.model_plan_id is None
    assert not tasks.session_naming.automatic.enabled
    assert tasks.session_naming.automatic.model_plan_id == "default"
    assert tasks.session_naming.input_scope == "latest_user_message"
    assert tasks.session_naming.instruction
    assert tasks.idle_compaction.quiet_seconds == 93780
    assert tasks.idle_compaction.trigger == "at_deadline"
    other_agent = next(agent for agent in service.list_agents() if agent != "default")
    other_tasks = service.get_agent_derived_tasks(other_agent)
    assert not other_tasks.session_naming.suggestion.enabled
    assert not other_tasks.session_naming.automatic.enabled
    assert not other_tasks.idle_compaction.model.enabled
    assert other_tasks.idle_compaction.quiet_seconds == 3600
    assert not other_tasks.composer_predictions.enabled
    assert "instruction" not in service.get_snapshot().to_dict()["agents"]["default"]["derived_tasks"]["session_naming"]


@pytest.mark.parametrize(("tasks", "field"), [
    ({"composer_predictions": {"enabled": False, "model_plan_id": "unavailable"}}, r"composer_predictions/model_plan_id"),
    ({"session_naming": {"automatic": {"enabled": True, "model_plan_id": "unavailable"}}},
     r"session_naming/automatic/model_plan_id"),
    ({"context_compaction": {"idle": {"enabled": True, "model_plan_id": "missing"}}},
     r"context_compaction/idle/model_plan_id"),
    ({"session_naming": {"instruction": "界" * 683}}, r"session_naming/instruction"),
])
def test_agent_derived_tasks_validate_declaring_scope(derived_task_config, tasks, field) -> None:
    service = derived_task_config(tasks)
    with pytest.raises(ValueError, match=f"field=/agents/default/derived_tasks/{field}"):
        service.validate_workspace_config()


@pytest.mark.parametrize("duration", ["00:00:00", "00:24:00", "00:00:60", "0:01:00", "００:０１:００", "00:01:00\n"])
def test_agent_derived_tasks_reject_invalid_idle_duration(derived_task_config, duration) -> None:
    service = derived_task_config({"context_compaction": {"idle": {"quiet_after": duration}}})
    with pytest.raises(ValueError, match="配置节点校验失败") as failure:
        service.validate_workspace_config()
    assert isinstance(failure.value.__cause__, jsonschema.ValidationError)
    assert failure.value.__cause__.path[-1] == "quiet_after"


@pytest.mark.parametrize("mode", ["off", "manual", "automatic"])
def test_workspace_config_rejects_retired_naming_policy_without_rewriting(derived_task_config, validation_files, mode) -> None:
    _, _, directory = validation_files
    service = derived_task_config({}, user_override={"llm": {"tasks": {"session_naming": {"mode": mode}}}})
    source = directory / "workspace.jsonc"
    original = source.read_bytes()
    with pytest.raises(ConfigNodeValidationError) as failure:
        service.validate_workspace_config()
    issue, = failure.value.issues
    assert failure.value.source_uri.endswith("/workspace_local_mutable_override")
    assert issue["code"] == "additionalProperties"
    assert issue["path"] == ["workspace", "llm", "<extra>"]
    assert isinstance(failure.value.__cause__, jsonschema.ValidationError)
    assert list(failure.value.__cause__.path)[-1] == "llm"
    assert "tasks" in failure.value.__cause__.message
    assert source.read_bytes() == original


def test_workspace_startup_rejects_invalid_schema_without_echoing_source(validation_files) -> None:
    inline, schema_path, directory = validation_files
    schema = read_jsonc_object(schema_path)
    marker = str(directory / "secret-marker")
    schema["type"] = marker
    schema_path.write_text(json.dumps(schema))
    service = ConfigService(config_dir=directory, inline_config_path=inline,
        config_path=directory / "workspace.jsonc")
    with pytest.raises(ValueError, match="stage=schema") as failure:
        service.validate_workspace_config()
    assert "secret-marker" not in str(failure.value)
    assert str(directory) not in str(failure.value)
    assert isinstance(failure.value.__cause__, jsonschema.SchemaError)
    assert failure.value.__cause__.instance == marker


def test_shadow_schema_validation_rejects_without_echoing_config(validation_files) -> None:
    inline, _schema_path, directory = validation_files
    service = ConfigService(config_dir=directory, inline_config_path=inline,
        config_path=directory / "workspace.jsonc")
    service.validate_workspace_config()
    snapshot = service.get_snapshot()
    config = snapshot.to_dict()
    config["llm"]["providers"]["primary"]["models"]["default"]["model"] = {
        "secret": str(directory / "secret-marker"),
    }
    with pytest.raises(ValueError, match="stage=config") as failure:
        service._validate_shadow_config(config)
    assert "secret-marker" not in str(failure.value)
    assert str(directory) not in str(failure.value)
    assert isinstance(failure.value.__cause__, jsonschema.ValidationError)
    assert failure.value.__cause__.validator == "type"
    assert service.get_snapshot() is snapshot


def test_config_admission_resolves_model_protocol_override(validation_files) -> None:
    service = _service_with_model_api_mode(
        validation_files,
        provider_api_mode={
            "protocol": "chat_completions",
            "model_info": {"supports_reasoning": True},
            "supports_reasoning": {"reasoning_content": True},
        },
        model_settings={
            "custom_llm_provider": "anthropic",
            "api_mode": {
                "protocol": "anthropic_messages",
                "model_info": {"supports_reasoning": True},
                "supports_reasoning": {
                    "thinking_blocks": {"thinking": True, "redacted_thinking": False}
                },
            },
        },
    )

    service.validate_workspace_config()


def test_config_admission_rejects_provider_fragment_invalid_for_resolved_protocol(
    validation_files,
) -> None:
    service = _service_with_model_api_mode(
        validation_files,
        provider_api_mode={
            "protocol": "responses",
            "model_info": {"supports_reasoning": True},
            "supports_reasoning": {"reasoning_content": True},
        },
    )

    with pytest.raises(ValueError, match="reasoning_content"):
        service.validate_workspace_config()
