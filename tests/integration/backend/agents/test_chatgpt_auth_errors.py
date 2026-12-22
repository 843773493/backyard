"""真实认证、模型工厂与 Agent HTTP 响应共用凭据错误合同。"""

from __future__ import annotations

import base64
import errno
import json
import logging
import os
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from app.api.agents import model_plans_router, router
from app.api.deps import get_agent_service, get_config_service, verify_local_token
from app.core.filesystem import _atomic, restrict_private_path_access
from app.core.trace_middleware import TraceMiddleware
from app.runtime import chatgpt_auth
from app.runtime.agent_runtime import prepare_agent_model
from app.services.business.agent_service import AgentService
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore
from configs import WORKSPACE_CONFIG_VERSION
from configs.installer import install_user_configuration
from tests.harness.python.run_context import TestRunContext


@pytest.fixture
async def auth_service(tmp_path, monkeypatch):
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    home = tmp_path / "private-home"
    monkeypatch.setenv("HOME", str(home))
    if os.name == "nt":
        monkeypatch.setenv("USERPROFILE", str(home))
    token_dir = tmp_path / "private-token-directory"
    token_dir.mkdir()
    monkeypatch.setenv("CHATGPT_TOKEN_DIR", str(token_dir))
    monkeypatch.delenv("CHATGPT_AUTH_FILE", raising=False)
    target = token_dir / "auth.json"
    source = home / ".codex/auth.json"
    monkeypatch.setenv("CODEX_HOME", str(source.parent))
    source.parent.mkdir(parents=True)
    claims = base64.urlsafe_b64encode(b'{"exp":2000000000}').decode().rstrip("=")
    tokens = {"access_token": f"header.{claims}.signature", "refresh_token": "test-refresh",
              "id_token": "test-id", "account_id": "test-account"}
    source.write_text(json.dumps({"tokens": tokens}), encoding="utf-8")
    record = {**tokens, "expires_at": 2_000_000_000}
    target.write_text(json.dumps(record), encoding="utf-8")
    restrict_private_path_access(target)
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    install_user_configuration(config_root=config_dir, profile="default", workspace_root=workspace)
    config = config_dir / "workspace.jsonc"
    config.write_text(json.dumps({
        "config_version": WORKSPACE_CONFIG_VERSION, "extends": "builtin:workspace",
        "settings": {"workspace": {
            "agents": {"default": {"model_plan_id": "oauth"}},
            "llm": {
                "providers": {"codex": {"config_ref": "#/profiles/codex", "models": {
                    "main": {"model": "gpt-6-luna", "config_ref": "context:provider/codex"},
                }}},
                "model_plans": {"oauth": {"name": "OAuth", "primary": {"provider_id": "codex", "model_id": "main"}}},
            },
        }},
        "profiles": {"codex": {"extends": "context:workspace", "settings": {"model_options": {
            "endpoint": "https://chatgpt.com/backend-api/codex", "custom_llm_provider": "chatgpt",
            "api_mode": {"protocol": "responses"}, "auth": {"type": "oauth", "method": "chatgpt"},
        }}}},
    }), encoding="utf-8")
    with WorkspaceStateStore(workspace_root=workspace) as store:
        config_service = ConfigService(
            config_dir=config_dir, config_path=config, workspace_root=workspace, workspace_state_store=store,
        )
        service = AgentService(config_service=config_service)
        app = FastAPI()
        app.add_middleware(TraceMiddleware)
        app.include_router(router, prefix="/api/v1")
        app.include_router(model_plans_router, prefix="/api/v1")
        app.dependency_overrides[get_agent_service] = lambda: service
        app.dependency_overrides[get_config_service] = lambda: config_service
        app.dependency_overrides[verify_local_token] = lambda: "local"
        try:
            config_service.validate_workspace_config()
            yield app, config_service, target, source, record
        finally:
            await config_service.close()


@pytest.fixture(params=[False, True], ids=["log-ok", "log-failed"])
def auth_log_failure(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path | None:
    if not request.param:
        return None
    blocker = tmp_path / "auth-log-secret"
    blocker.write_text("这是文件，不能作为日志父目录", encoding="utf-8")
    destination = blocker / "errors.log"
    original = logging.Logger.callHandlers

    def call_handlers(logger: logging.Logger, record: logging.LogRecord) -> None:
        original(logger, record)
        if record.getMessage().startswith((
            "OAuth 凭据访问失败:", "ChatGPT OAuth 凭据缺少 access_token。artifact=", "Codex 认证文件缺少 tokens 对象: artifact=",
        )):
            # 原主错误已交现有诊断handler；本次日志写入由真实OS拒绝。
            with destination.open("a", encoding="utf-8"):
                pass

    monkeypatch.setattr(logging.Logger, "callHandlers", call_handlers)
    return destination


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    "access_token", "tokens", "read_target", "read_migration", "read_refresh",
    "publish_migration", "publish_refresh",
])
async def test_auth_failure_keeps_agent_visible_and_recovers_same_entry(
    auth_service, monkeypatch, caplog, request, failure, auth_log_failure,
):
    app, config_service, target, source, record = auth_service
    artifact = "codex_auth" if failure in {"tokens", "read_migration", "read_refresh"} else "chatgpt_auth"
    path = target if artifact == "chatgpt_auth" else source
    io_failure = PermissionError(errno.EACCES, "读取失败 private-auth-marker", str(path))
    original_read = Path.read_text
    original_open_private = chatgpt_auth.open_private_file

    def read_text(current, *args, **kwargs):
        if current == path:
            raise io_failure
        return original_read(current, *args, **kwargs)

    def open_private_file(current, *args, **kwargs):
        if current == target:
            raise io_failure
        return original_open_private(current, *args, **kwargs)

    def publish(*args, **kwargs):
        raise io_failure

    async def prepare_model():
        binding = config_service.get_agent_runtime_config("default")
        credentials = await config_service.prepare_llm_credentials(binding["models"])
        with config_service.use_llm_credentials(credentials):
            return prepare_agent_model("default", config_service).model

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
        initial = await client.get("/api/v1/agents/default")
        assert initial.status_code == 200, initial.text
        assert initial.json()["data"]["default_model_plan_id"] == "oauth"
        catalog = await client.get("/api/v1/model-plans")
        assert catalog.status_code == 200, catalog.text
        [plan] = catalog.json()["data"]["plans"]
        assert plan["model_plan_id"] == "oauth"
        assert plan["primary"]["model_ref"] == {"provider_id": "codex", "model_id": "main"}
        await (await prepare_model()).aclose()
        if failure == "access_token":
            target.write_bytes(b"{}\n")
        elif failure == "tokens":
            source.write_bytes(b"{}\n")
            target.unlink()
        elif failure in {"read_migration", "publish_migration"}:
            target.unlink()
        elif failure in {"read_refresh", "publish_refresh"}:
            target.write_text(json.dumps({**record, "expires_at": 0}), encoding="utf-8")
        before = {file: file.read_bytes() if file.exists() else None for file in (source, target)}
        responses = []
        with monkeypatch.context() as patch:
            if failure == "read_target":
                patch.setattr(chatgpt_auth, "open_private_file", open_private_file)
            elif failure.startswith("read_"):
                patch.setattr(Path, "read_text", read_text)
            elif failure == "publish_migration":
                patch.setattr(_atomic, "rename_entry_exclusive", publish)
            elif failure == "publish_refresh":
                patch.setattr(os, "replace", publish)
            for endpoint in ("/api/v1/agents", "/api/v1/agents/default"):
                response = await client.get(endpoint, headers={"X-Request-ID": "auth-diagnostics-contract"})
                assert response.status_code == 200, response.text
                assert response.headers["X-Request-ID"] == response.json()["request_id"] == "auth-diagnostics-contract"
                data = response.json()["data"]
                default = next(a for a in data if a["agent_id"] == "default") if isinstance(data, list) else data
                assert default == initial.json()["data"]
                assert str(source) not in response.text and str(target) not in response.text
                assert "private-auth-marker" not in response.text
                assert "auth-log-secret" not in response.text
                responses.append(response.json())
            active_catalog = await client.get("/api/v1/model-plans")
            assert active_catalog.status_code == 200, active_catalog.text
            assert active_catalog.json()["data"] == catalog.json()["data"]
            with pytest.raises(RuntimeError) as caught:
                await prepare_model()
            assert "provider_id=codex, model_id=main" in str(caught.value)
            assert f"artifact={artifact}: stage=" in str(caught.value)
            assert str(path) not in str(caught.value)
            assert "auth-log-secret" not in str(caught.value)
            if auth_log_failure is not None:
                assert "diagnostic_sink_error=" in str(caught.value)
                cause = caught.value.__cause__
                assert cause is not None and cause.__cause__ is not None
                assert any(str(auth_log_failure) in note for note in cause.__cause__.__notes__)
            else:
                assert "diagnostic_sink_error" not in str(caught.value)
            if failure.startswith(("read_", "publish_")):
                assert type(caught.value.__cause__) is PermissionError
                assert caught.value.__cause__.__cause__ is io_failure
        assert {file: file.read_bytes() if file.exists() else None for file in (source, target)} == before
        assert str(path) in caplog.text
        assert "test-refresh" not in caplog.text and "test-id" not in caplog.text
        assert record["access_token"] not in caplog.text
        if failure.startswith(("read_", "publish_")):
            assert f"{type(io_failure).__name__}: {io_failure}" in caplog.text
            assert all(r.exc_info is None for r in caplog.records if "OAuth 凭据访问失败" in r.getMessage())
        assert list(target.parent.glob(".auth.json.*")) == []
        if not failure.startswith("publish_"):
            target.write_text(json.dumps(record), encoding="utf-8")
            restrict_private_path_access(target)
        if failure == "tokens":
            source.write_text(json.dumps({"tokens": {key: value for key, value in record.items() if key != "expires_at"}}), encoding="utf-8")
        recovered = await client.get("/api/v1/agents/default")
        assert recovered.status_code == 200, recovered.text
        assert recovered.json()["data"] == initial.json()["data"]
        await (await prepare_model()).aclose()
        assert json.loads(target.read_bytes()) == record
        context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
        mode = "log-failed" if auth_log_failure is not None else "log-ok"
        (context.artifacts_dir / f"auth-errors-{failure}-{mode}.json").write_text(json.dumps({
            "responses": responses, "recovered": recovered.json(),
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
