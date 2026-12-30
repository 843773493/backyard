"""经真实 Gateway 与 Backend 核对随附团队的热启停、恢复与候选隔离。"""

import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import commentjson
import httpx
import psutil
import pytest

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
def test_workspace_team_hot_toggle_and_recovery(workspace_plugin_case, shared_backend, request):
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

    def eventually(read, *, timeout=25):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if result := read():
                return result
            time.sleep(0.1)
        pytest.fail("团队插件状态未在实际 Gateway 收敛")

    def workspace(name):
        return next(item for item in send("GET", "/api/gateway/workspaces")["items"] if item["name"] == name)

    def backend_identity(target):
        port = urlsplit(target["backend_url"]).port
        pid, = {connection.pid for connection in psutil.net_connections(kind="tcp")
                if connection.status == psutil.CONN_LISTEN and connection.laddr.port == port
                and connection.pid is not None}
        return {"pid": pid, "generation": target["backend_generation"]}

    def slot(workspace_id, state):
        result = send("POST", "/api/gateway/service-plugins/status", {"gateway_id": gateway_id})
        return next((entry for entry in result["plugins"] if entry["binding"]["package_id"] == "backyard.team"
                     and entry["binding"]["workspace_id"] == workspace_id and entry["state"] == state), None)

    def tool_ids(workspace_id):
        return {item["tool_id"] for item in send("GET", f"/api/v1/workspaces/{workspace_id}/tools?agent_id=default")}

    source_key = "workspace_root_mutable_override"

    def source_path(workspace_id):
        return f"/api/v1/workspaces/{workspace_id}/config/sources/{source_key}"

    def edit_plugins(workspace_id, entries, attempt, *, preflight=False, status=200, restart_field=False, document=None):
        path = source_path(workspace_id)
        if document is None:
            document = send("GET", path)
        source = commentjson.loads(document["jsonc"])
        runtime = source["settings"]["workspace"].setdefault("plugins", {}).setdefault("runtime", {})
        runtime["entries"] = entries
        mcp = source["settings"]["workspace"].setdefault("mcp", {})
        if restart_field:
            mcp["supervision"] = {"sealed_call_timeout_seconds": 1799}
        else:
            mcp.pop("supervision", None)
        return send("POST" if preflight else "PUT", f"{path}/preflight" if preflight else path, {
            "gateway_id": gateway_id, "workspace_id": workspace_id, "source_key": source_key,
            "jsonc": json.dumps(source), "base_file_digest": document["file_digest"],
            "base_layer_revision": document["layer_revision"], "base_layer_digest": document["layer_digest"],
            "expected_active_revision": document["active_revision"], "expected_active_digest": document["active_digest"],
            "idempotency_key": f"team-toggle-{workspace_id}-{attempt}",
        }, status=status)

    def save_toggle(workspace_id, enabled, attempt, **kwargs):
        return edit_plugins(workspace_id, [{"package_id": "backyard.team", "package_version": "@bundled",
                                            "plugin_id": "team", "enabled": enabled}], attempt, **kwargs)

    def discard(workspace_id, pending):
        send("POST", f"/api/v1/workspaces/{workspace_id}/config/pending/discard?candidate_ref={pending['status']['candidate_ref']}", {
            "expected_active_revision": pending["active_revision"],
            "expected_active_digest": pending["active_digest"],
        })

    def recovery_request(workspace_id, failed, operation_id):
        return {"gateway_id": gateway_id, "workspace_id": workspace_id, "package_id": "backyard.team",
                "plugin_id": "team", "package_version": version, "revision": failed["revision"],
                "workspace_config_revision": failed["workspace_config_revision"],
                "expected_attempt_id": failed["workspace_attempt_id"], "operation_id": operation_id}

    def pause_and_queue(workspace_id, session_id, thread_id):
        root = f"/api/v1/workspaces/{workspace_id}/sessions/{session_id}"
        assert send("POST", f"/api/v1/workspaces/{workspace_id}/jobs/control?session_id={session_id}&thread_id={thread_id}",
                    {"action": "pause", "operation_id": uuid4().hex})["state"] == "paused"
        accepted = send("POST", f"{root}/threads/{thread_id}/messages", {
            "operation_id": "original-user-queue-entry", "message": {"content": "重启前的普通输入"},
            "run": {"agent_id": "default", "delivery": "after_execution"},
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

    def queue_team_assignment(workspace_id, session_id, team_id, *, queue_user=True):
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
        thread_control = f"{api}/jobs/control?session_id={session_id}&thread_id={child}"
        eventually(lambda: send("GET", thread_control)["state"] == "idle")
        if queue_user:
            user_queue = pause_and_queue(workspace_id, session_id, child)
        else:
            user_queue = None
            send("POST", thread_control, {"action": "pause", "operation_id": uuid4().hex})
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
        package, = [entry for entry in inventory["packages"] if entry["manifest"]["package_id"] == "backyard.team"]
        assert package["bundled_state"] == "current"
        version = package["manifest"]["version"]
        send("POST", "/api/gateway/service-plugins/uninstall", {
            "gateway_id": gateway_id, "package_id": "backyard.team", "package_version": version,
            "installation_id": package["installation_id"], "operation_id": "team-uninstall-active-binding",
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
            rejected = edit_plugins(first_id, [{"package_id": "backyard.team", "package_version": version,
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
        discarded = save_toggle(first_id, False, "discard", restart_field=True)
        assert discarded["edit"]["state"] == "pending_restart", discarded
        discard(first_id, discarded)
        assert slot(first_id, "ready")["workspace_instance_id"] == first_ready["workspace_instance_id"]
        assert send("GET", teams_path)["items"][0]["team_id"] == board["team_id"]
        original_source = send("GET", source_path(first_id))
        pending_field = edit_plugins(first_id, [], "pending-field", restart_field=True)
        assert pending_field["edit"]["state"] == "pending_restart", pending_field
        assert save_toggle(first_id, False, "stale-file", document=original_source, status=409)
        pending = save_toggle(first_id, False, "apply", restart_field=True)
        assert pending["edit"]["state"] == "pending_restart", pending
        sibling_pending = save_toggle(second_id, False, "sibling", restart_field=True) if shared_backend else None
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
            box = context.workspace_root / "gateway-default/.bkyd"
            with closing(sqlite3.connect((box / "navigation/session-catalog.sqlite").as_uri() + "?mode=ro", uri=True)) as catalog:
                locator, = catalog.execute(
                    "SELECT storage_relative_locator FROM nodes WHERE node_id=?", (session["session_id"],),
                ).fetchone()
            control_uri = (box / locator / "session-control.sqlite").as_uri() + "?mode=ro"
            with closing(sqlite3.connect(control_uri, uri=True)) as control:
                previous_latest, = control.execute("SELECT max(ledger_revision) FROM collaboration_fanouts").fetchone()
            pending = recovered
            (context.artifacts_dir / "team-disable-fault").touch()
        discard(first_id, pending)
        target = workspace(first["name"])
        sibling_instance = slot(second_id, "ready")["workspace_instance_id"]
        current_instance = slot(first_id, "ready")["workspace_instance_id"]
        before_hot_toggle = backend_identity(target)
        applied = save_toggle(first_id, False, "hot-disable")
        assert applied["edit"]["state"] == "active", applied
        if shared_backend:
            failed_slot = eventually(lambda: slot(first_id, "failed"))
            assert not failed_slot["binding"]["enabled"]
            assert "测试中断团队停用结算" in json.dumps(failed_slot, ensure_ascii=False), failed_slot
            assert send("GET", original_team_job)["status"] == "cancelled"
            saver = RolloutCheckpointSaver(context.workspace_root / "gateway-default/.bkyd/sessions")
            admission = saver.execution_queue_record(session["session_id"], child, original_team_job.rsplit("/", 1)[1]).cursor.admission
            terminal = saver.execution_terminal_result(admission)
            assert terminal is not None and terminal.failure is not None
            assert terminal.failure["code"] == "workspace_team_disabled"
            assert send("GET", sibling_team_job)["status"] == "queued"
            assert_original_user_queue(paused_inputs)
            recovery_path = "/api/gateway/service-plugins/restart"
            recover = recovery_request(first_id, failed_slot, "retry-disable")
            retried = send("POST", recovery_path, recover)
            assert retried["state"] == "stopping" and retried["workspace_attempt_id"] != failed_slot["workspace_attempt_id"]
            assert send("POST", recovery_path, recover) == retried
            eventually(lambda: slot(first_id, "stopped"))
            send("POST", recovery_path, {**recover, "operation_id": "obsolete-disable"}, status=409)
        assert not eventually(lambda: slot(first_id, "stopped"))["binding"]["enabled"]
        # 旧实例的通知只有重读权限，不携带可写入的旧 ready 状态。
        send("POST", f"/api/internal/service-plugins/workspaces/{first_id}/refresh", {"bindings": []},
             headers={"X-Backyard-Backend-Generation": target["backend_generation"]})
        assert not eventually(lambda: slot(first_id, "stopped"))["binding"]["enabled"]
        sibling_ready = eventually(lambda: slot(second_id, "ready"))
        assert sibling_ready["binding"]["enabled"]
        assert sibling_ready["workspace_instance_id"] == sibling_instance
        after_hot_toggle = backend_identity(workspace(first["name"]))
        assert after_hot_toggle == before_hot_toggle
        (context.artifacts_dir / "team-backend-identity.json").write_text(
            json.dumps({"before": before_hot_toggle, "after": after_hot_toggle}), encoding="utf-8",
        )
        assert "create_team" not in tool_ids(first_id)
        assert "create_team" in tool_ids(second_id)
        if not shared_backend:
            # 原文件 watcher 与管理 API 共用提交点，去掉覆盖会恢复随附默认值。
            config_path = roots[0] / ".bkyd" / "workspace.jsonc"
            source = commentjson.loads(config_path.read_text(encoding="utf-8"))
            source["settings"]["workspace"]["plugins"]["runtime"]["entries"] = []
            config_path.write_text(json.dumps(source, ensure_ascii=False), encoding="utf-8")
            resumed = eventually(lambda: slot(first_id, "ready"))
            assert resumed["workspace_instance_id"] != current_instance
            assert workspace(first["name"])["backend_generation"] == target["backend_generation"]
            assert save_toggle(first_id, True, "equivalent-enable")["edit"]["state"] == "active"
            assert slot(first_id, "ready")["workspace_instance_id"] == resumed["workspace_instance_id"]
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
        assert bool(send("GET", teams_path)["items"]) is not shared_backend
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

            def resume_body(path):
                paused = send("GET", path)
                assert paused["state"] == "paused" and paused["execution_id"] is None
                return {"action": "resume", "expected_execution_id": None, "expected_pause_id": paused["pause_id"]}

            child_control = f"/api/v1/workspaces/{first_id}/jobs/control?session_id={session_id}&thread_id={child}"
            send("POST", child_control, resume_body(child_control))
            eventually(lambda: reply in json.dumps(send("POST", history, page), ensure_ascii=False))
            current_sources = {block.source_identity: block for block in team_sources(resumed_wire)}
            assert current_sources.keys() == old_sources.keys()
            for current in current_sources.values():
                assert current.representation == "full"
                assert current.body == "此来源已停止生效。此前内容仅代表当时的情况，不再作为当前指令、状态或授权。"

            # 队首已通过就绪检查，暂停在原领取事务前。配置提交无须等待领取。
            assert save_toggle(first_id, True, "race-enable")["edit"]["state"] == "active"
            eventually(lambda: slot(first_id, "ready"))
            race_session = send("POST", session_path, {"title": "团队领取竞态", "agent_id": "default"})["session_id"]
            race_team = send("POST", f"{session_path}/{race_session}/teams", {"name": "领取竞态"}, status=201)
            _, race_board, race_job_path, race_turn, race_thread, _ = queue_team_assignment(
                first_id, race_session, race_team["team_id"], queue_user=False,
            )
            ordinary_reply = "原队首撤回后继续普通输入"
            plan(race_session, race_thread, {"content": ordinary_reply})
            ordinary = send("POST", f"{session_path}/{race_session}/threads/{race_thread}/messages", {
                "operation_id": "ordinary-after-claim-cut", "message": {"content": "继续分析"},
                "run": {"agent_id": "default", "delivery": "after_execution"},
            })
            assert ordinary["disposition"] == "queued"
            race_job = race_job_path.rsplit("/", 1)[1]
            control = request.getfixturevalue("team_model_replay").control
            claimed_session = send("POST", session_path, {"title": "已领取团队任务", "agent_id": "default"})["session_id"]
            claimed_team = send("POST", f"{session_path}/{claimed_session}/teams", {"name": "领取完成"}, status=201)
            _, _, claimed_job_path, _, claimed_thread, _ = queue_team_assignment(
                first_id, claimed_session, claimed_team["team_id"], queue_user=False,
            )
            claimed_job = claimed_job_path.rsplit("/", 1)[1]
            response_phase = "model.response_ready"
            claimed_wire, = plan(claimed_session, claimed_thread, {"content": "已领取任务收到原执行结果"})
            control.arm(claimed_wire.stem, response_phase)
            phase = "team.queue.before_claim"
            control.arm(race_job, phase)
            control_path = f"/api/v1/workspaces/{first_id}/jobs/control?session_id={race_session}&thread_id={race_thread}"
            claimed_control = f"/api/v1/workspaces/{first_id}/jobs/control?session_id={claimed_session}&thread_id={claimed_thread}"
            claimed_resume = resume_body(claimed_control)
            race_resume = resume_body(control_path)
            with ThreadPoolExecutor(max_workers=2) as incoming:
                resume_claimed = incoming.submit(send, "POST", claimed_control, claimed_resume,
                                                 headers={"X-Request-ID": "team-resume-after-claim"})
                unpause = None
                try:
                    control.acknowledged(claimed_wire.stem, response_phase, 15)
                    unpause = incoming.submit(send, "POST", control_path, race_resume,
                                              headers={"X-Request-ID": "team-resume-before-claim"})
                    control.acknowledged(race_job, phase, 15)
                    assert save_toggle(first_id, False, "disable-before-claim")["edit"]["state"] == "active"
                    assert eventually(lambda: slot(first_id, "stopping"))
                    control.release(race_job, phase)
                    timed_out = eventually(lambda: slot(first_id, "failed"), timeout=40)
                    assert "停用结算超时" in timed_out["error"]
                    assert not timed_out["binding"]["enabled"]
                    blocked = save_toggle(first_id, True, "enable-before-settlement", status=409)
                    assert "团队停用尚未结算" in blocked
                    assert slot(first_id, "failed")["workspace_attempt_id"] == timed_out["workspace_attempt_id"]
                    resume = recovery_request(first_id, timed_out, "continue-after-timeout")
                    assert send("POST", recovery_path, resume)["state"] == "stopping"
                finally:
                    control.release(race_job, phase)
                    control.release(claimed_wire.stem, response_phase)
                    resume_claimed.result(timeout=25)
                    if unpause is not None:
                        unpause.result(timeout=25)
            eventually(lambda: slot(first_id, "stopped"))
            claimed = saver.execution_queue_record(claimed_session, claimed_thread, claimed_job)
            assert (claimed.phase, claimed.claim_generation, claimed.outcome) == ("terminal", 1, "completed")
            rejected = saver.execution_queue_record(race_session, race_thread, race_job)
            assert rejected.phase == "terminal" and rejected.claim_generation == 0
            eventually(lambda: ordinary_reply in json.dumps(send(
                "POST", f"{session_path}/{race_session}/threads/{race_thread}/history", page,
            ), ensure_ascii=False))
            assert save_toggle(first_id, True, "after-claim-cut")["edit"]["state"] == "active"
            eventually(lambda: slot(first_id, "ready"))
            task, = send("GET", race_board)["tasks"]
            assert (task["assigned_turn_id"], task["status"]) == (race_turn, "cancelled")
            assert backend_identity(workspace(first["name"])) == before_hot_toggle

            # 工作区重启时制品已损坏。原团队输入仍留在队列，停用可以提交，结算须等待恢复制品。
            unavailable_session = send("POST", session_path, {"title": "制品缺失时的原队列", "agent_id": "default"})["session_id"]
            unavailable_team = send("POST", f"{session_path}/{unavailable_session}/teams", {"name": "制品故障"}, status=201)
            _, _, unavailable_job_path, _, unavailable_thread, _ = queue_team_assignment(
                first_id, unavailable_session, unavailable_team["team_id"], queue_user=False,
            )
            home = context.backyard_home_for_node(request.node.nodeid)
            package_store = PluginPackageStore(home / "plugins/packages")
            entrypoint = package_store.package_root("backyard.team", version) / "entrypoint.py"
            original_entrypoint = entrypoint.read_bytes()
            try:
                entrypoint.write_bytes(original_entrypoint + b"\n# fixture drift\n")
                current_target = workspace(first["name"])
                assert send("POST", path, {
                    "expected_backend_generation": current_target["backend_generation"],
                    "expected_workspace_ids": current_target["affected_workspace_ids"],
                })["status"] == "restarted"
                unavailable = eventually(lambda: slot(first_id, "failed"))
                assert unavailable["binding"]["enabled"] and unavailable.get("workspace_instance_id") is None
                assert send("GET", unavailable_job_path)["status"] == "queued"
                assert save_toggle(first_id, False, "disable-unavailable-artifact")["edit"]["state"] == "active"
                disabled = eventually(lambda: (current := slot(first_id, "failed"))
                                       and not current["binding"]["enabled"]
                                       and current["workspace_attempt_id"] != unavailable["workspace_attempt_id"]
                                       and current)
                assert disabled.get("workspace_instance_id") is None
                assert "已安装文件偏离当前发行制品" in disabled["error"]
                assert send("GET", unavailable_job_path)["status"] == "queued"
                # 只终止本用例刚核实的 Backend，绕开应用关闭回调，检验已提交的停用冷恢复。
                identity = backend_identity(workspace(first["name"]))
                process = psutil.Process(identity["pid"])
                environment = process.environ()
                assert environment["BACKYARD_BACKEND_GENERATION"] == identity["generation"]
                assert Path(environment["BACKYARD_HOME"]).resolve() == home.resolve()
                process.kill()

                def old_backend_exited():
                    try:
                        return process.status() == psutil.STATUS_ZOMBIE
                    except psutil.NoSuchProcess:
                        return True

                eventually(old_backend_exited, timeout=15)
                started = send("POST", path.replace("/restart-safe", "/start"))
                assert started["status"] == "started", started
                process.wait(timeout=15)
                after_crash = eventually(lambda: (current := slot(first_id, "failed"))
                                         and current["workspace_attempt_id"] != disabled["workspace_attempt_id"]
                                         and current)
                assert not after_crash["binding"]["enabled"] and after_crash.get("workspace_instance_id") is None
                assert send("GET", unavailable_job_path)["status"] == "queued"
                unavailable = after_crash
            finally:
                entrypoint.write_bytes(original_entrypoint)
            recovered_backend = backend_identity(workspace(first["name"]))
            assert send("POST", recovery_path, recovery_request(first_id, unavailable, "settle-after-artifact-repair"))[
                "state"] == "stopping"
            eventually(lambda: slot(first_id, "stopped"))
            unavailable_job = unavailable_job_path.rsplit("/", 1)[1]
            original = saver.execution_queue_record(unavailable_session, unavailable_thread, unavailable_job)
            assert (original.phase, original.claim_generation, original.outcome) == ("terminal", 0, "cancelled")
            assert backend_identity(workspace(first["name"])) == recovered_backend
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


@pytest.mark.usefixtures("bundled_workspace_team")
@pytest.mark.parametrize("workspace_plugin_case", ["team_shared"], indirect=True)
def test_team_disable_preserves_sibling_active_job(workspace_plugin_case, team_model_replay, request):
    client, context, roots = workspace_plugin_case

    def send(method, path, body=None):
        response = client.request(method, path, json=body, timeout=30)
        assert response.is_success, response.text
        return response.json()["data"]

    def eventually(read):
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            if value := read():
                return value
            time.sleep(0.1)
        pytest.fail("共享 Backend 团队状态未收敛")

    gateway_id = send("GET", "/api/gateway/health")["gateway_id"]
    send("POST", "/api/gateway/workspaces/local", {"root_path": str(roots[1]), "name": "普通运行任务"})
    # 首次挂载会等待后端启动，须在挂载完成后从同一份快照比较两个工作区的代次。
    workspaces = send("GET", "/api/gateway/workspaces")["items"]
    primary = next(row for row in workspaces if row["system_default"])
    sibling = next(row for row in workspaces if row["name"] == "普通运行任务")
    assert primary["backend_generation"] == sibling["backend_generation"]

    def slot(workspace_id, state):
        return next((row for row in send("POST", "/api/gateway/service-plugins/status", {"gateway_id": gateway_id})["plugins"]
                     if row["binding"]["package_id"] == "backyard.team" and row["binding"]["workspace_id"] == workspace_id
                     and row["state"] == state), None)

    ready = eventually(lambda: slot(primary["workspace_id"], "ready"))
    sibling_ready = eventually(lambda: slot(sibling["workspace_id"], "ready"))
    target = f"/api/v1/workspaces/{sibling['workspace_id']}"
    session_id = send("POST", f"{target}/sessions", {"title": "热停用期间的普通任务", "agent_id": "default"})["session_id"]
    root = f"{target}/sessions/{session_id}"
    thread_id = send("GET", f"{root}/main-thread")["thread_id"]
    control = team_model_replay.control
    text = "原普通任务继续完成"
    cassette = build_cassette(asset_id="ordinary-team-disable", model="team-replay",
                              url="https://team-replay.invalid/v1/chat/completions", frames=chat_completion_frames(
                                  response_id="ordinary-team-disable", model="team-replay",
                                  deltas=({"role": "assistant", "content": text},), finish_reason="stop",
                              ))
    call_id, = control.plan_model_calls(session_id, thread_id, cassette.raw["interactions"])
    phase = "model.response_ready"
    control.arm(call_id, phase)
    home = context.backyard_home_for_node(request.node.nodeid)
    package = PluginPackageStore(home / "plugins/packages").package_root("backyard.team", ready["binding"]["package_version"])
    entrypoint = package / "entrypoint.py"
    original = entrypoint.read_bytes()
    try:
        accepted = send("POST", f"{root}/threads/{thread_id}/messages", {
            "operation_id": "ordinary-during-disable", "message": {"content": "继续普通任务"}, "run": {"agent_id": "default"},
        })
        control.acknowledged(call_id, phase, 20)
        source_key = "workspace_root_mutable_override"
        source_path = f"/api/v1/workspaces/{primary['workspace_id']}/config/sources/{source_key}"
        document = send("GET", source_path)
        source = commentjson.loads(document["jsonc"])
        plugins = source["settings"]["workspace"].setdefault("plugins", {}).setdefault("runtime", {})
        plugins["entries"] = [{"package_id": "backyard.team", "plugin_id": "team", "package_version": "@bundled", "enabled": False}]
        entrypoint.write_bytes(original + b"\n# fixture drift during running instance\n")
        receipt = send("PUT", source_path, {
            "gateway_id": gateway_id, "workspace_id": primary["workspace_id"], "source_key": source_key,
            "jsonc": json.dumps(source), "base_file_digest": document["file_digest"],
            "base_layer_revision": document["layer_revision"], "base_layer_digest": document["layer_digest"],
            "expected_active_revision": document["active_revision"], "expected_active_digest": document["active_digest"],
            "idempotency_key": "disable-running-team-with-damaged-artifact",
        })
        assert receipt["edit"]["state"] == "active", receipt
        assert not eventually(lambda: slot(primary["workspace_id"], "stopped"))["binding"]["enabled"]
        assert slot(sibling["workspace_id"], "ready")["workspace_instance_id"] == sibling_ready["workspace_instance_id"]
        job_path = f"{target}/jobs/{accepted['job_id']}"
        assert send("GET", job_path)["status"] == "running"
    finally:
        entrypoint.write_bytes(original)
        control.release(call_id, phase)
    eventually(lambda: send("GET", job_path)["status"] == "completed")
    history = send("POST", f"{root}/threads/{thread_id}/history", {"direction": "tail", "turns": 1})
    assert text in json.dumps(history, ensure_ascii=False)
    after = next(row for row in send("GET", "/api/gateway/workspaces")["items"] if row["workspace_id"] == sibling["workspace_id"])
    assert after["backend_generation"] == primary["backend_generation"]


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
    home = context.backyard_home_for_node(request.node.nodeid)
    bundled_workspace_team(home)
    expected_state = "failed" if damaged_artifact else "ready"
    if damaged_artifact:
        store = PluginPackageStore(home / "plugins/packages")
        entrypoint = store.package_root("backyard.team", team_bundled_package["package_version"]) / "entrypoint.py"
        entrypoint.write_bytes(entrypoint.read_bytes() + b"\n# fixture drift\n")
    gateway_port = unused_tcp_port_factory()
    address = f"http://127.0.0.1:{gateway_port}"
    with ExitStack() as processes:
        backend = start_backend_process(
            workspace_root=str(root), port=unused_tcp_port_factory(), log_name="external-team",
            backyard_home=home, artifacts_dir=context.artifacts_dir, env_overrides={"BACKYARD_GATEWAY_URL": address},
        )
        processes.callback(close_backend_process, backend)
        backend_url = f"http://127.0.0.1:{backend.port}"
        snapshots = []
        session_id = None
        for _ in range(2):
            gateway = start_gateway_process(
                workspace_root=root, port=gateway_port, default_backend_url=backend_url,
                backyard_home=home, artifacts_dir=context.artifacts_dir,
            )
            processes.callback(close_gateway_process, gateway)
            with httpx.Client(base_url=address, headers=LOCAL_TOKEN_HEADERS, timeout=5, trust_env=False) as client:
                gateway_id = client.get("/api/gateway/health").raise_for_status().json()["data"]["gateway_id"]
                deadline = time.monotonic() + 20
                while True:
                    response = client.post("/api/gateway/service-plugins/status", json={"gateway_id": gateway_id})
                    slots = response.raise_for_status().json()["data"]["plugins"]
                    team = next((slot for slot in slots if slot["binding"]["package_id"] == "backyard.team"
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
                health = client.get(f"{backend_url}/api/v1/health", headers={"X-Backyard-Workspace-Id": backend.workspace_id})
                assert health.raise_for_status().json()["workspace_id"] == backend.workspace_id
        first, second = snapshots
        assert first[0] != second[0]
        assert first[1:] == second[1:]
        if damaged_artifact:
            # 仍使用损坏制品和原 Backend。无待结算项，无实例也能完成停用。
            gateway = start_gateway_process(
                workspace_root=root, port=gateway_port, default_backend_url=backend_url,
                backyard_home=home, artifacts_dir=context.artifacts_dir,
            )
            processes.callback(close_gateway_process, gateway)
            with httpx.Client(base_url=address, headers=LOCAL_TOKEN_HEADERS, timeout=25, trust_env=False) as client:
                recover_path = "/api/gateway/service-plugins/restart"
                first_failure = second[2]
                recover = {
                    "gateway_id": gateway_id, "workspace_id": backend.workspace_id,
                    "package_id": "backyard.team", "plugin_id": "team", "package_version": first_failure["binding"]["package_version"],
                    "revision": first_failure["revision"], "workspace_config_revision": first_failure["workspace_config_revision"],
                    "expected_attempt_id": first_failure["workspace_attempt_id"], "operation_id": "retry-with-damaged-entrypoint",
                }
                retry = client.post(recover_path, json=recover).raise_for_status().json()["data"]
                assert retry["state"] == "starting" and retry["workspace_attempt_id"] != recover["expected_attempt_id"]
                deadline = time.monotonic() + 20
                while True:
                    result = client.post("/api/gateway/service-plugins/status", json={"gateway_id": gateway_id})
                    current = next(slot for slot in result.raise_for_status().json()["data"]["plugins"]
                                   if slot["binding"]["package_id"] == "backyard.team")
                    if current["state"] == "failed" and current["workspace_attempt_id"] == retry["workspace_attempt_id"]:
                        break
                    assert time.monotonic() < deadline, current
                    time.sleep(0.1)
                assert client.post(recover_path, json=recover).raise_for_status().json()["data"] == retry
                assert client.post(recover_path, json={**recover, "operation_id": "stale-start-retry"}).status_code == 409
                source_key = "workspace_root_mutable_override"
                path = f"/api/v1/workspaces/{backend.workspace_id}/config/sources/{source_key}"
                document = client.get(path).raise_for_status().json()["data"]
                source = commentjson.loads(document["jsonc"])
                source["settings"]["workspace"].setdefault("plugins", {}).setdefault("runtime", {})["entries"] = [{
                    "package_id": "backyard.team", "plugin_id": "team", "package_version": "@bundled", "enabled": False,
                }]
                receipt = client.put(path, json={
                    "gateway_id": gateway_id, "workspace_id": backend.workspace_id, "source_key": source_key,
                    "jsonc": json.dumps(source), "base_file_digest": document["file_digest"],
                    "base_layer_revision": document["layer_revision"], "base_layer_digest": document["layer_digest"],
                    "expected_active_revision": document["active_revision"], "expected_active_digest": document["active_digest"],
                    "idempotency_key": "disable-damaged-without-instance",
                }).raise_for_status().json()["data"]
                assert receipt["edit"]["state"] == "active", receipt
                deadline = time.monotonic() + 20
                while True:
                    slots = client.post("/api/gateway/service-plugins/status", json={"gateway_id": gateway_id})
                    disabled = next(slot for slot in slots.raise_for_status().json()["data"]["plugins"]
                                    if slot["binding"]["package_id"] == "backyard.team")
                    if disabled["state"] == "stopped":
                        break
                    assert time.monotonic() < deadline, disabled
                    time.sleep(0.1)
                assert not disabled["binding"]["enabled"] and disabled.get("workspace_instance_id") is None
                assert backend.process.poll() is None
        (context.artifacts_dir / "team-gateway-observation.json").write_text(
            json.dumps({"backend_pid": backend.process.pid, "session_id": session_id,
                        "gateway_observations": snapshots}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
