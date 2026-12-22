from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest

import app.services.infrastructure.config_service.config_source_layers as source_layers
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore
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


def test_session_naming_inherits_model_and_overrides_mode_without_persisting_prompt(validation_files) -> None:
    inline, _schema, directory = validation_files
    defaults = read_jsonc_object(inline)
    defaults["settings"]["workspace"]["llm"]["tasks"]["session_naming"] = {
        "mode": "automatic", "model_plan_id": "default",
    }
    inline.write_text(json.dumps(defaults))
    user = directory / "workspace.jsonc"
    source = read_jsonc_object(user)
    source["settings"]["workspace"] = {"llm": {"tasks": {"session_naming": {"mode": "off"}}}}
    user.write_text(json.dumps(source))
    service = ConfigService(config_dir=directory, inline_config_path=inline, config_path=user)
    service.validate_workspace_config()
    settings = service.get_session_naming_settings()
    assert settings.mode == "off"
    assert settings.model_plan_id == "default"
    assert settings.input_scope == "latest_user_message"
    assert settings.instruction
    assert "instruction" not in service.get_snapshot().to_dict()["llm"]["tasks"]["session_naming"]


def test_session_naming_validates_enabled_reference_at_its_declaring_scope(validation_files) -> None:
    inline, _schema, directory = validation_files
    defaults = read_jsonc_object(inline)
    llm = defaults["settings"]["workspace"]["llm"]
    llm["tasks"]["session_naming"] = {"mode": "automatic", "model_plan_id": "workspace-only"}
    inline.write_text(json.dumps(defaults))
    user = directory / "workspace.jsonc"
    source = read_jsonc_object(user)
    source["settings"]["workspace"] = {"llm": {"model_plans": {"workspace-only": llm["model_plans"]["default"]}}}
    user.write_text(json.dumps(source))
    service = ConfigService(config_dir=directory, inline_config_path=inline, config_path=user)
    with pytest.raises(ValueError, match="会话命名必须选择在当前来源可用的模型方案"):
        service.validate_workspace_config()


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
