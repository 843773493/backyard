"""真实 Gateway 与多 Workspace 的搜索装具。"""


import json
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

import commentjson
import pytest

from app.gateway.control.gateway_state import GatewayStateStore
from app.gateway.credentials import load_or_create_gateway_id
from app.gateway.registry import GatewayWorkspaceRegistry, WorkspaceTarget
from tests.harness.python.run_context import TestRunContext
from tests.support.developer_tools import (
    seed_developer_tools_package,
)
from tests.support.model_stream.config import ModelStreamReplay, model_stream_replay
from tests.support.model_stream.workspace import prepare_source_workspace
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    start_gateway_process,
)
from tests.support.processes.workspace import (
    BackendProcess,
    close_backend_process,
    start_backend_process,
    workspace_backend_id_for_root,
)
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_default_test_workspace,
)


@dataclass(frozen=True)
class FederatedSearchNetwork:
    workspace: Path
    secondary: Path
    stopped: Path
    gateway_home: Path
    gateway_id: str
    gateway_port: int
    backend_port: int
    artifacts: Path
    backends: list[BackendProcess]
    developer_tools_version: str
    model: ModelStreamReplay | None = None

    def start(self):
        return start_gateway_process(
            workspace_root=self.workspace, default_backend_url=f"http://127.0.0.1:{self.backend_port}",
            port=self.gateway_port, backyard_home=self.gateway_home, artifacts_dir=self.artifacts,
        )


@pytest.fixture
def federated_search_network(request: pytest.FixtureRequest, integration_workspace_root_path: str, monkeypatch: pytest.MonkeyPatch,
            prepared_developer_tools_package: Path) -> Iterator[FederatedSearchNetwork]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    runtime = context.runtime_root_for_node(request.node.nodeid)
    workspace = Path(integration_workspace_root_path)
    ports = integration_ports_for_file(Path(request.node.path))
    use_model_stream = getattr(request, "param", {}).get("model_stream", False)
    if use_model_stream:
        monkeypatch.setenv("BACKYARD_E2E_MODEL_KEY", "e2e-local-model-key")
        workspace = prepare_source_workspace(context, ports.port(10))
    secondary, stopped = workspace / "secondary-b", workspace / "stopped-c"
    for root in (secondary, stopped):
        prepare_default_test_workspace(workspace_root=root, template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace", fresh_identity=True)
        install_test_workspace_config(workspace_root=root, config_path=workspace / ".bkyd/workspace.jsonc",
                                      schema_path=workspace / ".bkyd/workspace_schema.jsonc")
    for root in (workspace, secondary):
        for directory in ("search-one", "search-two"):
            target = root / directory
            (target / "needle-directory").mkdir(parents=True)
            (target / "empty").mkdir()
            for name in ("needle-a.txt", "needle-b.txt", "needle-c.md"):
                (target / name).write_text("🧪 needle\ncontext\nneedle\n", encoding="utf-8")
            (target / "long-preview.txt").write_text("c" * 2200 + "\nnoticeword " + "p" * 2200 + "\n", encoding="utf-8")
            (target / "covered.txt").write_bytes(b"\xffneedle in a file without valid UTF-8")
    gateway_home = runtime / "gateway-home"
    seed_developer_tools_package(prepared_developer_tools_package, gateway_home)
    gateway_id = load_or_create_gateway_id(gateway_home / "state/gateway/identity.json")
    # 本机目录控制链和 Gateway 使用同一原生身份；独立 HOME 会产生互不相认的本机令牌。
    credential = gateway_home / "state/gateway/credentials/local-token"
    credential.parent.mkdir(parents=True, exist_ok=True)
    credential.write_text(LOCAL_TOKEN_HEADERS["X-Local-Token"] + "\n", encoding="utf-8")
    credential.chmod(0o600)
    with ExitStack() as cleanup:
        service_ports = {"backend-0": ports.port(0), "backend-1": ports.port(1), "gateway": ports.port(20)}
        (context.artifacts_dir / "port-allocation.json").write_text(
            json.dumps({"ports": service_ports}) + "\n", encoding="utf-8",
        )
        gateway_url = f"http://127.0.0.1:{service_ports['gateway']}"
        monkeypatch.setenv("BACKYARD_GATEWAY_URL", gateway_url)
        model = cleanup.enter_context(model_stream_replay(
            context.artifacts_dir, runtime_root=runtime,
            business_assertion="agent-discovers-selected-workspaces-and-searches-canonical-messages",
        )) if use_model_stream else None
        fixture = FederatedSearchNetwork(workspace, secondary, stopped, gateway_home, gateway_id, service_ports["gateway"],
                          service_ports["backend-0"], context.artifacts_dir, [],
                          prepared_developer_tools_package.name, model)
        for index, root in enumerate((workspace, secondary)):
            # 独立 Backend 的配置校验和运行时交接均须指向本装具的 Gateway。
            config_path = root / ".bkyd/workspace.jsonc"
            config = commentjson.loads(config_path.read_text(encoding="utf-8"))
            config["settings"]["workspace"].setdefault("runtime", {}).setdefault("gateway", {}).setdefault("connection", {})["url"] = gateway_url
            config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            backend = start_backend_process(workspace_root=str(root), port=service_ports[f"backend-{index}"], log_name=f"backend-{index}",
                                            backyard_home=fixture.gateway_home, artifacts_dir=fixture.artifacts,
                                            asgi_app="tests.support.e2e_control.communication_backend_app:app" if model else "app.main:app",
                                            env_overrides=model.environment if model else None,
                                            )
            cleanup.callback(close_backend_process, backend)
            fixture.backends.append(backend)
        # 外部后端登记是查询输入，目录历史不通过磁盘写入或 mock 准备。
        gateway_root = fixture.gateway_home / "state/gateway"
        state = GatewayStateStore(path=gateway_root / "gateway.sqlite")
        registry = GatewayWorkspaceRegistry(gateway_id=gateway_id, storage_path=gateway_root / "workspaces.json", state_store=state)
        try:
            for root, url, name in ((secondary, f"http://127.0.0.1:{service_ports['backend-1']}", "Unrelated workspace"), (stopped, "", "Stopped")):
                registry.upsert(WorkspaceTarget(
                    gateway_id=gateway_id, workspace_id=workspace_backend_id_for_root(root), name=name,
                    root_path=str(root), backend_url=url, connection_kind="local", desired_running=False,
                ), activate=False)
        finally:
            registry.close()
            state.close()
        yield fixture
