"""用隔离 Gateway 与两个 Workbench 客户端验收默认角色切换。"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import subprocess
from uuid import uuid4

import httpx
import pytest
from backyard_process_runtime import bounded_command_args

from tests.harness.python.web_workbench import (
    source_workbench_assets,
)
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.integration.test_shared_managed_backend_lifecycle import (
    SharedBackendCase,
)
from tests.integration.test_shared_managed_backend_lifecycle import (
    shared_backend_case as shared_backend_case,  # noqa: PLC0414
)
from tests.support.goal_control import goal_control_payload
from tests.support.paths import chromium_temporary_environment
from tests.support.processes.gateway import close_gateway_process
from tests.support.session_navigation.http_operations import (
    submit_navigation_operation,
    wait_for_navigation_operation,
)


@pytest.fixture
def selection_web_assets(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    assets = source_workbench_assets(request, os.getenv("BACKYARD_TEST_WEB_ASSETS"))
    monkeypatch.setenv("BACKYARD_WEB_ASSETS", str(assets))


@pytest.fixture
def hold_catalog_mirror(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BACKYARD_E2E_CATALOG_MIRROR_PHASE", "1")


async def _run_workbench(case: SharedBackendCase, request: pytest.FixtureRequest, **fixture):
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "默认工作区 Workbench 验收需要 Chromium"
    root = case.context.artifacts_dir
    command = [*bounded_command_args(case.context.project_root), "--memory-limit-kb", "4194304", "--timeout-seconds", "120",
               "--", "bun", "tests/integration/clients/web/default_workspace_selection.mjs"]
    receipt_path = root / "workbench-observation.json"
    with chromium_temporary_environment(case.context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
        run = await asyncio.to_thread(subprocess.run, command, cwd=case.context.project_root, capture_output=True,
            text=True, timeout=135, check=False, env={**os.environ, **temporary,
                "BACKYARD_BROWSER_BASE_URL": str(case.client.base_url),
                "BACKYARD_BROWSER_FIXTURE": json.dumps(fixture),
                "BACKYARD_BROWSER_RESULT_PATH": str(receipt_path),
                "BACKYARD_BROWSER_SCREENSHOT_PATH": str(root / "workbench-failure.png"),
                "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
            })
    (root / "workbench-process.json").write_text(json.dumps({
        "command": command, "exit_code": run.returncode, "stdout": run.stdout, "stderr": run.stderr,
    }), encoding="utf-8")
    assert run.returncode == 0, run.stdout + run.stderr
    return json.loads(receipt_path.read_text(encoding="utf-8"))["data"]


async def _change_archive(client: httpx.AsyncClient, session_id: str, kind: str) -> None:
    path = f"/api/v1/session-catalog/breadcrumb/{session_id}"
    response = await client.get(path)
    assert response.status_code == 200, response.text
    breadcrumb = response.json()["data"]
    node = breadcrumb["items"][-1]
    operation = f"op_{uuid4().hex}"
    accepted = await client.post("/api/v1/session-catalog/operations:enqueue", json={"intents": [{
        "client_operation_id": operation, "client_sequence": 1, "kind": kind,
        "base_catalog_revision": breadcrumb["catalog_revision"],
        "target_node_id": node["node_id"], "expected_revision": node["node_revision"],
    }]})
    assert accepted.status_code == 202, accepted.text
    receipt = await wait_for_navigation_operation(client, operation)
    assert receipt["state"] == "committed", receipt


async def _wait_for_copy_target(case: SharedBackendCase, target_headers: dict[str, str]) -> None:
    async with asyncio.timeout(30):
        while True:
            response = await case.client.get("/api/v1/workspace", headers=target_headers)
            if response.status_code != 503:
                assert response.status_code == 200, response.text
                assert response.json()["data"]["workspace_id"] == target_headers["X-Backyard-Workspace-Id"]
                return
            await asyncio.sleep(0.1)


@pytest.mark.asyncio
@pytest.mark.usefixtures("selection_web_assets")
async def test_default_selection_is_shared_and_independent_of_runtime(
    shared_backend_case: SharedBackendCase, request: pytest.FixtureRequest,
) -> None:
    case = shared_backend_case
    initial = await case.data("GET", "/api/gateway/workspaces")
    original = next(item for item in initial["items"] if item["system_default"])
    added = await case.data("POST", "/api/gateway/workspaces/local", json={
        "root_path": str(case.roots[1]), "name": "目标工作区",
    })
    target = next(item for item in added["items"] if item["name"] == "目标工作区")
    original_id, target_id = original["workspace_id"], target["workspace_id"]
    headers = {"X-Backyard-Workspace-Id": original_id}
    session = await case.data("POST", "/api/v1/sessions", headers=headers, json={"title": "保留原来源会话"})
    session_id = session["session_id"]
    call = await case.plan(original_id, session_id, "改选不打断当前任务")
    case.replay.control.arm(call, "model.response_ready")
    try:
        job_id = await case.submit_turn(original_id, session_id, "改选时保持本会话运行")
        await asyncio.to_thread(case.replay.control.acknowledged, call, "model.response_ready", 30)
        snapshot = await _run_workbench(case, request, original=original, target=target)
        job = await case.data("GET", f"/api/v1/jobs/{job_id}", headers=headers)
        assert job["status"] == "running" and job["session_id"] == session_id
    finally:
        case.replay.control.release(call, "model.response_ready")
    await case.wait_for_completed_turn(original_id, session_id, job_id)
    assert snapshot["active_workspace"] == initial["active_workspace"]
    assert {item["workspace_id"]: item["backend_generation"] for item in snapshot["items"]} == {
        item["workspace_id"]: item["backend_generation"] for item in added["items"]
    }
    change = f"/api/gateway/workspaces/{target_id}/default"
    stale = await case.client.put(change, json={
        "expected_default_workspace_id": original_id,
    })
    assert stale.status_code == 409, stale.text
    unauthorized = await case.client.put(f"/api/gateway/workspaces/{original_id}/default",
        json={"expected_default_workspace_id": target_id}, headers={"X-Local-Token": "invalid"})
    assert unauthorized.status_code == 401, unauthorized.text
    unchanged = await case.data("PUT", change, json={"expected_default_workspace_id": target_id})
    assert unchanged["active_workspace"] == snapshot["active_workspace"]
    assert next(item["workspace_id"] for item in unchanged["items"] if item["system_default"]) == target_id
    for method, action in (("DELETE", ""), ("POST", "/runtime/stop")):
        protected = await case.client.request(method, f"/api/gateway/workspaces/{target_id}{action}")
        assert 400 <= protected.status_code < 500, protected.text
    assert (await case.data("GET", f"/api/v1/sessions/{session_id}", headers=headers))["session_id"] == session_id

    # 在两边正常停机后模拟下一次开机盘不可用，不破坏正在关闭的 Backend。
    await asyncio.to_thread(close_gateway_process, case.gateway)
    unavailable = case.roots[1].rename(case.roots[1].with_name("secondary-unavailable"))
    await case.restart_gateway(bootstrap_workspace=False)
    restored = await case.data("GET", "/api/gateway/workspaces")
    now = {item["workspace_id"]: item for item in restored["items"]}
    assert now[target_id]["system_default"] and now[target_id]["status"] == "offline"
    assert now[original_id]["status"] == "ready" and not now[original_id]["system_default"]
    assert not case.roots[1].exists()
    await case.complete_turn(original_id, session_id, "旧会话可继续", "可继续")
    unavailable.rename(case.roots[1])
    await case.restart_gateway(bootstrap_workspace=False)
    recovered = await case.data("GET", "/api/gateway/workspaces")
    assert next(item for item in recovered["items"] if item["system_default"])["status"] == "ready"
    after_removal = await case.data("DELETE", f"/api/gateway/workspaces/{original_id}")
    assert [item["workspace_id"] for item in after_removal["items"]] == [target_id]
    assert next((case.roots[0] / ".bkyd/sessions").glob(f"*/*/*/{session_id}/session.json")).is_file()


@pytest.mark.asyncio
@pytest.mark.usefixtures("selection_web_assets", "hold_catalog_mirror")
async def test_workspace_copy_keeps_archived_history_and_attachments_after_source_delete(
    shared_backend_case: SharedBackendCase, request: pytest.FixtureRequest,
) -> None:
    case = shared_backend_case
    mounted = await case.data("POST", "/api/gateway/workspaces/local", json={
        "root_path": str(case.roots[1]), "name": "目标工作区",
    })
    original = next(item for item in mounted["items"] if item["system_default"])
    target = next(item for item in mounted["items"] if not item["system_default"])
    parent = await case.data("POST", "/api/v1/sessions", json={"title": "父会话"})
    source_goal = f"/api/v1/sessions/{parent['session_id']}/goal"
    goal = await case.data("PUT", source_goal, json=await goal_control_payload(case.client, parent["session_id"], {
        "objective": "留在来源的暂停目标", "status": "paused", "token_budget": 456,
    }))
    assert goal["goal"]["objective"] == "留在来源的暂停目标"
    folder = await submit_navigation_operation(case.client, "create_folder", name="中间目录", parent_node_id=parent["session_id"])
    assert folder["state"] == "committed", folder
    child = await case.data("POST", "/api/v1/sessions", json={"title": "子会话", "folder_id": folder["created_node_id"]})
    original_bytes = "原始会话附件 Ω\n".encode()
    source_marker = case.roots[0] / "copy-test-project-only.txt"
    source_marker.write_bytes(b"project files must stay at source")
    await case.plan(original["workspace_id"], child["session_id"], "来源回答")
    accepted = await case.data("POST", f"/api/v1/sessions/{child['session_id']}/messages", json={
        "operation_id": f"op_{uuid4().hex}",
        "message": {"content": "复制来源正文", "attachments": [{
            "file_id": "inline:copy-note", "name": "copy-note.txt", "content_type": "text/plain",
            "data_url": "data:text/plain;base64," + base64.b64encode(original_bytes).decode(),
        }]}, "run": {"mode": "single_agent", "agent_id": "default"},
    })
    await case.wait_for_completed_turn(original["workspace_id"], child["session_id"], accepted["job_id"])
    fork_url = f"/api/v1/sessions/{child['session_id']}"
    point = await case.data("GET", fork_url + "/fork-source-point", params={"mode": "full_rollout_copy"})
    fork_point = {
        "source_uri": point["source_uri"],
        "source_view_id": point["source_view_id"],
        "source_view_revision": point["source_view_revision"],
        "mode": "full_rollout_copy",
    }
    branch = await case.data("POST", fork_url + "/fork-context", json={
        **fork_point,
        "idempotency_key": f"workspace-copy-{uuid4().hex}",
        "target_container_uri": point["child_container_uri"],
        "creation_kind": "new_child_thread",
        "relationship": "detached",
        "title": "子 Thread",
    })
    assert branch["session"]["session_id"] == child["session_id"]
    pinned = (await case.data("POST", fork_url + "/fork-context", json={
        **fork_point,
        "idempotency_key": f"workspace-copy-{uuid4().hex}",
        "target_container_uri": point["main_container_uri"],
        "creation_kind": "new_session_main",
        "relationship": "pinned",
        "title": "保留来源的 Fork",
    }))["session"]
    for session in (pinned, child, parent):
        await _change_archive(case.client, session["session_id"], "archive_session")

    version = "/api/v1/session-catalog/version"
    target_headers = {"X-Backyard-Workspace-Id": target["workspace_id"]}
    before_source = await case.data("GET", version)
    before_target = await case.data("GET", version, headers=target_headers)
    preview = f"/api/gateway/workspaces/{original['workspace_id']}/migration-preview"
    result = await case.data("GET", preview, params={"target_workspace_id": target["workspace_id"]})
    assert result == {
        "source_workspace_id": original["workspace_id"], "target_workspace_id": target["workspace_id"],
        "source_catalog_revision": before_source["catalog_revision"],
        "source_backend_generation": original["backend_generation"], "target_backend_generation": target["backend_generation"],
        "session_count": 3, "archived_session_count": 3, "unavailable_session_count": 0, "folder_count": 1,
    }
    assert await case.data("GET", version) == before_source
    assert await case.data("GET", version, headers=target_headers) == before_target
    same = await case.client.get(preview, params={"target_workspace_id": original["workspace_id"]})
    assert same.status_code == 400, same.text
    unsecured = await case.client.get(preview, params={"target_workspace_id": target["workspace_id"]},
                                      headers={"X-Local-Token": "invalid"})
    assert unsecured.status_code == 401, unsecured.text
    internal = await case.client.get(f"/api/internal/workspaces/{original['workspace_id']}/session-catalog/copy-scope")
    assert internal.status_code == 404, internal.text

    source_base = f"{original['backend_url']}/api/internal/workspaces/{original['workspace_id']}/session-catalog"
    summary = await case.data("GET", source_base + "/copy-preview")
    assert summary == {
        "workspace_id": original["workspace_id"], "catalog_revision": before_source["catalog_revision"],
        "session_count": 3, "archived_session_count": 3, "unavailable_session_count": 0, "folder_count": 1,
    }
    scope = await case.data("GET", source_base + "/copy-scope", params={"expected_catalog_revision": before_source["catalog_revision"]})
    source_nodes = {node["node_id"]: node for node in scope["nodes"]}
    assert set(source_nodes) == {parent["session_id"], folder["created_node_id"], child["session_id"], pinned["session_id"]}
    assert source_nodes[parent["session_id"]]["parent_node_id"] is None
    assert source_nodes[folder["created_node_id"]]["parent_node_id"] == parent["session_id"]
    assert source_nodes[child["session_id"]]["parent_node_id"] == folder["created_node_id"]
    for node, has_history in ((source_nodes[parent["session_id"]], False), (source_nodes[child["session_id"]], True)):
        capture_plan = f"{source_base}/copy-source/{node['node_id']}"
        plan = (await case.data("GET", capture_plan, params={"expected_node_revision": node["revision"]}))["result"]
        by_kind = {entry["kind"]: entry for entry in plan["threads"]}
        entry = by_kind["main"]
        assert entry["thread_id"] == node["main_thread_id"] and entry["kind"] == "main"
        if has_history:
            assert entry["rollout"]["view_id"] and entry["rollout"]["committed_sequence"] > 0
            subthread = by_kind["child"]
            assert len(plan["threads"]) == 2
            assert subthread["thread_id"] == branch["thread_id"] and subthread["title"] == "子 Thread"
            assert subthread["rollout"]["committed_sequence"] > 0
        else:
            assert len(plan["threads"]) == 1
            assert entry["rollout"] is None
            thread_path, = list((case.roots[0] / ".bkyd/sessions").glob(f"*/*/*/{node['node_id']}/threads/{entry['thread_id']}"))
            assert not (thread_path / "rollout").exists()
        rejected = await case.data("GET", capture_plan, params={"expected_node_revision": node["revision"] + 1})
        assert rejected["result"]["source_node_id"] == node["node_id"] and rejected["result"]["retryable"] is False
    from_browser = await case.client.get(source_base + "/copy-scope", headers={"Origin": str(case.client.base_url).rstrip("/")})
    assert from_browser.status_code == 403, from_browser.text

    # 目标原有同名导入目录仍保留；归档树第一次发布就不可在活动树检索。
    async with httpx.AsyncClient(base_url=case.client.base_url, headers={**dict(case.client.headers), **target_headers}) as target_client:
        original_folder = await submit_navigation_operation(
            target_client, "create_folder", name=f"{original['name']} · 导入的会话",
        )
    assert original_folder["state"] == "committed", original_folder
    existing = await case.data("POST", "/api/v1/sessions", headers=target_headers, json={"title": "子会话"})
    target_before = (await case.data("GET", version, headers=target_headers))["catalog_revision"]
    roots_path = "/api/v1/session-catalog/roots"
    # 写后携带已确认的目录版本，触发旧镜像核实，不依赖后台刷新周期。
    authoritative = await case.data("GET", roots_path, headers=target_headers,
                                    params={"limit": 1, "minimum_catalog_revision": target_before})
    known = {**target_headers, "X-Backyard-Catalog-Revision": authoritative["revision"]}
    async with asyncio.timeout(20):
        while True:
            old_page = await case.data("GET", roots_path, headers=known, params={"limit": 1})
            if old_page["sync"]["source"] == "gateway_mirror" and old_page["catalog_revision"] == target_before:
                break
            await asyncio.sleep(0.1)
    assert old_page["cursor"] and old_page["total"] == 2
    mirror_phase = "catalog.mirror.before_save"
    case.replay.control.arm(target["workspace_id"], mirror_phase)
    try:
        copied = await _run_workbench(case, request, original=original, target=target, migration=True,
                                      existingFolder=original_folder["created_node_id"])
        revision = max(row["catalog_revision"] for row in copied["entries"])
        fresh = await case.data("GET", roots_path, headers=target_headers, params={"minimum_catalog_revision": revision})
        assert fresh["sync"]["source"] == "authoritative" and fresh["catalog_revision"] >= revision
        assert fresh["total"] == 3
        await case.data("GET", roots_path, headers={**target_headers, "X-Backyard-Catalog-Revision": fresh["revision"]})
        await asyncio.to_thread(case.replay.control.acknowledged, target["workspace_id"], mirror_phase, 10)
        stale = await case.data("GET", roots_path, headers=target_headers, params={"limit": 1})
        assert stale["catalog_revision"] == target_before and stale["sync"]["source"] == "gateway_mirror"
        next_page = await case.client.get(roots_path, headers=target_headers, params={
            "cursor": old_page["cursor"], "limit": 1, "minimum_catalog_revision": revision,
        })
        assert next_page.status_code == 409 and next_page.json()["detail"]["code"] == "stale_catalog_cursor", next_page.text
    finally:
        case.replay.control.release(target["workspace_id"], mirror_phase)
    migration = f"/api/gateway/workspaces/{original['workspace_id']}/migrations/{copied['operation_id']}"
    params = {"target_workspace_id": target["workspace_id"]}
    assert copied["root"]["status"] == "published", copied
    rows = {entry["source_node_id"]: entry for entry in copied["entries"]}
    assert all(row["status"] == "published" for row in rows.values()), copied
    target_parent = rows[parent["session_id"]]["target_node_id"]
    target_child = rows[child["session_id"]]["target_node_id"]
    target_pinned = rows[pinned["session_id"]]["target_node_id"]
    catalog_revision = max(row["catalog_revision"] for row in rows.values())
    root = copied["root"]["target_node_id"]
    assert root != original_folder["created_node_id"]
    assert target_parent != parent["session_id"] and target_child != child["session_id"]
    breadcrumb = await case.data("GET", f"/api/v1/session-catalog/breadcrumb/{target_child}",
                                 params={"minimum_catalog_revision": catalog_revision}, headers=target_headers)
    assert [node["node_id"] for node in breadcrumb["items"]] == [
        root, target_parent, rows[folder["created_node_id"]]["target_node_id"], target_child,
    ]
    assert breadcrumb["items"][0]["name"] != f"{original['name']} · 导入的会话"
    threads = await case.data("GET", f"/api/v1/sessions/{target_child}/child-threads", headers=target_headers)
    assert len(threads["items"]) == 1 and threads["items"][0]["thread_id"] != branch["thread_id"]
    target_thread = threads["items"][0]["thread_id"]
    assert threads["items"][0]["activity"]["status"] == threads["main_activity"]["status"] == "idle"
    assert threads["items"][0]["report_execution_id"] is None
    selection = await case.data("GET", f"/api/v1/sessions/{target_child}/threads/{target_thread}/selection",
                                headers=target_headers)
    assert threads["items"][0]["title"] == selection["display_title"] == "子 Thread"
    assert rows[child["session_id"]]["captured_at"] and breadcrumb["items"][-1]["archived_at"]
    active_matches = await case.data("GET", "/api/v1/session-catalog/search", headers=target_headers, params={"query": "子会话"})
    assert [item["node"]["node_id"] for item in active_matches["items"]] == [existing["session_id"]]
    assert await case.data("PUT", migration, params=params) == copied
    assert (await case.data("GET", source_goal))["goal"]["objective"] == "留在来源的暂停目标"
    assert (await case.data("GET", f"/api/v1/sessions/{target_parent}/goal", headers=target_headers))["goal"] is None

    # 先用普通删除解除源工作区内原有的 pinned 关系，不绕过真实保留约束。
    for session in (pinned, parent):
        receipt = await submit_navigation_operation(
            case.client, "delete_session", target_node_id=session["session_id"], wait_for_settlement=True,
        )
        assert receipt["state"] == "committed" and receipt["settlement"] == "settled", receipt
    removed = await case.client.get(f"/api/v1/session-catalog/breadcrumb/{child['session_id']}")
    assert removed.status_code == 404, removed.text
    assert source_marker.is_file() and not (case.roots[1] / source_marker.name).exists()
    await case.restart_gateway(bootstrap_workspace=False)
    await _wait_for_copy_target(case, target_headers)
    target_session = f"/api/v1/sessions/{target_child}"
    reopened = await case.data("GET", f"{target_session}/child-threads", headers=target_headers)
    assert reopened["main_activity"] == threads["main_activity"]
    assert reopened["items"][0]["activity"] == threads["items"][0]["activity"]
    fork_session = f"/api/v1/sessions/{target_pinned}"
    for session_url, thread_suffix in ((target_session, ""), (target_session, f"/threads/{target_thread}"), (fork_session, "")):
        history = await case.data("POST", f"{session_url}{thread_suffix}/history", headers=target_headers,
                                  json={"direction": "head", "turns": 10, "include": ["user", "final_response"]})
        attachment, = history["items"][0]["user_messages"][0]["attachments"]
        body = await case.client.get(f"{session_url}/attachments/content", headers=target_headers,
                                     params={"file_id": attachment["file_id"]})
        assert body.status_code == 200 and body.content == original_bytes
    async with httpx.AsyncClient(base_url=case.client.base_url, headers={**dict(case.client.headers), **target_headers}) as target_client:
        for session_id in (target_parent, target_child, target_pinned):
            await _change_archive(target_client, session_id, "restore_session")
        for session_id in (target_child, target_pinned):
            call = await case.complete_turn(target["workspace_id"], session_id, "导入后继续对话", "成功继续")
            assert "来源回答" in json.dumps(case.request(call), ensure_ascii=False)
        receipt = await submit_navigation_operation(
            target_client, "delete_session", target_node_id=target_child, wait_for_settlement=True,
        )
        assert receipt["state"] == "committed", receipt
    replayed = await case.data("PUT", migration, params=params)
    deleted = next(entry for entry in replayed["entries"] if entry["target_node_id"] == target_child)
    assert deleted["status"] == "deleted" and deleted["catalog_revision"] == rows[child["session_id"]]["catalog_revision"]


@pytest.mark.asyncio
async def test_workspace_copy_reconciles_both_sides_of_publish_and_preserves_partial_cancel(
    shared_backend_case: SharedBackendCase,
) -> None:
    case = shared_backend_case
    source = next(item for item in (await case.data("GET", "/api/gateway/workspaces"))["items"] if item["system_default"])
    target = next(item for item in (await case.data("POST", "/api/gateway/workspaces/local", json={
        "root_path": str(case.roots[1]), "name": "恢复目标",
    }))["items"] if not item["system_default"])
    first_source = await case.data("POST", "/api/v1/sessions", json={"title": "先发布"})
    await case.complete_turn(source["workspace_id"], first_source["session_id"], "已经提交的历史", "重启后仍可读")
    await case.data("POST", "/api/v1/sessions", json={"title": "后发布"})
    params = {"target_workspace_id": target["workspace_id"]}
    target_headers = {"X-Backyard-Workspace-Id": target["workspace_id"]}
    base = f"/api/gateway/workspaces/{source['workspace_id']}"
    initial = await case.data("GET", base + "/migration-preview", params=params)
    confirmation = {key: initial[key] for key in (
        "source_catalog_revision", "source_backend_generation", "target_backend_generation",
    )}
    key = f"copy_{uuid4().hex}"
    url = f"{base}/migrations/{key}"
    source_scope_url = (
        f"{source['backend_url']}/api/internal/workspaces/{source['workspace_id']}/session-catalog/copy-scope"
    )
    rejected_read = await case.client.get(source_scope_url, params={"expected_catalog_revision": initial["source_catalog_revision"]},
                                          headers={"X-Local-Token": "invalid"})
    assert rejected_read.status_code == 401, rejected_read.text
    wrong_connection = await case.client.put(
        url, params=params, json=confirmation, headers={"X-Backyard-Gateway-Connection-Id": "remote"},
    )
    assert wrong_connection.status_code == 400, wrong_connection.text
    target_command_url = f"{target['backend_url']}/api/internal/workspaces/{target['workspace_id']}/session-catalog/copies/{key}"
    rejected_write = await case.client.put(target_command_url, headers={"X-Local-Token": "invalid"}, json={
        "source_workspace_id": source["workspace_id"],
        "target": {"workspace_id": target["workspace_id"], "generation": target["backend_generation"], "revision": 0},
        "confirmation": confirmation,
    })
    assert rejected_write.status_code == 401, rejected_write.text
    assert (await case.client.get(url, params=params)).status_code == 404
    control = case.replay.control
    expected_node = None
    for phase in ("workspace.copy.before_publish", "workspace.copy.published"):
        control.arm(key, phase)
        run = asyncio.create_task(case.client.put(url, params=params, json=confirmation if expected_node is None else None))
        try:
            await asyncio.to_thread(control.acknowledged, key, phase, 30)
            state = await case.data("GET", url, params=params)
            first = state["entries"][0]
            before_publish = expected_node is None
            if before_publish:
                expected_node = first["target_node_id"]
            assert first["target_node_id"] == expected_node
            assert first["status"] == ("pending" if before_publish else "published")
            view = await case.client.get(f"/api/v1/session-catalog/breadcrumb/{expected_node}", headers=target_headers)
            assert view.status_code == (404 if before_publish else 200), view.text
            await case.restart_gateway(bootstrap_workspace=False, force=True)
            ended, = await asyncio.gather(run, return_exceptions=True)
            assert isinstance(ended, httpx.HTTPError) or not ended.is_success
            # Gateway 先开放控制面；用正常工作区读取等待目标 owner 恢复，而不是轮询迁移接口。
            await _wait_for_copy_target(case, target_headers)
            assert await case.data("GET", url, params=params) == state
        finally:
            control.release(key, phase)
            if not run.done():
                run.cancel()
                await asyncio.gather(run, return_exceptions=True)
    new_preview = await case.data("GET", base + "/migration-preview", params=params)
    assert new_preview["source_backend_generation"] != confirmation["source_backend_generation"]
    stale_url = f"{base}/migrations/copy_{uuid4().hex}"
    stale = await case.client.put(stale_url, params=params, json=confirmation)
    assert stale.status_code == 409, stale.text
    assert (await case.client.get(stale_url, params=params)).status_code == 404
    finished, replay = await asyncio.gather(
        case.data("PUT", url, params=params), case.data("PUT", url, params=params),
    )
    assert finished == replay
    assert [entry["status"] for entry in finished["entries"]] == ["published", "published"]
    assert finished["entries"][0]["target_node_id"] == expected_node
    history = await case.data("POST", f"/api/v1/sessions/{expected_node}/history", headers=target_headers,
                              json={"direction": "head", "turns": 1, "include": ["user", "final_response"]})
    assert history["items"][0]["user_messages"][0]["content"] == "已经提交的历史"

    current = await case.data("GET", base + "/migration-preview", params=params)
    key = f"copy_{uuid4().hex}"
    url = f"{base}/migrations/{key}"
    phase = "workspace.copy.published"
    control.arm(key, phase)
    run = asyncio.create_task(case.client.put(url, params=params, json={name: current[name] for name in confirmation}))
    stop = None
    try:
        await asyncio.to_thread(control.acknowledged, key, phase, 30)
        stop = asyncio.create_task(case.client.delete(url, params=params))
        async with asyncio.timeout(15):
            while not (await case.data("GET", url, params=params))["cancelled"]:
                await asyncio.sleep(0.05)
    finally:
        control.release(key, phase)
        await asyncio.gather(run, *([stop] if stop is not None else []), return_exceptions=True)
    assert stop is not None and stop.result().status_code == 200, stop.result().text if stop else None
    cancelled = await case.data("PUT", url, params=params)
    assert cancelled["cancelled"]
    assert [entry["status"] for entry in cancelled["entries"]] == ["published", "cancelled"]

    key = f"copy_{uuid4().hex}"
    url = f"{base}/migrations/{key}"
    phase = "workspace.copy.before_publish"
    control.arm(key, phase)
    run = asyncio.create_task(case.client.put(url, params=params, json={name: current[name] for name in confirmation}))
    try:
        await asyncio.to_thread(control.acknowledged, key, phase, 30)
        pending_copy = await case.data("GET", url, params=params)
        async with httpx.AsyncClient(base_url=case.client.base_url, headers={**dict(case.client.headers), **target_headers}) as target_client:
            removed = await submit_navigation_operation(
                target_client, "delete_folder", target_node_id=pending_copy["root"]["target_node_id"],
                recursive=True, wait_for_settlement=True,
            )
        assert removed["state"] == "committed" and removed["settlement"] == "settled", removed
    finally:
        control.release(key, phase)
        settled = await run
    assert settled.status_code == 200, settled.text
    conflict = settled.json()["data"]
    assert conflict["root"]["status"] == "deleted"
    assert all(entry["status"] == "failed" and "目标父级" in entry["message"] for entry in conflict["entries"]), conflict
