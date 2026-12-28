"""真实 Gateway 与共享 Backend；模型使用共享精确回放。"""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import sqlite3
from collections.abc import AsyncIterator
from contextlib import ExitStack, closing
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

import commentjson
import httpx
import pytest
import websockets
from fastapi import FastAPI, HTTPException

from app.core.gateway_credentials import get_gateway_local_token
from app.core.trace_middleware import TraceMiddleware
from app.domain.agent_memory import HistoryMemory, MemorySource
from app.gateway.credentials import (
    FederationCredential,
    FederationCredentialStore,
    load_or_create_gateway_id,
)
from app.gateway.federation import FEDERATION_PROTOCOL_VERSION, RemoteGatewayConnection
from app.gateway.main import gateway_http_exception_handler
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.routes.workspaces_managed import router as managed_workspaces_router
from app.gateway.runtime.controller import GatewayWorkspaceRuntimeController
from app.gateway.runtime.port_forwarding import PortForwardManager
from app.gateway.runtime.workspace import WorkspaceRuntime
from app.schemas.internal_v2.agent_memory import MemoryRoute
from app.services.infrastructure.agent_memory.store import (
    AgentMemoryStore,
    history_contribution_id,
)
from app.services.infrastructure.session_trace.store import TraceEventStore
from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.harness.python.run_context import TestRunContext
from tests.support.model_stream.config import ModelStreamReplay, model_stream_replay
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    GatewayProcess,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_default_test_workspace,
)


@dataclass
class SharedBackendCase:
    client: httpx.AsyncClient
    context: TestRunContext
    roots: tuple[Path, Path]
    backyard_home: Path
    replay: ModelStreamReplay
    gateway: GatewayProcess
    planned_calls: dict[str, dict[str, str]] = field(default_factory=dict)

    async def data(self, method: str, path: str, **kwargs):
        response = await self.client.request(method, path, **kwargs)
        assert response.status_code == 200, response.text
        payload = response.json()
        assert response.headers["X-Request-ID"] == payload["request_id"]
        return payload["data"]

    async def plan(self, workspace_id: str, session_id: str, text: str) -> str:
        main = await self.data("GET", f"/api/v1/sessions/{session_id}/main-thread", headers={"X-Backyard-Workspace-Id": workspace_id})
        thread_id = main["thread_id"]
        port = integration_ports_for_file(self.context.test_file).port(48)
        interaction = build_cassette(
            asset_id="shared-managed-backend", model="e2e-stub-model",
            url=f"http://127.0.0.1:{port}/v1/chat/completions",
            frames=chat_completion_frames(
                response_id="chatcmpl-shared-owner", model="e2e-stub-model",
                deltas=({"role": "assistant", "content": text},), finish_reason="stop",
            ),
        ).raw["interactions"][0]
        call, = self.replay.control.plan_model_calls(session_id, thread_id, [interaction])
        self.planned_calls[call] = {"session_id": session_id, "thread_id": thread_id, "model_call_id": call}
        return call

    def request(self, call: str) -> dict[str, object]:
        artifact = json.loads((self.replay.artifacts / (call + ".json")).read_text(encoding="utf-8"))
        assert artifact["identity"] == self.planned_calls[call]
        assert artifact["request"]["stream"] is True
        return artifact["request"]

    async def complete_turn(self, workspace_id: str, session_id: str, message: str, answer: str) -> str:
        call = await self.plan(workspace_id, session_id, answer)
        job_id = await self.submit_turn(workspace_id, session_id, message)
        await self.wait_for_completed_turn(workspace_id, session_id, job_id)
        wire = self.request(call)
        messages = wire["messages"]
        assert isinstance(messages, list)
        assert any(item["role"] == "user" and item["content"] == message for item in messages)
        return call

    async def submit_turn(self, workspace_id: str, session_id: str, message: str) -> str:
        headers = {"X-Backyard-Workspace-Id": workspace_id}
        accepted = await self.data("POST", f"/api/v1/sessions/{session_id}/messages", headers=headers, json={
            "operation_id": f"op_{uuid4().hex}",
            "message": {"content": message}, "run": {"mode": "single_agent", "agent_id": "default"},
        })
        return accepted["job_id"]

    async def wait_for_completed_turn(self, workspace_id: str, session_id: str, job_id: str) -> None:
        headers = {"X-Backyard-Workspace-Id": workspace_id}
        async with asyncio.timeout(60):
            while True:
                job = await self.data("GET", f"/api/v1/jobs/{job_id}", headers=headers)
                if job["status"] in {"completed", "failed", "interrupted", "cancelled"}:
                    assert job["status"] == "completed", job
                    assert job["session_id"] == session_id
                    return
                await asyncio.sleep(0.1)

    async def restart_gateway(self, *, bootstrap_workspace: bool = True, force: bool = False) -> None:
        previous = self.gateway
        await asyncio.to_thread(close_gateway_process, previous, force=force)
        self.gateway = await asyncio.to_thread(
            start_gateway_process, workspace_root=self.roots[0], default_backend_url=None, port=previous.port,
            backyard_home=self.backyard_home, artifacts_dir=self.context.artifacts_dir / "gateway-restarted",
            asgi_app="tests.support.e2e_control.gateway_app:app",
            bootstrap_workspace=bootstrap_workspace,
            extra_env={**self.replay.environment, "LITELLM_LOCAL_MODEL_COST_MAP": "true"},
        )
        assert self.gateway.process.pid != previous.process.pid


@pytest.fixture
async def shared_backend_case(request: pytest.FixtureRequest) -> AsyncIterator[SharedBackendCase]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    ports = integration_ports_for_file(Path(request.node.path))
    roots = (context.workspace_root / getattr(request, "param", "primary"), context.workspace_root / "secondary")
    for root in roots:
        prepare_default_test_workspace(
            workspace_root=root, template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
        )
        (root / ".bkyd/workspace-identity.json").unlink(missing_ok=True)
        config_path = install_test_workspace_config(
            workspace_root=root, config_path=Path.cwd() / "configs/tests/workspace/default.jsonc",
            schema_path=Path.cwd() / "configs/workspace_schema.jsonc",
        )
        config = commentjson.loads(config_path.read_text())
        workspace_settings = config["settings"]["workspace"]
        provider = workspace_settings["llm"]["providers"]["primary"]
        config["profiles"]["provider.primary"]["settings"]["model_options"] = {
            "endpoint": f"http://127.0.0.1:{ports.port(48)}/v1",
            "api_key": "", "custom_llm_provider": "openai",
            "api_mode": {
                "protocol": "chat_completions", "model_info": {"supports_function_calling": True, "supports_reasoning": False},
                "supports_reasoning": {"reasoning_content": False},
            },
        }
        provider["models"]["default"]["model"] = "e2e-stub-model"
        workspace_settings["llm"]["model_plans"]["default"]["fallbacks"] = []
        config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n")
    backyard_home = context.backyard_home_for_node(request.node.nodeid)
    with model_stream_replay(
        context.artifacts_dir / request.node.name, runtime_root=context.runtime_root_for_node(request.node.nodeid),
        business_assertion="shared-backend-mount-isolation-and-controlled-exit",
    ) as replay:
        ports.port(20)
        gateway = await asyncio.to_thread(
            start_gateway_process, workspace_root=roots[0], default_backend_url=None, port=ports.port(20),
            backyard_home=backyard_home, artifacts_dir=context.artifacts_dir / "gateway",
            asgi_app="tests.support.e2e_control.gateway_app:app",
            extra_env={**replay.environment, "LITELLM_LOCAL_MODEL_COST_MAP": "true"},
        )
        case = None
        try:
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{ports.port(20)}", headers=LOCAL_TOKEN_HEADERS, timeout=180,
            ) as client:
                case = SharedBackendCase(client, context, roots, backyard_home, replay, gateway)
                yield case
                assert {path.stem for path in replay.artifacts.glob("*.json")} == set(case.planned_calls)
        finally:
            await asyncio.to_thread(close_gateway_process, case.gateway if case is not None else gateway)


async def _join_group(case: SharedBackendCase):
    # Gateway 先监听再恢复 Backend。代次须取自真正启动完成的主挂载。
    async with asyncio.timeout(60):
        while (await case.client.get("/api/v1/health")).status_code == 503:
            await asyncio.sleep(0.25)
    initial = await case.data("GET", "/api/gateway/workspaces")
    primary = next(item for item in initial["items"] if item["system_default"])
    added = await case.data("POST", "/api/gateway/workspaces/local", json={
        "root_path": str(case.roots[1]), "name": "Secondary",
    })
    secondary = next(item for item in added["items"] if item["name"] == "Secondary")
    assert secondary["status"] == "ready"
    assert secondary["backend_generation"] == primary["backend_generation"]
    assert set(secondary["affected_workspace_ids"]) == {primary["workspace_id"], secondary["workspace_id"]}
    return primary["workspace_id"], secondary["workspace_id"], secondary


@pytest.mark.asyncio
async def test_memory_audience_uses_target_mount_on_shared_backend(shared_backend_case: SharedBackendCase) -> None:
    case = shared_backend_case
    primary, secondary, joined = await _join_group(case)
    origin, target = ({"X-Backyard-Target-Gateway-Id": joined["gateway_id"], "X-Backyard-Workspace-Id": workspace}
                      for workspace in (primary, secondary))
    endpoint = "/api/v1/agent-memory"
    personal = "/api/gateway/agent-memory"
    home = {"X-Backyard-Target-Gateway-Id": joined["gateway_id"]}
    operation = "/writes/" + uuid4().hex
    for prefix, headers, audience in ((endpoint, target, "workspace"), (personal, home, "home")):
        await case.data("POST", prefix + operation, headers=headers,
                        json={"action": "create", "text": audience, "audience": audience})
    assert (case.backyard_home / "state/agent-memory.sqlite").is_file()
    assert all((root / ".bkyd/agent-memory.sqlite").is_file() for root in case.roots)
    assert await case.data("GET", endpoint + operation, headers=origin) == {"status": "unknown"}
    assert not (await case.data("POST", endpoint + "/read", headers=origin, json={}))["entries"]
    assert [row["text"] for row in (await case.data("POST", endpoint + "/read", headers=target, json={}))["entries"]] == ["workspace"]
    assert [row["text"] for row in (await case.data("POST", personal + "/read", headers=home, json={}))["entries"]] == ["home"]

    writers = [{**home, "X-Backyard-Memory-Workspace-Id": workspace,
                "X-Backyard-Backend-Generation": joined["backend_generation"]} for workspace in (primary, secondary)]
    write = personal + "/writes/" + uuid4().hex
    body = {"action": "create", "audience": "home", "text": "第一工作区提交"}
    receipt = await case.data("POST", write, headers=writers[0], json=body)
    assert await case.data("GET", write, headers=writers[0]) == receipt
    forged = {**writers[1], "X-Backyard-Memory-Actor": f"{joined['gateway_id']}/{primary}"}
    assert await case.data("GET", write, headers=forged) == {"status": "unknown"}
    assert (await case.client.post(write, headers=writers[1], json=body)).status_code == 409
    assert (await case.client.get(write, headers={**writers[0], "Origin": "http://localhost"})).status_code == 403
    publication = personal + "/publications/" + uuid4().hex
    await case.data("POST", publication, headers=writers[0], json={
        "audience": "home", "entries": [{"contribution_id": "one", "text": "独立贡献"}],
    })
    assert (await case.client.post(publication + "/withdraw", headers=writers[1], json={"contribution_id": "one"})).status_code == 409
    assert (await case.data("GET", publication, headers=writers[1]))["revision"] is None
    stopped = await case.data("POST", f"/api/gateway/workspaces/{secondary}/runtime/stop")
    assert stopped["affected_workspace_ids"] == [secondary]
    assert await case.data("GET", write, headers=writers[0]) == receipt
    await case.data("POST", f"/api/gateway/workspaces/{secondary}/runtime/start")
    assert [row["text"] for row in (await case.data("POST", endpoint + "/read", headers=target, json={}))["entries"]] == ["workspace"]


@pytest.mark.asyncio
async def test_memory_withdrawal_stays_with_removed_workspace(shared_backend_case: SharedBackendCase) -> None:
    case = shared_backend_case
    primary, secondary, joined = await _join_group(case)
    gateway = joined["gateway_id"]
    action = uuid4().hex
    source = MemorySource(gateway, primary, "ses_" + uuid4().hex, "thr_" + uuid4().hex)
    entry = HistoryMemory(source, None, "frozen-boundary", "已失效的约定")
    contribution = history_contribution_id(action, source)
    path = f"/api/gateway/agent-memory/publications/{action}/withdraw"

    def writer(member):
        return {"X-Backyard-Target-Gateway-Id": gateway, "X-Backyard-Memory-Workspace-Id": member["workspace_id"],
                "X-Backyard-Backend-Generation": member["backend_generation"]}

    # 经原 owner 登记交接，目标已收，发起库仍未登记结果。
    with closing(AgentMemoryStore.workspace(case.roots[1], secondary)) as sender:
        default = await case.data("GET", "/api/gateway/agent-memory/default", headers=writer(joined))
        route = MemoryRoute.model_validate(default["route"])
        assert sender.begin_delivery(action, "input", route, origin_workspace_id=secondary, sources=(entry,))
        assert sender.begin_forwarded_withdrawal(action, source)
        await case.data("POST", path, headers=writer(joined), json={"contribution_id": contribution})
        await case.data("DELETE", f"/api/gateway/workspaces/{secondary}")

        async def register(root):
            listing = await case.data("POST", "/api/gateway/workspaces/local", json={"root_path": str(root), "name": "Secondary"})
            return next(member for member in listing["items"] if member["name"] == "Secondary")

        replacement = case.context.workspace_root / "replacement"
        replacement.mkdir()
        other = await register(replacement)
        assert other["workspace_id"] != secondary
        assert await case.data("GET", f"{path}/{contribution}", headers=writer(other)) == {"status": "unknown"}
        assert sender.forwarded_history_routes(secondary)
        await case.data("DELETE", f"/api/gateway/workspaces/{other['workspace_id']}")
        restored = await register(case.roots[1])
        assert restored["workspace_id"] == secondary
        assert await case.data("GET", f"{path}/{contribution}", headers=writer(restored)) == {"status": "committed"}
        async with asyncio.timeout(20):
            while sender.forwarded_history_routes(secondary):
                await asyncio.sleep(0.05)


@pytest.fixture
def root_binding_peer_credential(shared_backend_case: SharedBackendCase) -> FederationCredential:
    return FederationCredentialStore(
        storage_path=shared_backend_case.backyard_home / "state/gateway/credentials/federation.json",
    ).issue(connection_id="root-binding-peer", peer_gateway_id="gateway_0123456789abcdef0123456789abcdef", issued_via_ssh_pairing=True)


@pytest.fixture
async def root_binding_relay_client(
    shared_backend_case: SharedBackendCase, root_binding_peer_credential: FederationCredential,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[httpx.AsyncClient]:
    case = shared_backend_case
    source_home = case.backyard_home.with_name(case.backyard_home.name + "-relay")
    source_root = source_home / "state/gateway"
    monkeypatch.setenv("BACKYARD_HOME", str(source_home))
    monkeypatch.setenv("BACKYARD_GATEWAY_ROOT", str(source_root))
    registry = GatewayWorkspaceRegistry(storage_path=source_root / "workspaces.json")
    registry.upsert_remote_gateway(RemoteGatewayConnection(
        connection_id="root-binding-peer", name="Target", host="127.0.0.1", port=22,
        username="integration", private_key_path=None, ssh_config_host=None,
        remote_gateway_port=case.client.base_url.port,
        remote_gateway_id=load_or_create_gateway_id(case.backyard_home / "state/gateway/identity.json"),
        protocol_version=FEDERATION_PROTOCOL_VERSION, source_owner="manual",
    ), runtime=WorkspaceRuntime(service_urls={"workspace_api": str(case.client.base_url)}))
    FederationCredentialStore(storage_path=source_root / "credentials/federation.json").put(root_binding_peer_credential)
    app = FastAPI()
    app.add_middleware(TraceMiddleware)
    app.add_exception_handler(HTTPException, gateway_http_exception_handler)
    app.state.registry = registry
    app.state.port_forward_manager = PortForwardManager(
        registry=registry, storage_path=source_root / "port-forwards.json", log_dir=source_root / "logs",
    )
    app.state.workspace_runtime_controller = GatewayWorkspaceRuntimeController(
        registry=registry, project_root=Path.cwd(), log_dir=source_root / "logs",
    )
    app.include_router(managed_workspaces_router)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://source-gateway",
            headers={"X-Local-Token": get_gateway_local_token()},
        ) as client:
            yield client
    finally:
        registry.close()


@pytest.mark.asyncio
async def test_workspace_startup_log_keeps_owner_without_native_roots_in_diagnostics(
    shared_backend_case: SharedBackendCase, root_binding_peer_credential: FederationCredential,
) -> None:
    case = shared_backend_case
    targets = await case.data("GET", "/api/gateway/workspaces")
    target = next(item for item in targets["items"] if item["system_default"])
    workspace_id = target["workspace_id"]
    health = await case.client.get("/api/v1/health", headers={"X-Backyard-Workspace-Id": workspace_id})
    assert health.status_code == 200, health.text
    assert health.json()["workspace_id"] == workspace_id
    log_id = f"workspace:{workspace_id}:workspace_api"
    receipts = []
    for route, owner_field, headers in (
        ("/api/gateway/diagnostics", "workspace_id", LOCAL_TOKEN_HEADERS),
        ("/api/gateway/federation/diagnostics", "remote_workspace_id", {
            "X-Backyard-Federation-Token": root_binding_peer_credential.token,
        }),
    ):
        response = await case.client.get(route, params={
            owner_field: workspace_id, "log_id": log_id, "tail_lines": 1000,
        }, headers=headers)
        assert response.status_code == 200, response.text
        payload = response.json()
        assert response.headers["X-Request-ID"] == payload["request_id"]
        data = payload["data"]
        assert data["selected_log_id"] == log_id
        log = next(item for item in data["logs"] if item["log_id"] == log_id)
        assert log["status"] == "available"
        assert log["workspace_id"] == workspace_id
        assert f"Workspace 挂载 ready: workspace_id={workspace_id}" in log["tail"]
        assert f"Workspace 启动阶段 end: workspace_id={workspace_id}" in log["tail"]
        # 管理诊断有两个明确的原生目录展示字段；其余数据仍不得借用这些路径。
        assert Path(data["control_directory"]) == case.backyard_home / "state/gateway"
        assert Path(data["log_directory"]) == case.backyard_home / "state/logs"
        other_data = json.dumps(
            {key: value for key, value in data.items() if key not in {"control_directory", "log_directory"}},
            ensure_ascii=False,
        )
        for native_root in (*case.roots, case.backyard_home, Path.cwd()):
            assert str(native_root) not in other_data
        receipts.append({"route": route, "request_id": payload["request_id"], "log": log})
    assert not case.planned_calls
    (case.context.artifacts_dir / "startup-log-uri-boundary.json").write_text(
        json.dumps(receipts, ensure_ascii=False, indent=2) + "\n",
    )


@pytest.mark.asyncio
async def test_real_gateway_denies_ungranted_peer_before_directory_registry_or_process_changes(
    shared_backend_case: SharedBackendCase, root_binding_peer_credential: FederationCredential,
    root_binding_relay_client: httpx.AsyncClient,
) -> None:
    case = shared_backend_case
    gateway_root = case.backyard_home / "state/gateway"
    credential = root_binding_peer_credential
    initial = await case.data("GET", "/api/gateway/workspaces")
    target = initial["items"][0]
    backend_before = (await case.client.get("/api/v1/health")).json()
    state_path = gateway_root / "gateway.sqlite"

    def registry_rows():
        with sqlite3.connect(f"file:{state_path}?mode=ro", uri=True) as connection:
            return {
                "targets": connection.execute("SELECT * FROM gateway_workspace_registry ORDER BY workspace_id").fetchall(),
                "metadata": connection.execute("SELECT * FROM gateway_config WHERE config_key='workspace_registry_meta'").fetchall(),
                "revision": connection.execute("SELECT * FROM registry_meta WHERE registry_key='workspace'").fetchall(),
                "journal": connection.execute("SELECT * FROM registry_apply_journal ORDER BY rowid").fetchall(),
            }

    before = registry_rows()
    denied_root = case.context.workspace_root / "denied-peer-created-root"
    assert not denied_root.exists()
    peer_headers = {"X-Backyard-Federation-Token": credential.token}
    receipts = []
    async with httpx.AsyncClient(base_url=str(case.client.base_url), headers=peer_headers, timeout=30) as peer:
        for route, key in (
            ("/api/gateway/federation/workspaces", "items"),
            ("/api/gateway/federation/managed-workspaces", "items"),
            ("/api/gateway/federation/diagnostics", "workspaces"),
        ):
            response = await peer.get(route)
            assert response.status_code == 200, response.text
            assert response.headers["X-Request-ID"] == response.json()["request_id"]
            items = response.json()["data"][key]
            assert items
            assert all("root_path" not in item and "workspace_root" not in item for item in items)
        for method, path, payload in (
            ("POST", "/api/gateway/federation/managed-workspaces", {"root_path": str(denied_root), "create_directory": True}),
            ("DELETE", f"/api/gateway/federation/managed-workspaces/{target['workspace_id']}", None),
        ):
            request_id = f"root-binding-denied-{method.lower()}"
            response = await peer.request(method, path, json=payload, headers={"X-Request-ID": request_id})
            assert response.status_code == 403, response.text
            assert response.headers["X-Request-ID"] == response.json()["request_id"] == request_id
            receipts.append({"method": method, "status": response.status_code, "request_id": request_id})
            assert registry_rows() == before
            assert not denied_root.exists()

    # 源端 ASGI 走生产 relay 路由及真实 HTTP；源策略 allow 不能替代目标独立进程的授权。
    relay_statuses = []
    for method, path, payload in (
        ("POST", "/api/gateway/managed-workspaces", {
            "gateway_connection_id": credential.connection_id, "root_path": str(denied_root), "create_directory": True,
        }),
        ("DELETE", f"/api/gateway/managed-workspaces/{target['workspace_id']}?gateway_connection_id={credential.connection_id}", None),
    ):
        request_id = f"root-binding-relay-denied-{method.lower()}"
        response = await root_binding_relay_client.request(method, path, json=payload, headers={"X-Request-ID": request_id})
        assert response.status_code == 403, response.text
        assert response.headers["X-Request-ID"] == response.json()["request_id"] == request_id
        relay_statuses.append(response.status_code)
        assert registry_rows() == before
        assert not denied_root.exists()
    for route, key in (
        ("/api/gateway/workspaces", "items"), ("/api/gateway/managed-workspaces", "items"),
        ("/api/gateway/inbound-access", "items"), ("/api/gateway/diagnostics", "workspaces"),
    ):
        data = await case.data("GET", route)
        assert data[key]
        assert all("root_path" not in item and "workspace_root" not in item for item in data[key])
    backend_after = (await case.client.get("/api/v1/health")).json()
    for key in ("process_id", "workspace_id", "backend_generation", "mount_manifest_digest"):
        assert backend_after[key] == backend_before[key]
    assert not list(case.replay.artifacts.glob("*.json"))
    (case.context.artifacts_dir / "root-binding-peer-denied.json").write_text(json.dumps({
        "receipts": receipts, "relay_statuses": relay_statuses,
        "registry_unchanged": True, "backend_before": backend_before, "backend_after": backend_after,
    }, ensure_ascii=False, indent=2) + "\n")


@pytest.mark.asyncio
async def test_real_peer_admin_root_binding_survives_restart_and_revocation(
    shared_backend_case: SharedBackendCase, root_binding_peer_credential: FederationCredential,
    root_binding_relay_client: httpx.AsyncClient,
) -> None:
    case = shared_backend_case
    probe = case.roots[1] / "root-binding-probe.txt"
    probe.write_text("原生 owner 的固定根\n")
    registered = await root_binding_relay_client.post("/api/gateway/managed-workspaces", json={
        "gateway_connection_id": root_binding_peer_credential.connection_id,
        "root_path": str(case.roots[1]), "name": "Peer managed root",
    })
    assert registered.status_code == 200, registered.text
    native = await case.data("GET", "/api/gateway/workspaces")
    target = next(item for item in native["items"] if item["name"] == "Peer managed root")
    target_id = target["workspace_id"]
    backend_id = target["workspace_id"]
    assert target["status"] == "ready"
    for forbidden in (str(case.roots[1]), root_binding_peer_credential.token):
        assert forbidden not in registered.text

    async def read_bound_root() -> dict:
        response = await case.client.post(f"/api/v1/workspaces/{backend_id}/resources/navigation", json={
            "uri": f"backyard://workspace/{backend_id}/resources/files/root/{probe.name}", "operation": "read",
        })
        assert response.status_code == 200, response.text
        assert response.headers["X-Request-ID"] == response.json()["request_id"]
        assert response.json()["data"]["content"] == "原生 owner 的固定根\n"
        assert str(case.roots[1]) not in response.text
        return response.json()

    await read_bound_root()
    await case.restart_gateway()
    restored = await case.data("GET", "/api/gateway/workspaces")
    restored_target = next(item for item in restored["items"] if item["workspace_id"] == target_id)
    assert restored_target["workspace_id"] == backend_id
    await read_bound_root()

    removed = await root_binding_relay_client.delete(
        f"/api/gateway/managed-workspaces/{target_id}",
        params={"gateway_connection_id": root_binding_peer_credential.connection_id},
    )
    assert removed.status_code == 200, removed.text
    assert all(item["workspace_id"] != target_id for item in (await case.data("GET", "/api/gateway/workspaces"))["items"])
    assert probe.read_text() == "原生 owner 的固定根\n"
    assert not list(case.replay.artifacts.glob("*.json"))
    (case.context.artifacts_dir / "root-binding-peer-granted.json").write_text(json.dumps({
        "target_id": target_id, "backend_id": backend_id, "gateway_restarted": True,
        "removed_status": removed.status_code,
    }, ensure_ascii=False, indent=2) + "\n")


@pytest.mark.asyncio
async def test_real_gateway_one_backend_two_mounts_and_isolated_session_jobs(shared_backend_case: SharedBackendCase) -> None:
    case = shared_backend_case
    primary, secondary, joined = await _join_group(case)
    ids = (primary, secondary)
    healths = [await case.data("GET", "/api/v1/workspace", headers={"X-Backyard-Workspace-Id": identity}) for identity in ids]
    assert len({item["workspace_id"] for item in healths}) == 2
    for identity, health in zip(ids, healths, strict=True):
        for path in ("/api/v1/workspace", f"/api/v1/workspaces/{health['workspace_id']}/workspace"):
            for invalid in ("/private/backend-header-marker/workspace", r"C:\private\backend-header-marker\workspace",
                            r"\\server\backend-header-marker\workspace"):
                response = await case.client.get(path, headers={
                    "X-Request-ID": "shared-backend-header-rejected", "X-Backyard-Workspace-Id": identity,
                    "X-Backyard-Backend-Workspace-Id": invalid,
                })
                assert response.status_code == 400, response.text
                assert response.headers["X-Request-ID"] == response.json()["request_id"] == "shared-backend-header-rejected"
                assert response.json()["detail"] == "旧 Backend 工作区身份头已失效，请使用同一工作区 UUID"
                assert "backend-header-marker" not in response.text
        recovered = await case.data("GET", "/api/v1/workspace", headers={
            "X-Backyard-Workspace-Id": identity,
        })
        assert recovered["workspace_id"] == health["workspace_id"]
        assert recovered["runtime"]["pid"] == health["runtime"]["pid"]
    await case.data("POST", f"/api/gateway/workspaces/{secondary}/activate")
    for index, (root, health) in enumerate(zip(case.roots, healths, strict=True)):
        probe = root / "uri-mount-probe.txt"
        probe.write_text(f"固定挂载 {index}\n")
        uri = f"backyard://workspace/{health['workspace_id']}/resources/files/root/{probe.name}"
        response = await case.client.post("/api/v1/resources/navigation", json={"uri": uri, "operation": "read"}, headers={"X-Backyard-Workspace-Id": ids[1 - index]})
        assert response.status_code == 200, response.text
        assert response.json()["data"]["content"] == f"固定挂载 {index}\n"
        assert response.json()["data"]["node"]["uri"] == uri
        assert str(root) not in response.text
        assert response.headers["X-Request-ID"] == response.json()["request_id"]
    assert (await case.data("GET", "/api/gateway/workspaces"))["active_workspace"] == {"gateway_id": joined["gateway_id"], "workspace_id": secondary}
    backend_healths = []
    sessions = []
    for index, identity in enumerate(ids):
        headers = {"X-Backyard-Workspace-Id": identity}
        response = await case.client.get("/api/v1/health", headers=headers)
        response.raise_for_status()
        backend_healths.append(response.json())
        session = await case.data("POST", "/api/v1/sessions", headers=headers, json={"title": f"mount-{index}"})
        sessions.append(session["session_id"])
        await case.complete_turn(identity, sessions[-1], f"回复 mount-{index}", f"mount-{index} 已完成")
        history = await case.data("POST", f"/api/v1/sessions/{sessions[-1]}/history", headers=headers, json={"direction": "tail"})
        assert history["items"][-1]["final_response"] == f"mount-{index} 已完成"
    assert len({item["process_id"] for item in backend_healths}) == 1
    assert {item["backend_generation"] for item in backend_healths} == {joined["backend_generation"]}
    assert len({item["mount_manifest_digest"] for item in backend_healths}) == 1
    for root, session_id, other in zip(case.roots, sessions, reversed(sessions), strict=True):
        path = root / ".bkyd/navigation/session-catalog.sqlite"
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as connection:
            assert connection.execute("SELECT count(*) FROM nodes WHERE node_id=?", (session_id,)).fetchone()[0] == 1
            assert connection.execute("SELECT count(*) FROM nodes WHERE node_id=?", (other,)).fetchone()[0] == 0
    wrong = await case.client.get(f"/api/v1/sessions/{sessions[0]}", headers={"X-Backyard-Workspace-Id": secondary})
    assert wrong.status_code == 404
    state_path = case.backyard_home / "state/gateway/gateway.sqlite"
    with sqlite3.connect(f"file:{state_path}?mode=ro", uri=True) as connection:
        metadata = json.loads(connection.execute(
            "SELECT payload_json FROM gateway_config WHERE config_key='workspace_registry_meta'",
        ).fetchone()[0])
    assert len(metadata["managed_backends"]) == 1
    assert len(metadata["managed_backends"][0]["members"]) == 2
    (case.context.artifacts_dir / "shared-owner-core.json").write_text(json.dumps({
        "members": ids, "health": backend_healths, "sessions": sessions,
        "managed_backends": metadata["managed_backends"],
    }, ensure_ascii=False, indent=2) + "\n")


@pytest.mark.asyncio
@pytest.mark.parametrize("restart_surface", ["backend", "gateway"])
async def test_real_group_restart_restores_each_mount_history_and_execution(
    shared_backend_case: SharedBackendCase, restart_surface: str,
) -> None:
    case = shared_backend_case
    primary, secondary, joined = await _join_group(case)
    ids = (primary, secondary)

    histories = []
    requests = []
    sessions = []
    threads = []
    healths = []
    for index, identity in enumerate(ids):
        headers = {"X-Backyard-Workspace-Id": identity}
        session = await case.data("POST", "/api/v1/sessions", headers=headers, json={"title": f"restart-mount-{index}"})
        session_id = session["session_id"]
        sessions.append(session_id)
        threads.append(await case.data("GET", f"/api/v1/sessions/{session_id}/main-thread", headers=headers))
        healths.append(await case.data("GET", "/api/v1/workspace", headers=headers))
        call = await case.complete_turn(identity, session_id, f"记住 restart-mount-{index}", f"restart-mount-{index} 已记录")
        requests.append(case.request(call))
        histories.append(await case.data("POST", f"/api/v1/sessions/{session_id}/history", headers=headers, json={"direction": "tail"}))

    if restart_surface == "backend":
        restarted = await case.data("POST", f"/api/gateway/workspaces/{secondary}/runtime/restart-safe", json={
            "expected_backend_generation": joined["backend_generation"], "expected_workspace_ids": list(ids),
        })
        assert restarted["status"] == "restarted"
        assert set(restarted["affected_workspace_ids"]) == set(ids)
        restored = restarted["workspaces"]
    else:
        # 完整关闭并新建Gateway进程，恢复只消费原产品公布的root/group合同。
        await case.restart_gateway()
        restored = await case.data("GET", "/api/gateway/workspaces")
        restarted = restored
    assert {item["workspace_id"] for item in restored["items"]} == set(ids)
    generations = {item["backend_generation"] for item in restored["items"]}
    assert len(generations) == 1 and joined["backend_generation"] not in generations
    if restart_surface == "backend":
        assert generations == {restarted["backend_generation"]}
    assert all(item["status"] == "ready" and set(item["affected_workspace_ids"]) == set(ids)
               for item in restored["items"])
    artifacts = case.context.artifacts_dir / f"history-restart-{restart_surface}"
    artifacts.mkdir(parents=True, exist_ok=True)
    restored_healths = []
    for index, identity in enumerate(ids):
        headers = {"X-Backyard-Workspace-Id": identity}
        session_id = sessions[index]
        restored_health = await case.data("GET", "/api/v1/workspace", headers=headers)
        restored_healths.append(restored_health)
        assert restored_health["workspace_id"] == healths[index]["workspace_id"]
        assert restored_health["runtime"]["pid"] != healths[index]["runtime"]["pid"]
        assert await case.data("GET", f"/api/v1/sessions/{session_id}/main-thread", headers=headers) == threads[index]
        history = await case.data("POST", f"/api/v1/sessions/{session_id}/history", headers=headers, json={"direction": "tail"})
        assert history["items"] == histories[index]["items"]
        call = await case.complete_turn(identity, session_id, f"继续 restart-mount-{index}", f"restart-mount-{index} 已恢复")
        wire = case.request(call)
        messages = wire["messages"]
        assert isinstance(messages, list)
        # 原始请求前缀包含 CSM 来源消息；重启不能丢失、重排或重新生成该历史输入。
        prefix = requests[index]["messages"]
        assert isinstance(prefix, list)
        assert messages[:len(prefix)] == prefix
        assert messages[len(prefix):] == [
            {"role": "assistant", "content": [{"text": f"restart-mount-{index} 已记录", "type": "text"}]},
            {"role": "user", "content": f"继续 restart-mount-{index}"},
        ]
        history = await case.data("POST", f"/api/v1/sessions/{session_id}/history", headers=headers, json={"direction": "tail"})
        (artifacts / f"mount-{index}.json").write_text(json.dumps({
            "before": histories[index], "continued": history,
        }, ensure_ascii=False, indent=2) + "\n")
        # 续轮后新页绑定本次读取快照；Turn、Job、消息正文及其顺序仍须逐项保持。
        assert history["thread_id"] == histories[index]["thread_id"]
        assert history["source_view_revision"] > histories[index]["source_view_revision"]
        assert history["items"][:-1] == [item | {
            "source_view_id": history["source_view_id"], "source_view_revision": history["source_view_revision"],
        } for item in histories[index]["items"]]
        assert history["items"][-1]["source_view_id"] == history["source_view_id"]
        assert history["items"][-1]["source_view_revision"] == history["source_view_revision"]
        assert history["items"][-1]["final_response"] == f"restart-mount-{index} 已恢复"
        wrong = await case.client.get(f"/api/v1/sessions/{session_id}", headers={"X-Backyard-Workspace-Id": ids[1 - index]})
        assert wrong.status_code == 404
    assert len({item["runtime"]["pid"] for item in restored_healths}) == 1
    (artifacts / "shared-owner.json").write_text(json.dumps({
        "members": ids, "sessions": sessions, "threads": threads, "before": healths,
        "after": restored_healths, "restart": restarted, "restart_surface": restart_surface,
    }, ensure_ascii=False, indent=2) + "\n")


@pytest.mark.asyncio
async def test_shared_member_requests_block_and_stale_contract_preserves_whole_group(shared_backend_case: SharedBackendCase) -> None:
    case = shared_backend_case
    primary, secondary, joined = await _join_group(case)
    for action in ("restart-safe", "restart-force"):
        blocked = await case.data("POST", f"/api/gateway/workspaces/{secondary}/runtime/{action}")
        assert blocked["status"] == "blocked"
        assert set(blocked["affected_workspace_ids"]) == {primary, secondary}
        assert blocked["blockers"][0]["workspace_id"] == secondary
        assert blocked["blockers"][0]["kind"] == "backend_group"
    response = await case.client.post(f"/api/gateway/workspaces/{primary}/runtime/restart-safe", json={
        "expected_backend_generation": joined["backend_generation"],
        "expected_workspace_ids": [primary],
    })
    assert response.status_code == 409
    after = await case.data("GET", "/api/gateway/workspaces")
    assert {item["backend_generation"] for item in after["items"]} == {joined["backend_generation"]}
    assert all(item["status"] == "ready" for item in after["items"])


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="候选退出注入需要 POSIX signal")
async def test_candidate_process_failure_recovers_complete_previous_group(shared_backend_case: SharedBackendCase) -> None:
    case = shared_backend_case
    primary, secondary, joined = await _join_group(case)
    gateway_log = case.context.artifacts_dir / "gateway/gateway.stderr.log"
    previous_pids = set(re.findall(r"启动工作区后端: pid=(\d+)", gateway_log.read_text()))

    async def interrupt_only_candidate() -> int:
        async with asyncio.timeout(45):
            while True:
                matches = re.findall(r"启动工作区后端: pid=(\d+) port=(\d+)", gateway_log.read_text())
                candidate = next(((int(pid), int(port)) for pid, port in matches if pid not in previous_pids), None)
                if candidate is not None:
                    pid, port = candidate
                    command = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\x00", b" ")
                    assert b"tests.support.e2e_control.backend_app:app" in command and str(port).encode() in command
                    os.kill(pid, signal.SIGKILL)
                    return pid
                await asyncio.sleep(0.05)

    monitor = asyncio.create_task(interrupt_only_candidate())
    try:
        response = await case.client.post(f"/api/gateway/workspaces/{primary}/runtime/restart-safe", json={
            "expected_backend_generation": joined["backend_generation"],
            "expected_workspace_ids": [primary, secondary],
        })
        killed_pid = await monitor
        assert response.status_code == 502, response.text
        failed_status = response.status_code
    finally:
        if not monitor.done():
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)
    recovered = await case.data("GET", "/api/gateway/workspaces")
    assert all(item["status"] == "ready" and item["connection_error"] is None for item in recovered["items"])
    assert {item["backend_generation"] for item in recovered["items"]} == {joined["backend_generation"]}
    healths = []
    for identity in (primary, secondary):
        response = await case.client.get("/api/v1/health", headers={"X-Backyard-Workspace-Id": identity})
        response.raise_for_status()
        healths.append(response.json())
    assert len({item["process_id"] for item in healths}) == 1
    assert all(item["process_id"] != killed_pid for item in healths)
    assert {item["backend_generation"] for item in healths} == {joined["backend_generation"]}
    assert len({item["mount_manifest_digest"] for item in healths}) == 1
    (case.context.artifacts_dir / "candidate-recovery.json").write_text(json.dumps({
        "candidate_pid": killed_pid, "response": failed_status, "recovered_health": healths,
    }, ensure_ascii=False, indent=2) + "\n")


async def _add_nondefault_member(case: SharedBackendCase):
    added = await case.data("POST", "/api/gateway/workspaces/local", json={
        "root_path": str(case.roots[1]), "name": "Exit Secondary",
    })
    return next(item for item in added["items"] if item["name"] == "Exit Secondary")


def _managed_owner_snapshot(case: SharedBackendCase):
    path = case.backyard_home / "state/gateway/gateway.sqlite"
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as connection:
        return json.loads(connection.execute(
            "SELECT payload_json FROM gateway_config WHERE config_key='workspace_registry_meta'",
        ).fetchone()[0])["managed_backends"]


@pytest.mark.asyncio
async def test_real_delete_member_blocks_job_then_force_commits_durable_interrupted(shared_backend_case: SharedBackendCase) -> None:
    case = shared_backend_case
    listing = await case.data("GET", "/api/gateway/workspaces")
    primary = next(item for item in listing["items"] if item["system_default"])["workspace_id"]
    primary_headers = {"X-Backyard-Workspace-Id": primary}
    primary_health = (await case.client.get("/api/v1/health", headers=primary_headers)).json()
    primary_session = await case.data("POST", "/api/v1/sessions", headers=primary_headers, json={"title": "保留成员工作"})
    primary_call = await case.plan(primary, primary_session["session_id"], "原工作区继续完成")
    with ExitStack() as release:
        case.replay.control.arm(primary_call, "model.response_ready")
        release.callback(case.replay.control.release, primary_call, "model.response_ready")
        primary_job = await case.submit_turn(primary, primary_session["session_id"], "跨成员挂载和关闭保持运行")
        await asyncio.to_thread(case.replay.control.acknowledged, primary_call, "model.response_ready", 60)

        secondary = await _add_nondefault_member(case)
        identity = secondary["workspace_id"]
        headers = {"X-Backyard-Workspace-Id": identity}
        health = (await case.client.get("/api/v1/health", headers=headers)).json()
        assert health["process_id"] == primary_health["process_id"]
        assert health["backend_generation"] == primary_health["backend_generation"]
        owner_before = _managed_owner_snapshot(case)
        log_path = case.context.artifacts_dir / "gateway/gateway.stderr.log"
        starts_before = re.findall(r"启动工作区后端: pid=(\d+)", log_path.read_text())
        assert starts_before[-1] == str(health["process_id"])
        request = {
            "expected_backend_generation": secondary["backend_generation"],
            "expected_workspace_ids": secondary["affected_workspace_ids"],
        }
        session = await case.data("POST", "/api/v1/sessions", headers=headers, json={"title": "待移除成员工作"})
        call = await case.plan(identity, session["session_id"], "退出探针完成")
        case.replay.control.arm(call, "model.response_ready")
        release.callback(case.replay.control.release, call, "model.response_ready")
        job_id = await case.submit_turn(identity, session["session_id"], "保持运行直到受控退出")
        await asyncio.to_thread(case.replay.control.acknowledged, call, "model.response_ready", 60)
        assert any(message["role"] == "user" and message["content"] == "保持运行直到受控退出" for message in case.request(call)["messages"])
        blocked = await case.client.request("DELETE", f"/api/gateway/workspaces/{identity}", json=request)
        assert blocked.status_code == 409, blocked.text
        detail = blocked.json()["detail"]
        assert detail["status"] == "blocked" and detail["backend_generation"] == secondary["backend_generation"]
        assert any(item["workspace_id"] == identity and item["kind"] == "job" and item["resource_id"] == job_id for item in detail["blockers"])
        assert all(item["workspace_id"] == identity for item in detail["blockers"])
        after = await case.data("GET", "/api/gateway/workspaces")
        preserved = next(item for item in after["items"] if item["workspace_id"] == identity)
        assert preserved["status"] == "ready"
        assert preserved["backend_generation"] == secondary["backend_generation"]
        assert {name: service["local_url"] for name, service in preserved["services"].items()} == {name: service["local_url"] for name, service in secondary["services"].items()}
        assert _managed_owner_snapshot(case) == owner_before
        with sqlite3.connect(f"file:{case.backyard_home / 'state/gateway/gateway.sqlite'}?mode=ro", uri=True) as connection:
            persisted = json.loads(connection.execute("SELECT payload_json FROM gateway_workspace_registry WHERE workspace_id=?", (identity,)).fetchone()[0])
        assert persisted["desired_running"]
        runtime = await case.data("GET", "/api/v1/runtime/status", headers=headers)
        assert runtime["lifecycle_state"] == "ready" and runtime["accepting_jobs"]
        forced = await case.data("DELETE", f"/api/gateway/workspaces/{identity}?force=true", json=request)
        assert all(item["workspace_id"] != identity for item in forced["items"])
        assert len(_managed_owner_snapshot(case)) == 1
        assert len(_managed_owner_snapshot(case)[0]["members"]) == 1
        interrupted = [
            event for event in TraceEventStore(case.roots[1] / ".bkyd/sessions").read_events(session["session_id"])
            if event.job_id == job_id and event.type == "session_interrupted"
        ]
        assert len(interrupted) == 1 and interrupted[0].payload.session_id == session["session_id"]
        sibling = next(item for item in forced["items"] if item["system_default"])
        sibling_response = await case.client.get("/api/v1/health", headers={"X-Backyard-Workspace-Id": sibling["workspace_id"]})
        sibling_response.raise_for_status()
        assert sibling_response.json()["process_id"] == health["process_id"]
        starts = re.findall(r"启动工作区后端: pid=(\d+)", log_path.read_text())
        assert starts == starts_before, "移除单个成员不得重启共享 Backend"
    await case.wait_for_completed_turn(primary, primary_session["session_id"], primary_job)
    (case.context.artifacts_dir / "controlled-last-member-delete.json").write_text(json.dumps({
        "safe_blocked": detail, "forced_workspaces": forced,
        "durable_interrupted": interrupted[0].model_dump(mode="json"),
        "old_process_id": health["process_id"], "backend_starts": starts,
        "remaining_owners": _managed_owner_snapshot(case), "retained_job": primary_job,
    }, ensure_ascii=False, indent=2) + "\n")


@pytest.mark.asyncio
async def test_installation_update_waits_for_active_job_then_stops_managed_gateway(
    shared_backend_case: SharedBackendCase,
) -> None:
    case = shared_backend_case
    primary, secondary, _ = await _join_group(case)
    headers = {"X-Backyard-Workspace-Id": secondary}
    session = await case.data("POST", "/api/v1/sessions", headers=headers, json={"title": "更新前的任务"})
    session_id = session["session_id"]
    call = await case.plan(secondary, session_id, "任务完成后允许更新")
    endpoint = "/api/gateway/internal/installation-update/stop-when-idle"
    case.replay.control.arm(call, "model.response_ready")
    try:
        job = await case.submit_turn(secondary, session_id, "在另一挂载中保留运行中的任务")
        await asyncio.to_thread(case.replay.control.acknowledged, call, "model.response_ready", 60)
        assert await case.data("POST", endpoint) is False
        assert case.gateway.process.poll() is None
        for workspace in (primary, secondary):
            status = await case.data("GET", "/api/v1/runtime/status", headers={"X-Backyard-Workspace-Id": workspace})
            assert status["lifecycle_state"] == "ready" and status["accepting_jobs"]
    finally:
        case.replay.control.release(call, "model.response_ready")
    await case.wait_for_completed_turn(secondary, session_id, job)
    # 保持另一挂载的真实实时订阅打开，模拟从仍在观察工作区的页面启动换代。
    realtime = str(case.client.base_url).replace("http://", "ws://", 1)
    async with websockets.connect(realtime.rstrip("/") + "/api/gateway/realtime") as socket:
        await socket.send(json.dumps({"type": "auth", "token": LOCAL_TOKEN_HEADERS["X-Local-Token"]}))
        assert json.loads(await asyncio.wait_for(socket.recv(), 5))["type"] == "ready"
        await socket.send(json.dumps({
            "type": "subscribe", "subscription_id": 1,
            "path": "/api/v1/session-catalog/snapshot/events",
            "headers": {"X-Backyard-Workspace-Id": primary},
        }))
        opened = json.loads(await asyncio.wait_for(socket.recv(), 5))
        assert opened["type"] == "headers" and opened["status"] == 200
        assert await case.data("POST", endpoint) is True
        assert await asyncio.to_thread(case.gateway.process.wait, 35) == 0


@pytest.mark.asyncio
async def test_stopped_member_keeps_registration_but_is_not_restored_after_gateway_restart(
    shared_backend_case: SharedBackendCase,
) -> None:
    case = shared_backend_case
    primary, secondary, _ = await _join_group(case)
    stopped = await case.data("POST", f"/api/gateway/workspaces/{secondary}/runtime/stop")
    assert stopped["status"] == "stopped"
    assert stopped["affected_workspace_ids"] == [secondary]
    await asyncio.to_thread(close_gateway_process, case.gateway)
    case.gateway = await asyncio.to_thread(
        start_gateway_process, workspace_root=case.roots[0], default_backend_url=None,
        port=case.client.base_url.port, backyard_home=case.backyard_home,
        artifacts_dir=case.context.artifacts_dir / "restart-gateway",
        extra_env={**case.replay.environment, "LITELLM_LOCAL_MODEL_COST_MAP": "true"},
    )
    async with asyncio.timeout(60):
        while (await case.client.get("/api/v1/health", headers={"X-Backyard-Workspace-Id": primary})).status_code == 503:
            await asyncio.sleep(0.25)
    listing = await case.data("GET", "/api/gateway/workspaces")
    offline = next(item for item in listing["items"] if item["workspace_id"] == secondary)
    assert offline["status"] == "offline" and offline["backend_generation"] is None
    assert [member["workspace_id"] for member in _managed_owner_snapshot(case)[0]["members"]] == [primary]
    removed = await case.data("DELETE", f"/api/gateway/workspaces/{secondary}")
    assert [item["workspace_id"] for item in removed["items"]] == [primary]
    assert case.roots[1].is_dir()


@pytest.mark.asyncio
async def test_missing_member_root_does_not_prevent_sibling_cold_restore(shared_backend_case: SharedBackendCase) -> None:
    case = shared_backend_case
    primary, secondary, _ = await _join_group(case)
    await asyncio.to_thread(close_gateway_process, case.gateway)
    original = case.roots[1]
    parked = original.with_name("secondary-offline")
    original.rename(parked)
    try:
        await case.restart_gateway()
        async with asyncio.timeout(60):
            while True:
                primary_health = await case.client.get("/api/v1/health", headers={"X-Backyard-Workspace-Id": primary})
                if primary_health.status_code == 200:
                    break
                assert primary_health.status_code == 503, primary_health.text
                await asyncio.sleep(0.25)
        listing = await case.data("GET", "/api/gateway/workspaces", params={"check_health": "false"})
        offline = next(item for item in listing["items"] if item["workspace_id"] == secondary)
        assert offline["status"] == "offline" and "根目录不存在" in offline["connection_error"]
        assert [member["workspace_id"] for member in _managed_owner_snapshot(case)[0]["members"]] == [primary]
    finally:
        parked.rename(original)
    started = await case.data("POST", f"/api/gateway/workspaces/{secondary}/runtime/start")
    assert started["affected_workspace_ids"] == [secondary]
    secondary_health = await case.client.get("/api/v1/health", headers={"X-Backyard-Workspace-Id": secondary})
    secondary_health.raise_for_status()
    assert secondary_health.json()["process_id"] == primary_health.json()["process_id"]
