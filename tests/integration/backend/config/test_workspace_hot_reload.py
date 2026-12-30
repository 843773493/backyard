"""已启动的 Workspace 通过配置来源入口发布冷热混合字段的正确边界。"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from app import main
from app.core.path_utils import get_backyard_home
from app.services.infrastructure import config_service
from app.services.infrastructure.config.source_document import parse_source_text
from configs.installer import install_workspace_configuration
from tests.support.processes.gateway import LOCAL_TOKEN_HEADERS
from tests.support.resource_owners.workspace_lifespan import MountedCase
from tests.support.resource_owners.workspace_lifespan import (
    mounted_case as mounted_case,  # noqa: PLC0414 - 运行目录沿当前测试路径。
)


async def test_new_browser_defaults_do_not_hold_back_a_saved_provider(
    bundled_workspace_team, mounted_case: MountedCase, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    bundled_workspace_team(get_backyard_home())
    for root in mounted_case.roots.values():
        install_workspace_configuration(workspace_root=root)
    inline = tmp_path / "workspace_inline.jsonc"
    installed = config_service.resolve_config_resource_source("workspace_inline.jsonc")
    new_inline = parse_source_text(installed.read_text(encoding="utf-8"))
    old_inline = parse_source_text(installed.read_text(encoding="utf-8"))
    del old_inline["settings"]["workspace"]["runtime"]["browser"]
    inline.write_text(json.dumps(old_inline), encoding="utf-8")
    monkeypatch.setattr(config_service, "resolve_config_resource_source", lambda _name: inline)

    async with main.lifespan(main.app) as lifespan:
        await lifespan["after_http_startup"]()
        container = mounted_case.containers[0]
        apply_candidate = container.config_service._candidate_applier
        assert apply_candidate is not None
        await container.config_service.stop_watching()
        base = f"/api/v1/workspaces/{container.workspace_id}/config"
        source = base + "/sources/workspace_root_mutable_override"
        headers = {**LOCAL_TOKEN_HEADERS, "X-Backyard-Gateway-Id": "gateway_" + "8" * 32}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app),
                                     base_url="http://workspace.test", headers=headers) as client:
            assert "browser" not in (await client.get(source)).json()["data"]["effective"]["runtime"]
            inline.write_text(json.dumps(new_inline), encoding="utf-8")
            document = (await client.get(source)).json()["data"]
            payload = parse_source_text(document["jsonc"])
            workspace_settings = payload["settings"].setdefault("workspace", {})
            assert container.config_service.get_llm_request_log_limits("session_naming") == (1, 1024**2)
            workspace_settings["logging"] = {"llm_requests": {"retention": {
                "max_records": 16, "by_task_type": {"session_naming": {"max_bytes": 65536}, "compaction": {"max_records": 0}},
            }}}
            workspace_settings.setdefault("llm", {}).setdefault("providers", {})["hot-provider"] = {
                "config_ref": "#/profiles/hot-provider",
                "models": {"main": {"model": "hot-model", "config_ref": "context:provider/hot-provider"}},
            }
            payload.setdefault("profiles", {})["hot-provider"] = {"extends": "context:workspace", "settings": {"model_options": {
                "endpoint": "https://hot-provider.invalid/v1", "api_key": "",
                "custom_llm_provider": "openai", "api_mode": {"protocol": "chat_completions"},
            }}}
            request = {name: document[name] for name in ("gateway_id", "workspace_id", "source_key")}
            request.update({
                "jsonc": json.dumps(payload), "idempotency_key": "publish-provider-with-new-browser-default",
                "base_file_digest": document["file_digest"], "base_layer_revision": document["layer_revision"],
                "base_layer_digest": document["layer_digest"], "expected_active_revision": document["active_revision"],
                "expected_active_digest": document["active_digest"],
            })
            preview = await client.post(source + "/preflight", params={"provider_id": "hot-provider"}, json=request)
            assert preview.status_code == 200, preview.text
            assert "/runtime/browser/recording_max_bytes" in preview.json()["data"]["changed_paths"]
            assert preview.json()["data"]["provider_options"]["provider_id"] == "hot-provider"
            assert preview.json()["data"]["active_provider_options"] is None
            saved = await client.put(source, json=request)
            assert saved.status_code == 200, saved.text
            data = saved.json()["data"]
            assert data["edit"]["state"] == "active"
            assert not data["status"]["restart_required"]
            assert data["active_revision"] > document["active_revision"]
            assert container.config_service.get_browser_recording_max_bytes() == 1_000_000_000
            assert container.config_service.get_llm_request_log_limits("agent") == (16, 1024**2)
            assert container.config_service.get_llm_request_log_limits("session_naming") == (16, 65536)
            assert container.config_service.get_llm_request_log_limits("compaction") == (0, 1024**2)
            second = mounted_case.containers[1]
            assert second.config_service.get_llm_request_log_limits("session_naming") == (1, 1024**2)
            inspected = await client.get(base + "/llm/inspection", params={"provider_id": "hot-provider", "model_id": "main"})
            assert inspected.status_code == 200, inspected.text
            assert inspected.json()["data"]["model_options"]["model"] == "hot-model"

            await container.config_service.start_watching(candidate_applier=apply_candidate)
            document = (await client.get(source)).json()["data"]
            payload = parse_source_text(document["jsonc"])
            workspace_settings = payload["settings"]["workspace"]
            retention = workspace_settings["logging"]["llm_requests"]["retention"]
            request.update({
                "base_file_digest": document["file_digest"], "base_layer_revision": document["layer_revision"],
                "base_layer_digest": document["layer_digest"], "expected_active_revision": document["active_revision"],
                "expected_active_digest": document["active_digest"],
            })
            retention["max_records"] = 0
            invalid = await client.post(source + "/preflight", json={
                **request, "jsonc": json.dumps(payload), "idempotency_key": "invalid-log-limit",
            })
            assert invalid.status_code == 422, invalid.text
            assert container.config_service.get_llm_request_log_limits("agent") == (16, 1024**2)

            retention["max_records"] = 2
            workspace_settings["mcp"] = {"supervision": {"sealed_call_timeout_seconds": 1799}}
            mixed = await client.put(source, json={
                **request, "jsonc": json.dumps(payload), "idempotency_key": "pending-mcp-and-log-limit",
            })
            assert mixed.status_code == 200, mixed.text
            candidate = mixed.json()["data"]
            assert candidate["edit"]["state"] == "pending_restart"
            assert candidate["source_effective"]["logging"]["llm_requests"]["retention"]["max_records"] == 2
            assert container.config_service.get_llm_request_log_limits("session_naming") == (16, 65536)
            assert container.config_service.get_llm_request_log_limits("compaction") == (0, 1024**2)
            assert second.config_service.get_llm_request_log_limits("session_naming") == (1, 1024**2)
