"""通信产品用例共用的独立 Gateway、工作区、受控 Provider 与执行观察装具。"""

from __future__ import annotations

import asyncio
import json
import os
import signal
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

import commentjson
import httpx
import pytest

from app.core.path_utils import get_session_path_resolver
from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.harness.python.run_context import TestRunContext
from tests.support.communication.federation import (
    CommunicationNode,
    open_communication_triad,
)
from tests.support.communication.workspace import prepare_communication_workspace
from tests.support.developer_tools import (
    enable_developer_tools_plugins,
    seed_developer_tools_package,
)
from tests.support.model_stream.config import ModelStreamReplay, model_stream_replay
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    GatewayProcess,
    close_gateway_process,
    reset_gateway_persistent_state,
    start_gateway_process,
)
from tests.support.processes.workspace import (
    BackendProcess,
    close_backend_process,
    start_backend_process,
    terminate_process,
)


async def _plan_communication_calls(
    replay: ModelStreamReplay, client: httpx.AsyncClient, workspace: Path,
    session_id: str, responses: list[dict[str, object]],
    *, thread_id: str | None = None, usage: Mapping[str, int] | None = None,
    finish_reason: str | None = None,
) -> tuple[list[str], str]:
    if thread_id is None:
        main = await client.get(f"/api/v1/sessions/{session_id}/main-thread")
        assert main.status_code == 200, main.text
        thread_id = main.json()["data"]["thread_id"]
    config = commentjson.loads((workspace / ".boxteam/workspace.jsonc").read_text(encoding="utf-8"))
    endpoint = config["profiles"]["provider.primary"]["settings"]["model_options"]["endpoint"]
    interactions = [build_cassette(
        asset_id="session-communication", model="e2e-stub-model", url=endpoint + "/chat/completions",
        frames=chat_completion_frames(
            response_id=f"chatcmpl-communication-{index}", model="e2e-stub-model",
            deltas=({"role": "assistant", **response},),
            finish_reason=finish_reason or ("tool_calls" if "tool_calls" in response else "stop"),
            usage=usage,
        ),
    ).raw["interactions"][0] for index, response in enumerate(responses)]
    return replay.control.plan_model_calls(session_id, thread_id, interactions), thread_id


def _communication_request(
    replay: ModelStreamReplay, planned_calls: dict[str, dict[str, str]], call: str,
) -> dict[str, object]:
    artifact = json.loads((replay.artifacts / (call + ".json")).read_text(encoding="utf-8"))
    assert artifact["identity"] == planned_calls[call]
    assert artifact["request"]["stream"] is True
    return artifact["request"]


def _committed_tool_result(replay: ModelStreamReplay, session_id: str, call_id: str) -> dict[str, object]:
    events = [event["details"] for event in replay.control.events
              if event["phase"] == "test.tool_result.committed" and event["operation_id"] == call_id]
    result, = events
    assert result["session_id"] == session_id
    assert result["item"]["payload"]["tool_call_id"] == call_id
    return result["item"]["payload"]


@dataclass
class CommunicationCase:
    client: httpx.AsyncClient
    replay: ModelStreamReplay
    workspace: Path
    artifacts: Path
    backend: BackendProcess
    gateway: GatewayProcess
    gateway_id: str
    barrier_stage: str | None = None
    planned_calls: dict[str, dict[str, str]] = field(default_factory=dict)

    def record(self, name: str, value: object) -> None:
        (self.artifacts / (name + ".json")).write_text(
            json.dumps(value, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    async def session_node(self, session_id: str) -> Path:
        response = await self.client.get("/api/v1/session-catalog/export")
        assert response.status_code == 200, response.text
        assert any(node["node_id"] == session_id for node in response.json()["data"]["items"])
        return get_session_path_resolver(self.workspace / ".boxteam/sessions").resolve_session_node(session_id)

    def main_thread_node(self, session_id: str) -> Path:
        resolver = get_session_path_resolver(self.workspace / ".boxteam/sessions")
        return resolver.resolve_thread_node(session_id, resolver.main_thread_id(session_id))

    async def plan(
        self, session_id: str, responses: list[dict[str, object]], *, thread_id: str | None = None,
        usage: Mapping[str, int] | None = None,
    ) -> list[str]:
        calls, thread_id = await _plan_communication_calls(
            self.replay, self.client, self.workspace, session_id, responses, thread_id=thread_id, usage=usage,
        )
        self.planned_calls.update({call: {"session_id": session_id, "thread_id": thread_id, "model_call_id": call} for call in calls})
        return calls

    def request(self, call: str) -> dict[str, object]:
        return _communication_request(self.replay, self.planned_calls, call)

    def tool_result(self, session_id: str, call_id: str) -> dict[str, object]:
        return _committed_tool_result(self.replay, session_id, call_id)

    async def hard_restart(self, *, before_start: Callable[[], None] | None = None) -> None:
        previous = self.backend
        await asyncio.to_thread(terminate_process, previous.process, force=True)
        # Windows kill 使用 TerminateProcess(1)，POSIX 使用 SIGKILL。
        assert previous.process.returncode == (1 if os.name == "nt" else -signal.SIGKILL)
        await asyncio.to_thread(close_backend_process, previous)
        if before_start is not None:
            await asyncio.to_thread(close_gateway_process, self.gateway)
            await asyncio.to_thread(before_start)
        self.backend = await asyncio.to_thread(
            start_backend_process, workspace_root=str(self.workspace), port=previous.port,
            log_name="communication-restarted", asgi_app="tests.support.e2e_control.communication_backend_app:app",
            env_overrides={**self.replay.environment, "LITELLM_LOCAL_MODEL_COST_MAP": "true",
                           "BOXTEAM_GATEWAY_URL": f"http://127.0.0.1:{self.gateway.port}"},
        )
        assert self.backend.process.pid != previous.process.pid
        if before_start is not None:
            self.gateway = await asyncio.to_thread(
                start_gateway_process, workspace_root=self.workspace, port=self.gateway.port,
                default_backend_url=f"http://127.0.0.1:{self.backend.port}",
            )
            health = await self.client.get("/api/gateway/health")
            assert health.raise_for_status().json()["data"]["gateway_id"] == self.gateway_id


@pytest.fixture
async def communication_case(request: pytest.FixtureRequest) -> AsyncIterator[CommunicationCase]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    ports = integration_ports_for_file(Path(request.node.path))
    workspace = getattr(request, "param", {}).get("prepare_workspace", prepare_communication_workspace)(context, ports.port(10), ports.port(1))
    reset_gateway_persistent_state(workspace_root=workspace)
    resources = getattr(request, "param", {}).get("resources", False)
    developer_tools_package = request.getfixturevalue("prepared_developer_tools_package") if resources else None
    if developer_tools_package is not None:
        await asyncio.to_thread(
            seed_developer_tools_package,
            developer_tools_package, context.boxteam_home,
        )
    artifacts = context.artifacts_dir / request.node.name
    artifacts.mkdir(parents=True, exist_ok=True)
    barrier = getattr(request, "param", {}).get("barrier", False)
    trace = getattr(request, "param", {}).get("trace", False)
    environment = {
        "BOXTEAM_GATEWAY_URL": f"http://127.0.0.1:{ports.port(1)}",
    }
    if barrier:
        environment["BOXTEAM_TEST_COMMUNICATION_BARRIER_DIR"] = str(artifacts)
        environment["BOXTEAM_TEST_COMMUNICATION_BARRIER_STAGE"] = "before_source" if barrier is True else barrier
        (artifacts / "before-source.json").unlink(missing_ok=True)
        for marker in artifacts.glob("barrier-*.json"):
            marker.unlink()
    if trace:
        environment["BOXTEAM_TEST_COMMUNICATION_TRACE_DIR"] = str(artifacts)
        (artifacts / "carrier-observations.jsonl").unlink(missing_ok=True)
        (artifacts / "carrier-failure.json").unlink(missing_ok=True)
    with model_stream_replay(
        artifacts, runtime_root=context.runtime_root_for_node(request.node.nodeid),
        business_assertion="session-communication-and-direct-file-tool-consumers",
    ) as replay:
        environment.update({**replay.environment, "LITELLM_LOCAL_MODEL_COST_MAP": "true"})
        backend = await asyncio.to_thread(
            start_backend_process, workspace_root=str(workspace), port=ports.port(0),
            log_name="communication-backend", env_overrides=environment,
            asgi_app="tests.support.e2e_control.communication_backend_app:app",
        )
        gateway = None
        case = None
        try:
            gateway = await asyncio.to_thread(
                start_gateway_process, workspace_root=workspace, port=ports.port(1),
                default_backend_url=f"http://127.0.0.1:{backend.port}",
                extra_env=getattr(request, "param", {}).get("gateway_environment"),
            )
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{gateway.port}", headers=LOCAL_TOKEN_HEADERS, timeout=90,
            ) as client:
                health = await client.get("/api/gateway/health")
                assert health.status_code == 200, health.text
                gateway_id = health.json()["data"]["gateway_id"]
                if developer_tools_package is not None:
                    await enable_developer_tools_plugins(
                        client, gateway_id=gateway_id, workspace_id=backend.workspace_id,
                        package_version=developer_tools_package.name, plugin_ids=("terminal", "browser"),
                    )
                case = CommunicationCase(client, replay, workspace, artifacts, backend, gateway, gateway_id, environment.get("BOXTEAM_TEST_COMMUNICATION_BARRIER_STAGE"))
                try:
                    yield case
                finally:
                    case.record("provider-wire", [case.request(call) for call in case.planned_calls if (replay.artifacts / (call + ".json")).exists()])
        finally:
            if gateway is not None:
                await asyncio.to_thread(close_gateway_process, case.gateway if case is not None else gateway)
            await asyncio.to_thread(close_backend_process, case.backend if case is not None else backend)


def _tool(name: str, arguments: dict[str, object], call_id: str) -> dict[str, object]:
    return {"tool_calls": [{"index": 0, "id": call_id, "type": "function", "function": {
        "name": name, "arguments": json.dumps(arguments, ensure_ascii=False),
    }}]}


async def _completed(client: httpx.AsyncClient, job_id: str) -> dict[str, object]:
    async with asyncio.timeout(60):
        while True:
            response = await client.get(f"/api/v1/jobs/{job_id}")
            assert response.status_code == 200, response.text
            job = response.json()["data"]
            if job["status"] in {"completed", "failed", "cancelled", "timed_out", "execution_lost"}:
                assert job["status"] == "completed", job.get("error_message") or job
                return job
            await asyncio.sleep(0.05)


@dataclass
class FederatedCommunicationCase:
    nodes: dict[str, CommunicationNode]
    replay: ModelStreamReplay
    artifacts: Path
    planned_calls: dict[str, dict[str, str]] = field(default_factory=dict)

    async def plan(
        self, node: CommunicationNode, session_id: str, responses: list[dict[str, object]],
        *, thread_id: str | None = None, finish_reason: str | None = None,
    ) -> list[str]:
        calls, thread_id = await _plan_communication_calls(
            self.replay, node.client, node.workspace, session_id, responses, thread_id=thread_id,
            finish_reason=finish_reason,
        )
        self.planned_calls.update({call: {"session_id": session_id, "thread_id": thread_id, "model_call_id": call} for call in calls})
        return calls

    def request(self, call: str) -> dict[str, object]:
        return _communication_request(self.replay, self.planned_calls, call)

    def requests(self) -> list[dict[str, object]]:
        assert {path.stem for path in self.replay.artifacts.glob("*.json")} == set(self.planned_calls)
        return [self.request(call) for call in self.planned_calls]

    def tool_result(self, session_id: str, call_id: str) -> dict[str, object]:
        return _committed_tool_result(self.replay, session_id, call_id)


@pytest.fixture
async def communication_triad(request: pytest.FixtureRequest) -> AsyncIterator[FederatedCommunicationCase]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    runtime_root = context.runtime_root_for_node(request.node.nodeid)
    artifacts = context.artifacts_dir / runtime_root.parent.name / request.node.name
    artifacts.mkdir(parents=True, exist_ok=True)
    with model_stream_replay(
        artifacts, runtime_root=runtime_root,
        business_assertion="three-gateway-communication-and-resource-owner-contracts",
    ) as replay:
        browser_plugin_nodes = getattr(request, "param", {}).get("browser_plugin_nodes", ())
        async with open_communication_triad(
            context, getattr(request, "param", {}).get("prepare_workspace", prepare_communication_workspace),
            browser_plugin_nodes=browser_plugin_nodes,
            prepared_developer_tools_package=request.getfixturevalue("prepared_developer_tools_package")
            if browser_plugin_nodes else None,
            shared_session_ids=getattr(request, "param", {}).get("shared_session_ids", ()),
            gateway_asgi_apps=getattr(request, "param", {}).get("gateway_asgi_apps"),
            backend_asgi_app="tests.support.e2e_control.communication_backend_app:app",
            backend_environment={**replay.environment, "LITELLM_LOCAL_MODEL_COST_MAP": "true",
                                 "BOXTEAM_TEST_REAL_COMMUNICATION_WAIT_CLOCK": "1"},
        ) as nodes:
            case = FederatedCommunicationCase(nodes, replay, artifacts)
            try:
                yield case
            finally:
                (artifacts / "provider-wire.json").write_text(json.dumps(case.requests(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
