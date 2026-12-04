from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from websockets.asyncio.client import connect

from app.core.path_utils import get_session_path_resolver
from app.schemas.event import JobStartedEvent, JobStartedPayload
from app.services.infrastructure.session_trace.store import TraceEventStore
from tests.support.api_helpers import running_job_dispatch_snapshot
from tests.support.ports import e2e_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)


@pytest.mark.asyncio
async def test_gateway_preserves_trace_cursor_and_relays_idle_heartbeat(
    request: pytest.FixtureRequest,
    e2e_workspace_root_path: str,
) -> None:
    workspace_root = Path(e2e_workspace_root_path).resolve()
    gateway_port = e2e_ports_for_file(Path(request.node.fspath)).port(20)
    gateway = start_gateway_process(
        workspace_root=workspace_root,
        default_backend_url=None,
        port=gateway_port,
    )

    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway.port}",
            headers=LOCAL_TOKEN_HEADERS,
            timeout=httpx.Timeout(25.0, read=20.0),
        ) as client:
            create_response = await client.post(
                "/api/v1/sessions",
                json={"title": "Trace 心跳 E2E"},
            )
            assert create_response.status_code == 200, create_response.text
            session_id = create_response.json()["data"]["session_id"]

            thread_id = get_session_path_resolver(workspace_root / ".boxteam" / "sessions").main_thread_id(session_id)
            event_id = "evt_gateway_sse_cursor"
            trace_store = TraceEventStore(
                sessions_dir=workspace_root / ".boxteam" / "sessions"
            )
            records = ["evt_gateway_page_0", "evt_gateway_page_1", event_id]
            for recorded_id in records:
                await trace_store.append(
                    session_id,
                    JobStartedEvent(
                        event_id=recorded_id,
                        job_id="job_gateway_sse_cursor",
                        agent_id="default",
                        timestamp=datetime.now(UTC),
                        payload=JobStartedPayload(
                            session_id=session_id,
                            thread_id=thread_id,
                            dispatch=running_job_dispatch_snapshot(
                                session_id, thread_id, "job_gateway_sse_cursor",
                                queued_job_count=0, queue_snapshot_version=0,
                            ),
                        ),
                    ),
                )
            trace_response = await client.get(
                f"/api/v1/sessions/{session_id}/traces",
                params={"limit": 1},
            )
            assert trace_response.status_code == 200, trace_response.text
            trace_page = trace_response.json()["data"]
            assert [event["event_id"] for event in trace_page["items"]] == [event_id]
            assert trace_page["has_more"] is True
            assert trace_page["next_cursor"]

            older_response = await client.get(
                f"/api/v1/sessions/{session_id}/traces",
                params={"limit": 1, "cursor": trace_page["next_cursor"]},
            )
            assert older_response.status_code == 200, older_response.text
            assert [
                event["event_id"] for event in older_response.json()["data"]["items"]
            ] == ["evt_gateway_page_1"]

            stale_page_response = await client.get(
                f"/api/v1/sessions/{session_id}/traces",
                params={"cursor": "not-a-trace-page-cursor"},
            )
            assert stale_page_response.status_code == 410

            stale_cursor_response = await client.get(
                f"/api/v1/sessions/{session_id}/traces/stream",
                headers={"Last-Event-ID": "evt_missing_cursor"},
            )
            assert stale_cursor_response.status_code == 410
            stale_detail = stale_cursor_response.json()["detail"]
            assert stale_detail["code"] == "trace_cursor_gone"
            assert stale_detail["requested_cursor"] == "evt_missing_cursor"

            async with (asyncio.timeout(20.0),
                        connect(f"ws://127.0.0.1:{gateway.port}/api/gateway/realtime", proxy=None) as socket):
                await socket.send(json.dumps({"type": "auth", "token": LOCAL_TOKEN_HEADERS["X-Local-Token"]}))
                ready = json.loads(await socket.recv())
                assert ready["type"] == "ready"
                path = f"/api/v1/sessions/{session_id}/traces/stream"
                await socket.send(json.dumps({"type": "subscribe", "subscription_id": 1, "path": path}))
                opened = json.loads(await socket.recv())
                assert opened["type"] == "headers" and opened["status"] == 200
                headers = opened["headers"]
                assert headers["content-type"] == "application/x-ndjson"
                assert headers["cache-control"] == "no-cache"
                assert headers["x-accel-buffering"] == "no"
                route_revision = headers["x-boxteam-route-revision"]
                assert route_revision
                assert headers["x-request-id"] != ready["request_id"]
                for recorded_id in records:
                    frame = json.loads(await socket.recv())
                    assert frame["subscription_id"] == 1 and frame["event"] == "trace"
                    assert frame["data"]["event_id"] == recorded_id
                await socket.send(json.dumps({"type": "unsubscribe", "subscription_id": 1}))
                await socket.send(json.dumps({"type": "subscribe", "subscription_id": 2, "path": path,
                                              "headers": {"Last-Event-ID": frame["id"]}}))
                resumed = json.loads(await socket.recv())
                assert (resumed["type"], resumed["status"], resumed["subscription_id"]) == ("headers", 200, 2)
                assert resumed["headers"]["x-boxteam-route-revision"] == route_revision
                assert json.loads(await socket.recv()) == {"type": "heartbeat", "subscription_id": 2}
    finally:
        close_gateway_process(gateway)
