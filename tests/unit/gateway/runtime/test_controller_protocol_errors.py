"""生命周期响应错误保留原请求定位，诊断不记录未校验正文。"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest

from app.gateway.registry import GatewayWorkspaceRegistry, WorkspaceTarget
from app.gateway.runtime.controller import GatewayWorkspaceRuntimeController
from app.schemas.internal_v2.config import (
    ConfigPendingHealthProofRequest,
    ConfigRestartCandidateDTO,
    ConfigStartupContractDTO,
)

GATEWAY_ID = "gateway_00000000000040008000000000000001"


@dataclass
class RuntimeReply:
    success: dict[str, object]
    payload: object
    status: int = 200
    content: bytes | None = None
    requests: list[httpx.Request] = field(default_factory=list)


@pytest.fixture(params=["status", "action", "restart-prepare", "restart-start"])
def entry(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture
def runtime_reply(entry: str) -> RuntimeReply:
    if entry == "restart-start":
        data = {"candidate_ref": "candidate_test", "target_generation": "generation_test",
                "fencing_token": "private-fence-token", "expected_proof": {
                    "config_domain": "workspace", "loaded_source": "pending", "candidate_id": "candidate_id",
                    "loaded_commit_revision": 1, "candidate_digest": "candidate_digest", "effective_digest": "effective_digest",
                    "generation_id": "generation_test", "fencing_token_digest": "fence_digest",
                    "secret_binding_digest": "binding_digest",
                }}
    elif entry == "restart-prepare":
        data = {"candidate": None}
    else:
        data = {"lifecycle_state": "ready", "accepting_jobs": True, "blockers": []}
    return RuntimeReply(data, {"data": data})


@pytest.fixture
def runtime_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> tuple[GatewayWorkspaceRuntimeController, WorkspaceTarget]:
    monkeypatch.setenv("BACKYARD_GATEWAY_ROOT", str(tmp_path / "gateway"))
    controller = GatewayWorkspaceRuntimeController(
        registry=GatewayWorkspaceRegistry(gateway_id=GATEWAY_ID, storage_path=tmp_path / "registry.json"),
        project_root=tmp_path, log_dir=tmp_path / "logs",
    )
    target = WorkspaceTarget(gateway_id=GATEWAY_ID,
        workspace_id='00000000-0000-4000-8000-000000000001', name="协议测试", root_path=str(tmp_path),
        backend_url="http://127.0.0.1:41000", connection_kind="local",

    )
    return controller, target


@pytest.fixture
def invoke_runtime(
    entry: str, runtime_reply: RuntimeReply, runtime_target, monkeypatch: pytest.MonkeyPatch,
) -> Callable[[], Awaitable[object]]:
    controller, target = runtime_target
    client_class = httpx.AsyncClient

    def respond(request: httpx.Request) -> httpx.Response:
        runtime_reply.requests.append(request)
        if runtime_reply.content is not None:
            return httpx.Response(runtime_reply.status, content=runtime_reply.content)
        return httpx.Response(runtime_reply.status, json=runtime_reply.payload)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **options: client_class(
        **options, transport=httpx.MockTransport(respond),
    ))
    if entry == "status":
        return lambda: controller._runtime_status(target, request_id="req_runtime_protocol")
    if entry == "action":
        return lambda: controller._runtime_action(target, "/api/v1/runtime/drain", request_id="req_runtime_protocol")
    if entry == "restart-prepare":
        return lambda: controller._prepare_config_restart(target, request_id="req_runtime_protocol")
    candidate = ConfigRestartCandidateDTO(candidate_ref="candidate_test", pending_revision=1,
        target_generation="generation_test", state="pending_restart")
    return lambda: controller._start_config_restart(target, candidate, request_id="req_runtime_protocol")


@pytest.mark.parametrize("shape", ["root-string", "root-list", "missing", "null", "data-string", "data-list"])
async def test_protocol_error_retains_request_location_and_retry(
    invoke_runtime: Callable[[], Awaitable[object]], runtime_reply: RuntimeReply,
    entry: str, shape: str, caplog: pytest.LogCaptureFixture,
) -> None:
    body = "/private/runtime-marker\nC:\\private\\runtime-marker\n\\\\host\\share\\runtime-marker" + "x" * 2048
    runtime_reply.payload = {
        "root-string": body, "root-list": [body], "missing": {"detail": body},
        "null": {"data": None, "detail": body}, "data-string": {"data": body},
        "data-list": {"data": [body]},
    }[shape]
    with pytest.raises(TypeError) as caught:
        await invoke_runtime()
    assert type(caught.value) is TypeError
    assert str(caught.value) == "Workspace API 生命周期响应缺少 data 对象: status=200"
    first_requests = list(runtime_reply.requests)
    assert len(first_requests) == 1
    for request in first_requests:
        assert request.headers["X-Request-ID"] == "req_runtime_protocol"
        assert request.headers["X-Backyard-Workspace-Id"] == "00000000-0000-4000-8000-000000000001"
        assert request.headers["X-Backyard-Gateway-Id"].startswith("gateway_")
    record, = [record for record in caplog.records if record.name == "app.gateway.runtime.controller"]
    assert record.args == (200, "req_runtime_protocol", first_requests[0].url.path)
    assert "/private/runtime-marker" not in caplog.text
    assert "private-fence-token" not in caplog.text
    runtime_reply.payload = {"data": runtime_reply.success}
    result = await invoke_runtime()
    if entry == "restart-start":
        assert result == ConfigStartupContractDTO.model_validate(runtime_reply.success)
    else:
        assert result == (None if entry == "restart-prepare" else runtime_reply.success)
    second_requests = runtime_reply.requests[len(first_requests):]
    assert [(request.method, request.url, request.headers, request.content) for request in first_requests] == [
        (request.method, request.url, request.headers, request.content) for request in second_requests
    ]


async def test_http_rejection_keeps_structured_blockers(
    invoke_runtime: Callable[[], Awaitable[object]], runtime_reply: RuntimeReply,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    runtime_reply.status = 409
    runtime_reply.payload = {"detail": {"status": "blocked", "blockers": [{"reason": "运行中"}]}}
    with pytest.raises(httpx.HTTPStatusError) as caught:
        await invoke_runtime()
    assert caught.value.response.status_code == 409
    assert caught.value.response.json() == runtime_reply.payload
    assert not caplog.records


async def test_invalid_json_keeps_decoder_contract(
    invoke_runtime: Callable[[], Awaitable[object]], runtime_reply: RuntimeReply,
) -> None:
    runtime_reply.content = b'{"invalid":'
    with pytest.raises(json.JSONDecodeError) as caught:
        await invoke_runtime()
    assert caught.value.doc == runtime_reply.content.decode()


@pytest.mark.parametrize("resolution", ["success", "conflict", "receipt-committed", "receipt-absent"])
async def test_restart_resolution_uses_group_proof_and_reads_receipt_only_if_response_is_lost(
    runtime_target, monkeypatch: pytest.MonkeyPatch, resolution: str,
) -> None:
    controller, target = runtime_target
    proof = ConfigPendingHealthProofRequest(
        config_domain="workspace", loaded_source="pending", candidate_id="candidate",
        loaded_commit_revision=5, candidate_digest="candidate-digest", effective_digest="effective-digest",
        secret_binding_digest="binding-digest", generation_id="generation", fencing_token_digest="fence-digest",
    )
    resolve_path = "/api/v1/config/pending/resolve"
    receipt_path = f"/api/internal/workspaces/{target.workspace_id}/config/managed-restart/receipt"
    requests = []
    lost = httpx.ReadError("配置提交响应已丢失")

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        assert request.method == "POST"
        assert request.headers["X-Request-ID"] == "req_restart_proof"
        assert request.url.params["candidate_ref"] == "candidate-ref"
        assert json.loads(request.content) == proof.model_dump(mode="json")
        if request.url.path == resolve_path:
            if resolution.startswith("receipt-"):
                raise lost
            return httpx.Response(409 if resolution == "conflict" else 200, json={})
        assert request.url.path == receipt_path
        return httpx.Response(200, json={"data": {"committed": resolution == "receipt-committed"}})

    client_class = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **options: client_class(
        **options, transport=httpx.MockTransport(respond),
    ))

    async def resolve() -> None:
        await controller._resolve_pending_restart(
            target, candidate_ref="candidate-ref", health_proof=proof, request_id="req_restart_proof",
        )

    if resolution == "conflict":
        with pytest.raises(httpx.HTTPStatusError) as rejected:
            await resolve()
        assert rejected.value.response.status_code == 409
    elif resolution == "receipt-absent":
        with pytest.raises(httpx.ReadError) as unknown:
            await resolve()
        assert unknown.value is lost
    else:
        await resolve()
    assert requests == ([resolve_path, receipt_path] if resolution.startswith("receipt-") else [resolve_path])
