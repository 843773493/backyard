"""双端访问期间对真实入口的指定搜索截流，保留原 Gateway 的路由和业务结果。"""

import asyncio
import json
import os
from pathlib import Path
from uuid import uuid4

from starlette.types import Message, Receive, Scope, Send

from app.core.resource_uri import thread_resource_uri
from app.schemas.search_federation import SEARCH_CONCURRENCY, FederatedSearchRequest
from app.services.infrastructure.gateway_search.client import (
    IncompleteSearchStreamError,
)
from app.services.infrastructure.gateway_session_context_client import (
    GatewaySessionContextClient,
)
from tests.support.api_helpers import create_session
from tests.support.communication.federation import CommunicationNode
from tests.support.processes.gateway import LOCAL_TOKEN_HEADERS

SEARCH = "/api/gateway/search/agent"
HISTORY = "/api/v1/sessions/history/evidence/sources"
CONNECTION = "rgw_c3_b"


async def app(scope: Scope, receive: Receive, send: Send) -> None:
    from app.gateway.main import app as gateway

    if scope["type"] != "http" or scope["path"] not in (SEARCH, HISTORY):
        await gateway(scope, receive, send)
        return
    headers = dict(scope["headers"])
    request_id = headers[b"x-request-id"].decode()
    evidence = Path(os.environ["BACKYARD_TEST_RECOVERY_TRACE"])

    def record(phase: str) -> None:
        state = gateway.state.registry.connection_state(CONNECTION)
        with evidence.open("a", encoding="utf-8") as log:
            log.write(json.dumps({
                "request_id": request_id, "phase": phase, "path": scope["path"],
                "connection": headers.get(b"x-backyard-gateway-connection-id", b"").decode(),
                "status": state.status, "failure_scope": state.failure_scope, "generation": state.generation, "attempt": state.attempt,
            }) + "\n")

    async def forward(message: Message) -> None:
        if request_id == "req_recovery_cut" and b'"type":"page"' in message.get("body", b""):
            record("page_eof")
            await send({**message, "more_body": False})
        else:
            await send(message)

    record("start")
    try:
        await gateway(scope, receive, forward)
    finally:
        record("closed")


async def prepare_search(nodes: dict[str, CommunicationNode], trace: Path):
    from tests.integration.backend.sessions.test_persistent_tasks import (
        _check,
        _configuration,
        _control,
        _create,
    )

    source, slow, healthy = nodes["a"], nodes["b"], nodes["c"]
    owners = [{"gateway_id": node.gateway_id, "workspace_id": node.workspace_id} for node in (slow, healthy)]
    targets = []
    for owner, node, count in zip(owners, (slow, healthy), (SEARCH_CONCURRENCY, 1), strict=True):
        root = (await node.client.get("/api/v1/workspace/files/roots")).raise_for_status().json()["data"]["workspace_uri"]
        for index in range(count):
            folder = node.workspace / f"recovery-{index}"
            folder.mkdir()
            for name in ("needle-1.txt", "needle-2.txt"):
                (folder / name).write_text(name, encoding="utf-8")
            targets.append({"owner": owner, "target": {"uri": root + "/" + folder.name,
                            "search_options": {"include_globs": ["*.txt"]}}})
    queries = [{"category": "file", "operation": "name", "query": "needle", "match_mode": "fuzzy",
                "limit": 1, "file_targets": targets}]
    payload = {"scope": {"mode": "selected", "owners": owners}, "queries": queries}

    async def thread(title: str) -> str:
        session = await create_session(source.client, title)
        response = await source.client.get(f"/api/v1/sessions/{session}/main-thread")
        thread_id = response.raise_for_status().json()["data"]["thread_id"]
        return thread_resource_uri(source.workspace_id, session, thread_id, gateway_authority=source.gateway_id)

    configuration = _configuration(await thread("恢复期间的任务目标"))
    configuration["condition"] = {"version": "1", "type_id": "builtin.model", "model": {
        "thread_uri": await thread("恢复期间的历史判断"), "instruction": "根据历史判断", "history": {
            "range": "absolute", "start": "2000-01-01T00:00:00Z", "end": "2100-01-01T00:00:00Z",
            "targets": [{**owners[0], "connection_id": CONNECTION}],
        },
    }}
    task = await _create(source, configuration, "recovery-task")
    mirrored = await create_session(slow.client, "RecoveryMirror")
    async with asyncio.timeout(30):
        while True:
            response = await source.client.get("/api/v1/session-catalog/roots", headers={
                "X-Backyard-Target-Gateway-Id": slow.gateway_id, "X-Backyard-Workspace-Id": slow.workspace_id,
            })
            catalog = response.raise_for_status().json()["data"]
            if catalog["sync"]["source"] == "gateway_mirror" and any(item["session_id"] == mirrored for item in catalog["items"]):
                break
            await asyncio.sleep(0.25)
    first = []

    def records() -> list[dict]:
        return [json.loads(line) for line in trace.read_text().splitlines()] if trace.exists() else []

    async def background() -> dict:
        async with asyncio.timeout(45):
            while True:
                directory = (await source.client.get("/api/gateway/management/gateways")).raise_for_status().json()["data"]
                route = next(item for item in directory["items"] if item["gateway_connection_id"] == CONNECTION)
                if route["status"] == "reconnecting" and route["failure_scope"] in {"gateway", "ssh"}:
                    break
                await asyncio.sleep(0.25)
        run = await _check(source, task, "recovery-run")
        transport = GatewaySessionContextClient(gateway_url=str(source.client.base_url),
            local_token_supplier=lambda: LOCAL_TOKEN_HEADERS["X-Local-Token"])
        try:
            request = FederatedSearchRequest.model_validate(payload)
            try:
                async for event in transport.resource_search.search(request, request_id="req_recovery_cut"):
                    first.append(event.model_dump(mode="json"))
            except IncompleteSearchStreamError as error:
                assert error.request_id == "req_recovery_cut"
            else:
                raise AssertionError("截断的搜索流被当作成功")
        finally:
            await transport.aclose()
        assert [item["type"] for item in first] == ["scope", "page"], first
        assert first[1]["branch"]["branch"]["owner"] == owners[1] and first[1]["branch"]["cursor"]
        async with asyncio.timeout(10):
            while not any(item["path"] == HISTORY for item in records()):
                await asyncio.sleep(0.05)
        history = next(item for item in records() if item["path"] == HISTORY)
        assert history["connection"] == CONNECTION and history["request_id"] == run["request_id"], history
        assert [row["phase"] for row in records() if row["path"] == HISTORY] == ["start"]
        paused = await _control(source, task, "pause")
        assert paused["lifecycle"] == "paused"
        rejected = {}
        for key, selection, headers, status, code in (
            ("unknown", [*owners, {**owners[1], "workspace_id": str(uuid4())}], {}, 404, "owner_unavailable"),
            ("ambiguous", owners, {"X-Backyard-Gateway-Connection-Id": CONNECTION}, 400, "route_scope_mismatch"),
        ):
            request_id = "req_recovery_" + key
            response = await source.client.post(SEARCH, json={**payload, "scope": {"mode": "selected", "owners": selection}},
                                                headers={**headers, "X-Request-ID": request_id})
            assert response.status_code == status and response.json()["detail"]["code"] == code, response.text
            assert response.headers["X-Request-ID"] == response.json()["request_id"] == request_id
            rejected[request_id] = code
        explicit = await source.client.post(SEARCH, headers={
            "X-Request-ID": "req_recovery_explicit", "X-Backyard-Gateway-Connection-Id": CONNECTION,
        }, json={"scope": {"mode": "origin", "origin": owners[0]},
                 "queries": [{"category": "catalog", "query": "RecoveryMirror", "allow_catalog_mirror": True}]})
        events = [json.loads(line[6:]) for line in explicit.raise_for_status().text.splitlines() if line.startswith("data: ")]
        branch, = events[-1]["summary"]["branches"]
        assert branch["state"] == "failed" and not any(event["type"] == "page" for event in events), events
        trace_rows = records()
        cut = [item for item in trace_rows if item["request_id"] == "req_recovery_cut"]
        assert [item["phase"] for item in cut] == ["start", "page_eof", "closed"], cut
        assert all(item["status"] == "reconnecting" and item["failure_scope"] in {"gateway", "ssh"} for item in cut), cut
        return {"runId": run["run_id"], "taskId": task["task_id"], "requestId": run["request_id"],
                "history": history, "paused": paused["lifecycle"], "rejected": rejected, "explicit": branch["code"],
                "mirror": catalog["sync"], "interrupted": first, "targets": targets}

    async def resume() -> dict:
        async with asyncio.timeout(25):
            while True:
                directory = (await source.client.get("/api/gateway/management/gateways")).raise_for_status().json()["data"]
                if any(item["gateway_id"] == healthy.gateway_id and item["status"] == "connected" for item in directory["items"]):
                    break
                await asyncio.sleep(0.1)
        continuation = {"scope": {"mode": "resume", "scope": first[0]["scope"]["scope"]}, "queries": queries,
                        "continuations": [{key: first[1]["branch"][key] for key in ("branch", "cursor")}]}
        transport = GatewaySessionContextClient(gateway_url=str(source.client.base_url),
            local_token_supplier=lambda: LOCAL_TOKEN_HEADERS["X-Local-Token"])
        try:
            events = [event.model_dump(mode="json") async for event in transport.resource_search.search(
                FederatedSearchRequest.model_validate(continuation), request_id="req_recovery_resume")]
        finally:
            await transport.aclose()
        page, = [event for event in events if event["type"] == "page"]
        assert len(events[-1]["summary"]["branches"]) == 1
        assert page["branch"]["branch"] == first[1]["branch"]["branch"]
        assert page["page"]["files"]["entries"][0]["uri"] != first[1]["page"]["files"]["entries"][0]["uri"]
        response = await source.client.get(f"/api/v1/persistent-tasks/{task['task_id']}/runs")
        run, = response.raise_for_status().json()["data"]["items"]
        assert run["phase"] == "suppressed", run
        return {"resumed": events, "runId": run["run_id"], "phase": run["phase"]}

    return background, resume


def assert_recovery_dispatch(artifacts: Path, background: dict) -> None:
    """重启后核对真实逐跳日志，同时捕获取消后迟到的请求。"""
    ids = ["req_recovery_cut", "req_recovery_resume", "req_recovery_explicit", *background["rejected"]]
    history_id = background["requestId"]
    assert background["history"]["request_id"] == history_id
    hops = {}
    for node in ("a", "b", "c"):
        for service, filename in (("gateway", "gateway"), ("backend", "c3-backend")):
            name = f"{service}-{node}"
            log = (artifacts / name / f"{filename}.stderr.log").read_text(encoding="utf-8")
            access = [line for line in log.splitlines() if "logger=uvicorn.access" in line and "POST " in line]
            requests = [key for key in ids for line in access if f'request_id="{key}"' in line
                        and f'POST {SEARCH if name == "gateway-a" else "/api/v1/search"} ' in line]
            history = [line for line in access if f'request_id="{history_id}"' in line and f"POST {HISTORY} " in line]
            hops[name] = {"search": requests, "history": history}
    (artifacts / "background-dispatch.json").write_text(json.dumps(hops, indent=2), encoding="utf-8")
    for name, observations in hops.items():
        expected = ids if name == "gateway-a" else ids[:2] if name.endswith("-c") else []
        assert observations["search"] == expected, (name, observations)
        assert len(observations["history"]) == int(name in {"gateway-a", "gateway-b", "backend-b"}), (name, observations)
