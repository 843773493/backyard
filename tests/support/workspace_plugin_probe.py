"""双 Workspace 插件生命周期装具及按 Workspace 绑定的探针包。"""


from __future__ import annotations

import json
import zipfile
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
from tests.support.service_plugin_probe import PYTHON_PLUGIN
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_test_workspace,
)


@pytest.fixture
def workspace_plugin_case(request: pytest.FixtureRequest, unused_tcp_port: int):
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

    gateway_url = f"http://127.0.0.1:{unused_tcp_port}"
    for workspace in [gateway_workspace, *workspaces]:
        config_path = workspace / ".boxteam/workspace.jsonc"
        payload = commentjson.loads(config_path.read_text(encoding="utf-8"))
        workspace_settings = payload["settings"]["workspace"]
        for profile in payload["profiles"].values():
            options = profile["settings"].get("model_options", {})
            if "api_key" in options:
                options["api_key"] = ""
        workspace_settings.setdefault("runtime", {}).setdefault("gateway", {}).setdefault("connection", {})["url"] = gateway_url
        config_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    interrupted_creation = getattr(request, "param", "normal") in {"interrupted", "deleted", "cancelled"}
    creation_gate = context.artifacts_dir / "creation.blocked"
    if interrupted_creation:
        creation_gate.touch()
    gateway = start_gateway_process(workspace_root=gateway_workspace, default_backend_url=None,
        port=unused_tcp_port,
        asgi_app="tests.support.workspace_plugin_creation_app:app" if interrupted_creation else "app.gateway.main:app",
        extra_env={"BOXTEAM_PLUGIN_CREATION_TEST_MODE": getattr(request, "param", "normal"),
            "BOXTEAM_PLUGIN_CREATION_TEST_GATE": str(creation_gate),
            "BOXTEAM_PLUGIN_CREATION_TEST_AUDIT": str(context.artifacts_dir / "creation-attempts.jsonl")}
            if interrupted_creation else None,
        boxteam_home=context.boxteam_home_for_node(request.node.nodeid), artifacts_dir=context.artifacts_dir)
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{gateway.port}", headers=LOCAL_TOKEN_HEADERS,
            timeout=30, trust_env=False) as client:
            yield client, context, workspaces
    finally:
        close_gateway_process(gateway)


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
            "'parameters': {key: ('<private-present>' if key == 'credentialValue' else value) for key, value in json.loads(os.environ['BOXTEAM_PLUGIN_PARAMETERS']).items()}, 'credential_digest': __import__('hashlib').sha256(json.loads(os.environ['BOXTEAM_PLUGIN_PARAMETERS']).get('credentialValue', '').encode()).hexdigest(), 'pid': os.getpid(), 'instance_id': identity['instance_id'],"))
        archive.writestr("nested/local_module.py", "VALUE = 1\n")
    return path
