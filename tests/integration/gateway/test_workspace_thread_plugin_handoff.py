"""真实 Thread 执行经 Workspace 活动交接唤醒独立插件。"""

from __future__ import annotations

import hashlib
import json
import time

import commentjson
import pytest

from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.harness.python.run_context import TestRunContext
from tests.support.model_stream.config import model_stream_replay
from tests.support.plugin_package import install_plugin
from tests.support.workspace_plugin_probe import _package
from tests.support.workspace_plugin_probe import (
    workspace_plugin_case as workspace_plugin_case,  # noqa: PLC0414
)


@pytest.fixture
def team_model_replay(request: pytest.FixtureRequest):
    context = TestRunContext.from_test_file(request.path).prepare()
    with model_stream_replay(context.artifacts_dir, runtime_root=context.runtime_root_for_node(request.node.nodeid),
                             business_assertion="workspace-plugin-thread-activity") as replay:
        yield replay


@pytest.mark.parametrize("workspace_plugin_case", ["team_shared"], indirect=True)
def test_thread_execution_wakes_workspace_plugin_through_authenticated_handoff(
    workspace_plugin_case, request: pytest.FixtureRequest,
) -> None:
    client, context, _roots = workspace_plugin_case
    evidence: list[dict[str, object]] = []

    def send(method: str, path: str, body: dict[str, object] | None = None) -> dict[str, object]:
        response = client.request(method, path, json=body, timeout=90)
        evidence.append({"method": method, "path": path, "status": response.status_code,
                         "request_id": response.headers.get("X-Request-ID"), "bytes": len(response.content)})
        response.raise_for_status()
        return response.json()["data"]

    def eventually(read, *, timeout: float = 40):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = read()
            if value is not None:
                return value
            time.sleep(0.05)
        pytest.fail("真实 Thread 活动未通过 Gateway 交接唤醒插件")

    gateway_id = send("GET", "/api/gateway/health")["gateway_id"]
    workspace = next(row for row in send("GET", "/api/gateway/workspaces")["items"] if row["system_default"])
    workspace_id = workspace["workspace_id"]

    def workspace_ready():
        response = client.get(f"/api/v1/workspaces/{workspace_id}/workspace", timeout=90)
        evidence.append({"method": "GET", "path": f"/api/v1/workspaces/{workspace_id}/workspace",
                         "status": response.status_code, "request_id": response.headers.get("X-Request-ID"),
                         "bytes": len(response.content)})
        if response.status_code == 503:
            return None
        response.raise_for_status()
        return response.json().get("data")

    eventually(workspace_ready, timeout=90)
    archive = _package(context.artifacts_dir / "thread-activity-plugin.zip", package_id="thread.activity")
    install_plugin(lambda path, body: client.post(path, json=body), gateway_id=gateway_id,
                   path=str(archive), expected_digest=hashlib.sha256(archive.read_bytes()).hexdigest())

    source_path = f"/api/v1/workspaces/{workspace_id}/config/sources/workspace_root_mutable_override"
    document = send("GET", source_path)
    source = commentjson.loads(document["jsonc"])
    source["settings"]["workspace"].setdefault("plugins", {})["runtime"] = {"entries": [{
        "package_id": "thread.activity", "plugin_id": "probe", "package_version": "1.0.0", "enabled": True,
    }]}
    saved = send("PUT", source_path, {
        "gateway_id": gateway_id, "workspace_id": workspace_id,
        "source_key": "workspace_root_mutable_override", "jsonc": json.dumps(source),
        "base_file_digest": document["file_digest"], "base_layer_revision": document["layer_revision"],
        "base_layer_digest": document["layer_digest"], "expected_active_revision": document["active_revision"],
        "expected_active_digest": document["active_digest"], "idempotency_key": "thread-activity-enable-plugin",
    })
    assert saved["edit"]["state"] == "active"

    def plugin_status():
        data = send("POST", "/api/gateway/service-plugins/status", {"gateway_id": gateway_id})
        return next((row for row in data["plugins"] if row["binding"].get("workspace_id") == workspace_id
                     and row["binding"]["package_id"] == "thread.activity"), None)

    def sleeping_status():
        row = plugin_status()
        return row if row and row["state"] == "sleeping" else None

    sleeping = eventually(sleeping_status)
    assert sleeping["instance"] is None

    sessions = [send("POST", f"/api/v1/workspaces/{workspace_id}/sessions",
                     {"title": f"Thread 活动插件验收 {index}", "agent_id": "default"})["session_id"]
                for index in (1, 2)]
    threads = [(session_id, f"/api/v1/workspaces/{workspace_id}/sessions/{session_id}",
                send("GET", f"/api/v1/workspaces/{workspace_id}/sessions/{session_id}/main-thread")["thread_id"])
               for session_id in sessions]
    replay = request.getfixturevalue("team_model_replay")
    planned = []
    accepted = []
    for index, (session_id, root, thread_id) in enumerate(threads, start=1):
        cassette = build_cassette(
            asset_id=f"thread-activity-wakeup-{index}", model="team-replay",
            url="https://team-replay.invalid/v1/chat/completions",
            frames=chat_completion_frames(response_id=f"thread-activity-wakeup-{index}", model="team-replay",
                                          deltas=({"role": "assistant", "content": "Thread 执行完成。"},),
                                          finish_reason="stop"),
        )
        call_id, = replay.control.plan_model_calls(session_id, thread_id, cassette.raw["interactions"])
        replay.control.arm(call_id, "model.response_ready")
        planned.append((call_id, session_id, thread_id, root))
        accepted.append(send("POST", f"{root}/threads/{thread_id}/messages", {
            "operation_id": f"thread-activity-start-{index}", "message": {"content": "开始执行并唤醒插件"},
            "run": {"agent_id": "default"},
        }))
    for call_id, _, _, _ in planned:
        replay.control.acknowledged(call_id, "model.response_ready", 30)

    try:
        def active_status():
            row = plugin_status()
            return row if row and row["state"] == "ready" else None

        active = eventually(active_status)
        assert active["instance"] is not None
        instance_id = active["instance"]["instance_id"]
        assert active["instance"]["process_id"] > 0
        assert len([row for row in send("POST", "/api/gateway/service-plugins/status", {"gateway_id": gateway_id})["plugins"]
                    if row["binding"].get("workspace_id") == workspace_id
                    and row["binding"]["package_id"] == "thread.activity" and row["state"] == "ready"]) == 1
        for call_id, _, _, _ in planned:
            replay.control.release(call_id, "model.response_ready")
        for job in accepted:
            job_path = f"/api/v1/workspaces/{workspace_id}/jobs/{job['job_id']}"
            eventually(lambda path=job_path: True if send("GET", path)["status"] == "completed" else None)
        assert active["instance"]["instance_id"] == instance_id
        assert any(item["path"].endswith("/service-plugins/status") for item in evidence)
    finally:
        for call_id, _, _, _ in planned:
            replay.control.release(call_id, "model.response_ready")
        (context.artifacts_dir / "thread-plugin-activity.json").write_text(
            json.dumps({"workspace_id": workspace_id,
                        "threads": [{"session_id": session_id, "thread_id": thread_id, "job_id": job["job_id"]}
                                    for (_, session_id, thread_id, _), job in zip(planned, accepted, strict=True)],
                        "requests": evidence}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
