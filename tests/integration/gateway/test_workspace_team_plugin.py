"""经真实 Gateway 与 Backend 核对团队随附绑定、候选和完整组重启。"""

import json
import sqlite3
import time
from contextlib import ExitStack, closing
from pathlib import Path

import commentjson
import httpx
import pytest

from app.core.text_diff import apply_source_unified_diff
from app.domain.itemized.epoch.source_protocol import parse_source_blocks
from app.gateway.plugins.packages import PluginPackageStore
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.harness.python.run_context import TestRunContext
from tests.support.model_stream.config import model_stream_replay
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.processes.workspace import (
    close_backend_process,
    start_backend_process,
)
from tests.support.workspace_plugin_probe import (
    workspace_plugin_case as workspace_plugin_case,  # noqa: PLC0414
)
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_test_workspace,
)


@pytest.fixture
def team_model_replay(request):
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    with model_stream_replay(context.artifacts_dir, runtime_root=context.runtime_root_for_node(request.node.nodeid),
                             business_assertion="bundled-workspace-team-restart") as replay:
        yield replay


@pytest.mark.usefixtures("bundled_workspace_team")
@pytest.mark.parametrize(("workspace_plugin_case", "shared_backend"),
                         [("team_independent", False), ("team_shared", True)],
                         indirect=["workspace_plugin_case"], ids=["independent", "shared"])
def test_team_binding_commits_only_through_the_target_workspace_restart(workspace_plugin_case, shared_backend, request):
    client, context, roots = workspace_plugin_case
    evidence = []
    inventory_path = "/api/gateway/service-plugins/inventory"
    teams_path = None

    def send(method, path, body=None, *, status=200, headers=None):
        headers = {"X-Request-ID": f"team-host-entry-{len(evidence)}", **(headers or {})}
        request_id = headers["X-Request-ID"]
        started = time.perf_counter()
        response = client.request(method, path, json=body, headers=headers, timeout=100)
        evidence.append({"request_id": request_id, "path": path, "status": response.status_code,
                         "elapsed_ms": (time.perf_counter() - started) * 1000, "bytes": len(response.content)})
        assert response.headers["X-Request-ID"] == request_id
        assert response.status_code == status, response.text
        return response.json().get("data") if response.is_success else response.json().get("detail")

    def eventually(read):
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            if result := read():
                return result
            time.sleep(0.1)
        pytest.fail("团队插件状态未在实际 Gateway 收敛")

    def workspace(name):
        return next(item for item in send("GET", "/api/gateway/workspaces")["items"] if item["name"] == name)

    def slot(workspace_id, state):
        result = send("POST", "/api/gateway/service-plugins/status", {"gateway_id": gateway_id})
        return next((entry for entry in result["plugins"] if entry["binding"]["package_id"] == "boxteam.team"
                     and entry["binding"]["workspace_id"] == workspace_id and entry["state"] == state), None)

    def tool_ids(workspace_id):
        return {item["tool_id"] for item in send("GET", f"/api/v1/workspaces/{workspace_id}/tools?agent_id=default")}

    source_key = "workspace_root_mutable_override"

    def source_path(workspace_id):
        return f"/api/v1/workspaces/{workspace_id}/config/sources/{source_key}"

    def edit_plugins(workspace_id, entries, attempt, *, preflight=False, status=200):
        path = source_path(workspace_id)
        document = send("GET", path)
        source = commentjson.loads(document["jsonc"])
        runtime = source["settings"]["workspace"].setdefault("plugins", {}).setdefault("runtime", {})
        runtime["entries"] = entries
        return send("POST" if preflight else "PUT", f"{path}/preflight" if preflight else path, {
            "gateway_id": gateway_id, "workspace_id": workspace_id, "source_key": source_key,
            "jsonc": json.dumps(source), "base_file_digest": document["file_digest"],
            "base_layer_revision": document["layer_revision"], "base_layer_digest": document["layer_digest"],
            "expected_active_revision": document["active_revision"], "expected_active_digest": document["active_digest"],
            "idempotency_key": f"team-toggle-{workspace_id}-{attempt}",
        }, status=status)

    def save_toggle(workspace_id, enabled, attempt):
        return edit_plugins(workspace_id, [{"package_id": "boxteam.team", "package_version": "@bundled",
                                            "plugin_id": "team", "enabled": enabled}], attempt)

    def pause_and_queue(workspace_id, session_id, thread_id):
        root = f"/api/v1/workspaces/{workspace_id}/sessions/{session_id}"
        assert send("POST", f"/api/v1/workspaces/{workspace_id}/jobs/control?session_id={session_id}&thread_id={thread_id}",
                    {"action": "pause", "expected_execution_id": None})["state"] == "paused"
        accepted = send("POST", f"{root}/threads/{thread_id}/messages", {
            "operation_id": "original-user-queue-entry", "message": {"content": "重启前的普通输入"},
            "run": {"agent_id": "default", "queue_dispatch_policy": "after_execution"},
        })
        assert accepted["disposition"] == "queued"
        return f"{root}/pending-requests?thread_id={thread_id}", accepted["message_id"]

    def assert_original_user_queue(inputs):
        for pending_path, message_id in inputs:
            rows = send("GET", pending_path)["requests"]
            assert [(row["message_id"], row["job_id"]) for row in rows if row["job_id"] is None] == [(message_id, None)]

    def plan(session_id, thread_id, *deltas):
        replay = request.getfixturevalue("team_model_replay")
        interactions = [build_cassette(
            asset_id=f"{thread_id.replace('_', '-')}-{index}", model="team-replay", url="https://team-replay.invalid/v1/chat/completions",
            frames=chat_completion_frames(response_id=f"team-{index}", model="team-replay",
                deltas=({"role": "assistant", **delta},), finish_reason="tool_calls" if "tool_calls" in delta else "stop"),
        ).raw["interactions"][0] for index, delta in enumerate(deltas)]
        return [replay.artifacts / f"{call_id}.json" for call_id in replay.control.plan_model_calls(session_id, thread_id, interactions)]

    def team_sources(wire_path):
        return [block for message in json.loads(wire_path.read_text(encoding="utf-8"))["request"]["messages"]
                if isinstance(content := message.get("content"), str) and content.startswith("<context_sources ")
                for block in parse_source_blocks(content) if block.source_kind == "team_state"]

    def queue_team_assignment(workspace_id, session_id, team_id):
        replay = request.getfixturevalue("team_model_replay")
        api = f"/api/v1/workspaces/{workspace_id}"
        root = f"{api}/sessions/{session_id}"
        board_path = f"{root}/teams/{team_id}"
        parent = send("GET", f"{root}/main-thread")["thread_id"]
        child = f"thr_{replay.control.next_uuid('thr')}"

        def run_team_tool(name, arguments):
            plan(session_id, parent, {"tool_calls": [{"id": f"team-{name}", "type": "function", "function": {
                "name": "invoke_extension_tool", "arguments": json.dumps({"tool_name": name, "arguments": arguments}),
            }}]}, {"content": "已完成本次团队操作。"})
            accepted = send("POST", f"{root}/threads/{parent}/messages", {
                "operation_id": name, "message": {"content": "执行团队工作项"}, "run": {"agent_id": "default"},
            })
            def finished():
                state = send("GET", f"{api}/jobs/{accepted['job_id']}")["status"]
                assert state not in {"failed", "cancelled"}, state
                return state == "completed"
            eventually(finished)

        child_wire, = plan(session_id, child, {"content": "已确认团队成员职责。"})
        run_team_tool("create_team_member", {"team_id": team_id, "role": "reviewer", "startup_prompt": "只确认职责。"})
        member = next(row for row in send("GET", board_path)["members"] if row["thread_id"] == child)
        assert member["role"] == "reviewer"
        eventually(lambda: any(turn["status"] == "completed" for turn in
                               send("POST", f"{root}/threads/{child}/history", {"direction": "tail", "turns": 5})["items"]))
        user_queue = pause_and_queue(workspace_id, session_id, child)
        run_team_tool("assign_team_task", {"team_id": team_id, "assignee_thread_id": child, "title": "等待领取的审查",
                                         "description": "在重启后保留原派发身份。", "phase": "review"})
        task, = send("GET", board_path)["tasks"]
        assert task["assigned_job_id"] and task["assigned_turn_id"]
        job_path = f"{api}/jobs/{task['assigned_job_id']}"
        assert send("GET", job_path)["status"] == "queued"
        return user_queue, board_path, job_path, task["assigned_turn_id"], child, child_wire

    try:
        gateway_id = send("GET", "/api/gateway/health")["gateway_id"]
        inventory = send("POST", inventory_path, {"gateway_id": gateway_id})
        package, = [entry for entry in inventory["packages"] if entry["manifest"]["package_id"] == "boxteam.team"]
        assert package["bundled_state"] == "current"
        version = package["manifest"]["version"]
        send("POST", "/api/gateway/service-plugins/uninstall", {
            "gateway_id": gateway_id, "package_id": "boxteam.team", "package_version": version,
        }, status=409)
        default = next(item for item in send("GET", "/api/gateway/workspaces")["items"] if item["system_default"])
        if shared_backend:
            first = default
            send("POST", "/api/gateway/workspaces/local", {"root_path": str(roots[1]), "name": "Team B"})
            second = workspace("Team B")
        else:
            send("POST", "/api/gateway/managed-workspaces", {"root_path": str(roots[0]), "name": "Team A"})
            first = workspace("Team A")
            second = default
        first_id, second_id = first["workspace_id"], second["workspace_id"]
        assert (first["backend_generation"] == second["backend_generation"]) == shared_backend
        first_ready = eventually(lambda: slot(first_id, "ready"))
        second_ready = eventually(lambda: slot(second_id, "ready"))
        assert first_ready["binding"]["package_version"] == version
        assert second_ready["binding"]["enabled"]
        assert "create_team" in tool_ids(first_id)
        if not shared_backend:
            rejected = edit_plugins(first_id, [{"package_id": "boxteam.team", "package_version": version,
                                               "plugin_id": "team", "enabled": True, "pinned": True}],
                                    "pin", preflight=True, status=422)
            assert "@bundled" in json.dumps(rejected, ensure_ascii=False), rejected
        for _ in range(20):
            assert send("POST", inventory_path, {"gateway_id": gateway_id})["packages"]
        session_path = f"/api/v1/workspaces/{first_id}/sessions"
        session = send("POST", session_path, {"title": "团队摘要验收", "agent_id": "default"})
        teams_path = f"{session_path}/{session['session_id']}/teams"
        board = send("POST", teams_path, {"name": "已持久化的团队"}, status=201)
        for _ in range(21):
            summary = send("GET", teams_path)
            assert summary["session_id"] == session["session_id"]
            assert summary["items"][0]["team_id"] == board["team_id"]
        discarded = save_toggle(first_id, False, "discard")
        assert discarded["edit"]["state"] == "pending_restart", discarded
        candidate_ref = discarded["status"]["candidate_ref"]
        send("POST", f"/api/v1/workspaces/{first_id}/config/pending/discard?candidate_ref={candidate_ref}", {
            "expected_active_revision": discarded["active_revision"],
            "expected_active_digest": discarded["active_digest"],
        })
        assert slot(first_id, "ready")["workspace_instance_id"] == first_ready["workspace_instance_id"]
        assert send("GET", teams_path)["items"][0]["team_id"] == board["team_id"]
        pending = save_toggle(first_id, False, "apply")
        assert pending["edit"]["state"] == "pending_restart", pending
        sibling_pending = save_toggle(second_id, False, "sibling") if shared_backend else None
        assert slot(first_id, "ready")["binding"]["enabled"]
        assert slot(second_id, "ready")["binding"]["enabled"]
        path = f"/api/gateway/workspaces/{first_id}/runtime/restart-safe"
        if shared_backend:
            blocked = send("POST", path)
            assert blocked["status"] == "blocked" and blocked["blockers"][0]["kind"] == "backend_group"
            assert send("GET", source_path(first_id))["status"]["candidate_id"] == pending["edit"]["candidate_id"]
        send("POST", path, {"expected_backend_generation": "obsolete",
                            "expected_workspace_ids": [first_id]}, status=409)
        target = workspace(first["name"])
        confirmation = {
            "expected_backend_generation": target["backend_generation"],
            "expected_workspace_ids": target["affected_workspace_ids"],
        }
        paused_inputs = []
        if shared_backend:
            sibling_session = send("POST", f"/api/v1/workspaces/{second_id}/sessions", {"title": "兄弟工作区待发", "agent_id": "default"})
            sibling_board = send("POST", f"/api/v1/workspaces/{second_id}/sessions/{sibling_session['session_id']}/teams",
                                 {"name": "兄弟工作区团队"}, status=201)
            original_user, original_board, original_team_job, original_turn, child, child_wire = queue_team_assignment(
                first_id, session["session_id"], board["team_id"],
            )
            sibling_user, sibling_board_path, sibling_team_job, sibling_turn, _, _ = queue_team_assignment(
                second_id, sibling_session["session_id"], sibling_board["team_id"],
            )
            paused_inputs = [original_user, sibling_user]
            failed = send("POST", path, confirmation, status=502,
                          headers={"X-Request-ID": "team-fail-before-config-commit"})
            assert "测试中断候选配置提交" in json.dumps(failed, ensure_ascii=False), failed
            recovered = send("GET", source_path(first_id))
            assert recovered["active_revision"] == pending["active_revision"]
            assert recovered["status"]["state"] == "pending_restart"
            assert recovered["status"]["candidate_id"] == pending["edit"]["candidate_id"]
            eventually(lambda: (current := slot(first_id, "ready"))
                       and current["workspace_instance_id"] != first_ready["workspace_instance_id"])
            assert send("GET", teams_path)["items"][0]["team_id"] == board["team_id"]
            assert_original_user_queue(paused_inputs)
            assert send("GET", original_board)["tasks"][0]["assigned_turn_id"] == original_turn
            assert send("GET", original_team_job)["status"] == "queued"
            assert send("GET", sibling_team_job)["status"] == "queued"
            box = context.workspace_root / "gateway-default/.boxteam"
            with closing(sqlite3.connect((box / "navigation/session-catalog.sqlite").as_uri() + "?mode=ro", uri=True)) as catalog:
                locator, = catalog.execute(
                    "SELECT storage_relative_locator FROM nodes WHERE node_id=?", (session["session_id"],),
                ).fetchone()
            control_uri = (box / locator / "session-control.sqlite").as_uri() + "?mode=ro"
            with closing(sqlite3.connect(control_uri, uri=True)) as control:
                previous_latest, = control.execute("SELECT max(ledger_revision) FROM collaboration_fanouts").fetchone()
            send("POST", f"/api/v1/workspaces/{first_id}/config/pending/retry?candidate_ref={recovered['status']['candidate_ref']}")
            confirmation["expected_backend_generation"] = workspace(first["name"])["backend_generation"]
            (context.artifacts_dir / "team-disable-fault").touch()
        if not shared_backend:
            store = PluginPackageStore(context.boxteam_home_for_node(request.node.nodeid) / "plugins/packages")
            entrypoint = store.package_root("boxteam.team", version) / "entrypoint.py"
            original = entrypoint.read_bytes()
            try:
                # 仅破坏本场景安装的副本；候选预检必须在排空前阻止切换。
                entrypoint.write_bytes(original + b"\n# fixture drift\n")
                failed = send("POST", path, confirmation, status=409)
                assert "已安装文件偏离当前发行制品" in json.dumps(failed, ensure_ascii=False), failed
                assert slot(first_id, "ready")["workspace_instance_id"] == first_ready["workspace_instance_id"]
                assert send("GET", source_path(first_id))["status"]["candidate_id"] == pending["edit"]["candidate_id"]
                assert "create_team" in tool_ids(first_id)
            finally:
                entrypoint.write_bytes(original)
        restarted = send("POST", path, confirmation)
        assert restarted["status"] == "restarted", restarted
        assert restarted["committed_config_candidate_id"] == pending["edit"]["candidate_id"]
        assert set(restarted["affected_workspace_ids"]) == set(target["affected_workspace_ids"])
        if shared_backend:
            failed_slot = eventually(lambda: slot(first_id, "failed"))
            assert not failed_slot["binding"]["enabled"]
            assert "测试中断团队停用结算" in json.dumps(failed_slot, ensure_ascii=False), failed_slot
            assert send("GET", original_team_job)["status"] == "cancelled"
            saver = RolloutCheckpointSaver(context.workspace_root / "gateway-default/.boxteam/sessions")
            admission = saver.execution_queue_record(session["session_id"], child, original_team_job.rsplit("/", 1)[1]).cursor.admission
            terminal = saver.execution_terminal_result(admission)
            assert terminal is not None and terminal.failure is not None
            assert terminal.failure["code"] == "workspace_team_disabled"
            assert send("GET", sibling_team_job)["status"] == "queued"
            assert_original_user_queue(paused_inputs)
            confirmation["expected_backend_generation"] = restarted["backend_generation"]
            retried = send("POST", path, confirmation)
            assert retried["status"] == "restarted", retried
            assert retried["committed_config_candidate_id"] is None
        assert not eventually(lambda: slot(first_id, "stopped"))["binding"]["enabled"]
        # 旧实例的通知只有重读权限，不携带可写入的旧 ready 状态。
        send("POST", f"/api/internal/service-plugins/workspaces/{first_id}/refresh", {"bindings": []},
             headers={"X-BoxTeam-Backend-Generation": target["backend_generation"]})
        assert not eventually(lambda: slot(first_id, "stopped"))["binding"]["enabled"]
        sibling_ready = eventually(lambda: slot(second_id, "ready"))
        assert sibling_ready["binding"]["enabled"]
        assert (sibling_ready["workspace_instance_id"] != second_ready["workspace_instance_id"]) == shared_backend
        assert "create_team" not in tool_ids(first_id)
        assert "create_team" in tool_ids(second_id)
        if not shared_backend:
            reset = edit_plugins(first_id, [], "reset-override")
            assert reset["edit"]["state"] == "pending_restart"
            assert not slot(first_id, "stopped")["binding"]["enabled"]
        if sibling_pending is not None:
            sibling = send("GET", source_path(second_id))["status"]
            assert sibling["state"] == "pending_restart"
            assert sibling["candidate_id"] == sibling_pending["edit"]["candidate_id"]
            assert send("GET", sibling_board_path)["tasks"][0]["assigned_turn_id"] == sibling_turn
            assert send("GET", sibling_team_job)["status"] == "queued"
            assert saver.execution_terminal_result(admission) == terminal
            def disabled_team_reclaimed():
                with closing(sqlite3.connect(control_uri, uri=True)) as control:
                    version, = control.execute(
                        "SELECT json_extract(payload_json,'$.retired_version') FROM collaboration_fanouts "
                        "WHERE ledger_revision=?", (previous_latest,),
                    ).fetchone()
                    return version == 1

            eventually(disabled_team_reclaimed)
        assert send("GET", teams_path)["items"] == []
        assert send("GET", f"{session_path}/{session['session_id']}")["session_id"] == session["session_id"]
        assert_original_user_queue(paused_inputs)
        if shared_backend:
            session_id = session["session_id"]
            history = f"{session_path}/{session_id}/threads/{child}/history"
            page = {"direction": "tail", "turns": 5}
            old_reply = "已确认团队成员职责。"
            assert old_reply in json.dumps(send("POST", history, page), ensure_ascii=False)
            old_sources = {block.source_identity: block for block in team_sources(child_wire)}
            assert len(old_sources) == 2 and all(block.body for block in old_sources.values())
            reply = "停用后继续普通对话。"
            resumed_wire, = plan(session_id, child, {"content": reply})
            send("POST", f"/api/v1/workspaces/{first_id}/jobs/control?session_id={session_id}&thread_id={child}",
                 {"action": "resume", "expected_execution_id": None})
            eventually(lambda: reply in json.dumps(send("POST", history, page), ensure_ascii=False))
            current_sources = {block.source_identity: block for block in team_sources(resumed_wire)}
            for identity, old in old_sources.items():
                if (current := current_sources.get(identity)) is not None:
                    assert current.revision != old.revision
                    body = (apply_source_unified_diff(old.body, current.body)
                            if current.representation == "unified_diff" else current.body)
                    assert body == "", current
        for workspace_id in (first_id, second_id):
            send("GET", f"/api/v1/workspaces/{workspace_id}/health")
    finally:
        budgets = {}
        for label, path in (("inventory", inventory_path), ("team_summary", teams_path)):
            reads = [row for row in evidence if row["path"] == path and row["status"] == 200][:21]
            warm = sorted(row["elapsed_ms"] for row in reads[1:])
            if warm:
                budgets[label] = {"cold": reads[0], "warm_samples": len(warm),
                                  "max_bytes": max(row["bytes"] for row in reads),
                                  "p50_ms": warm[(len(warm) + 1) // 2 - 1],
                                  "p95_ms": warm[(len(warm) * 95 + 99) // 100 - 1], "max_ms": warm[-1]}
        (context.artifacts_dir / "team-plugin-http.json").write_text(
            json.dumps({"full_body_requests": evidence, "budgets": budgets}, indent=2), encoding="utf-8",
        )
    assert set(budgets) == {"inventory", "team_summary"}
    for budget in budgets.values():
        assert budget["warm_samples"] == 20 and budget["max_bytes"] <= 512 * 1024, budget
        assert budget["cold"]["elapsed_ms"] <= 3000 and budget["p95_ms"] <= 500 and budget["max_ms"] <= 1500, budget


@pytest.mark.parametrize("damaged_artifact", [False, True], ids=["ready", "damaged-artifact"])
def test_gateway_restarts_observation_without_restarting_the_workspace_team(
    request, unused_tcp_port_factory, bundled_workspace_team, team_bundled_package, damaged_artifact,
):
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    root = prepare_test_workspace(
        workspace_root=context.workspace_root / "external", template_root=Path("tests/fixtures/workspaces/default_test_workspace"),
        template_items=(),
    )
    install_test_workspace_config(
        workspace_root=root, config_path=Path("configs/tests/workspace/default.jsonc"),
        schema_path=Path("configs/workspace_schema.jsonc"),
    )
    home = context.boxteam_home_for_node(request.node.nodeid)
    bundled_workspace_team(home)
    expected_state = "failed" if damaged_artifact else "ready"
    if damaged_artifact:
        store = PluginPackageStore(home / "plugins/packages")
        entrypoint = store.package_root("boxteam.team", team_bundled_package["package_version"]) / "entrypoint.py"
        entrypoint.write_bytes(entrypoint.read_bytes() + b"\n# fixture drift\n")
    gateway_port = unused_tcp_port_factory()
    address = f"http://127.0.0.1:{gateway_port}"
    with ExitStack() as processes:
        backend = start_backend_process(
            workspace_root=str(root), port=unused_tcp_port_factory(), log_name="external-team",
            boxteam_home=home, artifacts_dir=context.artifacts_dir, env_overrides={"BOXTEAM_GATEWAY_URL": address},
        )
        processes.callback(close_backend_process, backend)
        backend_url = f"http://127.0.0.1:{backend.port}"
        snapshots = []
        session_id = None
        for _ in range(2):
            gateway = start_gateway_process(
                workspace_root=root, port=gateway_port, default_backend_url=backend_url,
                boxteam_home=home, artifacts_dir=context.artifacts_dir,
            )
            processes.callback(close_gateway_process, gateway)
            with httpx.Client(base_url=address, headers=LOCAL_TOKEN_HEADERS, timeout=5, trust_env=False) as client:
                gateway_id = client.get("/api/gateway/health").raise_for_status().json()["data"]["gateway_id"]
                deadline = time.monotonic() + 20
                while True:
                    response = client.post("/api/gateway/service-plugins/status", json={"gateway_id": gateway_id})
                    slots = response.raise_for_status().json()["data"]["plugins"]
                    team = next((slot for slot in slots if slot["binding"]["package_id"] == "boxteam.team"
                                 and slot["binding"]["workspace_id"] == backend.workspace_id), None)
                    if team is not None and team["state"] == expected_state:
                        snapshots.append((gateway.process.pid, gateway_id, team))
                        break
                    assert time.monotonic() < deadline, slots
                    time.sleep(0.1)
                assert team["binding"]["enabled"]
                api = f"/api/v1/workspaces/{backend.workspace_id}"
                if session_id is None:
                    created = client.post(f"{api}/sessions", json={"title": "普通会话", "agent_id": "default"})
                    session_id = created.raise_for_status().json()["data"]["session_id"]
                assert client.get(f"{api}/sessions/{session_id}").raise_for_status().json()["data"]["session_id"] == session_id
                tools = client.get(f"{api}/tools", params={"agent_id": "default"}).raise_for_status().json()["data"]
                assert ("create_team" in {tool["tool_id"] for tool in tools}) == (not damaged_artifact)
                if damaged_artifact:
                    assert team.get("workspace_instance_id") is None
                    assert "已安装文件偏离当前发行制品" in team["error"]
                    rejected = client.post(f"{api}/sessions/{session_id}/teams", json={"name": "不可用的团队"})
                    assert rejected.status_code == 409
                    assert team["error"] in rejected.json()["detail"]
                else:
                    assert team["workspace_instance_id"] and team["error"] is None
            close_gateway_process(gateway)
            assert backend.process.poll() is None
            with httpx.Client(headers=LOCAL_TOKEN_HEADERS, timeout=5, trust_env=False) as client:
                health = client.get(f"{backend_url}/api/v1/health", headers={"X-BoxTeam-Workspace-Id": backend.workspace_id})
                assert health.raise_for_status().json()["workspace_id"] == backend.workspace_id
        first, second = snapshots
        assert first[0] != second[0]
        assert first[1:] == second[1:]
        (context.artifacts_dir / "team-gateway-observation.json").write_text(
            json.dumps({"backend_pid": backend.process.pid, "session_id": session_id,
                        "gateway_observations": snapshots}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
