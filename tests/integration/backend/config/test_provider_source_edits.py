"""Provider／Agent 定义经原来源 HTTP 预检、CAS 与真实配置 owner 提交。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from app.api import config as config_api
from app.api.agents import model_plans_router
from app.api.deps import get_config_service, verify_local_token
from app.core.mounted_workspaces import MountedWorkspace
from app.core.trace_middleware import TraceMiddleware
from app.core.workspace_identity import load_or_create_workspace_id
from app.main import workspace_http_exception_handler
from app.schemas.internal_v2.model_reference import ModelReferenceDTO
from app.services.infrastructure.config import ConfigRestartRequiredError
from app.services.infrastructure.config.source_document import parse_source_text
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore
from configs.installer import install_user_configuration
from tests.harness.python.run_context import TestRunContext
from tests.support.workspaces import prepare_default_test_workspace

SOURCE = "workspace_mutable_override"
GATEWAY = "gateway_" + "7" * 32
URL = f"/api/v1/config/sources/{SOURCE}"
PRIMARY = {"provider_id": "edit-primary", "model_id": "main"}
FALLBACK = {"provider_id": "edit-fallback", "model_id": "main"}


@dataclass(frozen=True)
class ProviderCase:
    client: AsyncClient
    service: ConfigService
    source: Path
    workspace: Path
    app: FastAPI

    async def document(self, *, url: str = URL, key: str | None = None) -> dict:
        response = await self.client.get(url, params={"idempotency_key": key} if key else {})
        assert response.status_code == 200, response.text
        assert response.headers["X-Request-ID"] == response.json()["request_id"] == "provider-edit"
        return response.json()["data"]

    async def save(self, payload: dict, key: str, *, url: str = URL) -> dict:
        document = await self.document(url=url)
        request = _request(document, payload, key)
        preview = await self.client.post(url + "/preflight", json=request)
        assert preview.status_code == 200, preview.text
        saved = await self.client.put(url, json=request)
        assert saved.status_code == 200, saved.text
        assert saved.headers["X-Request-ID"] == saved.json()["request_id"] == "provider-edit"
        assert saved.json()["data"]["edit"]["source_saved"]
        return saved.json()["data"]


@pytest.fixture
async def provider_case(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AsyncIterator[ProviderCase]:
    context = TestRunContext.from_test_file(Path(__file__)).prepare()
    workspace = prepare_default_test_workspace(
        workspace_root=context.workspace_root,
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
    )
    load_or_create_workspace_id(workspace)
    monkeypatch.delenv("PROVIDER_SOURCE_UNSET_KEY", raising=False)
    options = {name: {
        "endpoint": f"https://{name}.example/v1", "custom_llm_provider": "openai",
        "api_key": "secret:sec_" + "1" * 32,
        "api_mode": {"protocol": "chat_completions", "model_info": {
            "supports_function_calling": True, "supports_reasoning": False,
        }, "supports_reasoning": {"reasoning_content": False}},
    } for name in ("unused", "primary", "fallback")}
    options["fallback"]["api_key"] = "${PROVIDER_SOURCE_UNSET_KEY}"
    providers = {f"edit-{name}": {"config_ref": f"#/profiles/{name}",
        "models": {"main": {"model": f"{name}-model", "config_ref": f"context:provider/edit-{name}"}}}
        for name in options}
    payload = {"config_version": 7, "extends": "builtin:workspace", "settings": {"workspace": {
        "llm": {"providers": providers, "model_plans": {
            "edit-main": {"name": "编辑测试", "primary": PRIMARY, "fallbacks": [FALLBACK]},
        }}, "default_agent": "default",
        "agents": {"default": {"name": "Default", "instructions": {"system_prompt": "test"},
            "model_plan_id": "edit-main"},
            **{name: {"model_plan_id": "edit-main"} for name in ("coder", "reviewer", "researcher")}}}},
        "profiles": {name: {"extends": "context:workspace", "settings": {"model_options": value}}
            for name, value in options.items()}}
    install_user_configuration(config_root=tmp_path, profile="default", workspace_root=workspace)
    source = tmp_path / "workspace.jsonc"
    source.write_text("// 保留来源注释\n" + json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with WorkspaceStateStore(workspace_root=workspace) as store:
        service = ConfigService(config_dir=Path.cwd() / "configs", config_path=source,
                                workspace_root=workspace, workspace_state_store=store)
        app = FastAPI()
        app.add_middleware(TraceMiddleware)
        app.exception_handler(HTTPException)(workspace_http_exception_handler)
        app.include_router(config_api.router, prefix="/api/v1")
        app.include_router(model_plans_router, prefix="/api/v1/workspaces/{workspace_id}")
        app.dependency_overrides[verify_local_token] = lambda: "test-token"
        app.dependency_overrides[get_config_service] = lambda: service
        try:
            service.validate_workspace_config()
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                                   headers={"X-Backyard-Gateway-Id": GATEWAY, "X-Request-ID": "provider-edit"}) as client:
                yield ProviderCase(client, service, source, workspace, app)
        finally:
            await service.close()


def _request(document: dict, payload: dict[str, object], key: str) -> dict:
    return {"gateway_id": document["gateway_id"], "workspace_id": document["workspace_id"],
            "source_key": document["source_key"], "jsonc": "// 保留来源注释\n" + json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            "base_file_digest": document["file_digest"], "base_layer_revision": document["layer_revision"],
            "base_layer_digest": document["layer_digest"], "expected_active_revision": document["active_revision"],
            "expected_active_digest": document["active_digest"], "idempotency_key": key}


async def test_voice_settings_source_inheritance_and_cas(provider_case: ProviderCase, monkeypatch: pytest.MonkeyPatch) -> None:
    case = provider_case
    monkeypatch.delenv("TEST_VOICE_API_KEY", raising=False)
    document = await case.document()
    payload = parse_source_text(document["jsonc"])
    workspace = payload["settings"]["workspace"]
    voice_ref = {"provider_id": "edit-voice", "model_id": "main"}
    workspace["voice"] = {"transcription": {"model": voice_ref}}
    workspace["llm"]["providers"]["edit-voice"] = {"config_ref": "#/profiles/voice-provider", "models": {"main": {
        "model": "voice-source-test", "config_ref": "#/profiles/voice-model",
    }}}
    payload["profiles"].update({
        "voice-provider": {"extends": "context:workspace", "settings": {"model_options": {
            "custom_llm_provider": "openai", "endpoint": "https://voice.example/v1", "api_key": "${TEST_VOICE_API_KEY}",
        }}},
        "voice-model": {"extends": "context:provider/edit-voice", "settings": {"model_options": {
            "mode": "audio_transcription", "supported_endpoints": ["/v1/audio/transcriptions"],
        }}},
    })
    preview = await case.client.post(URL + "/preflight", params=voice_ref, json=_request(document, payload, "preview-voice"))
    assert preview.status_code == 200, preview.text
    preview_data = preview.json()["data"]
    assert any(model["model_ref"] == voice_ref and not model["voice"]["coding"] for model in preview_data["voice_models"])
    assert preview_data["model_options"]["voice"]["transcription_status"] == "available"
    assert "api_mode" not in preview_data["model_options"]["options"]
    assert preview_data["active_model_options"] is None
    await case.save(payload, "set-parent-voice")

    async def effective() -> dict:
        response = await case.client.get("/api/v1/config")
        assert response.status_code == 200, response.text
        return response.json()["data"]["voice"]["transcription"]

    assert await effective() == {"model": voice_ref, "status": "available", "reason": None}
    plans = await case.client.get(f"/api/v1/workspaces/{document['workspace_id']}/model-plans", params={"include_models": "true"})
    assert plans.status_code == 200, plans.text
    data = plans.json()["data"]
    assert voice_ref in [model["model_ref"] for model in data["voice_models"]]
    assert voice_ref not in [model["model_ref"] for model in data["configured_models"]]
    assert case.service.get_llm_model(ModelReferenceDTO.model_validate(PRIMARY))["model"] == "primary-model"
    with pytest.raises(ValueError, match="TEST_VOICE_API_KEY 未设置"):
        await case.service.prepare_voice_model("transcription")
    monkeypatch.setenv("TEST_VOICE_API_KEY", "isolated-unit-token")
    assert (await case.service.prepare_voice_model("transcription"))["api_key"] == "isolated-unit-token"

    workspace_url = "/api/v1/config/sources/workspace_root_mutable_override"
    workspace_document = await case.document(url=workspace_url)
    draft = parse_source_text(workspace_document["jsonc"])
    draft.setdefault("settings", {}).setdefault("workspace", {})["voice"] = {"transcription": {"model": None}}
    invalid = deepcopy(draft)
    invalid["settings"]["workspace"]["voice"]["transcription"]["model"] = {"provider_id": "edit-voice"}
    incomplete = await case.client.post(workspace_url + "/preflight", json=_request(workspace_document, invalid, "partial-reference"))
    assert incomplete.status_code == 422, incomplete.text

    stale = _request(workspace_document, draft, "stale-voice")
    await case.save(draft, "disable-workspace-voice", url=workspace_url)
    assert await effective() == {"model": None, "status": "disabled", "reason": None}
    conflict = await case.client.put(workspace_url, json=stale)
    assert conflict.status_code == 409, conflict.text
    del draft["settings"]["workspace"]["voice"]["transcription"]["model"]
    await case.save(draft, "inherit-workspace-voice", url=workspace_url)
    assert await effective() == {"model": voice_ref, "status": "available", "reason": None}


async def test_source_validation_delivers_safe_issues_with_original_source_uri(
    provider_case: ProviderCase,
) -> None:
    case = provider_case
    document = await case.document()
    original, active = case.source.read_bytes(), case.service.get_snapshot()
    source_uri = next(node["source_uri"] for node in document["nodes"] if node["source_key"] == SOURCE)
    for validation_kind in ("document", "options", "extra"):
        payload = parse_source_text(document["jsonc"])
        if validation_kind == "document":
            payload["profiles"]["field.with.dot/and.slash"] = {"extends": 7, "settings": {}}
            expected = ["profiles", "field.with.dot/and.slash", "extends"]
        elif validation_kind == "options":
            payload["profiles"]["primary"]["settings"]["model_options"].pop("endpoint")
            expected = ["model_options"]
        else:
            payload["private-extra-field"] = "private-input"
            expected = ["<extra>"]
        request = _request(document, payload, "source-path-" + validation_kind)
        for method, suffix in (("POST", "/preflight"), ("PUT", "")):
            response = await case.client.request(method, URL + suffix, json=request)
            assert response.status_code == 422, response.text
            result = response.json()
            assert response.headers["X-Request-ID"] == result["request_id"] == "provider-edit"
            detail = result["detail"]
            assert detail["message"].startswith("配置节点校验失败:")
            assert detail["details"]["source_uri"] == source_uri
            assert "cause" not in detail["details"]
            issue, = detail["details"]["issues"]
            assert issue["path"] == expected
            assert issue["path_exact"] is (validation_kind == "document")
            assert "private-extra-field" not in response.text and "private-input" not in response.text
    assert case.source.read_bytes() == original and case.service.get_snapshot() is active


async def test_context_window_round_trips_source_and_removing_model_override_restores_provider(
    provider_case: ProviderCase,
) -> None:
    case = provider_case
    payload = parse_source_text((await case.document())["jsonc"])
    payload["profiles"]["primary"]["settings"]["model_options"]["api_mode"]["model_info"].update(
        max_input_tokens=64000, context_window=128000,
    )
    payload["profiles"]["capacity-model"] = {"extends": "context:provider/edit-primary", "settings": {
        "model_options": {"api_mode": {"model_info": {"context_window": 96000}}},
    }}
    payload["settings"]["workspace"]["llm"]["providers"]["edit-primary"]["models"]["main"]["config_ref"] = "#/profiles/capacity-model"
    for override, expected in ((True, 96000), (False, 128000)):
        if not override:
            payload["profiles"]["capacity-model"]["settings"]["model_options"]["api_mode"]["model_info"].pop("context_window")
        saved = await case.save(payload, f"context-window-{override}")
        assert saved["edit"]["state"] == "active"
        document = await case.document()
        persisted = parse_source_text(document["jsonc"])
        assert persisted == parse_source_text(case.source.read_text(encoding="utf-8"))
        local = persisted["profiles"]["capacity-model"]["settings"]["model_options"]["api_mode"]["model_info"]
        assert local == ({"context_window": 96000} if override else {})
        response = await case.client.post(URL + "/preflight", params=PRIMARY,
            json=_request(document, persisted, f"inspect-context-window-{override}"))
        assert response.status_code == 200, response.text
        result = response.json()["data"]
        for projection in ("model_options", "active_model_options"):
            options = result[projection]["options"]
            assert options["api_mode"]["model_info"]["context_window"] == expected
            assert options["api_mode"]["model_info"]["max_input_tokens"] == 64000
            assert not {"max_tokens", "max_completion_tokens", "max_output_tokens"}.intersection(
                options.get("request_options", {}).get("parameters", {}),
            )


async def test_agent_source_crud_and_remove_override_reveal_lower_definition(
    provider_case: ProviderCase,
) -> None:
    case = provider_case
    document = await case.document()
    payload = parse_source_text(document["jsonc"])
    # deep_agent 是普通稳定 ID，不能被历史别名改绑到 default。
    payload["settings"]["workspace"]["agents"]["deep_agent"] = {
        "name": "来源 Agent", "instructions": {"system_prompt": "用户来源提示词"},
        "model_plan_id": "edit-main",
    }
    await case.save(payload, "agent-create")
    assert case.service.validate_agent_id("deep_agent") == "deep_agent"
    original = case.service.get_snapshot()
    runtime = case.service.get_agent_runtime_config("deep_agent")
    assert runtime["system_prompt"] == "用户来源提示词"
    assert [(model["provider_id"], model["model_id"]) for model in runtime["models"]] == [("edit-primary", "main"), ("edit-fallback", "main")]

    workspace_url = "/api/v1/config/sources/workspace_root_mutable_override"
    override = {"config_version": 7, "extends": "user:workspace_local", "settings": {"workspace": {"agents": {"deep_agent": {
        "name": "本工作区显示名", "instructions": {"system_prompt": "本工作区提示词"},
    }}}}}
    saved = await case.save(override, "agent-override", url=workspace_url)
    assert saved["effective"]["agents"]["deep_agent"]["name"] == "本工作区显示名"
    assert saved["effective"]["agents"]["deep_agent"]["model_plan_id"] == "edit-main"
    assert parse_source_text(case.source.read_text())["settings"]["workspace"]["agents"]["deep_agent"]["name"] == "来源 Agent"

    # 删除仅作用于选定层，不写 tombstone，也不删除下层定义。
    override["settings"]["workspace"]["agents"].pop("deep_agent")
    restored = await case.save(override, "agent-restore-inheritance", url=workspace_url)
    assert "deep_agent" not in parse_source_text(restored["jsonc"])["settings"]["workspace"]["agents"]
    assert restored["effective"]["agents"]["deep_agent"]["instructions"]["system_prompt"] == "用户来源提示词"

    document = await case.document()
    payload = parse_source_text(document["jsonc"])
    payload["settings"]["workspace"]["agents"]["deep_agent"]["name"] = "可编辑显示名"
    edited = await case.save(payload, "agent-edit-name")
    assert edited["effective"]["agents"]["deep_agent"]["name"] == "可编辑显示名"
    payload = parse_source_text(edited["jsonc"])
    payload["settings"]["workspace"]["agents"].pop("deep_agent")
    removed = await case.save(payload, "agent-remove-definition")
    assert "deep_agent" not in removed["effective"]["agents"]
    for resolve in (case.service.validate_agent_id, case.service.get_agent_runtime_config,
                    case.service.resolve_new_session_agent_id):
        with pytest.raises(ValueError, match="agent deep_agent 不存在"):
            resolve("deep_agent")
    # 已持有的执行快照仍由原 owner 提供；删除不改写旧快照。
    with case.service.use_snapshot(original):
        assert case.service.get_agent_runtime_config("deep_agent")["system_prompt"] == "用户来源提示词"


@pytest.mark.parametrize("reference", ["config-default", "workspace-default", "workspace-model"])
async def test_agent_remove_rejects_current_defaults_without_writing_source(
    provider_case: ProviderCase, reference: str,
) -> None:
    case = provider_case
    payload = parse_source_text((await case.document())["jsonc"])
    payload["settings"]["workspace"]["agents"]["custom_agent"] = {
        "name": "默认值引用测试", "instructions": {"system_prompt": "独立定义"},
        "model_plan_id": "edit-main",
    }
    if reference == "config-default":
        payload["settings"]["workspace"]["default_agent"] = "custom_agent"
    await case.save(payload, "agent-with-default")
    if reference == "workspace-default":
        case.service.set_workspace_default_agent("custom_agent")
    elif reference == "workspace-model":
        case.service.set_workspace_default_model_plan("custom_agent", "edit-main")
    document = await case.document()
    payload = parse_source_text(document["jsonc"])
    payload["settings"]["workspace"]["agents"].pop("custom_agent")
    request = _request(document, payload, "agent-remove-rejected")
    original = case.source.read_bytes()
    active = case.service.get_snapshot()
    for method, suffix in (("POST", "/preflight"), ("PUT", "")):
        response = await case.client.request(method, URL + suffix, json=request)
        assert response.status_code == 422, response.text
        assert response.headers["X-Request-ID"] == response.json()["request_id"] == "provider-edit"
    assert case.source.read_bytes() == original and case.service.get_snapshot() is active
    assert (await case.document(key="agent-remove-rejected"))["edit"] is None


async def test_provider_reorder_create_remove_and_cas_share_original_source_writer(provider_case: ProviderCase) -> None:
    case = provider_case
    document = await case.document()
    nodes = document["nodes"]
    assert len({node["node_id"] for node in nodes}) == len(nodes)
    assert all(node["parent_id"] is None or any(parent["node_id"] == node["parent_id"] for parent in nodes) for node in nodes)
    profiles = [node for node in nodes if node["source_key"] == SOURCE and node["definition_path"].startswith("/profiles/")]
    assert {node["definition_path"] for node in profiles} == {"/profiles/primary", "/profiles/fallback", "/profiles/unused"}
    payload = parse_source_text(document["jsonc"])
    # 未展开的缺失环境凭据不应阻止定义管理。
    providers = payload["settings"]["workspace"]["llm"]["providers"]
    providers.pop("edit-unused")
    payload["settings"]["workspace"]["llm"]["providers"] = {name: providers[name] for name in ("edit-fallback", "edit-primary")}
    original = case.source.read_bytes()
    request = _request(document, payload, "provider-reorder")
    preview = await case.client.post(URL + "/preflight", json=request)
    assert preview.status_code == 200, preview.text
    assert case.source.read_bytes() == original
    saved = await case.client.put(URL, json=request)
    assert saved.status_code == 200, saved.text
    assert saved.headers["X-Request-ID"] == saved.json()["request_id"] == "provider-edit"
    assert saved.json()["data"]["edit"]["state"] == "active"
    assert "secret:sec_" + "1" * 32 in saved.text and "${PROVIDER_SOURCE_UNSET_KEY}" in saved.text
    raw = case.source.read_text()
    assert raw.startswith("// 保留来源注释\n")
    assert list(parse_source_text(raw)["settings"]["workspace"]["llm"]["providers"]) == ["edit-fallback", "edit-primary"]
    assert parse_source_text(raw)["profiles"]["primary"]["settings"]["model_options"]["api_key"] == "secret:sec_" + "1" * 32
    repeated = await case.client.put(URL, json=request)
    assert repeated.status_code == 200 and repeated.json()["data"]["edit"] == saved.json()["data"]["edit"]
    stale = await case.client.put(URL, json={**request, "idempotency_key": "provider-stale"})
    assert stale.status_code == 409 and case.source.read_text() == raw
    document = await case.document()
    payload = parse_source_text(document["jsonc"])
    payload["settings"]["workspace"]["llm"]["providers"]["created"] = deepcopy(payload["settings"]["workspace"]["llm"]["providers"]["edit-primary"])
    created = await case.client.put(URL, json=_request(document, payload, "provider-create"))
    assert created.status_code == 200, created.text
    document = await case.document()
    payload = parse_source_text(document["jsonc"])
    assert list(payload["settings"]["workspace"]["llm"]["providers"]) == ["edit-fallback", "edit-primary", "created"]
    payload["settings"]["workspace"]["llm"]["providers"].pop("created")
    removed = await case.client.put(URL, json=_request(document, payload, "provider-remove"))
    assert removed.status_code == 200, removed.text
    assert "created" not in parse_source_text(case.source.read_text())["settings"]["workspace"]["llm"]["providers"]


async def test_public_secret_reference_can_follow_endpoint_edit_and_source_copy(
    provider_case: ProviderCase,
) -> None:
    case = provider_case
    payload = parse_source_text((await case.document())["jsonc"])
    options = payload["profiles"]["primary"]["settings"]["model_options"]
    reference = options["api_key"]
    options["endpoint"] = "https://changed.example/v1"
    await case.save(payload, "provider-endpoint-change")
    assert case.service.get_llm_model(PRIMARY)["api_key"] == reference

    workspace_url = "/api/v1/config/sources/workspace_root_mutable_override"
    document = await case.document(url=workspace_url)
    draft = parse_source_text(document["jsonc"])
    request = _request(document, draft, "provider-copy-draft")
    params = {"provider_id": "edit-primary", "name": "副本"}
    original_source = case.source.read_bytes()
    preview = await case.client.post(workspace_url + "/definition-copy", params=params, json=request)
    assert preview.status_code == 200, preview.text
    copy = preview.json()["data"]
    copy_id = copy["provider_id"]
    assert copy_id != "edit-primary"
    assert (await case.document(url=workspace_url))["jsonc"] == document["jsonc"]
    for edit in copy["edits"]:
        parent = draft
        for part in edit["path"][:-1]:
            parent = parent.setdefault(part, {})
        parent[edit["path"][-1]] = edit["value"]
    definition = draft["settings"]["workspace"]["llm"]["providers"][copy_id]
    assert draft["profiles"][definition["models"]["main"]["config_ref"].split("/")[-1]]["extends"] == f"context:provider/{copy_id}"
    assert draft["profiles"][definition["config_ref"].split("/")[-1]]["settings"]["model_options"]["api_key"] == reference
    await case.save(draft, "provider-copy-reference", url=workspace_url)
    assert case.service.get_llm_model({"provider_id": copy_id, "model_id": "main"})["api_key"] == reference
    assert case.source.read_bytes() == original_source

    document = await case.document(url=workspace_url)
    draft = parse_source_text(document["jsonc"])
    model_copy = await case.client.post(workspace_url + "/definition-copy",
        params={"provider_id": copy_id, "model_id": "main", "name": "other-preset"},
        json=_request(document, draft, "model-copy-draft"))
    assert model_copy.status_code == 200, model_copy.text
    model_preview = model_copy.json()["data"]
    assert (model_preview["provider_id"], model_preview["model_id"]) == (copy_id, "other-preset")
    profile_edit, model_edit = model_preview["edits"]
    assert profile_edit["value"] == {"extends": f"context:provider/{copy_id}", "settings": {}}
    assert model_edit["path"][-3:] == [copy_id, "models", "other-preset"]
    assert model_edit["value"] == {"model": "primary-model", "name": "other-preset",
                                     "config_ref": "#/profiles/" + profile_edit["path"][-1]}

    provider_profile = definition["config_ref"].split("/")[-1]
    draft["profiles"][provider_profile]["settings"]["model_options"]["request_options"] = {
        "default_headers": {"X-Test": "private-copy-header"},
    }
    refused = await case.client.post(workspace_url + "/definition-copy",
        params={"provider_id": copy_id, "name": "拒绝复制"},
        json=_request(document, draft, "blocked-copy-draft"))
    assert refused.status_code == 422, refused.text
    assert "字面凭据" in refused.text
    assert "private-copy-header" not in refused.text


async def test_selected_model_preflight_reports_values_and_both_origins_without_saving(
    provider_case: ProviderCase,
) -> None:
    case = provider_case
    payload = parse_source_text((await case.document())["jsonc"])
    provider = payload["settings"]["workspace"]["llm"]["providers"]["edit-primary"]
    payload["profiles"]["primary"]["settings"]["model_options"]["request_options"] = {"parameters": {"temperature": 0.8, "top_p": 0.9, "max_tokens": 128},
                                                "default_headers": {"X-Route": "lower"}}
    provider["models"]["main"]["config_ref"] = "#/profiles/model-main"
    payload["profiles"]["model-main"] = {"extends": "context:provider/edit-primary", "settings": {"model_options": {
        "request_options": {"parameters": {"temperature": 0.25}},
        "api_mode": {"supports_reasoning": {}},
    }}}
    await case.save(payload, "inspection-lower-source")
    workspace_url = "/api/v1/config/sources/workspace_root_mutable_override"
    document = await case.document(url=workspace_url)
    draft = {"config_version": 7, "extends": "user:workspace_local", "settings": {"workspace": {
        "llm": {"providers": {"edit-primary": {"config_ref": "#/profiles/draft-provider",
            "models": {"main": {"config_ref": "#/profiles/draft-model"}},
        }}}}}, "profiles": {
        "draft-provider": {"extends": "user:workspace#/profiles/primary", "settings": {"model_options": {
            "request_options": {"parameters": {"temperature": 0, "max_output_tokens": 64},
                                           "default_headers": {"x-ROUTE": "draft"}}},
        }},
        "draft-model": {"extends": "user:workspace#/profiles/model-main", "settings": {"model_options": {"request_options": {"parameters": {
            "top_p": None, "extra_body": {"switch": False, "nullable": None},
        }}}}},
    }}
    original = case.source.read_bytes()
    active = case.service.get_snapshot()
    response = await case.client.post(workspace_url + "/preflight", params=PRIMARY,
        json=_request(document, draft, "inspect-model"))
    assert response.status_code == 200, response.text
    assert response.headers["X-Request-ID"] == response.json()["request_id"] == "provider-edit"
    result = response.json()["data"]
    inspected = result["model_options"]
    assert inspected["model_ref"] == PRIMARY
    assert inspected["options"]["request_options"]["parameters"] == {
        "temperature": 0.25, "top_p": None, "max_tokens": 64,
        "extra_body": {"switch": False, "nullable": None},
    }
    header_placeholder = "backyard-redacted:/settings/model_options/request_options/default_headers/x-route"
    assert inspected["options"]["request_options"]["default_headers"] == {"x-route": header_placeholder}
    assert inspected["options"]["api_mode"]["supports_reasoning"] == {}
    origins = {origin["path"]: origin for origin in inspected["origins"]}
    assert origins["/request_options/parameters/temperature"]["source_key"] == SOURCE
    assert origins["/request_options/parameters/temperature"]["definition"] == "node"
    assert origins["/request_options/parameters/temperature"]["definition_path"] == "/profiles/model-main/settings/model_options/request_options/parameters/temperature"
    assert origins["/request_options/parameters/temperature"]["node_id"].endswith("#/profiles/model-main")
    assert origins["/request_options/parameters/top_p"]["source_key"] == "workspace_root_mutable_override"
    assert origins["/request_options/parameters/max_tokens"]["definition_path"].endswith("/parameters/max_output_tokens")
    assert origins["/request_options/parameters/max_tokens"]["source_key"] == "workspace_root_mutable_override"
    assert origins["/request_options/default_headers/x-route"]["definition_path"].endswith("/default_headers/x-ROUTE")
    assert origins["/endpoint"]["source_key"] == SOURCE and origins["/endpoint"]["definition"] == "node"
    assert origins["/api_mode/supports_reasoning"]["definition_path"] == "/profiles/model-main/settings/model_options/api_mode/supports_reasoning"
    assert "request_url" not in inspected
    assert inspected["options"]["endpoint"] == "https://primary.example/v1"
    assert inspected["options"]["api_mode"]["protocol"] == "chat_completions"
    assert inspected["catalog_url"] == "https://primary.example/v1/models"
    assert inspected["options"]["api_key"] == "secret:sec_" + "1" * 32
    running = result["active_model_options"]
    assert running["options"]["request_options"]["parameters"] == {"temperature": 0.25, "top_p": 0.9, "max_tokens": 128}
    assert running["options"]["request_options"]["default_headers"] == {"x-route": header_placeholder}
    assert case.service.get_llm_model(ModelReferenceDTO.model_validate(PRIMARY))["request_options"]["default_headers"] == {"x-route": "lower"}
    assert {origin["source_key"] for origin in running["origins"] if origin["path"].startswith("/request_options/")} == {SOURCE}
    assert case.source.read_bytes() == original and case.service.get_snapshot() is active
    assert (await case.document(url=workspace_url, key="inspect-model"))["edit"] is None


async def test_source_model_preview_excludes_descendant_options_but_workspace_keeps_them(
    provider_case: ProviderCase,
) -> None:
    case = provider_case
    shared = parse_source_text((await case.document())["jsonc"])
    options = shared["profiles"]["primary"]["settings"]["model_options"]
    options["api_mode"] = {"protocol": "responses", "model_info": {}, "supports_reasoning": {}}
    options["request_options"] = {"parameters": {"max_completion_tokens": 89, "temperature": 0.4}}
    await case.save(shared, "source-responses-defaults")
    workspace_url = "/api/v1/config/sources/workspace_root_mutable_override"
    workspace = parse_source_text((await case.document(url=workspace_url))["jsonc"])
    workspace.setdefault("settings", {}).setdefault("workspace", {}).setdefault("llm", {})["providers"] = {
        "edit-primary": {"config_ref": "#/profiles/local-primary"},
    }
    workspace.setdefault("profiles", {})["local-primary"] = {
        "extends": "user:workspace#/profiles/primary",
        "settings": {"model_options": {"request_options": {"parameters": {
            "max_output_tokens": 47, "temperature": 0.8,
        }}}},
    }
    await case.save(workspace, "workspace-responses-defaults", url=workspace_url)

    document = await case.document()
    query = {"plan_id": "edit-main"}
    saved = await case.client.get(URL + "/model-options", params=query)
    assert saved.status_code == 200, saved.text
    assert saved.json()["data"][0]["parameters"] == {"max_output_tokens": 89, "temperature": 0.4}
    options["request_options"]["parameters"]["temperature"] = 0.5
    response = await case.client.post(URL + "/model-options", params=query,
        json=_request(document, shared, "inspect-exact-source"))
    assert response.status_code == 200, response.text
    inspected, fallback = response.json()["data"]
    assert inspected == {
        "model_ref": PRIMARY, "protocol": "responses",
        "parameters": {"max_output_tokens": 89, "temperature": 0.5},
        "parameter_sources": {"max_output_tokens": SOURCE, "temperature": SOURCE},
    }
    assert fallback["model_ref"] == FALLBACK
    assert case.service.get_llm_model(ModelReferenceDTO.model_validate(PRIMARY))["request_options"]["parameters"] == {
        "max_output_tokens": 47, "temperature": 0.8,
    }
    assert await case.document() == document


async def test_model_inspection_uses_nearest_parent_output_alias(provider_case: ProviderCase) -> None:
    case = provider_case
    document = await case.document()
    payload = parse_source_text(document["jsonc"])
    primary = payload["profiles"]["primary"]["settings"]["model_options"]
    primary["api_mode"] = {"protocol": "responses", "model_info": {}, "supports_reasoning": {}}
    primary["request_options"] = {"parameters": {"max_output_tokens": 11}}
    previous = "primary"
    for profile, parameters in [
        ("middle", {"max_completion_tokens": 22}),
        ("nearest", {"max_output_tokens": 31}),
        ("leaf", {"temperature": 0.5}),
    ]:
        payload["profiles"][profile] = {"extends": f"#/profiles/{previous}",
            "settings": {"model_options": {"request_options": {"parameters": parameters}}}}
        previous = profile
    payload["settings"]["workspace"]["llm"]["providers"]["edit-primary"]["models"]["main"]["config_ref"] = "#/profiles/leaf"
    response = await case.client.post(URL + "/preflight", params=PRIMARY, json=_request(document, payload, "inherited-alias"))
    assert response.status_code == 200, response.text
    inspected = response.json()["data"]["model_options"]
    assert inspected["inherited_settings"]["model_options"]["request_options"]["parameters"] == {"max_output_tokens": 31}
    assert inspected["local_settings"]["model_options"]["request_options"]["parameters"] == {"temperature": 0.5}


async def test_descendant_cannot_hide_invalid_member_parameters_in_shared_source(provider_case: ProviderCase) -> None:
    case = provider_case
    workspace_url = "/api/v1/config/sources/workspace_root_mutable_override"
    workspace = parse_source_text((await case.document(url=workspace_url))["jsonc"])
    llm = workspace.setdefault("settings", {}).setdefault("workspace", {}).setdefault("llm", {})
    llm["model_plans"] = {"edit-main": {"primary": PRIMARY}}
    llm["providers"] = {"edit-primary": {"config_ref": "user:workspace#/profiles/primary"}}
    await case.save(workspace, "replace-shared-primary", url=workspace_url)
    document = await case.document()
    payload = parse_source_text(document["jsonc"])
    shared = payload["settings"]["workspace"]["llm"]
    provider = shared["providers"]["edit-primary"]
    provider["config_ref"] = "#/profiles/missing"
    original = case.source.read_bytes()
    request = _request(document, payload, "invalid-shared-model")
    preview = await case.client.post(URL + "/preflight", json=request)
    response = await case.client.put(URL, json=request)
    for rejection in (preview, response):
        assert rejection.status_code == 422, rejection.text
        assert "/llm/model_plans/edit-main/primary" in rejection.text and "配置引用未指向节点" in rejection.text
    assert case.source.read_bytes() == original

    external = case.source.with_name("provider-options.jsonc")
    external.write_text(json.dumps({
        "config_version": 7, "extends": "builtin:workspace", "settings": {},
        "profiles": {"shared-responses": {"extends": "user:workspace#/profiles/primary", "settings": {
            "model_options": {"api_mode": {"protocol": "responses", "model_info": {}, "supports_reasoning": {}}},
        }}},
    }), encoding="utf-8")
    provider["config_ref"] = "provider-options.jsonc#/profiles/shared-responses"
    descriptors = shared["model_plans"]["edit-main"]
    descriptors["primary"] = {
        **PRIMARY, "request_options": {"parameters": {"extra_body": {"text_format": "custom"}}},
    }
    response = await case.client.put(URL, json=_request(document, payload, "invalid-shared-member"))
    assert response.status_code == 422, response.text
    assert "/llm/model_plans/edit-main/primary" in response.text and "text_format" in response.text
    assert case.source.read_bytes() == original
    descriptors["primary"]["request_options"]["parameters"] = {"max_output_tokens": 37}
    saved = await case.save(payload, "valid-shared-member")
    assert any("shared-responses" in layer["payload"].get("profiles", {}) for layer in saved["layers"])
    assert case.service.get_llm_model(ModelReferenceDTO.model_validate(PRIMARY))["api_mode"]["protocol"] == "chat_completions"


@pytest.mark.parametrize("pending", [False, True])
async def test_active_model_origins_survive_source_changes_and_service_restart(
    provider_case: ProviderCase, monkeypatch: pytest.MonkeyPatch, pending: bool,
) -> None:
    case = provider_case
    payload = parse_source_text((await case.document())["jsonc"])
    payload["profiles"]["primary"]["settings"]["model_options"]["request_options"] = {"parameters": {"temperature": 0.25}}
    await case.save(payload, "origin-initial-active")
    workspace_url = "/api/v1/config/sources/workspace_root_mutable_override"
    document = await case.document(url=workspace_url)
    original_revision = document["active_revision"]
    temperature = 0.75 if pending else 0.25
    draft = {"config_version": 7, "extends": "user:workspace_local", "settings": {"workspace": {
        "llm": {"providers": {"edit-primary": {"config_ref": "#/profiles/workspace-primary"}}}}},
        "profiles": {"workspace-primary": {"extends": "user:workspace#/profiles/primary", "settings": {
            "model_options": {"request_options": {"parameters": {"temperature": temperature}}},
        }}}}

    async def require_restart(*_args):
        raise ConfigRestartRequiredError("候选等待重启", changed_sections=("llm",))

    with monkeypatch.context() as runtime:
        if pending:
            runtime.setattr(case.service, "_candidate_applier", require_restart)
        saved = await case.save(draft, "origin-workspace-source", url=workspace_url)
    assert saved["edit"]["state"] == ("pending_restart" if pending else "active")
    assert saved["active_revision"] == original_revision
    active_source = SOURCE if pending else "workspace_root_mutable_override"
    path = "/llm/providers/edit-primary/config_ref"
    assert next(origin["source_key"] for origin in saved["active_origins"] if origin["path"] == path) == active_source
    assert case.service.get_llm_model(PRIMARY)["request_options"]["parameters"]["temperature"] == 0.25
    assert next(origin["source_key"] for origin in saved["origins"] if origin["path"] == path) == "workspace_root_mutable_override"
    old_origins = case.service.get_snapshot().source_origins()
    await case.service.close()
    restored = ConfigService(config_dir=Path.cwd() / "configs", config_path=case.source,
        workspace_root=case.workspace, workspace_state_store=case.service._workspace_state_store)
    try:
        restored.validate_workspace_config()
        assert restored.get_snapshot().source_origins() == old_origins
        with monkeypatch.context() as restarted:
            restarted.setitem(case.app.dependency_overrides, get_config_service, lambda: restored)
            document = await case.document(url=workspace_url)
            response = await case.client.post(workspace_url + "/preflight", params=PRIMARY,
                json=_request(document, parse_source_text(document["jsonc"]), "origin-after-restart"))
        assert response.status_code == 200, response.text
        assert response.headers["X-Request-ID"] == response.json()["request_id"] == "provider-edit"
        result = response.json()["data"]
        assert result["model_options"]["options"]["request_options"]["parameters"]["temperature"] == temperature
        running = result["active_model_options"]
        assert running["options"]["request_options"]["parameters"]["temperature"] == 0.25
        assert next(origin["source_key"] for origin in running["origins"]
                    if origin["path"] == "/request_options/parameters/temperature") == active_source
        assert result["document"]["active_revision"] == original_revision
    finally:
        await restored.close()


@pytest.mark.parametrize("change", ["primary", "fallback", "provider-id-field", "model-id-field", "literal-secret", "invalid-item", "endpoint", "identity", "missing-model", "old-array", "config-default", "workspace-default"])
async def test_source_preflight_and_save_reject_invalid_current_references_and_secret_binding(
    provider_case: ProviderCase, change: str,
) -> None:
    case = provider_case
    document = await case.document()
    payload = parse_source_text(document["jsonc"])
    providers = payload["settings"]["workspace"]["llm"]["providers"]
    if change in {"primary", "fallback"}:
        providers.pop(f"edit-{change}")
    elif change == "invalid-item":
        providers["invalid"] = None
    elif change == "provider-id-field":
        providers["edit-primary"]["id"] = "edit-primary"
    elif change == "model-id-field":
        providers["edit-primary"]["models"]["main"]["id"] = "main"
    elif change == "literal-secret":
        payload["profiles"]["primary"]["settings"]["model_options"]["api_key"] = "explicit-test-key"
    elif change == "endpoint":
        payload["profiles"]["primary"]["settings"]["model_options"]["endpoint"] = 7
    elif change == "identity":
        providers["changed"] = providers.pop("edit-primary")
    elif change == "missing-model":
        providers["edit-primary"]["models"].pop("main")
    elif change == "old-array":
        payload["settings"]["workspace"]["llm"]["providers"] = list(providers.values())
    elif change == "config-default":
        payload["settings"]["workspace"]["default_agent"] = "missing"
    else:
        case.service.set_workspace_default_model_plan("default", "edit-main")
        del payload["settings"]["workspace"]["llm"]["model_plans"]["edit-main"]
        for agent in payload["settings"]["workspace"]["agents"].values():
            agent.pop("model_plan_id")
    url = f'/api/v1/config/sources/{document["source_key"]}'
    original = case.source.read_bytes()
    snapshot = case.service.get_snapshot()
    request = _request(document, payload, "provider-rejected")
    for method, suffix in (("POST", "/preflight"), ("PUT", "")):
        response = await case.client.request(method, url + suffix, json=request)
        assert response.status_code == 422, response.text
        assert response.headers["X-Request-ID"] == response.json()["request_id"] == "provider-edit"
        assert "explicit-test-key" not in response.text
        if change == "workspace-default":
            assert "field=model_plan_by_agent" in response.text
    assert case.source.read_bytes() == original and case.service.get_snapshot() is snapshot
    assert (await case.document(key="provider-rejected"))["edit"] is None


async def test_plan_preflight_checks_inherited_output_limits_even_without_member_overrides(provider_case: ProviderCase) -> None:
    case = provider_case
    document = await case.document()
    payload = parse_source_text(document["jsonc"])
    options = payload["profiles"]["primary"]["settings"]["model_options"]
    options["request_options"] = {"parameters": {"max_tokens": 64, "max_completion_tokens": 96}}
    original = case.source.read_bytes()
    snapshot = case.service.get_snapshot()
    request = _request(document, payload, "conflicting-inherited-limits")
    for method, suffix in (("POST", "/preflight"), ("PUT", "")):
        rejected = await case.client.request(method, URL + suffix, json=request)
        assert rejected.status_code == 422, rejected.text
        assert "/llm/model_plans/edit-main/primary" in rejected.text and "多个非空长度参数" in rejected.text
    assert case.source.read_bytes() == original and case.service.get_snapshot() is snapshot

    primary = payload["settings"]["workspace"]["llm"]["model_plans"]["edit-main"]["primary"]
    primary["request_options"] = {"parameters": {"max_tokens": None}}
    await case.save(payload, "select-one-inherited-limit")
    bound = case.service.freeze_model_plan_binding("default", "edit-main")
    assert bound["models"][0]["request_options"]["parameters"] == {"max_tokens": None, "max_completion_tokens": 96}


async def test_source_retries_same_accepted_edit_after_replace_failure(
    provider_case: ProviderCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = provider_case
    document = await case.document()
    payload = parse_source_text(document["jsonc"])
    payload["settings"]["workspace"]["llm"]["providers"] = dict(reversed(payload["settings"]["workspace"]["llm"]["providers"].items()))
    payload["settings"]["workspace"]["llm"]["providers"]["edit-primary"]["name"] = "已编辑的服务名称"
    request = _request(document, payload, "provider-reorder-recover")

    def fail_after_replace():
        raise RuntimeError("来源已替换，导入前故障")

    with monkeypatch.context() as fault:
        fault.setattr(case.service._snapshot_store, "_candidate_builder", fail_after_replace)
        failed = await case.client.put(URL, json=request)
    assert failed.status_code == 500, failed.text
    document = await case.document(key="provider-reorder-recover")
    assert document["edit"]["source_saved"] and document["edit"]["state"] == "candidate_validated"
    candidate_id = document["edit"]["candidate_id"]
    recovered = await case.client.put(URL, json=request)
    assert recovered.status_code == 200, recovered.text
    edit = recovered.json()["data"]["edit"]
    assert edit["candidate_id"] == candidate_id and edit["state"] == "active"
    assert list(parse_source_text(case.source.read_text())["settings"]["workspace"]["llm"]["providers"]) == ["edit-fallback", "edit-primary", "edit-unused"]
    assert recovered.json()["data"]["effective"]["llm"]["providers"]["edit-primary"]["name"] == "已编辑的服务名称"


async def test_source_watcher_settles_original_edit_when_new_dependency_is_first_imported(
    provider_case: ProviderCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = provider_case
    document = await case.document()
    payload = parse_source_text(document["jsonc"])
    dependency = case.source.with_name("new-provider-options.jsonc")
    dependency.write_text(json.dumps({
        "config_version": payload["config_version"], "extends": "builtin:workspace", "settings": {},
        "profiles": {"added": {"extends": "user:workspace#/profiles/primary", "settings": {
            "model_options": {"request_options": {"parameters": {"temperature": 0.35}}},
        }}},
    }), encoding="utf-8")
    payload["settings"]["workspace"]["llm"]["providers"]["edit-primary"]["config_ref"] = dependency.name + "#/profiles/added"
    request = _request(document, payload, "source-watcher-first-import")

    def fail_after_replace():
        raise RuntimeError("来源已替换，导入前故障")

    with monkeypatch.context() as fault:
        fault.setattr(case.service._snapshot_store, "_candidate_builder", fail_after_replace)
        response = await case.client.put(URL, json=request)
    assert response.status_code == 500, response.text
    saved = (await case.document(key=request["idempotency_key"]))["edit"]
    assert saved["source_saved"] and saved["state"] == "candidate_validated"

    await case.service.reload()

    settled = (await case.document(key=request["idempotency_key"]))["edit"]
    assert settled["candidate_id"] == saved["candidate_id"] and settled["state"] == "active"
    live = case.service.get_llm_model(ModelReferenceDTO.model_validate(PRIMARY))
    assert live["request_options"]["parameters"]["temperature"] == 0.35


@pytest.mark.parametrize("resume", ["retry", "watcher"])
async def test_saved_candidate_rechecks_defaults_changed_after_source_replace(
    provider_case: ProviderCase, monkeypatch: pytest.MonkeyPatch, resume: str,
) -> None:
    case = provider_case
    document = await case.document()
    payload = parse_source_text(document["jsonc"])
    del payload["settings"]["workspace"]["llm"]["model_plans"]["edit-main"]
    for agent in payload["settings"]["workspace"]["agents"].values():
        agent.pop("model_plan_id")
    request = _request(document, payload, "provider-defaults-recover")

    async def fail_apply(*_args):
        raise RuntimeError("来源已导入，应用候选前故障")

    with monkeypatch.context() as fault:
        fault.setattr(case.service, "_candidate_applier", fail_apply)
        failed = await case.client.put(URL, json=request)
    assert failed.status_code == 500, failed.text
    case.service.set_workspace_default_model_plan("default", "edit-main")
    snapshot = case.service.get_snapshot()
    if resume == "watcher":
        # 已拒绝来源等待显式操作；文件监听不能重放失败应用。
        pending = await case.document(key=request["idempotency_key"])
        assert pending["edit"]["state"] == "rejected"
        assert await case.service.reload() is False
        assert (await case.document(key=request["idempotency_key"]))["edit"] == pending["edit"]
    with pytest.raises(ValueError, match="field=model_plan_by_agent"):
        await case.service.retry_source_edit(source_key=SOURCE, gateway_id=GATEWAY, idempotency_key=request["idempotency_key"])
    assert case.service.get_snapshot() is snapshot
    document = await case.document(key=request["idempotency_key"])
    assert document["edit"]["source_saved"] and document["edit"]["state"] == "rejected"


@pytest.mark.parametrize("resume", ["retry", "resolve", "startup"])
async def test_pending_restart_source_rechecks_current_defaults_before_effect(
    provider_case: ProviderCase, monkeypatch: pytest.MonkeyPatch, resume: str,
) -> None:
    case = provider_case
    document = await case.document()
    payload = parse_source_text(document["jsonc"])
    del payload["settings"]["workspace"]["llm"]["model_plans"]["edit-main"]
    for agent in payload["settings"]["workspace"]["agents"].values():
        agent.pop("model_plan_id")
    request = _request(document, payload, "provider-pending-restart")

    async def require_restart(*_args):
        raise ConfigRestartRequiredError("候选等待重启", changed_sections=("llm",))

    with monkeypatch.context() as pending_runtime:
        pending_runtime.setattr(case.service, "_candidate_applier", require_restart)
        saved = await case.client.put(URL, json=request)
    assert saved.status_code == 200, saved.text
    assert saved.json()["data"]["edit"]["state"] == "pending_restart"
    store = case.service._workspace_state_store
    pending = store.get_pending_config_candidate(config_domain="workspace", idempotency_key=request["idempotency_key"])
    proof = case.service._pending_restart.build_pending_restart_health_proof(pending)
    case.service.set_workspace_default_model_plan("default", "edit-main")
    snapshot = case.service.get_snapshot()
    if resume == "startup":
        mount = MountedWorkspace(document["workspace_id"], case.workspace.resolve(),
            config_candidate_ref=pending.candidate_ref, config_generation=pending.target_generation,
            config_fencing_token=pending.fencing_token)
        restarted = ConfigService(config_dir=Path.cwd() / "configs", config_path=case.source,
            workspace_root=case.workspace, workspace_state_store=store, startup_mount=mount)
        try:
            with pytest.raises(ValueError, match="field=model_plan_by_agent"):
                restarted.validate_workspace_config()
        finally:
            await restarted.close()
    else:
        response = await case.client.post(f"/api/v1/config/pending/{resume}", params={"candidate_ref": pending.candidate_ref},
                                         json=proof if resume == "resolve" else None)
        assert response.status_code == 409 and "field=model_plan_by_agent" in response.text, response.text
        assert response.headers["X-Request-ID"] == response.json()["request_id"] == "provider-edit"
    assert case.service.get_snapshot() is snapshot
    assert store.get_pending_config_candidate(config_domain="workspace", idempotency_key=request["idempotency_key"]) == pending


async def test_definition_sync_uses_exact_source_and_keeps_credentials_at_destination(
    provider_case: ProviderCase,
) -> None:
    case = provider_case
    workspace_url = "/api/v1/config/sources/workspace_root_mutable_override"
    shared = await case.document()
    existing = parse_source_text(shared["jsonc"])
    source_options = deepcopy(existing["profiles"]["primary"]["settings"]["model_options"])
    source_options["api_key"] = "${SYNC_SOURCE_CREDENTIAL}"
    source_options["request_options"] = {
        "default_headers": {"X-Test-Header": "only-at-source"},
        "parameters": {"temperature": 0.2, "extra_body": {"credential": "private-extension"}},
    }
    options = {"extends": "context:workspace", "settings": {"model_options": source_options}}
    source = {"config_version": 7, "extends": "user:workspace_local", "profiles": {
        "source-primary": options,
        "source-new": options,
        "source-oauth": {"extends": "context:workspace", "settings": {"model_options": {
            "endpoint": "https://chatgpt.com/backend-api/codex", "custom_llm_provider": "chatgpt",
            "api_mode": {"protocol": "responses"},
            "auth": {"type": "oauth", "method": "chatgpt", "codex_home": "~/.private-source-codex"},
        }}},
    }, "settings": {"workspace": {"llm": {
        "providers": {
            "edit-primary": {"name": "来源连接", "config_ref": "#/profiles/source-primary", "models": {
                "main": {"model": "synced-model", "config_ref": "context:provider/edit-primary"},
                "extra": {"model": "extra-model", "config_ref": "context:provider/edit-primary"},
            }},
            "sync-new": {"name": "新连接", "config_ref": "#/profiles/source-new", "models": {
                "main": {"model": "synced-new", "config_ref": "context:provider/sync-new"},
            }},
            "source-chatgpt": {"name": "Codex", "config_ref": "#/profiles/source-oauth", "models": {}},
        },
        "model_plans": {"sync-plan": {"name": "同步方案", "primary": {"provider_id": "sync-new", "model_id": "main"},
                                      "fallbacks": [FALLBACK]}},
    }, "agents": {"sync-agent": {"name": "同步 Agent", "model_plan_id": "sync-plan",
        "instructions": {"system_prompt": "同步配置验收"},
        "derived_tasks": {"composer_predictions": {"enabled": True, "model_plan_id": "sync-plan"},
                          "context_compaction": {"idle": {"enabled": True, "quiet_after": "00:01:20"}}}}},
    }}}
    source["settings"]["workspace"]["agents"]["local-only"] = {
        "name": "仅本机", "model_plan_id": "sync-plan", "instructions": {"system_prompt": "Bearer private-token-for-test"},
    }
    await case.save(source, "definition-sync-setup", url=workspace_url)
    source_path = case.workspace / ".bkyd/workspace.jsonc"
    original_source = source_path.read_bytes()

    async def exported(*ids: str, url: str = workspace_url, revision: str | None = None) -> dict:
        params = [("item", key) for key in ids]
        if ids:
            params.append(("source_revision", revision or (await exported(url=url))["source_revision"]))
        response = await case.client.get(url + "/definition-sync", params=params)
        assert response.status_code == 200, response.text
        assert response.headers["X-Request-ID"] == response.json()["request_id"] == "provider-edit"
        for secret in ("SYNC_SOURCE_CREDENTIAL", "only-at-source", "private-extension", "secret:sec_", "#/profiles/",
                       "private-source-codex", '"auth"', '"api_key"'):
            assert secret not in response.text
        return response.json()["data"]

    target = await case.document()
    draft = parse_source_text(target["jsonc"])
    draft["profiles"]["primary"]["settings"]["model_options"]["request_options"] = {"parameters": {"top_p": 0.82}}
    draft["settings"]["workspace"]["agents"]["default"]["name"] = "未保存名称"
    intent = _request(target, draft, "definition-sync-batch")
    before = case.source.read_bytes()

    async def preview(definitions: dict, status: int = 200) -> dict:
        kind, *related = definitions
        response = await case.client.post(URL + "/definition-sync", json={
            "intent": intent, "kind": kind, "definitions": definitions[kind],
            "related_definitions": {key: definitions[key] for key in related},
        })
        assert response.status_code == status, response.text
        assert case.source.read_bytes() == before
        return response.json()["data"] if status == 200 else response.json()

    response = await case.client.get("/api/v1/config/definition-sync/sources")
    assert response.status_code == 200, response.text
    directory = response.json()["data"]
    assert directory["layer_by_key"]["workspace_root_mutable_override"] == "workspace"
    assert all(not node["definition_path"] for node in directory["nodes"])
    for private in ("sync-new", "only-at-source", "secret:sec_", "api_key", str(case.workspace), "\"jsonc\":"):
        assert private not in response.text
    assert "providers/sync-new" not in (await exported(url=URL))["labels"]
    catalog = await exported()
    assert "providers/sync-new/main" in catalog["labels"]
    assert not catalog["definitions"]
    blocked = await case.client.get(workspace_url + "/definition-sync", params={
        "source_revision": catalog["source_revision"], "item": "agents/local-only",
    })
    assert blocked.status_code == 422 and "private-token-for-test" not in blocked.text
    assert (await exported("providers/source-chatgpt", "providers/edit-unused"))["definitions"]["providers"][
        "source-chatgpt"]["options"]["custom_llm_provider"] == "chatgpt"
    selected = await exported("agents/sync-agent", "model_plans/sync-plan", "providers/edit-primary/main",
                              "providers/sync-new", revision=catalog["source_revision"])
    assert "providers/sync-new/request_options" in selected["omitted_paths"]
    batch = selected["definitions"]
    assert "sync-plan" in str(await preview({"agents": batch["agents"]}, 422))
    assert "sync-new/main" in str(await preview({"model_plans": batch["model_plans"]}, 422))
    for private in ("Bearer private-token-for-test", "https://user:pass@private.example",
                    "/home/private-user/token", r"D:\private-user\credentials", "api_key=private-value"):
        unsafe = deepcopy(batch)
        unsafe["agents"]["sync-agent"]["instructions"]["system_prompt"] = f"请读取 {private}"
        rejection = await preview(unsafe, 422)
        assert "本机路径" in str(rejection) and private not in str(rejection)
    for node in (batch["agents"]["sync-agent"]["derived_tasks"]["composer_predictions"],
                 batch["providers"]["sync-new"]["options"]["api_mode"]["model_info"]):
        node["future_private_field"] = "not-for-preview"
        assert "not-for-preview" not in str(await preview(batch, 422))
        del node["future_private_field"]
    # 备用模型属于有序数组。只导入显式参数时，应按模型身份保留目标独有的选项。
    draft_plan = draft["settings"]["workspace"]["llm"]["model_plans"]["edit-main"]
    draft_plan["fallbacks"][0]["request_options"] = {"parameters": {"top_p": 0.81}}
    plan = {"name": "编辑测试", "primary": PRIMARY, "fallbacks": [
        {**FALLBACK, "request_options": {"parameters": {"temperature": 0.4}}},
    ]}
    previous_jsonc = intent["jsonc"]
    intent["jsonc"] = json.dumps(draft)
    planned = await preview({"model_plans": {"edit-main": plan}})
    planned_llm = parse_source_text(planned["jsonc"])["settings"]["workspace"]["llm"]
    assert planned_llm["model_plans"]["edit-main"]["fallbacks"][0]["request_options"] == {
        "parameters": {"top_p": 0.81, "temperature": 0.4},
    }
    intent["jsonc"] = planned["jsonc"]
    assert (await preview({"model_plans": {"edit-main": plan}}))["unchanged"] == ["model_plans/edit-main"]
    intent["jsonc"] = previous_jsonc
    conflict = deepcopy(batch)
    conflict["providers"]["edit-primary"]["options"]["endpoint"] = "https://different.example/v1"
    assert "目标服务地址" in str(await preview(conflict, 422))
    data = await preview(batch)
    assert "未保存名称" in data["jsonc"] and "// 保留来源注释" in data["jsonc"]
    assert parse_source_text(data["jsonc"])["profiles"]["primary"] == draft["profiles"]["primary"]
    assert data["updates"] == ["providers/edit-primary/main"]
    assert set(data["additions"]) == {"providers/sync-new", "providers/sync-new/main", "model_plans/sync-plan", "agents/sync-agent"}
    assert set(data["credentials_missing"]) == {"providers/sync-new", "providers/sync-new/main"}
    assert "SYNC_SOURCE_CREDENTIAL" not in data["jsonc"]
    intent["jsonc"] = data["jsonc"]
    repeated = await preview(batch)
    assert data["candidate_digest"] == repeated["candidate_digest"]
    assert "/agents/default/name" in data["effective_paths"]
    assert "/agents/sync-agent/name" in data["shadowed_paths"]
    assert set(data["restart_paths"]) <= set(data["effective_paths"])
    assert repeated["jsonc"] == data["jsonc"]
    assert not repeated["additions"] and not repeated["updates"] and not repeated["changed_paths"]
    assert set(repeated["unchanged"]) == set(data["additions"] + data["updates"])
    saved = await case.client.put(URL, json=intent)
    assert saved.status_code == 200 and saved.json()["data"]["edit"]["source_saved"], saved.text
    # 父级已变，旧目录不能继续导出。
    stale = await case.client.get(workspace_url + "/definition-sync", params={
        "source_revision": catalog["source_revision"], "item": "agents/sync-agent",
    })
    assert stale.status_code == 409
    assert source_path.read_bytes() == original_source
    saved = parse_source_text(case.source.read_text())
    assert saved["profiles"]["primary"]["settings"]["model_options"]["api_key"] == "secret:sec_" + "1" * 32
    shared_providers = saved["settings"]["workspace"]["llm"]["providers"]
    assert "extra" not in shared_providers["edit-primary"]["models"]
    assert "edit-unused" in shared_providers
    model_ref = shared_providers["edit-primary"]["models"]["main"]["config_ref"]
    assert saved["profiles"][model_ref.removeprefix("#/profiles/")]["extends"] == "context:provider/edit-primary"
    synced_tasks = saved["settings"]["workspace"]["agents"]["sync-agent"]["derived_tasks"]
    assert synced_tasks["composer_predictions"]["enabled"]
    assert synced_tasks["context_compaction"]["idle"] == {"enabled": True, "quiet_after": "00:01:20"}
