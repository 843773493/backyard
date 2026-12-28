"""双 Workspace 插件生命周期装具及按 Workspace 绑定的探针包。"""


from __future__ import annotations

import json
import zipfile
from contextlib import ExitStack
from pathlib import Path

import commentjson
import httpx
import pytest

from tests.harness.python.run_context import TestRunContext
from tests.support.plugin_package import native_plugin_target
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.processes.workspace import (
    close_backend_process,
    start_backend_process,
)
from tests.support.service_plugin_probe import PYTHON_PLUGIN
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_test_workspace,
)

HOOK_PLUGIN = """
import asyncio, os
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import uvicorn
from backyard.gateway.v2.service_plugin_pb2 import PluginHookEvent, PluginHookReply
from google.protobuf.json_format import MessageToDict, ParseDict
from backyard_plugin_sdk.commands import plugin_command_router
from backyard_plugin_sdk.logging import configure_application_logging

configure_application_logging(service="hook-probe")
app = FastAPI()
events = []

async def shutdown():
    server.should_exit = True

@app.middleware("http")
async def authenticate(request, call_next):
    if request.headers.get("X-Local-Token") != os.environ["BACKYARD_RUNTIME_CONTROL_TOKEN"]:
        return JSONResponse({}, status_code=403)
    return await call_next(request)

app.include_router(plugin_command_router({}, shutdown=shutdown))

@app.post("/services/checks/api/hooks/v1")
async def observe(request: Request):
    event = ParseDict(await request.json(), PluginHookEvent())
    events.append(MessageToDict(event, preserving_proto_field_name=True))
    if event.hook_id == "deny":
        return {"decision": "deny", "reason": "策略禁止此次写入"}
    if event.hook_id == "wait":
        return {"decision": "continue", "require_user_confirmation": True}
    if event.hook_id == "timeout":
        await asyncio.sleep(5)
    return MessageToDict(PluginHookReply(decision="continue"))

@app.get("/services/checks/observed")
async def observed():
    return events

server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=int(os.environ["BACKYARD_PLUGIN_PORT"]), log_config=None))
asyncio.run(server.serve())
"""


@pytest.fixture
def workspace_plugin_case(request: pytest.FixtureRequest, unused_tcp_port_factory):
    if getattr(request, "param", "normal") == "team_defaults":
        request.getfixturevalue("bundled_workspace_team")
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    template = Path.cwd() / "tests/fixtures/workspaces/default_test_workspace"
    config = Path.cwd() / "configs/tests/workspace/default.jsonc"
    schema = Path.cwd() / "configs/workspace_schema.jsonc"
    gateway_workspace = prepare_test_workspace(workspace_root=context.workspace_root / "gateway-default",
        template_root=template, template_items=())
    install_test_workspace_config(workspace_root=gateway_workspace, config_path=config, schema_path=schema)
    workspaces = [
        prepare_test_workspace(workspace_root=context.workspace_root / name,
            template_root=template, template_items=())
        for name in ("workspace-a", "workspace-b")
    ]
    for workspace in workspaces:
        install_test_workspace_config(workspace_root=workspace, config_path=config, schema_path=schema)

    gateway_port = unused_tcp_port_factory()
    gateway_url = f"http://127.0.0.1:{gateway_port}"
    mode = getattr(request, "param", "normal")
    replay = request.getfixturevalue("team_model_replay") if mode == "team_shared" else None
    for workspace in [gateway_workspace, *workspaces]:
        config_path = workspace / ".bkyd/workspace.jsonc"
        payload = commentjson.loads(config_path.read_text(encoding="utf-8"))
        workspace_settings = payload["settings"]["workspace"]
        for profile in payload["profiles"].values():
            options = profile["settings"].get("model_options", {})
            if "api_key" in options:
                options["api_key"] = ""
        workspace_settings.setdefault("runtime", {}).setdefault("gateway", {}).setdefault("connection", {})["url"] = gateway_url
        if replay is not None:
            workspace_settings["llm"] = {
                "providers": {"team-replay": {"models": {"default": {"model": "team-replay", "config_ref": "context:provider/team-replay"}},
                                              "config_ref": "#/profiles/provider.team-replay"}},
                "model_plans": {"default": {"name": "团队回归", "primary": {"provider_id": "team-replay", "model_id": "default"}, "fallbacks": []}},
            }
            payload["profiles"]["provider.team-replay"] = {"extends": "context:workspace", "settings": {"model_options": {
                "endpoint": "https://team-replay.invalid/v1", "api_key": "${TEAM_MODEL_REPLAY_KEY}", "custom_llm_provider": "openai",
                "api_mode": {"protocol": "chat_completions", "model_info": {"supports_function_calling": True}},
            }}}
        config_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    interrupted_creation = mode in {"interrupted", "deleted", "cancelled"}
    asgi_app = "app.gateway.main:app"
    extra_env = None
    if interrupted_creation:
        asgi_app = "tests.support.workspace_plugin_creation_app:app"
    elif replay is not None:
        asgi_app = "tests.support.workspace_team_restart_app:app"
        extra_env = {
            **replay.environment, "TEAM_MODEL_REPLAY_KEY": "replay-only-not-a-credential",
            "BACKYARD_TEAM_DISABLE_FAULT": str(context.artifacts_dir / "team-disable-fault"),
        }
    creation_gate = context.artifacts_dir / "creation.blocked"
    if interrupted_creation:
        creation_gate.touch()
    home = context.backyard_home_for_node(request.node.nodeid)
    with ExitStack() as processes:
        attached_url = None
        if mode == "team_independent":
            backend = start_backend_process(
                workspace_root=str(gateway_workspace), port=unused_tcp_port_factory(), log_name="team-independent",
                backyard_home=home, artifacts_dir=context.artifacts_dir,
            )
            processes.callback(close_backend_process, backend)
            attached_url = f"http://127.0.0.1:{backend.port}"
        gateway = start_gateway_process(workspace_root=gateway_workspace, default_backend_url=attached_url,
            port=gateway_port,
            asgi_app=asgi_app,
            extra_env={"BACKYARD_PLUGIN_CREATION_TEST_MODE": mode,
                "BACKYARD_PLUGIN_CREATION_TEST_GATE": str(creation_gate),
                "BACKYARD_PLUGIN_CREATION_TEST_AUDIT": str(context.artifacts_dir / "creation-attempts.jsonl")}
                if interrupted_creation else extra_env,
            backyard_home=home, artifacts_dir=context.artifacts_dir)
        processes.callback(close_gateway_process, gateway)
        with httpx.Client(base_url=f"http://127.0.0.1:{gateway.port}", headers=LOCAL_TOKEN_HEADERS,
            timeout=30, trust_env=False) as client:
            yield client, context, workspaces


def _package(path: Path, *, package_id: str, version: str = "1.0.0", mode: str = "") -> Path:
    manifest = {
        "manifest_version": 1,
        "package_id": package_id,
        "version": version,
        "name": "Workspace 生命周期探针",
        "target": native_plugin_target("python"),
        "extension_contract_version": 1,
        "plugins": [{
            "id": "probe",
            "name": "Workspace 进程探针",
            "instance_scope": "workspace",
            "requires": [{"extension_point": "services", "version": 1}, {"extension_point": "configuration", "version": 1}],
            "contributes": {"services": [{"service_id": "echo", "service_type": "terminal", "protocol": "http"}],
                "configuration": {"type": "object", "additionalProperties": False,
                    "properties": {"label": {"type": "string"}, "credentialValue": {"type": "string", "writeOnly": True}}}},
            "runtime": "python",
            "entrypoint": ["nested/entry.py", mode] if mode else ["nested/entry.py"],
            "management_protocol_version": 1,
        }],
    }
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("plugin.jsonc", json.dumps(manifest))
        archive.writestr("nested/entry.py", PYTHON_PLUGIN.replace(
            "'pid': os.getpid(), 'instance_id': identity['instance_id'],",
            "'parameters': {key: ('<private-present>' if key == 'credentialValue' else value) for key, value in json.loads(os.environ['BACKYARD_PLUGIN_PARAMETERS']).items()}, 'credential_digest': __import__('hashlib').sha256(json.loads(os.environ['BACKYARD_PLUGIN_PARAMETERS']).get('credentialValue', '').encode()).hexdigest(), 'pid': os.getpid(), 'instance_id': identity['instance_id'],"))
        archive.writestr("nested/local_module.py", "VALUE = 1\n")
    return path
