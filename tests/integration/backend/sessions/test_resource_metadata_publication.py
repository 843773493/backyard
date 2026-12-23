"""通过真实资源 owner 验证会话资源的时间和展示元数据。"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest

from app import main
from app.core.path_utils import workspace_context
from app.schemas.internal_v2.session_resource import (
    SessionResourceAction,
    SessionResourceDTO,
)
from app.schemas.internal_v2.workspace_resource import WorkspaceResourceDTO
from app.services.mapping import session_resource_mapper
from tests.integration.backend.sessions.test_persistent_tasks import _target
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    RuntimeSourceCase,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    source_case as source_case,  # noqa: PLC0414 - 沿当前文件路径隔离真实 Terminal。
)
from tests.support.background_work import spawn_waiting_task
from tests.support.ports import integration_ports_for_file
from tests.support.terminal_runtime.attachment_shell import (
    process_running,
)


@pytest.fixture
async def publication_client(source_case: RuntimeSourceCase) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app, raise_app_exceptions=False),
        base_url="http://workspace.test", headers=source_case.client.headers,
    ) as client:
        yield client


@pytest.mark.parametrize("source_case", [{"terminal": True, "browser": True, "managed_gateway": True}], indirect=True)
async def test_session_resource_list_sorts_terminal_browser_and_persisted_task(
    source_case: RuntimeSourceCase, request: pytest.FixtureRequest,
) -> None:
    case = source_case
    session_id, thread_id, _ = await _target(case)
    port = integration_ports_for_file(Path(request.node.path)).port(12)
    owner = {"session_id": session_id, "thread_id": thread_id, "retention_scope": "workspace"}
    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{port}", headers=case.client.headers, timeout=30,
    ) as client:
        terminal = await client.post("/api/v1/resources/terminals", json=owner)
        assert terminal.status_code == 200, terminal.text
        browser = await client.post("/api/v1/resources/browsers", json={**owner, "url": "about:blank"})
        assert browser.status_code == 200, browser.text
        with workspace_context(case.container.workspace_id, case.workspace, session_catalog=case.container.session_catalog):
            task = await spawn_waiting_task(
                case.container.background_task_registry, case.workspace / ".bkyd" / "sessions", session_id,
            )
        listing = await client.get(f"/api/v1/sessions/{session_id}/resources")
        assert listing.status_code == 200, listing.text

    items = listing.json()["data"]["items"]
    assert [(item["kind"], item["resource_id"]) for item in items] == [
        ("background_task", task.task_id),
        ("browser", browser.json()["data"]["resource_id"]),
        ("terminal", terminal.json()["data"]["resource_id"]),
    ]
    created = [datetime.fromisoformat(item["created_at"]) for item in items]
    assert all(value.utcoffset() == timedelta(0) for value in created)
    assert created[0] > created[1] > created[2]
    assert created[0] == task.created_at
    case.write_actual("mixed-session-resources", {"status_code": listing.status_code, "items": items})


@pytest.mark.parametrize("source_case", [{"terminal": True, "browser": True, "managed_gateway": True}], indirect=True)
async def test_resource_publication_failure_keeps_same_pty_and_owner_facts(
    source_case: RuntimeSourceCase, publication_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    case, client = source_case, publication_client
    session_id, thread_id, _ = await _target(case)
    directory = case.context.runtime_root_for_node(request.node.nodeid) / "outside-workspace"
    directory.mkdir()
    relative = os.path.relpath(directory.resolve(), case.workspace)
    created = await client.post("/api/v1/resources/terminals", json={
        "session_id": session_id, "thread_id": thread_id, "retention_scope": "workspace",
        "cwd_relative": str(directory.resolve()), "title": "元数据发布校验",
    })
    assert created.status_code == 200, created.text
    resource = created.json()["data"]
    assert resource["metadata"]["cwd_relative"] == relative
    rid, raw_pid = resource["resource_id"], resource["metadata"]["os_pid"]
    # metadata 经 Protobuf Struct 传递数值；核对无损整数值，再用原生 PID 检查同一进程。
    assert type(raw_pid) in {int, float} and raw_pid > 0
    pid = int(raw_pid)
    assert pid == raw_pid
    os.kill(pid, 0)
    owner = case.container.terminal_resource_owner
    detail = f"/api/v1/resources/{rid}"
    session_list = f"/api/v1/sessions/{session_id}/resources"
    routes = (detail, "/api/v1/resources?kind=terminal", session_list)
    for route in routes:
        response = await client.get(route)
        assert response.status_code == 200, response.text
    facts = owner._store.path.read_bytes()
    ledger_path = owner._leases._state_path
    assert ledger_path is not None
    leases = ledger_path.read_bytes()
    original_projection = WorkspaceResourceDTO.from_owner
    original_mapping = session_resource_mapper.terminal_to_session_resource
    failures: list[dict[str, object]] = []
    for native in (str(directory.resolve()), r"C:\private\runtime-secret",
                   r"\\target\private\runtime-secret", directory.resolve().as_uri()):
        def damaged_projection(
            cls: type[WorkspaceResourceDTO], snapshot: dict[str, object], *, native: str = native,
        ) -> WorkspaceResourceDTO:
            result = original_projection(snapshot)
            result.metadata["nested"] = {"checkpoint_path": native}
            return result

        def damaged_mapping(
            terminal: dict[str, object], *, available_actions: list[SessionResourceAction],
            native: str = native,
        ) -> SessionResourceDTO:
            result = original_mapping(terminal, available_actions=available_actions)
            result.metadata["log_path"] = native
            return result

        with monkeypatch.context() as patch:
            # 只补充原入口产生后的展示信息，不代建 PTY、Session、关联或 lease。
            patch.setattr(WorkspaceResourceDTO, "from_owner", classmethod(damaged_projection))
            patch.setattr(session_resource_mapper, "terminal_to_session_resource", damaged_mapping)
            for route in routes:
                rejected = await client.get(route, headers={"X-Request-ID": "resource-publication-rejected"})
                assert rejected.status_code == 200, rejected.text
                published = rejected.json()["data"]
                if route == detail:
                    assert published["metadata"]["nested"]["checkpoint_path"] == native
                elif route == session_list:
                    assert next(item for item in published["items"] if item["resource_id"] == rid)["metadata"]["log_path"] == native
                else:
                    assert next(item for item in published["items"] if item["resource_id"] == rid)["metadata"]["nested"]["checkpoint_path"] == native
                assert rejected.json()["request_id"] == rejected.headers["X-Request-ID"] == "resource-publication-rejected"
                failures.append({"route": route, "response": rejected.json()})
                os.kill(pid, 0)
                assert owner._store.path.read_bytes() == facts and ledger_path.read_bytes() == leases

    # 原生清单也必须拒绝 file URL；不能先发布该观察或改变持久资源状态。
    listing = owner._transport.list_resources
    async def damaged_listing(**query) -> list[dict[str, object]]:
        result = await listing(**query)
        result[0]["cwd_relative"] = directory.resolve().as_uri()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(owner._transport, "list_resources", damaged_listing)
        rejected = await client.get(detail)
    assert rejected.status_code == 400, rejected.text
    assert rejected.json()["detail"] == "ValueError: Node 运行时 工作目录不是工作区内相对目录"
    assert directory.resolve().as_uri() not in rejected.text
    assert owner._store.path.read_bytes() == facts and ledger_path.read_bytes() == leases
    for route in routes:
        restored = await client.get(route)
        assert restored.status_code == 200, restored.text
    restored_resource = (await client.get(detail)).json()["data"]
    assert restored_resource["metadata"]["os_pid"] == pid
    assert restored_resource["metadata"]["cwd_relative"] == relative
    assert restored_resource["owner_revision"] == resource["owner_revision"]
    async with owner.operation(session_id=session_id, thread_id=thread_id,
                               holder_id="request:publication-retry", operation_id="publication-retry") as operation:
        await operation.write_terminal(terminal_id=rid, data="printf 'SAME_PTY' > publication-proof.txt\r")
        async with asyncio.timeout(5):
            while not (directory / "publication-proof.txt").exists():
                await asyncio.sleep(0.02)
    assert (directory / "publication-proof.txt").read_text() == "SAME_PTY"
    stopped = await client.post(f"{detail}/stop", json={"expected_revision": resource["owner_revision"]})
    assert stopped.status_code == 200 and stopped.json()["data"]["status"] == "terminated", stopped.text
    assert not process_running(pid)
    assert not owner._leases.leases_for_resource(rid)
    case.write_actual("resource-metadata-publication", {"created": resource, "rejected": failures,
        "runtime_rejected": rejected.json(), "restored": restored_resource, "stopped": stopped.json()["data"]})
