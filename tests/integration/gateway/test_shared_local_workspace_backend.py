"""通过产品 Gateway 验证同一进程维护多个工作区。"""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from stat import S_IMODE

import httpx
import pytest
from websockets.asyncio.client import connect

from app.core.workspace_identity import read_workspace_id
from app.services.infrastructure.attachment_blob_catalog.maintenance import (
    AttachmentMaintenanceLock,
)
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)


@pytest.mark.asyncio
async def test_local_member_lifecycle_keeps_sibling_stream_and_process(
    request: pytest.FixtureRequest, integration_workspace_root_path: str,
) -> None:
    root = Path(integration_workspace_root_path)
    listen = integration_ports_for_file(Path(request.node.fspath)).port(0)
    member_root = root / "shared-backend-member"
    member_root.mkdir(exist_ok=True)
    (member_root / "keep.txt").write_text("独立的工作区数据", encoding="utf-8")
    gateway = await asyncio.to_thread(
        start_gateway_process, workspace_root=root, default_backend_url=None, port=listen,
        extra_env={"LITELLM_LOCAL_MODEL_COST_MAP": "true"},
    )
    base_url = f"http://127.0.0.1:{gateway.port}"
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=45, headers=LOCAL_TOKEN_HEADERS, trust_env=False) as client:
            a = read_workspace_id(root)
            a_headers = {"X-BoxTeam-Workspace-Id": a}

            async def health(workspace_id: str) -> dict[str, object]:
                response = await client.get("/api/v1/health", headers={"X-BoxTeam-Workspace-Id": workspace_id})
                assert response.status_code == 200, response.text
                return response.json()

            async with asyncio.timeout(50):
                while (await client.get("/api/v1/health", headers=a_headers)).status_code == 503:
                    await asyncio.sleep(0.25)
            initial = await health(a)
            async with connect(f"ws://127.0.0.1:{gateway.port}/api/gateway/realtime") as socket:
                await socket.send(json.dumps({"type": "auth", "token": LOCAL_TOKEN_HEADERS["X-Local-Token"]}))
                assert json.loads(await socket.recv())["type"] == "ready"
                await socket.send(json.dumps({
                    "type": "subscribe", "subscription_id": 1,
                    "path": "/api/v1/session-catalog/snapshot/events", "headers": a_headers,
                }))

                async def navigation(*, after_revision: int = -1, subscription_id: int = 1) -> dict:
                    async with asyncio.timeout(8):
                        while True:
                            raw = await socket.recv()
                            frame = json.loads(raw)
                            if frame["type"] == "headers":
                                assert frame["status"] == 200, frame
                                continue
                            assert frame["type"] in {"event", "heartbeat"}, frame
                            await socket.send(json.dumps({
                                "type": "ack", "subscription_id": frame["subscription_id"], "consumed_bytes": len(raw.encode()),
                            }))
                            if (frame["subscription_id"] == subscription_id and frame.get("event") == "session_navigation"
                                    and frame["data"]["catalog_revision"] > after_revision):
                                return frame["data"]

                initial_navigation = await navigation()
                started = time.monotonic()
                async with asyncio.TaskGroup() as requests:
                    creation = requests.create_task(client.post(
                        "/api/gateway/managed-workspaces", json={"root_path": str(member_root)},
                    ))
                    async with asyncio.timeout(40):
                        while not creation.done():
                            listing = await client.get("/api/gateway/workspaces", params={"check_health": "false"})
                            if any(item["name"] == member_root.name for item in listing.json()["data"]["items"]):
                                print(f"共享工作区登记可见: {(time.monotonic() - started) * 1000:.0f} ms")
                                break
                            await asyncio.sleep(0.025)
                response = creation.result()
                print(f"共享工作区添加至响应: {(time.monotonic() - started) * 1000:.0f} ms")
                assert response.status_code == 200, response.text
                b = read_workspace_id(member_root)
                assert b != a
                statuses = {item["workspace_id"]: item["status"] for item in response.json()["data"]["items"]}
                assert statuses[a] == statuses[b] == "ready"
                b_ready = await health(b)
                print(f"共享工作区首个业务健康验证完成: {(time.monotonic() - started) * 1000:.0f} ms")
                assert b_ready["process_id"] == initial["process_id"]
                assert b_ready["backend_generation"] == initial["backend_generation"]
                b_headers = {"X-BoxTeam-Workspace-Id": b}
                backend_log, = (root.parent / "boxteam-home/state/logs/backend").glob("local-backend-*.log")
                with backend_log.open(encoding="utf-8") as access_log:
                    access_log.seek(0, os.SEEK_END)
                    receipt = await client.get("/api/gateway/workspaces", params={"check_health": "false"})
                    assert receipt.status_code == 200, receipt.text
                    assert not re.findall(r'logger=uvicorn\.access .*"GET (\S+)', access_log.read())

                    receipt = await client.get("/api/gateway/workspaces", params={"check_health": "true"})
                    assert receipt.status_code == 200, receipt.text
                    assert re.findall(r'logger=uvicorn\.access .*"GET (\S+)', access_log.read()) == [
                        "/api/v1/health", "/api/v1/health",
                    ]
                    assert all("config_reload" not in item for item in receipt.json()["data"]["items"])

                    config = await client.get("/api/v1/config/reload-status", headers=b_headers)
                    assert config.status_code == 200, config.text
                    assert config.json()["data"]["revision"]
                    assert re.findall(r'logger=uvicorn\.access .*"GET (\S+)', access_log.read()) == [
                        "/api/v1/config/reload-status",
                    ]
                created = await client.post("/api/v1/sessions", headers=b_headers, json={"title": "B 独立数据"})
                assert created.status_code == 200, created.text
                activated = await client.post(f"/api/gateway/workspaces/{b}/activate")
                assert activated.status_code == 200, activated.text

                await socket.send(json.dumps({
                    "type": "subscribe", "subscription_id": 2,
                    "path": "/api/v1/session-catalog/snapshot/events", "headers": b_headers,
                }))
                assert (await navigation(subscription_id=2))["workspace_id"] == b
                await socket.send(json.dumps({"type": "unsubscribe", "subscription_id": 2}))
                metadata = member_root / ".boxteam"
                previous_mode = S_IMODE(metadata.stat().st_mode)
                try:
                    if os.name == "posix":
                        metadata.chmod(previous_mode & ~0o222)
                    stopped = await client.post(f"/api/gateway/workspaces/{b}/runtime/stop")
                    assert stopped.status_code == 200, stopped.text
                    if os.name == "posix" and not os.access(metadata, os.W_OK):
                        # 关闭已结算；同一目录此时仍不满足新挂载的写入条件。
                        denied = await client.post(f"/api/gateway/workspaces/{b}/runtime/start")
                        assert denied.status_code == 502, denied.text
                        assert "工作区运行时目录不可写" in denied.json()["detail"]
                        listing = await client.get("/api/gateway/workspaces", params={"check_health": "false"})
                        member = next(item for item in listing.json()["data"]["items"] if item["workspace_id"] == b)
                        assert "工作区运行时目录不可写" in member["connection_error"]
                        assert (await health(a))["backend_generation"] == initial["backend_generation"]
                finally:
                    if os.name == "posix":
                        metadata.chmod(previous_mode)
                assert stopped.json()["data"]["affected_workspace_ids"] == [b]
                assert stopped.json()["data"]["workspaces"]["active_workspace"]["workspace_id"] == a
                assert (await client.get("/api/v1/health", headers=b_headers)).status_code != 200
                restarted = await client.post(f"/api/gateway/workspaces/{b}/runtime/start")
                assert restarted.status_code == 200, restarted.text
                assert (await health(b))["process_id"] == initial["process_id"]
                assert "B 独立数据" in (await client.get("/api/v1/sessions", headers=b_headers)).text
                assert "B 独立数据" not in (await client.get("/api/v1/sessions", headers=a_headers)).text

                removed = await client.delete(f"/api/gateway/workspaces/{b}")
                assert removed.status_code == 200, removed.text
                assert b not in {item["workspace_id"] for item in removed.json()["data"]["items"]}
                assert (await health(a))["process_id"] == initial["process_id"]
                assert (await health(a))["backend_generation"] == initial["backend_generation"]
                assert (member_root / "keep.txt").read_text(encoding="utf-8") == "独立的工作区数据"

                with AttachmentMaintenanceLock(member_root / ".boxteam/attachments", exclusive=True):
                    failed = await client.post("/api/gateway/workspaces/local", json={"root_path": str(member_root)})
                    assert failed.status_code == 500, failed.text
                    assert (await health(a))["process_id"] == initial["process_id"]
                failed_listing = await client.get("/api/gateway/workspaces", params={"check_health": "false"})
                failed_member = next(item for item in failed_listing.json()["data"]["items"] if item["workspace_id"] == b)
                assert failed_member["status"] == "offline" and failed_member["connection_error"]
                retried = await client.post(f"/api/gateway/workspaces/{b}/runtime/start")
                assert retried.status_code == 200, retried.text
                assert (await health(b))["process_id"] == initial["process_id"]

                created_in_a = await client.post("/api/v1/sessions", headers=a_headers, json={"title": "A 仍可观察"})
                assert created_in_a.status_code == 200, created_in_a.text
                observed = await navigation(after_revision=initial_navigation["catalog_revision"])
                assert observed["workspace_id"] == a
                assert "A 仍可观察" in (await client.get("/api/v1/sessions", headers=a_headers)).text

                if os.name == "posix":
                    state_path = root.parent / "boxteam-home/state/gateway/gateway.sqlite"
                    with closing(sqlite3.connect(f"{state_path.as_uri()}?mode=ro", uri=True)) as state:
                        def registry_revision() -> int:
                            row, = state.execute("SELECT revision FROM registry_meta WHERE registry_key='workspace'").fetchone()
                            return row

                        revision = registry_revision()
                        os.kill(int(initial["process_id"]), signal.SIGKILL)
                        async with asyncio.timeout(8):
                            while True:
                                offline = await client.get("/api/gateway/workspaces", params={"check_health": "false"})
                                offline.raise_for_status()
                                items = offline.json()["data"]["items"]
                                if all("进程已退出" in (item["connection_error"] or "") for item in items):
                                    break
                                await asyncio.sleep(0.05)
                        assert registry_revision() == revision
                        assert (await client.get("/api/v1/sessions", headers=a_headers)).is_error
                        assert registry_revision() == revision + 1
                        assert (await client.get("/api/v1/sessions", headers=b_headers)).is_error
                        assert registry_revision() == revision + 1

                        started_group = await client.post(f"/api/gateway/workspaces/{a}/runtime/start")
                        assert started_group.status_code == 200, started_group.text
                        recovered = await health(a)
                        assert recovered["backend_generation"] != initial["backend_generation"]
                        assert (await health(b))["process_id"] == recovered["process_id"]
    finally:
        await asyncio.to_thread(close_gateway_process, gateway)
