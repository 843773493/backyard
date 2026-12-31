"""真实三端 Gateway/SSH fork；模型使用按产品 owner 精确匹配的共享回放。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import sqlite3
from collections.abc import AsyncIterator
from contextlib import closing
from pathlib import Path

import commentjson
import httpx
import pytest
from pydantic import ValidationError

from app.core.path_utils import get_session_path_resolver
from app.core.resource_uri import (
    parse_resource_uri,
    parse_session_thread_uri,
    resource_display_uri,
    thread_resource_uri,
)
from app.core.text_diff import apply_source_unified_diff
from app.domain.session_catalog import ForkCapturedPoint
from app.protocol.federation import FEDERATION_CAPABILITY_DENIED
from app.schemas.internal_v2.session import SessionForkRequest
from app.schemas.internal_v2.session_fork_transfer import FORK_TRANSFER_CHUNK_BYTES
from app.services.infrastructure.attachment_blob_catalog.locator import (
    resolve_attachment_directory,
    resolve_captured_directory,
)
from app.services.infrastructure.attachment_blob_catalog.store import (
    AttachmentBlobStore,
)
from app.services.infrastructure.persistent_tasks.store import PersistentTaskStore
from app.services.infrastructure.resource_platform.virtual_resources.session_context import (
    workspace_session_inventory_uri,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.harness.python.run_context import TestRunContext
from tests.integration.backend.sessions.fork.test_compacted_prefix import (
    _agents_blocks,
    _catalog_history,
    _write_catalog,
)
from tests.integration.backend.sessions.fork.test_prefix_integrity import (
    _committed_tool_snapshot,
    _wire_tool_exchange,
)
from tests.integration.backend.sessions.fork.test_prefix_restart import (
    _retired_tool_cuts,
)
from tests.support.api_helpers import create_session, with_message_run_operation_id
from tests.support.communication.cases import (
    _completed,
)
from tests.support.communication.federation import (
    CommunicationNode,
    open_communication_triad,
)
from tests.support.communication.workspace import prepare_communication_workspace
from tests.support.developer_tools import enable_developer_tools_plugins
from tests.support.e2e_control.harness import E2ETestControlHarness
from tests.support.fork_deadline import ForkDeadlineRegistry, ForkOperationDeadline
from tests.support.goal_control import goal_control_payload
from tests.support.model_stream.config import ModelStreamReplay, model_stream_replay
from tests.support.processes.gateway import close_gateway_process
from tests.support.rollout.request_snapshots import read_retained_request_snapshots
from tests.support.sealed_request_audit import (
    assert_frozen_requests,
    expected_replay_profile,
)
from tests.support.session_navigation.http_operations import submit_navigation_operation


@pytest.fixture
async def transfer_triad(request: pytest.FixtureRequest) -> AsyncIterator[
    tuple[dict[str, CommunicationNode], ModelStreamReplay, Path, E2ETestControlHarness, ForkDeadlineRegistry]
]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    run_partition = context.runtime_root_for_node(request.node.nodeid).parent.name
    artifacts = context.artifacts_dir / run_partition / request.node.name
    artifacts.mkdir(parents=True, exist_ok=True)
    options = getattr(request, "param", {})
    interrupted_key = options.get("interrupt_chunk")
    same_backend_routes = bool(options.get("same_backend_routes"))
    browser_plugin_nodes = options.get("browser_plugin_nodes", ())

    def prepare_home(home: Path) -> None:
        home.mkdir(parents=True, exist_ok=True)
        (home / "AGENTS.md").write_text(f"个人规则-{home.parent.name}", encoding="utf-8")

    def prepare_workspace(node_context: TestRunContext, model_port: int, gateway_port: int) -> Path:
        workspace = prepare_communication_workspace(node_context, model_port, gateway_port)
        if options.get("user_instructions"):
            _write_catalog(workspace, workspace.parent.name)
            (workspace / "AGENTS.md").write_text(f"项目规则-{workspace.parent.name}", encoding="utf-8")
        if options.get("distinct_fork_agents"):
            config_path = workspace / ".bkyd/workspace.jsonc"
            config = commentjson.loads(config_path.read_text(encoding="utf-8"))
            settings = config["settings"]["workspace"]
            if workspace.parent.name == "b":
                settings["agents"]["source_only"] = {
                    **settings["agents"]["default"], "name": "仅来源工作区的 Agent",
                }
                settings["llm"]["model_plans"]["source_idle"] = settings["llm"]["model_plans"]["default"]
                settings["agents"]["source_only"]["derived_tasks"] = {"context_compaction": {"idle": {
                    "enabled": True, "model_plan_id": "source_idle", "quiet_after": "00:12:00", "trigger": "next_activity",
                }}}
            elif workspace.parent.name == "c":
                settings["llm"]["model_plans"]["target_plan"] = settings["llm"]["model_plans"]["default"]
                settings["agents"]["default"]["model_plan_id"] = "target_plan"
                settings["agents"]["default"]["derived_tasks"] = {"context_compaction": {"idle": {
                    "enabled": True, "model_plan_id": "target_plan", "quiet_after": "00:02:00", "trigger": "at_deadline",
                }}}
            config_path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        return workspace

    fork_deadlines = ForkDeadlineRegistry(artifacts)
    try:
        with model_stream_replay(
            context.artifacts_dir, runtime_root=context.runtime_root_for_node(request.node.nodeid),
            business_assertion="cross-gateway-fork-transfer",
        ) as model:
            control = model.control
            async with open_communication_triad(
                context, prepare_workspace, backend_environment={
                    **model.environment, **({"BACKYARD_TEST_INTERRUPT_FORK_KEY": interrupted_key} if interrupted_key else {}),
                },
                install_workspace_bundled=prepare_home if options.get("user_instructions") else None,
                backend_asgi_app=("tests.support.e2e_control.fork_transfer_backend_app:app" if interrupted_key
                                  else "tests.support.e2e_control.backend_app:app"),
                # 共享 Backend 时真实 owner 是 A，辅助服务必须跟随该 owner 启动。
                browser_plugin_nodes=browser_plugin_nodes,
                prepared_developer_tools_package=request.getfixturevalue("prepared_developer_tools_package")
                if browser_plugin_nodes else None,
                on_sshd_started=fork_deadlines.watchdog.register_c3_sshd,
                same_backend_routes=same_backend_routes,
            ) as nodes:
                try:
                    yield nodes, model, artifacts, control, fork_deadlines
                finally:
                    (artifacts / "provider-wire.json").write_text(json.dumps({"provider_call_count": _provider_call_count(model), "recordings": _provider_requests(model)}, ensure_ascii=False, indent=2) + "\n")
    finally:
        fork_deadlines.close()


def _provider_call_count(model: ModelStreamReplay) -> int:
    # 在 transport 前创建的真实 ModelCall 也计入，未匹配回放不能伪装成零请求。
    with model.control._condition:
        return sum(count for namespace, count in model.control._counters.items() if namespace.startswith("model_call/"))


def _provider_requests(model: ModelStreamReplay) -> list[dict[str, object]]:
    events = model.control._dispatch({"action": "events"})
    records = []
    for event in events:
        if event["phase"] != "model.response_ready":
            continue
        call_id = event["operation_id"]
        record = json.loads((model.artifacts / f"{call_id}.json").read_text(encoding="utf-8"))
        assert record["identity"]["model_call_id"] == call_id
        records.append(record["request"])
    return records


async def _plan_replies(
    node: CommunicationNode, model: ModelStreamReplay, session_id: str,
    responses: list[dict[str, object]], *, thread_id: str | None = None,
) -> list[str]:
    if thread_id is None:
        main = await node.client.get(f"/api/v1/sessions/{session_id}/main-thread")
        assert main.status_code == 200, main.text
        thread_id = main.json()["data"]["thread_id"]
    config = commentjson.loads((node.workspace / ".bkyd/workspace.jsonc").read_text())
    endpoint = config["profiles"]["provider.primary"]["settings"]["model_options"]["endpoint"]
    interactions = [build_cassette(
        asset_id="fork-transfer", model="e2e-stub-model",
        url=endpoint + "/chat/completions",
        frames=chat_completion_frames(
            response_id="chatcmpl-fork-transfer", model="e2e-stub-model",
            deltas=({"role": "assistant", **response},),
            finish_reason="tool_calls" if "tool_calls" in response else "stop",
            usage={"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12},
        ),
    ).raw["interactions"][0] for response in responses]
    return model.control.plan_model_calls(session_id, thread_id, interactions)


async def _send(
    node: CommunicationNode, session_id: str, content: str, *, model: ModelStreamReplay,
    reply: str, thread_id: str | None = None,
    attachments: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    address = f"/api/v1/sessions/{session_id}"
    if thread_id is not None:
        address += f"/threads/{thread_id}"
    message: dict[str, object] = {"content": content}
    if attachments is not None:
        message["attachments"] = attachments
    await _plan_replies(node, model, session_id, [{"content": reply}], thread_id=thread_id)
    response = await node.client.post(
        address + "/messages",
        json=with_message_run_operation_id({"message": message, "run": {"mode": "single_agent", "agent_id": "default"}}),
    )
    assert response.status_code == 200, response.text
    if thread_id is not None:
        assert response.json()["data"]["thread_id"] == thread_id
    return await _completed(node.client, response.json()["data"]["job_id"])


def _fork_deadline(
    target: CommunicationNode, request: dict[str, object], deadlines: ForkDeadlineRegistry,
) -> ForkOperationDeadline:
    return deadlines.for_operation(
        target=f"{target.gateway_id}/{target.workspace_id}",
        operation_key=str(request["idempotency_key"]),
    )


async def _post_fork(
    target: CommunicationNode,
    source_session_id: str,
    request: dict[str, object],
    deadline: ForkOperationDeadline,
    *,
    stage: str,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    response = await deadline.wait(
        target.client.post(
            f"/api/v1/sessions/{source_session_id}/fork-context", json=request, headers=headers,
        ),
        stage,
    )
    if response.status_code == 200:
        release = response.json()["data"].get("export_release")
        if release is None or release["state"] == "confirmed":
            deadline.complete()
    elif 400 <= response.status_code < 500:
        deadline.complete()
    return response


@pytest.mark.asyncio
async def test_attachment_choice_uses_source_owner_thread_across_gateway_routes(transfer_triad):
    nodes, model, _artifacts, _control, fork_deadlines = transfer_triad
    source, remote_target = nodes["b"], nodes["c"]
    attachment = b"source owner attachment"
    source_session_id = await create_session(source.client, "附件 fork 来源")
    await _send(source, source_session_id, "建立带附件的真实来源历史", model=model, reply="来源会话已准备",
                attachments=_inline_attachment(attachment))

    point_response = await source.client.get(
        f"/api/v1/sessions/{source_session_id}/fork-source-point",
        params={"mode": "full_rollout_copy"},
    )
    assert point_response.status_code == 200, point_response.text
    point = point_response.json()["data"]
    _, _, source_thread_id = parse_session_thread_uri(point["source_uri"])
    assert source_thread_id is not None
    source_uri_owner = thread_resource_uri(
        source.workspace_id, source_session_id, source_thread_id,
        gateway_authority=source.gateway_id,
    )
    source_resource, = point["resources"]
    source_choice_uri = source_resource["resource_uri"]
    assert source_resource["availability"] == "available"
    source_session_uri = resource_display_uri(
        scope="workspace", scope_id=source.workspace_id, kind="session",
        tail_segments=(source_session_id,),
    )
    explicit_source_session_uri = resource_display_uri(
        scope="workspace", scope_id=source.workspace_id, kind="session",
        tail_segments=(source_session_id,), gateway_authority=source.gateway_id,
    )

    async def fork_attachment(
        origin, target, *, source_uri: str, target_uri: str, idempotency_key: str,
    ) -> dict[str, object]:
        request = {
            "idempotency_key": idempotency_key,
            "source_uri": source_uri,
            "source_view_id": point["source_view_id"],
            "source_view_revision": point["source_view_revision"],
            "mode": "full_rollout_copy",
            "target_container_uri": target_uri,
            "creation_kind": "new_session_main",
            "title": idempotency_key,
            "resources": [{"resource_uri": source_choice_uri, "action": "copy_snapshot"}],
        }
        deadline = _fork_deadline(target, request, fork_deadlines)
        response = await _post_fork(
            origin, source_session_id, request, deadline, stage="fork_http_response",
        )
        assert response.status_code == 200, response.text
        result = response.json()["data"]
        assert result["target_gateway_id"] == target.gateway_id
        assert result["export_release"] == ({"state": "confirmed", "error": None} if target is not source else None)
        assert result["source_uri"] == source_uri_owner
        target_thread_uri = result["thread_uri"]
        target_parsed, target_session_id, target_thread_id = parse_session_thread_uri(target_thread_uri)
        assert target_session_id == result["session"]["session_id"]
        assert target_thread_id == result["thread_id"]
        assert target_parsed.gateway_authority == target.gateway_id
        assert target_parsed.scope_id == target.workspace_id

        assert len(result["resources"]) == 1
        copied = result["resources"][0]
        assert copied["resource_uri"] == source_choice_uri
        assert copied["action"] == "copy_snapshot" and copied["availability"] == "available"
        target_attachment = await target.client.get(
            f"/api/v1/sessions/{target_session_id}/attachments/content", params={"file_id": copied["target_uri"], "variant": "original"},
        )
        assert target_attachment.status_code == 200, target_attachment.text
        assert target_attachment.content == attachment

        operation_id = "fork-" + hashlib.sha256(idempotency_key.encode()).hexdigest()
        catalog = target.workspace / ".bkyd/navigation/session-catalog.sqlite"
        with sqlite3.connect(catalog.as_uri() + "?mode=ro", uri=True) as connection:
            creation_intent, = connection.execute(
                "SELECT request_intent_json FROM session_creation_records WHERE session_id=?",
                (target_session_id,),
            ).fetchone()
            capture_request, = connection.execute(
                "SELECT request_json FROM fork_source_captures WHERE copy_operation_id=?",
                (operation_id,),
            ).fetchone()
        assert json.loads(creation_intent)["request"]["resources"] == request["resources"]
        assert json.loads(capture_request)["resources"] == [{
            "resource_uri": copied["resource_uri"], "action": "copy_snapshot",
        }]
        target_capture = _capture_record(target, operation_id)
        source_capture = _capture_record(source, operation_id)
        assert target_capture is not None and source_capture is not None
        assert target_capture["state"] == source_capture["state"] == "materialized"
        assert target_capture["snapshot_sha256"] == source_capture["snapshot_sha256"] is not None
        assert target_capture["marker_sha256"] == source_capture["marker_sha256"] is not None
        assert target_capture["request_json"] == source_capture["request_json"]
        if target is not source:
            assert target_capture["export_release_state"] == "confirmed"
            receipt = json.loads(target_capture["export_release_receipt_json"])
            assert receipt == {field: value for field, value in source_capture.items() if not field.startswith("export_release_")}
        else:
            assert target_capture["export_release_state"] is None
        for node, capture in ((source, source_capture), (target, target_capture)):
            root = node.workspace / ".bkyd/navigation" / capture["snapshot_relative_locator"]
            assert not root.exists() and not root.is_symlink()

        retry = await _post_fork(
            origin, source_session_id, request, _fork_deadline(target, request, fork_deadlines),
            stage="completed_idempotency_replay",
        )
        assert retry.status_code == 200, retry.text
        repeated = retry.json()["data"]
        assert (repeated["session"]["session_id"], repeated["thread_id"], repeated["thread_uri"]) == (
            result["session"]["session_id"], result["thread_id"], result["thread_uri"],
        )
        assert repeated["resources"] == result["resources"]
        assert repeated["export_release"] == result["export_release"]
        assert _capture_record(target, operation_id) == target_capture
        assert _capture_record(source, operation_id) == source_capture
        return result

    local_workspace_uri = workspace_session_inventory_uri(remote_target.workspace_id)
    remote_target_uri = workspace_session_inventory_uri(
        remote_target.workspace_id, gateway_authority=remote_target.gateway_id,
    )

    local_to_remote = await fork_attachment(
        source, remote_target, source_uri=source_session_uri, target_uri=remote_target_uri,
        idempotency_key="attachment-choice-local-source-remote-target",
    )
    remote_to_local = await fork_attachment(
        remote_target, remote_target, source_uri=explicit_source_session_uri, target_uri=local_workspace_uri,
        idempotency_key="attachment-choice-remote-source-local-target",
    )
    same_gateway_to_local = await fork_attachment(
        source, source, source_uri=explicit_source_session_uri,
        target_uri=workspace_session_inventory_uri(source.workspace_id),
        idempotency_key="attachment-choice-explicit-gateway-source-local-target",
    )
    assert local_to_remote["thread_uri"] != remote_to_local["thread_uri"]
    assert same_gateway_to_local["thread_uri"] != local_to_remote["thread_uri"]

    async def visible_session_ids(node) -> set[str]:
        response = await node.client.get("/api/v1/session-catalog/export")
        assert response.status_code == 200, response.text
        return {item["node_id"] for item in response.json()["data"]["items"]}

    visible_before_rejections = await visible_session_ids(source)
    for key, choice_uri in (("attachment-choice-unknown-rejected", "file_" + "0" * 32),):
        rejected_request = {
            "idempotency_key": key,
            "source_uri": explicit_source_session_uri,
            "source_view_id": point["source_view_id"],
            "source_view_revision": point["source_view_revision"],
            "mode": "full_rollout_copy",
            "target_container_uri": workspace_session_inventory_uri(source.workspace_id),
            "creation_kind": "new_session_main",
            "resources": [{"resource_uri": choice_uri, "action": "copy_snapshot"}],
        }
        rejected = await _post_fork(
            source, source_session_id, rejected_request,
            _fork_deadline(source, rejected_request, fork_deadlines), stage="rejected_resource_http_response",
        )
        assert rejected.status_code == 400, rejected.text
        assert "unknown_fork_resource" in rejected.text
    assert await visible_session_ids(source) == visible_before_rejections

    conflicting_choices = (
        (
            "attachment-choice-canonical-duplicate-copy-then-omit",
            [
                {"resource_uri": source_choice_uri, "action": "copy_snapshot"},
                {"resource_uri": source_choice_uri, "action": "omit"},
            ],
        ),
        (
            "attachment-choice-canonical-duplicate-omit-then-copy",
            [
                {"resource_uri": source_choice_uri, "action": "omit"},
                {"resource_uri": source_choice_uri, "action": "copy_snapshot"},
            ],
        ),
        (
            "attachment-choice-canonical-duplicate-copy-twice",
            [
                {"resource_uri": source_choice_uri, "action": "copy_snapshot"},
                {"resource_uri": source_choice_uri, "action": "copy_snapshot"},
            ],
        ),
    )
    for key, choices in conflicting_choices:
        rejected_request = {
            "idempotency_key": key,
            "source_uri": explicit_source_session_uri,
            "source_view_id": point["source_view_id"],
            "source_view_revision": point["source_view_revision"],
            "mode": "full_rollout_copy",
            "target_container_uri": workspace_session_inventory_uri(source.workspace_id),
            "creation_kind": "new_session_main",
            "resources": choices,
        }
        rejected = await _post_fork(
            source, source_session_id, rejected_request,
            _fork_deadline(source, rejected_request, fork_deadlines), stage="rejected_resource_http_response",
        )
        assert rejected.status_code == 400, rejected.text
        assert rejected.json()["detail"] == "duplicate_fork_resource_after_owner_normalization"
        assert await visible_session_ids(source) == visible_before_rejections


def _inline_attachment(body: bytes) -> list[dict[str, object]]:
    return [{
        "file_id": "inline-fork-transfer-body", "name": "跨端附件.txt", "content_type": "text/plain",
        "data_url": "data:text/plain;base64," + base64.b64encode(body).decode("ascii"),
    }]


def _attachment_claims(node: CommunicationNode, key: str) -> list[dict[str, object]]:
    database = node.workspace / ".bkyd/attachments/catalog.sqlite"
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            "SELECT * FROM attachment_directory_fork_claims WHERE copy_operation_id=? ORDER BY claim_id", (key,),
        ).fetchall()
    return [dict(row) for row in rows]


@pytest.mark.asyncio
@pytest.mark.parametrize("transfer_triad", [{"same_backend_routes": True}], indirect=True)
@pytest.mark.parametrize(("creation_kind", "source_reference"), [
    ("new_child_thread", "qualified"), ("new_session_main", "qualified"),
    ("new_child_thread", "local"), ("new_session_main", "local"),
])
async def test_same_backend_two_gateway_routes_fork_and_cold_replay(
    transfer_triad, creation_kind: str, source_reference: str,
):
    nodes, model, artifacts, control, fork_deadlines = transfer_triad
    target, source = nodes["a"], nodes["b"]
    assert target.backend.process is source.backend.process
    assert target.workspace == source.workspace and target.workspace_id == source.workspace_id
    assert target.gateway_id != source.gateway_id and target.gateway_home != source.gateway_home
    assert target.gateway is not None and source.gateway is not None
    assert target.gateway.process.pid != source.gateway.process.pid
    topology = {}
    for name, node in nodes.items():
        health = await node.client.get("/api/gateway/health")
        inventory = await node.client.get("/api/gateway/workspaces")
        workspace = await node.client.get("/api/v1/workspace")
        assert health.status_code == inventory.status_code == workspace.status_code == 200
        for response in (health, inventory, workspace):
            assert response.headers["X-Request-ID"] == response.json()["request_id"]
        assert health.json()["data"]["gateway_id"] == node.gateway_id
        assert workspace.json()["data"]["workspace_id"] == node.workspace_id
        assert "root_path" not in workspace.json()["data"]
        assert "root" not in workspace.json()["data"]["git"]
        topology[name] = {"health": health.json(), "inventory": inventory.json(), "workspace": workspace.json(),
                          "backend_pid": node.backend.process.pid, "gateway_pid": node.gateway.process.pid, "gateway_home": str(node.gateway_home)}
    (artifacts / "same-owner-topology.json").write_text(json.dumps(topology, ensure_ascii=False, indent=2) + "\n")
    reply_text = "同 owner 来源已准备"
    # 本地来源 URI 仍可能引用上传时带 Gateway authority 的附件。
    history_node = target if source_reference == "local" else source
    session_id = await create_session(history_node.client, "同 Backend 双 Gateway")
    body = b"same-owner-attachment" * 4096
    await _send(history_node, session_id, "同 owner 主线程附件历史", attachments=_inline_attachment(body), model=model, reply=reply_text)
    point_response = await history_node.client.get(f"/api/v1/sessions/{session_id}/fork-source-point", params={"mode": "full_rollout_copy"})
    assert point_response.status_code == 200, point_response.text
    point = point_response.json()["data"]
    _, _, main_thread_id = parse_session_thread_uri(point["source_uri"])
    request = {
        "idempotency_key": "same-backend-two-gateway-" + creation_kind,
        "source_uri": thread_resource_uri(source.workspace_id, session_id, main_thread_id,
            gateway_authority=source.gateway_id if source_reference == "qualified" else None),
        "target_container_uri": resource_display_uri(scope="workspace", scope_id=target.workspace_id, kind="session",
            tail_segments=(session_id,) if creation_kind == "new_child_thread" else (), gateway_authority=target.gateway_id),
        "creation_kind": creation_kind, "mode": "full_rollout_copy",
        "source_view_id": point["source_view_id"], "source_view_revision": point["source_view_revision"],
    }
    (artifacts / "same-owner-source-point.json").write_text(point_response.text)
    (artifacts / "same-owner-request.json").write_text(json.dumps(request, ensure_ascii=False, indent=2) + "\n")
    source_database = source.workspace / ".bkyd/attachments/catalog.sqlite"
    with sqlite3.connect(source_database.as_uri() + "?mode=ro", uri=True) as connection:
        source_directories = connection.execute("SELECT attachment_id,relative_locator,availability,protection,created_at,retention_until FROM attachment_directories ORDER BY attachment_id").fetchall()
        source_refs = connection.execute("SELECT attachment_id,session_id,thread_id,created_at FROM attachment_directory_associations ORDER BY attachment_id,session_id,thread_id").fetchall()
    key = "fork-" + hashlib.sha256(request["idempotency_key"].encode()).hexdigest()
    session_node = await target.session_node(session_id)
    child_node = session_node if creation_kind == "new_child_thread" else None
    deadline = _fork_deadline(target, request, fork_deadlines)
    control.arm(key, "copy.target.prepared")
    fork_call = asyncio.create_task(target.client.post(f"/api/v1/sessions/{session_id}/fork-context", json=request))
    reached = asyncio.create_task(asyncio.to_thread(control.acknowledged, key, "copy.target.prepared"))
    try:
        done, _ = await deadline.wait(asyncio.wait((fork_call, reached), return_when=asyncio.FIRST_COMPLETED), "same_owner_pre_capture")
        if fork_call in done:
            early = await fork_call
            pytest.fail(f"same-owner 在 preparing 故障窗口前返回: {early.status_code}: {early.text}")
        await reached
        preparing = _creation_record(target, key, child_node)
        assert preparing["state"] == "preparing" and _capture_record(target, key) is None
        assert "source_owner_instance_id" not in preparing["request_intent_json"]
        assert "source_target_creation_preimage_hash" not in preparing["request_intent_json"]
        assert json.loads(preparing["request_intent_json"])["capture_decision"] == {
            "source_storage_domain_id": source.workspace_id, "target_storage_domain_id": target.workspace_id,
            "capture_owner": "local",
        }
        assert _attachment_claims(target, key) == []
        lifecycle = {"pre_capture_kill": target.restart_backend("kill")}
        control.release(key, "copy.target.prepared")
        interrupted = await deadline.wait(fork_call, "same_owner_interrupted_http")
        assert interrupted.status_code >= 400, interrupted.text
        # 首次真实握手已随 creation 固定；重启捕获不得依赖尚未监听的 Backend 或来源 Gateway。
        close_gateway_process(source.gateway)
        assert source.gateway.process.poll() is not None
        lifecycle["pre_capture_start"] = target.restart_backend("start")
    finally:
        control.release(key, "copy.target.prepared")
        for task in (fork_call, reached):
            if not task.done():
                task.cancel()
        await asyncio.gather(fork_call, reached, return_exceptions=True)
    response = await _post_fork(target, session_id, request, deadline, stage="same_owner_fork")
    (artifacts / "same-owner-response.json").write_text(response.text)
    assert response.status_code == 200, response.text
    published = response.json()["data"]
    target_thread_id = published["thread_id"]
    target_session_id = published["session"]["session_id"]
    assert target_thread_id != main_thread_id
    assert (target_session_id == session_id) == (creation_kind == "new_child_thread")
    assert published["source_uri"] == thread_resource_uri(
        history_node.workspace_id, session_id, main_thread_id, gateway_authority=history_node.gateway_id,
    )
    assert published["export_release"] is None
    assert len(published["resources"]) == 1
    resource = published["resources"][0]
    assert resource["action"] == "reuse_reference"
    assert resource["availability"] == "available"
    capture = _capture_record(target, key)
    assert capture is not None and capture["state"] == "materialized"
    frozen = json.loads(capture["request_json"])
    assert frozen["source_uri"] == published["source_uri"]
    assert frozen["source_storage_domain_id"] == frozen["target_storage_domain_id"] == target.workspace_id
    assert "source_owner_instance_id" not in capture["request_json"]
    assert "source_target_creation_preimage_hash" not in capture["request_json"]
    assert capture["export_release_state"] is None
    claims = _attachment_claims(target, key)
    assert len(claims) == 1 and claims[0]["state"] == "committed"
    assert not (target.workspace / ".bkyd/navigation" / capture["snapshot_relative_locator"]).exists()
    creation = _creation_record(target, key, child_node)
    with sqlite3.connect(source_database.as_uri() + "?mode=ro", uri=True) as connection:
        assert connection.execute("SELECT attachment_id,relative_locator,availability,protection,created_at,retention_until FROM attachment_directories ORDER BY attachment_id").fetchall() == source_directories
        refs = connection.execute("SELECT attachment_id,session_id,thread_id,created_at FROM attachment_directory_associations ORDER BY attachment_id,session_id,thread_id").fetchall()
    assert all(row in refs for row in source_refs)
    assert len(refs) == len(source_refs) + 1
    assert (claims[0]["target_attachment_id"], target_session_id, target_thread_id) in {row[:3] for row in refs}
    if creation_kind == "new_child_thread":
        with sqlite3.connect((session_node / "session-control.sqlite").as_uri() + "?mode=ro", uri=True) as connection:
            assert connection.execute("SELECT state,target_thread_id FROM copy_attachment_settlements WHERE copy_operation_id=?", (key,)).fetchall() == [("committed", target_thread_id)]
    assert creation["state"] == "published"
    assert creation["request_intent_json"] == preparing["request_intent_json"]
    assert creation["preimage_hash"] == preparing["preimage_hash"]
    assert creation["fork_delivery_request_id"] == preparing["fork_delivery_request_id"]
    assert "source_owner_instance_id" not in creation["request_intent_json"]
    assert "source_target_creation_preimage_hash" not in creation["request_intent_json"]
    phases = [event for event in control.events if event.get("operation_id") == key]
    source_phases = [event for event in phases if event["phase"] == "copy.source.export_authorized"]
    assert source_phases == []
    local_phases = [event for event in phases if event["phase"] == "copy.source.local_capture_authorized"]
    assert len(local_phases) == 1
    assert local_phases[0]["details"] == {
        "gateway_id": target.gateway_id, "source_gateway_id": history_node.gateway_id, "same_storage_owner": True,
    }
    assert all(event["details"]["gateway_id"] == target.gateway_id for event in phases if event["phase"] == "copy.target.prepared")
    (artifacts / "same-owner-capture.json").write_text(json.dumps({"capture": capture, "creation": creation, "phases": phases}, ensure_ascii=False, indent=2) + "\n")
    before_requests = _provider_call_count(model)
    assert source.gateway.process.poll() is not None
    lifecycle["cold_restart"] = target.restart_backend()
    (artifacts / "same-owner-backend-restart.json").write_text(json.dumps(lifecycle, indent=2) + "\n")
    replay = await _post_fork(target, session_id, request, _fork_deadline(target, request, fork_deadlines), stage="same_owner_cold_replay")
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"] == published
    history = await target.client.post(f"/api/v1/sessions/{target_session_id}/threads/{target_thread_id}/history", json={})
    assert history.status_code == 200 and "同 owner 主线程附件历史" in history.text, history.text
    attachment = await target.client.get(f"/api/v1/sessions/{target_session_id}/attachments/content", params={"file_id": resource["target_uri"], "variant": "original"})
    assert attachment.status_code == 200 and attachment.content == body
    (artifacts / "same-owner-cold-history.json").write_text(history.text)
    await _send(target, target_session_id, "同 owner 目标后继输入", thread_id=target_thread_id, model=model, reply=reply_text)
    wire = json.dumps(_provider_requests(model)[before_requests:], ensure_ascii=False)
    assert "同 owner 主线程附件历史" in wire and "同 owner 目标后继输入" in wire
    assert _capture_record(target, key) == capture and _attachment_claims(target, key) == claims
    (artifacts / "same-owner-successor-wire.json").write_text(wire)


@pytest.mark.asyncio
@pytest.mark.parametrize("transfer_triad", [{"user_instructions": True}], indirect=True)
async def test_cross_workspace_fork_uses_target_user_and_project_instructions(transfer_triad):
    nodes, model, _, _, deadlines = transfer_triad
    source, target = nodes["b"], nodes["c"]
    session = await create_session(source.client, "跨端指令来源")
    await _send(source, session, "需要保留的原问题", model=model, reply="来源已答复")
    first, = _provider_requests(model)
    original = json.dumps(first["messages"], ensure_ascii=False)
    assert original.index("个人规则-b") < original.index("项目规则-b")
    mode = "full_rollout_copy"
    point = (await source.client.get(
        f"/api/v1/sessions/{session}/fork-source-point", params={"mode": mode},
    )).raise_for_status().json()["data"]
    _, _, thread = parse_session_thread_uri(point["source_uri"])
    request = {
        "idempotency_key": "fork-user-instructions",
        "source_uri": thread_resource_uri(
            source.workspace_id, session, thread,
            gateway_authority=source.gateway_id,
        ),
        "source_view_id": point["source_view_id"], "source_view_revision": point["source_view_revision"],
        "target_container_uri": workspace_session_inventory_uri(target.workspace_id, gateway_authority=target.gateway_id),
        "creation_kind": "new_session_main", "mode": mode,
    }
    created = await _post_fork(target, session, request, _fork_deadline(target, request, deadlines),
                               stage="fork_user_instructions")
    child = created.raise_for_status().json()["data"]["session"]["session_id"]
    await _send(target, child, "在目标工作区继续", model=model, reply="目标已答复")
    previous, next_request = _provider_requests(model)
    assert previous == first
    wire = json.dumps(next_request["messages"], ensure_ascii=False)
    assert "需要保留的原问题" in wire and "来源已答复" in wire
    assert "个人规则-b" not in wire
    assert wire.index("个人规则-c") < wire.index("项目规则-b") < wire.index("项目规则-c")
    assert wire.count("个人规则-c") == wire.count("项目规则-c") == 1
    assert _catalog_history(first) == "b"
    assert _catalog_history(next_request) == "bc"
    baseline, change = _agents_blocks(next_request)
    assert (baseline.representation, baseline.body) == ("full", "项目规则-b")
    assert change.representation == "unified_diff"
    assert apply_source_unified_diff(baseline.body, change.body) == "项目规则-c"
    await _send(target, child, "保持当前指令继续", model=model, reply="指令未变")
    _, _, following = _provider_requests(model)
    assert _catalog_history(following) == "bc"
    assert _agents_blocks(following) == [baseline, change]
    assert json.dumps(following["messages"], ensure_ascii=False).count("个人规则-c") == 1


_INTERRUPTED_KEY = "cross-end-retired-interrupt-chunk"


async def _interrupt_second_chunk(transfer_triad, session_id: str, request: dict[str, object]) -> None:
    nodes, _, artifacts, control, deadlines = transfer_triad
    source, target = nodes["b"], nodes["c"]
    request = {**request, "idempotency_key": _INTERRUPTED_KEY}
    key = "fork-" + hashlib.sha256(_INTERRUPTED_KEY.encode()).hexdigest()
    phase = "test.fork.partial_response"
    control.arm(key, phase)
    deadline = _fork_deadline(target, request, deadlines)
    endpoint = f"/api/v1/sessions/{session_id}/fork-context"
    transfer = asyncio.create_task(target.client.post(endpoint, json=request))
    try:
        await deadline.wait(asyncio.to_thread(control.acknowledged, key, phase), "第二块响应仅传出部分字节")
        event, = (event["details"] for event in control.events
                  if event["operation_id"] == key and event["phase"] == phase)
        assert 0 < event["sent_bytes"] < event["total_bytes"]
        assert event["offset"] == FORK_TRANSFER_CHUNK_BYTES
        exported = _capture_record(source, key)
        receiving = _capture_record(target, key)
        assert exported["state"] == "source_captured" and receiving["state"] == "preparing"
        assert _creation_record(target, key, None)["state"] == "preparing"
        source_root = source.workspace / ".bkyd/navigation" / exported["snapshot_relative_locator"]
        target_root = target.workspace / ".bkyd/navigation" / receiving["snapshot_relative_locator"]
        assert (source_root / "captured.json").is_file() and not (target_root / "captured.json").exists()
        first = (target_root / event["file_name"]).read_bytes()
        with (source_root / event["file_name"]).open("rb") as stream:
            assert len(first) == FORK_TRANSFER_CHUNK_BYTES and first == stream.read(FORK_TRANSFER_CHUNK_BYTES)
            assert hashlib.sha256(stream.read(FORK_TRANSFER_CHUNK_BYTES)).hexdigest() == event["chunk_sha256"]
        control.release(key, phase)
        response = await deadline.wait(transfer, "真实连接中断后结清未发布操作")
    finally:
        control.release(key, phase)
        if not transfer.done():
            transfer.cancel()
        await asyncio.gather(transfer, return_exceptions=True)
    aborted = _capture_record(target, key)
    released = _capture_record(source, key)
    (artifacts / "interrupted-chunk.json").write_text(json.dumps({
        "event": event, "first_chunk_sha256": hashlib.sha256(first).hexdigest(),
        "status": response.status_code, "response": response.text, "target": aborted, "source": released,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    assert response.status_code == 502, response.text
    assert response.headers["X-Request-ID"] == response.json()["request_id"]
    assert _creation_record(target, key, None)["state"] == aborted["state"] == released["state"] == "aborted"
    assert aborted["export_release_state"] == "confirmed"
    assert not target_root.exists() and not source_root.exists()
    visible = await deadline.wait(target.client.get("/api/v1/session-catalog/export"), "确认未发布半份副本")
    assert receiving["target_session_id"] not in {item["node_id"] for item in visible.raise_for_status().json()["data"]["items"]}
    deadline.complete()


@pytest.mark.asyncio
@pytest.mark.parametrize("transfer_triad", [{"interrupt_chunk": _INTERRUPTED_KEY}], indirect=True)
async def test_exact_tool_prefix_survives_remote_source_completion_and_target_restart(transfer_triad):
    nodes, model, artifacts, control, fork_deadlines = transfer_triad
    source, target = nodes["b"], nodes["c"]
    agents_before = "# AGENTS\n\n跨工作区共用的冻结基准。\n"
    agents_after = "# AGENTS\n\n目标工作区发布的新指引。\n"
    (source.workspace / "AGENTS.md").write_text(agents_before, encoding="utf-8")
    target_agents = target.workspace / "AGENTS.md"
    target_agents.write_text(agents_before, encoding="utf-8")
    session_id = await create_session(source.client, "跨端冻结运行中的工具")
    source_base = f"/api/v1/sessions/{session_id}"
    main = (await source.client.get(f"{source_base}/main-thread")).raise_for_status().json()["data"]["thread_id"]
    (source.workspace / "README.md").write_text("remote-tool-evidence", encoding="utf-8")
    tool_id = "fork-remote-pending"
    later_reply = "源 Thread 完成后才提交的正文"
    source_call, followup = await _plan_replies(source, model, session_id, [
        {"tool_calls": [{
            "index": 0, "id": tool_id, "type": "function",
            "function": {"name": "read_file", "arguments": '{"path":"README.md"}'},
        }]},
        {"content": later_reply},
    ], thread_id=main)
    operation = f"{source_call}:tool-call:{tool_id}"
    phase = "canonical.tool_result.before_commit"
    control.arm(operation, phase)
    try:
        accepted = (await source.client.post(f"{source_base}/threads/{main}/messages", json=with_message_run_operation_id({
            "message": {"content": "读取当前工作区的 README"}, "run": {},
        }))).raise_for_status().json()["data"]
        await asyncio.to_thread(control.acknowledged, operation, phase, 35)
        snapshot = await _committed_tool_snapshot(
            source.client, session_id, main, accepted["turn_id"], operation, is_result=False,
        )
        tool, = (row for row in snapshot["tool_calls"] if row["tool_call_id"] == operation)
        assert "result_anchor" not in tool
        anchor = tool["arguments_anchor"]
        point_response = (await source.client.get(f"{source_base}/fork-source-point", params={
            "thread_id": main, "source_view_id": anchor["view_id"], "item_id": anchor["item_id"], "quick": True,
        })).raise_for_status()
        point = point_response.json()["data"]
        assert point["anchor_item_id"] == anchor["item_id"]
        request = {
            "idempotency_key": "exact-tool-prefix-cross-end-cold",
            "source_uri": thread_resource_uri(source.workspace_id, session_id, main, gateway_authority=source.gateway_id),
            "target_container_uri": workspace_session_inventory_uri(target.workspace_id, gateway_authority=target.gateway_id),
            "creation_kind": "new_session_main", "mode": "view_prefix_fork",
            "source_view_id": point["source_view_id"], "anchor_item_id": point["anchor_item_id"],
        }
        wrong_scope = {
            **request, "idempotency_key": "exact-tool-prefix-wrong-source-workspace",
            "source_uri": thread_resource_uri(
                target.workspace_id, session_id, main, gateway_authority=source.gateway_id,
            ),
        }
        rejection = _fork_deadline(target, wrong_scope, fork_deadlines)
        denied = await rejection.wait(
            target.client.post(f"{source_base}/fork-context", json=wrong_scope),
            "reject_wrong_source_workspace",
        )
        rejection.complete()
        assert denied.status_code == 502, denied.text
        denied_body = denied.json()
        assert denied.headers["X-Request-ID"] == denied_body["request_id"]
        assert "code=target_not_resolvable" in denied_body["detail"]
        assert agents_before not in denied.text
        created = await _post_fork(target, session_id, request, _fork_deadline(target, request, fork_deadlines),
                                   stage="pending_remote_tool_fork")
        frozen = created.raise_for_status().json()["data"]
        assert frozen["source_uri"] == request["source_uri"]
        assert created.headers["X-Request-ID"] == created.json()["request_id"]
        assert not any(event["operation_id"] == followup and event["phase"] == "model.response_ready"
                       for event in control.events)
    finally:
        control.release(operation, phase)
    await _completed(source.client, accepted["job_id"])
    # 先推进来源到 C，待旧请求、日志和详情都退役后，重新从 B 的两个切点跨端复制。
    agents_later = "# AGENTS\n\n仅来源工作区可见的后继指引。\n"
    (source.workspace / "AGENTS.md").write_text(agents_later, encoding="utf-8")
    await _send(source, session_id, "来源后继问题", model=model, reply="来源后继回答")
    _, completed, later = _provider_requests(model)
    assert "remote-tool-evidence" in _wire_tool_exchange(completed)[2][0][2]
    assert apply_source_unified_diff(agents_before, _agents_blocks(later)[-1].body) == agents_later
    later_call, = [event["operation_id"] for event in control.events if event["phase"] == "model.response_ready"
                   and event["operation_id"] not in (source_call, followup)]
    cuts = await _retired_tool_cuts(source, session_id, main, source_call, followup, later_call)
    retired = {}
    lifecycle = {}
    for kind, (item_id, view_id) in cuts.items():
        copy_request = {
            **request, "idempotency_key": f"cross-end-retired-{kind}",
            "source_view_id": view_id, "anchor_item_id": item_id,
        }
        if kind == "tool_result":
            await _interrupt_second_chunk(transfer_triad, session_id, copy_request)
        deadline = _fork_deadline(target, copy_request, fork_deadlines)
        copy_key = "fork-" + hashlib.sha256(copy_request["idempotency_key"].encode()).hexdigest()
        if kind == "tool_result":
            # 接收端已验完文件但尚未登记捕获。回收来源、强退接收端，再沿原操作恢复。
            phase = "copy.target.transfer_verified"
            control.arm(copy_key, phase)
            transfer = asyncio.create_task(target.client.post(f"{source_base}/fork-context", json=copy_request))
            try:
                await deadline.wait(asyncio.to_thread(control.acknowledged, copy_key, phase), "已接收退役工具切点")
                exported = _capture_record(source, copy_key)
                receiving = _capture_record(target, copy_key)
                assert exported["state"] == "source_captured" and receiving["state"] == "preparing"
                assert receiving["export_release_state"] == "pending"
                assert await _retired_tool_cuts(source, session_id, main, source_call, followup, later_call) == cuts
                for node, record in ((source, exported), (target, receiving)):
                    marker = node.workspace / ".bkyd/navigation" / record["snapshot_relative_locator"] / "captured.json"
                    assert hashlib.sha256(marker.read_bytes()).hexdigest() == exported["marker_sha256"]
                lifecycle["verified_target_kill"] = target.restart_backend("kill")
                interrupted = await deadline.wait(transfer, "未发布的传输中断")
                assert interrupted.status_code >= 400, interrupted.text
            finally:
                control.release(copy_key, phase)
                if not transfer.done():
                    transfer.cancel()
                await asyncio.gather(transfer, return_exceptions=True)
            lifecycle["verified_target_start"] = await deadline.wait(
                asyncio.to_thread(target.restart_backend, "start"), "重启接收端恢复原操作",
            )
            # HTTP 就绪只表示后端可用。只读等待本项原操作，不能用重发请求驱动恢复。
            async def wait_for_capture(capture_key: str):
                while True:
                    current = _capture_record(target, capture_key)
                    if current["state"] not in {"preparing", "source_captured"}:
                        return current
                    await asyncio.sleep(0.05)

            recovered = await deadline.wait(wait_for_capture(copy_key), "等待接收端原切点完成恢复")
            assert recovered["state"] == "materialized"
            assert recovered["snapshot_sha256"] == exported["snapshot_sha256"]
            for field in ("target_session_id", "target_thread_id", "snapshot_id", "preimage_hash"):
                assert recovered[field] == receiving[field]
        result = await _post_fork(target, session_id, copy_request, deadline,
                                  stage=f"retired_remote_{kind}")
        copy = result.raise_for_status().json()["data"]
        assert (copy["source_view_id"], copy["anchor_item_id"]) == (view_id, item_id)
        assert copy["export_release"] == {"state": "confirmed", "error": None}
        for node in (source, target):
            record = _capture_record(node, copy_key)
            assert record["state"] == "materialized"
            assert (record["target_session_id"], record["target_thread_id"]) == (copy["session"]["session_id"], copy["thread_id"])
            assert not (node.workspace / ".bkyd/navigation" / record["snapshot_relative_locator"]).exists()
        retired[kind] = copy

    # 仅撤销接收端经中继访问来源的授权。新操作不能再取同一切点，已交付的独立副本仍归接收端。
    hub = nodes["a"].client
    gateways = (await hub.get("/api/gateway/management/gateways")).raise_for_status().json()["data"]["items"]
    route, = (entry for entry in gateways if entry["gateway_id"] == target.gateway_id)
    (await hub.put(f"/api/gateway/remote-gateways/{route['gateway_connection_id']}/reverse-access", json={
        "expected_revision": route["reverse_access_revision"], "allowed": False,
    })).raise_for_status()
    result_item, result_view = cuts["tool_result"]
    revoked_request = {
        **request, "idempotency_key": "cross-end-retired-revoked",
        "source_view_id": result_view, "anchor_item_id": result_item,
    }
    revoked_key = "fork-" + hashlib.sha256(revoked_request["idempotency_key"].encode()).hexdigest()
    deadline = _fork_deadline(target, revoked_request, fork_deadlines)
    rejected = await deadline.wait(target.client.post(f"{source_base}/fork-context", json=revoked_request), "撤权后拒绝再次复制")
    deadline.complete()
    assert rejected.status_code == 502 and f"code={FEDERATION_CAPABILITY_DENIED}" in rejected.json()["detail"], rejected.text
    assert rejected.headers["X-Request-ID"] == rejected.json()["request_id"]
    assert "remote-tool-evidence" not in rejected.text and "跨工作区共用的冻结基准" not in rejected.text
    assert all(_capture_record(node, revoked_key) is None for node in (source, target))
    catalog = target.workspace / ".bkyd/navigation/session-catalog.sqlite"
    with closing(sqlite3.connect(catalog.as_uri() + "?mode=ro", uri=True)) as connection:
        assert connection.execute(
            "SELECT 1 FROM session_creation_records WHERE session_creation_idempotency_key=?", (revoked_key,),
        ).fetchone() is None
    key = "fork-" + hashlib.sha256(request["idempotency_key"].encode()).hexdigest()
    capture = _capture_record(target, key)
    assert capture is not None and capture["state"] == "materialized"
    lifecycle.update(source_offline=source.restart_backend("kill"), target_restart=target.restart_backend())
    replay = await _post_fork(target, session_id, request, _fork_deadline(target, request, fork_deadlines),
                              stage="pending_remote_tool_fork_replay")
    assert replay.raise_for_status().json()["data"] == frozen
    assert _capture_record(target, key) == capture
    target_session, target_thread = frozen["session"]["session_id"], frozen["thread_id"]
    history = await target.client.post(f"/api/v1/sessions/{target_session}/threads/{target_thread}/history", json={})
    assert history.status_code == 200 and later_reply not in history.text, history.text
    assert "分支截点尚无结果" not in history.text, "请求回执不能成为公开历史中的真实工具结果"
    await _send(target, target_session, "从原工具参数继续", model=model, reply="分支已回复", thread_id=target_thread)
    wire = _provider_requests(model)[-1]["messages"]
    calls = [call["id"] for message in wire for call in message.get("tool_calls", ())]
    replies = [(message["tool_call_id"], message["content"]) for message in wire if message["role"] == "tool"]
    assert calls == [tool_id] and replies == [(tool_id, "分支截点尚无结果")]
    assert later_reply not in json.dumps(wire, ensure_ascii=False)
    source_blocks = _agents_blocks({"messages": wire})
    assert [(block.representation, block.body) for block in source_blocks] == [("full", agents_before)]
    target_agents.write_text(agents_after, encoding="utf-8")
    await _send(target, target_session, "采用目标工作区的新指引", model=model, reply="已读取指引", thread_id=target_thread)
    next_wire = _provider_requests(model)[-1]["messages"]
    assert next_wire[:len(wire)] == wire
    update, = _agents_blocks({"messages": next_wire[len(wire):]})
    assert update.representation == "unified_diff" and update.revision is None
    assert apply_source_unified_diff(agents_before, update.body) == agents_after
    for kind, copy in retired.items():
        child, thread = copy["session"]["session_id"], copy["thread_id"]
        await _send(target, child, "断源后从工具切点继续", model=model, reply="分支续聊完成", thread_id=thread)
        successor = _provider_requests(model)[-1]
        messages, calls, replies = _wire_tool_exchange(successor)
        assert calls == [tool_id]
        (_, call_id, body), = replies
        assert call_id == tool_id
        if kind == "tool_call":
            assert body == "分支截点尚无结果"
        else:
            assert "remote-tool-evidence" in body
        text = json.dumps(messages, ensure_ascii=False)
        assert "读取当前工作区的 README" in text
        assert later_reply not in text and "来源后继" not in text and "仅来源工作区可见" not in text
        baseline, delta = _agents_blocks(successor)
        assert (baseline.representation, baseline.body) == ("full", agents_before)
        assert delta.representation == "unified_diff"
        assert apply_source_unified_diff(agents_before, delta.body) == agents_after
    assert source.backend.process.poll() is not None
    (artifacts / "exact-remote-tool-prefix.json").write_text(json.dumps({
        "precheck": point_response.json(), "created": created.json(), "replay": replay.json(), "retired": retired,
        "rejected_source_scope": {"status": denied.status_code, "response": denied_body},
        "revoked_access": {"status": rejected.status_code, "response": rejected.json()},
        "lifecycle": lifecycle, "history": history.json(), "wire": wire, "next_wire": next_wire,
    }, ensure_ascii=False, indent=2), encoding="utf-8")


def _read_goal_ledger(node: CommunicationNode, session_id: str):
    database = node.workspace / ".bkyd/state/workspace.sqlite"
    resolver = get_session_path_resolver(node.workspace / ".bkyd/sessions")
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        return PersistentTaskStore._goal(connection, node.workspace_id, session_id, resolver.main_thread_id(session_id))


@pytest.mark.asyncio
@pytest.mark.parametrize("transfer_triad", [{"distinct_fork_agents": True, "browser_plugin_nodes": ("b",)}], indirect=True)
@pytest.mark.parametrize("fork_mode", ["full_rollout_copy", "last_completed_turn_fork"])
async def test_real_b_to_c_full_copy_cold_read_and_new_input_with_source_offline(
    transfer_triad, fork_mode, prepared_developer_tools_package: Path,
):
    nodes, model, artifacts, control, fork_deadlines = transfer_triad
    source, target = nodes["b"], nodes["c"]
    await enable_developer_tools_plugins(
        source.client, gateway_id=source.gateway_id, workspace_id=source.workspace_id,
        package_version=prepared_developer_tools_package.name, plugin_ids=("terminal",),
    )
    instances = []
    addresses = []
    for kind in ("terminal", "browser"):
        created = await source.client.post(f"/api/v1/resources/{kind}s", json={"retention_scope": "workspace"})
        resource = created.raise_for_status().json()["data"]
        assert resource["source_thread"] is None and resource["status"] == "running"
        instances.append(resource)
        address = resource_display_uri(
            scope="workspace", scope_id=source.workspace_id, kind=kind, gateway_authority=source.gateway_id,
            tail_segments=(resource["resource_id"],),
        )
        addresses.append(address)
        if kind == "browser":
            addresses.append(f"{address}/tabs/{resource['metadata']['active_page_id']}")
    original = "来源 B 冻结正文：跨 Gateway 原字节历史必须独立保留。" + " ".join(addresses)
    successor = "目标 C 首次新输入：继续使用已经导入的本地历史。"
    reply_text = "确定性生产 Provider 回应"
    created = await source.client.post("/api/v1/sessions", json={"title": "跨端来源 B", "agent_id": "source_only"})
    assert created.status_code == 200, created.text
    source_session_id = created.json()["data"]["session_id"]
    attachment_body = b"b" * FORK_TRANSFER_CHUNK_BYTES + b"c"
    await _send(source, source_session_id, original, attachments=_inline_attachment(attachment_body), model=model, reply=reply_text)
    prefix_message = "来源 B 的第二轮：核对选集切点保留的后续正文。"
    if fork_mode == "last_completed_turn_fork":
        await _send(source, source_session_id, prefix_message, model=model, reply=reply_text)
    source_objective = "跨端来源 Goal：验证实际用量清零后由用户决定继续。"

    await _plan_replies(source, model, source_session_id, [
        {"tool_calls": [{
            "index": 0, "id": "call_fork_source_goal_complete", "type": "function",
            "function": {"name": "manage_task", "arguments": json.dumps({"kind": "goal", "action": "complete"})},
        }]},
        {"content": "来源 Goal 已完成，保留真实计量。"},
    ])
    goal_response = await source.client.put(f"/api/v1/sessions/{source_session_id}/goal", json=await goal_control_payload(source.client, source_session_id, {
        "objective": source_objective, "token_budget": 500,
    }))
    assert goal_response.status_code == 200, goal_response.text
    async with asyncio.timeout(60):
        while True:
            goal_response = await source.client.get(f"/api/v1/sessions/{source_session_id}/goal")
            assert goal_response.status_code == 200, goal_response.text
            source_goal = goal_response.json()["data"]["goal"]
            if source_goal["status"] == "complete" and source_goal["tokens_used"] > 0:
                break
            await asyncio.sleep(0.05)
    source_state = _read_goal_ledger(source, source_session_id)
    assert source_state is not None and source_state.last_accounted_job_id is not None
    await _completed(source.client, source_state.last_accounted_job_id)
    goal_response = await source.client.put(f"/api/v1/sessions/{source_session_id}/goal", json=await goal_control_payload(source.client, source_session_id, {"status": "paused"}))
    assert goal_response.status_code == 200, goal_response.text
    source_goal = goal_response.json()["data"]["goal"]
    assert source_goal["tokens_used"] > 0 and source_state.accounted_jobs
    assert source_goal["status"] == "paused"
    (artifacts / "source-goal.json").write_text(goal_response.text)
    started = asyncio.get_running_loop().time()
    point_response = await source.client.get(
        f"/api/v1/sessions/{source_session_id}/fork-source-point", params={"mode": fork_mode},
    )
    preflight_seconds = asyncio.get_running_loop().time() - started
    (artifacts / "source-point.json").write_text(point_response.text)
    assert point_response.status_code == 200, point_response.text
    point = point_response.json()["data"]
    assert point["source_agent_id"] == "source_only" and "live_resources" not in point
    assert point["goal_available"] is True
    assert len(point["resources"]) == 1
    attachment_source = point["resources"][0]
    assert attachment_source["availability"] == "available" and attachment_source["required_for_context"]
    source_uri = parse_resource_uri(point["source_uri"])
    request = {
        "source_uri": resource_display_uri(
            scope=source_uri.scope, scope_id=source_uri.scope_id, kind=source_uri.kind,
            tail_segments=source_uri.tail_segments, gateway_authority=source.gateway_id,
        ),
        "target_container_uri": workspace_session_inventory_uri(
            target.workspace_id, gateway_authority=target.gateway_id,
        ),
        "creation_kind": "new_session_main", "mode": fork_mode,
        "source_view_id": point["source_view_id"],
        "source_view_revision": point["source_view_revision"],
        "idempotency_key": f"real-triad-attachment-and-goal-{fork_mode}", "title": "真实目标 C",
        "resources": [{"resource_uri": attachment_source["resource_uri"], "action": "copy_snapshot"}],
        "goal": {"token_budget": 123},
    }
    (artifacts / "fork-request.json").write_text(json.dumps(request, ensure_ascii=False, indent=2) + "\n")
    provider_requests_before_fork = _provider_call_count(model)
    child_request = {
        **request, "idempotency_key": "real-triad-child-goal-must-reject",
        "creation_kind": "new_child_thread",
        "target_container_uri": resource_display_uri(
            scope="workspace", scope_id=source.workspace_id, kind="session", tail_segments=(source_session_id,),
            gateway_authority=source.gateway_id,
        ),
    }
    with pytest.raises(ValidationError, match="Goal 只能在显式创建新 Session main 时继承"):
        SessionForkRequest.model_validate(child_request)
    child_threads_before = await source.client.get(f"/api/v1/sessions/{source_session_id}/child-threads")
    assert child_threads_before.status_code == 200, child_threads_before.text
    rejected_child = await _post_fork(
        source, source_session_id, child_request,
        _fork_deadline(source, child_request, fork_deadlines), stage="rejected_goal_http_response",
    )
    assert rejected_child.status_code == 422, rejected_child.text
    (validation_issue,) = rejected_child.json()["detail"]
    assert (validation_issue["loc"], validation_issue["type"]) == (["body"], "value_error")
    child_threads_after = await source.client.get(f"/api/v1/sessions/{source_session_id}/child-threads")
    assert child_threads_after.status_code == 200, child_threads_after.text
    assert child_threads_after.json()["data"] == child_threads_before.json()["data"]
    unchanged_source_goal = await source.client.get(f"/api/v1/sessions/{source_session_id}/goal")
    assert unchanged_source_goal.status_code == 200, unchanged_source_goal.text
    assert unchanged_source_goal.json()["data"]["goal"] == source_goal
    assert _provider_call_count(model) == provider_requests_before_fork
    rejected_request = {**request, "idempotency_key": "real-triad-missing-target-agent"}
    rejected = await _post_fork(
        source, source_session_id, rejected_request, _fork_deadline(target, rejected_request, fork_deadlines),
        stage="rejected_target_agent",
    )
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["detail"]["code"] == "fork_target_agent_unavailable"
    rejected_key = "fork-" + hashlib.sha256(rejected_request["idempotency_key"].encode()).hexdigest()
    catalog = target.workspace / ".bkyd/navigation/session-catalog.sqlite"
    with closing(sqlite3.connect(catalog.as_uri() + "?mode=ro", uri=True)) as connection:
        assert connection.execute(
            "SELECT 1 FROM session_creation_records WHERE session_creation_idempotency_key=?", (rejected_key,),
        ).fetchone() is None
    request["target_agent_id"] = "default"
    (artifacts / "target-agent-rejected.json").write_text(rejected.text)
    (artifacts / "fork-request.json").write_text(json.dumps(request, ensure_ascii=False, indent=2) + "\n")
    key = "fork-" + hashlib.sha256(request["idempotency_key"].encode()).hexdigest()
    phase = "copy.source.marker_published"
    control.arm(key, phase)
    deadline = _fork_deadline(target, request, fork_deadlines)
    started = asyncio.get_running_loop().time()
    fork_call = asyncio.create_task(_post_fork(
        source, source_session_id, request, deadline, stage="fork_http_response",
    ))
    reached = asyncio.create_task(asyncio.to_thread(control.acknowledged, key, phase))
    hidden = live = None
    try:
        done, _ = await deadline.wait(
            asyncio.wait((fork_call, reached), return_when=asyncio.FIRST_COMPLETED),
            "wait_for_frozen_attachment_or_http_response",
        )
        if fork_call in done:
            early = await fork_call
            pytest.fail(f"fork 未到冻结文件验证窗口即返回: {early.status_code}: {early.text}")
        await deadline.wait(reached, "source_attachment_frozen")
        capture_seconds = asyncio.get_running_loop().time() - started
        source_capture = _capture_record(source, key)
        capture_root = source.workspace / ".bkyd/navigation" / source_capture["snapshot_relative_locator"]
        marker = json.loads((capture_root / "captured.json").read_bytes())
        marker_version = 6 if fork_mode == "last_completed_turn_fork" else 5
        assert marker["schema"] == f"source-copy-snapshot:v{marker_version}"
        assert marker["source_point"] == {
            "source_view_id": point["source_view_id"], "source_view_revision": point["source_view_revision"],
            "anchor_item_id": point["anchor_item_id"] if fork_mode == "last_completed_turn_fork" else None,
        }
        (snapshot,) = marker["attachments"]
        frozen_file = resolve_captured_directory(capture_root / source_session_id, snapshot["source_attachment_id"]) / "original/content"
        assert frozen_file.read_bytes() == attachment_body
        database = source.workspace / ".bkyd/attachments/catalog.sqlite"
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
            (locator,) = connection.execute("SELECT relative_locator FROM attachment_directories WHERE attachment_id=?", (snapshot["source_attachment_id"],)).fetchone()
        live = resolve_attachment_directory(source.workspace / ".bkyd/attachments", locator) / "original/content"
        assert frozen_file.stat().st_ino != live.stat().st_ino
        # 关键状态由真实上传/执行/fork 生成；在 marker 发布后注入来源原件丢失故障。
        hidden = live.with_name(live.name + ".fault-hidden")
        live.parent.chmod(0o700)
        live.rename(hidden)
        if fork_mode == "last_completed_turn_fork":
            # 复现旧中继在 8 秒放弃等待的边界，目标仍必须在原 Fork 期限内确认发布。
            await deadline.wait(asyncio.sleep(max(0, 9 - (asyncio.get_running_loop().time() - started))),
                                "cross_old_federation_deadline")
        control.release(key, phase)
        response = await deadline.wait(fork_call, "fork_from_frozen_attachment")
    finally:
        control.release(key, phase)
        if hidden is not None and hidden.exists():
            hidden.rename(live)
        if not fork_call.done():
            fork_call.cancel()
        await asyncio.gather(fork_call, return_exceptions=True)
        await asyncio.gather(reached, return_exceptions=True)
    (artifacts / "published-response.json").write_text(response.text)
    assert response.status_code == 200, response.text
    published = response.json()["data"]
    target_session_id = published["session"]["session_id"]
    assert target_session_id != source_session_id
    assert published["session"]["workspace_id"] == target.workspace_id
    target_selection = await target.client.get(
        f"/api/v1/sessions/{target_session_id}/threads/{published['thread_id']}/selection",
    )
    assert target_selection.status_code == 200, target_selection.text
    assert (target_selection.json()["data"]["agent_id"], target_selection.json()["data"]["model_plan_id"]) == (
        "default", "target_plan",
    )
    assert target_selection.json()["data"]["idle_timing_source"] == "agent"
    with closing(sqlite3.connect((target.workspace / ".bkyd/state/workspace.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        period, = db.execute(
            "SELECT boundary_id,agent_id,due_at-settled_at,trigger,entered_by FROM thread_idle_periods "
            "WHERE session_id=? AND thread_id=?", (target_session_id, published["thread_id"]),
        )
        assert period == (key, "default", 7200.0, "at_deadline", None)
    with closing(sqlite3.connect(catalog.as_uri() + "?mode=ro", uri=True)) as db:
        frozen_intent, = db.execute(
            "SELECT request_intent_json FROM session_creation_records WHERE session_id=?", (target_session_id,),
        ).fetchone()
    idle_intent = json.loads(frozen_intent)["idle_fork"]
    assert set(idle_intent) == {"config_cursor", "quiet_seconds", "trigger"}
    assert idle_intent["quiet_seconds"] is idle_intent["trigger"] is None
    target_uri = parse_resource_uri(published["thread_uri"])
    assert target_uri.gateway_authority == target.gateway_id
    assert target_uri.scope_id == target.workspace_id
    assert target_uri.tail_segments == (target_session_id, "threads", published["thread_id"])
    assert published["export_release"] == {"state": "confirmed", "error": None}
    publish_seconds = asyncio.get_running_loop().time() - started
    if fork_mode == "last_completed_turn_fork":
        assert 8 < publish_seconds <= 60
    transfer, = (event["details"] for event in control.events
                 if event.get("operation_id") == key and event["phase"] == "copy.target.transfer_verified")
    assert transfer["pages"] >= 1 and transfer["chunk_requests"] >= 2
    assert transfer["content_bytes"] > len(attachment_body)
    (artifacts / "fork-timing.json").write_text(json.dumps({
        "mode": fork_mode,
        "preflight_request_id": point_response.headers["X-Request-ID"],
        "request_id": response.headers["X-Request-ID"],
        "preflight_seconds": preflight_seconds,
        "capture_seconds": capture_seconds,
        "published_seconds": publish_seconds,
        "target_capture_state": _capture_record(target, key)["state"],
        "transfer": transfer,
    }, indent=2) + "\n")
    for node in (source, target):
        frozen_capture = _capture_record(node, key)
        frozen_point = ForkCapturedPoint.from_frozen_json(
            frozen_capture["source_point_json"], preimage_hash=frozen_capture["preimage_hash"],
            snapshot_sha256=frozen_capture["snapshot_sha256"], marker_sha256=frozen_capture["marker_sha256"],
        )
        assert frozen_point.model_dump() == marker["source_point"] == {
            field: published[field] for field in ("source_view_id", "source_view_revision", "anchor_item_id")
        }
    assert _provider_call_count(model) == provider_requests_before_fork
    assert len(published["resources"]) == 1
    attachment_result = published["resources"][0]
    assert attachment_result["resource_uri"] == attachment_source["resource_uri"]
    assert attachment_result["action"] == "copy_snapshot" and attachment_result["availability"] == "available"
    target_file_id = attachment_result["target_uri"]
    target_file = parse_resource_uri(target_file_id)
    assert (target_file.scope_id, target_file.kind, target_file.tail_segments[1:]) == (target.workspace_id, "attachments", ("original", "content"))
    attachment_response = await target.client.get(f"/api/v1/sessions/{target_session_id}/attachments/content", params={
        "file_id": target_file_id, "variant": "original",
    })
    assert attachment_response.status_code == 200, attachment_response.text
    assert attachment_response.content == attachment_body
    key = "fork-" + hashlib.sha256(request["idempotency_key"].encode()).hexdigest()
    source_claims = _attachment_claims(source, key)
    assert len(source_claims) == 1
    source_claim = source_claims[0]
    assert (source_claim["state"], source_claim["export_released"]) == ("prepared", 1)
    target_claims = _attachment_claims(target, key)
    assert len(target_claims) == 1 and target_claims[0]["state"] == "committed"
    # 来源保留冻结回执但不再保活；目标提交与原 claim 的身份及正文必须完全相同。
    assert {field: value for field, value in source_claim.items() if field not in {"state", "export_released", "created_at", "updated_at"}} == {
        field: value for field, value in target_claims[0].items() if field not in {"state", "export_released", "created_at", "updated_at"}
    }
    assert target_claims[0]["export_released"] == 0
    assert (target_claims[0]["target_session_id"], target_claims[0]["target_thread_id"]) == (
        target_session_id, published["thread_id"],
    )
    goal_response = await target.client.get(f"/api/v1/sessions/{target_session_id}/goal")
    assert goal_response.status_code == 200, goal_response.text
    target_goal = goal_response.json()["data"]["goal"]
    assert target_goal["goal_id"] == published["goal_id"] != source_goal["goal_id"]
    assert (target_goal["session_id"], target_goal["thread_id"], target_goal["objective"], target_goal["token_budget"]) == (
        target_session_id, published["thread_id"], source_objective, 123,
    )
    assert target_goal["status"] == "paused"
    assert target_goal["tokens_used"] == target_goal["time_used_seconds"] == 0
    target_state = _read_goal_ledger(target, target_session_id)
    assert target_state is not None
    assert target_state.accounted_jobs == {}
    assert target_state.last_accounted_job_id is target_state.last_continued_job_id is None
    updated_objective = "目标 C 用户已改 Goal；重放不得覆盖。"
    goal_response = await target.client.put(f"/api/v1/sessions/{target_session_id}/goal", json=await goal_control_payload(target.client, target_session_id, {"objective": updated_objective}))
    assert goal_response.status_code == 200, goal_response.text
    edited_goal = goal_response.json()["data"]["goal"]
    assert edited_goal["goal_id"] == target_goal["goal_id"] and edited_goal["objective"] == updated_objective
    (artifacts / "edited-target-goal.json").write_text(goal_response.text)

    # URI 仅随原文传递，目标没有可控制的同名资源。关闭原实例也不能破坏附件。
    for before in instances:
        path = f"/api/v1/resources/{before['resource_id']}"
        wrong = await target.client.post(f"{path}/stop", json={"expected_revision": before["owner_revision"]})
        assert wrong.status_code == 404, wrong.text
        after = (await source.client.get(path)).raise_for_status().json()["data"]
        for field in ("source_thread", "owner_revision", "status", "retention_scope"):
            assert after[field] == before[field]
        keys = ("os_pid", "pty_worker_pid") if before["kind"] == "terminal" else ("runtime_generation", "active_page_id")
        for field in keys:
            assert after["metadata"][field] == before["metadata"][field]
        deleted = await source.client.post(f"{path}/delete", json={"expected_revision": before["owner_revision"]})
        assert deleted.raise_for_status().json()["data"]["status"] == "deleted"
    (artifacts / "source-resource-uris.json").write_text(json.dumps(addresses))
    # 停止实际来源后端，再重启实际目标后端；只使用 harness 持有的进程。
    source_stop = source.restart_backend("kill")
    target_restart = target.restart_backend()
    assert source.backend.process.poll() is not None
    assert target_restart["before_pid"] != target_restart["after_pid"]
    (artifacts / "backend-lifecycle.json").write_text(json.dumps({
        "source_stop": source_stop, "target_restart": target_restart,
    }, ensure_ascii=False, indent=2) + "\n")
    bootstrap = await target.client.get(f"/api/v1/sessions/{target_session_id}/bootstrap")
    (artifacts / "cold-bootstrap.json").write_text(bootstrap.text)
    assert bootstrap.status_code == 200, bootstrap.text
    messages = await target.client.get(f"/api/v1/sessions/{target_session_id}/messages")
    (artifacts / "cold-messages.json").write_text(messages.text)
    assert messages.status_code == 200, messages.text
    assert original in messages.text
    if fork_mode == "last_completed_turn_fork":
        assert prefix_message in messages.text
    attachment_response = await target.client.get(f"/api/v1/sessions/{target_session_id}/attachments/content", params={
        "file_id": target_file_id, "variant": "original",
    })
    assert attachment_response.status_code == 200, attachment_response.text
    assert attachment_response.content == attachment_body
    (artifacts / "cold-target-attachment.txt").write_bytes(attachment_response.content)

    retry = await _post_fork(
        target, source_session_id, request, _fork_deadline(target, request, fork_deadlines),
        stage="completed_idempotency_replay",
    )
    (artifacts / "published-retry.json").write_text(retry.text)
    assert retry.status_code == 200, retry.text
    repeated = retry.json()["data"]
    assert repeated["session"]["session_id"] == target_session_id
    assert repeated["thread_id"] == published["thread_id"]
    assert repeated["thread_uri"] == published["thread_uri"]
    assert repeated["export_release"] == published["export_release"]
    assert repeated["resources"] == published["resources"] and repeated["goal_id"] == published["goal_id"]
    goal_response = await target.client.get(f"/api/v1/sessions/{target_session_id}/goal")
    assert goal_response.status_code == 200, goal_response.text
    assert goal_response.json()["data"]["goal"] == edited_goal
    assert _attachment_claims(target, key) == target_claims
    assert _provider_call_count(model) == provider_requests_before_fork

    await _send(target, target_session_id, successor, model=model, reply=reply_text)
    assert _provider_call_count(model) == provider_requests_before_fork + 1
    successor_wire = json.dumps(_provider_requests(model)[provider_requests_before_fork:], ensure_ascii=False)
    assert original in successor_wire
    assert successor in successor_wire
    if fork_mode == "last_completed_turn_fork":
        assert prefix_message in successor_wire
    target_session_node = await target.session_node(target_session_id)
    deletion = await submit_navigation_operation(
        target.client,
        "delete_session",
        target_node_id=target_session_id,
        wait_for_settlement=True,
    )
    assert deletion["state"] == "committed", deletion
    assert deletion["settlement"] == "settled", deletion
    assert not target_session_node.exists()
    deleted_claims = _attachment_claims(target, key)
    assert [claim["claim_id"] for claim in deleted_claims] == [claim["claim_id"] for claim in target_claims]
    assert all(claim["state"] == "target_deleted" for claim in deleted_claims)
    database = target.workspace / ".bkyd/attachments/catalog.sqlite"
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
        assert connection.execute(
            "SELECT state FROM attachment_directory_associations WHERE attachment_id=? AND session_id=? AND thread_id=?",
            (target_claims[0]["target_attachment_id"], target_session_id, published["thread_id"]),
        ).fetchall() == [("released",)]
    (artifacts / "target-deletion.json").write_text(json.dumps(deletion, ensure_ascii=False, indent=2) + "\n")


@pytest.mark.asyncio
@pytest.mark.parametrize("transfer_triad", [{"browser_plugin_nodes": ("b", "c")}], indirect=True)
@pytest.mark.parametrize("creation_kind", ["new_session_main", "new_child_thread"])
async def test_real_source_child_fork_cold_history_attachment_and_successor(
    transfer_triad, creation_kind: str,
):
    nodes, model, artifacts, control, fork_deadlines = transfer_triad
    hub, source, target = nodes["a"], nodes["b"], nodes["c"]
    for node in (source, target):
        inventory = await node.client.get("/api/gateway/workspaces")
        assert inventory.status_code == 200, inventory.text
        own, = (item for item in inventory.json()["data"]["items"]
                if (item["gateway_id"], item["workspace_id"]) == (node.gateway_id, node.workspace_id))
        assert own["connection_kind"] == "local"
        node.client.headers.update({
            "X-Backyard-Target-Gateway-Id": own["gateway_id"],
            "X-Backyard-Workspace-Id": own["workspace_id"],
        })
    hub_inventory = await hub.client.get("/api/gateway/workspaces")
    assert hub_inventory.status_code == 200, hub_inventory.text
    hub_items = hub_inventory.json()["data"]["items"]
    source_projection, = (item for item in hub_items
                          if (item["gateway_id"], item["workspace_id"]) == (source.gateway_id, source.workspace_id))
    assert source_projection["connection_kind"] == "remote_gateway"
    hub_local, = (item for item in hub_items
                  if (item["gateway_id"], item["workspace_id"]) == (hub.gateway_id, hub.workspace_id))
    assert hub_local["connection_kind"] == "local"
    source_owner = {"gateway_id": source.gateway_id, "workspace_id": source.workspace_id}
    hub_owner = {"gateway_id": hub.gateway_id, "workspace_id": hub.workspace_id}
    source_headers = {
        "X-Backyard-Target-Gateway-Id": source_owner["gateway_id"],
        "X-Backyard-Workspace-Id": source_owner["workspace_id"],
    }
    hub_headers = {
        "X-Backyard-Target-Gateway-Id": hub_owner["gateway_id"],
        "X-Backyard-Workspace-Id": hub_owner["workspace_id"],
    }
    inherited = "来源 B 主线程的共同历史。"
    child_only = "来源 B child 独有输入：目标必须继承这个 thread。"
    main_only = "来源 B main 后来的独有输入：不能混入 child 分支。"
    successor = "目标 C 沿来源 child 历史继续一次。"
    reply_text = "来源 child 验收固定回答"
    source_session_id = await create_session(source.client, "来源 B child 验收")
    await _send(source, source_session_id, inherited, model=model, reply=reply_text)
    main_response = await source.client.get(
        f"/api/v1/sessions/{source_session_id}/fork-source-point", params={"mode": "full_rollout_copy"},
    )
    assert main_response.status_code == 200, main_response.text
    main_point = main_response.json()["data"]
    child_request = {
        "idempotency_key": "prepare-real-source-child",
        "source_uri": main_point["source_uri"], "target_container_uri": main_point["child_container_uri"],
        "source_view_id": main_point["source_view_id"], "source_view_revision": main_point["source_view_revision"],
        "creation_kind": "new_child_thread", "mode": "full_rollout_copy",
    }
    child_response = await _post_fork(
        source, source_session_id, child_request, _fork_deadline(source, child_request, fork_deadlines),
        stage="source_child_setup_response",
    )
    assert child_response.status_code == 200, child_response.text
    source_child = child_response.json()["data"]
    source_thread_id = source_child["thread_id"]
    assert source_child["session"]["session_id"] == source_session_id
    assert parse_resource_uri(source_child["thread_uri"]).tail_segments == (source_session_id, "threads", source_thread_id)
    attachment_body = b"c" * FORK_TRANSFER_CHUNK_BYTES + b"d"
    await _send(source, source_session_id, child_only, thread_id=source_thread_id, attachments=_inline_attachment(attachment_body), model=model, reply=reply_text)
    await _send(source, source_session_id, main_only, model=model, reply=reply_text)
    point_response = await source.client.get(
        f"/api/v1/sessions/{source_session_id}/fork-source-point",
        params={"mode": "full_rollout_copy", "thread_id": source_thread_id},
    )
    assert point_response.status_code == 200, point_response.text
    point = point_response.json()["data"]
    (artifacts / "source-child-point.json").write_text(point_response.text)
    source_address = parse_resource_uri(point["source_uri"])
    assert source_address.tail_segments == (source_session_id, "threads", source_thread_id)
    assert len(point["resources"]) == 1
    attachment_source = point["resources"][0]
    assert attachment_source["availability"] == "available" and attachment_source["required_for_context"]
    target_parent = await create_session(target.client, "已有目标 C child") if creation_kind == "new_child_thread" else None
    child_session_node = await target.session_node(target_parent) if target_parent is not None else None
    target_container_thread = None
    if target_parent is not None:
        target_main = await target.client.get(f"/api/v1/sessions/{target_parent}/main-thread")
        assert target_main.status_code == 200, target_main.text
        target_container_thread = target_main.json()["data"]["thread_id"]
    request = {
        "idempotency_key": f"real-source-child-{creation_kind}",
        "source_uri": resource_display_uri(
            scope=source_address.scope, scope_id=source_address.scope_id, kind=source_address.kind,
            tail_segments=source_address.tail_segments, gateway_authority=source.gateway_id,
        ),
        "target_container_uri": resource_display_uri(
            scope="workspace", scope_id=target.workspace_id,
            kind="session",
            tail_segments=(target_parent, "threads", target_container_thread) if target_parent is not None else (),
            gateway_authority=target.gateway_id,
        ),
        "creation_kind": creation_kind, "mode": "full_rollout_copy",
        "source_view_id": point["source_view_id"], "source_view_revision": point["source_view_revision"],
        "resources": [{"resource_uri": attachment_source["resource_uri"], "action": "copy_snapshot"}],
    }
    (artifacts / "source-child-fork-request.json").write_text(json.dumps(request, ensure_ascii=False, indent=2) + "\n")
    before_rejections = await target.client.get("/api/v1/session-catalog/export")
    assert before_rejections.status_code == 200, before_rejections.text
    missing_request = {
        **request, "idempotency_key": f"missing-target-session-{creation_kind}", "creation_kind": "new_child_thread",
        "target_container_uri": resource_display_uri(
            scope="workspace", scope_id=target.workspace_id, kind="session",
            tail_segments=("ses_00000000400070008000000000000001",), gateway_authority=target.gateway_id,
        ),
    }
    missing = await _post_fork(
        target, source_session_id, missing_request,
        _fork_deadline(target, missing_request, fork_deadlines), stage="missing_target_http_response",
    )
    assert missing.status_code == 404, missing.text
    rejections = {"missing_session": missing.json()}
    rejected_keys = [missing_request["idempotency_key"]]
    for case, gateway_id, workspace_id, expected_code in (
        ("unknown_gateway", "gateway_unknown", target.workspace_id, "federation-unknown-peer"),
        ("missing_workspace", target.gateway_id, "00000000-0000-4000-8000-000000000099", "target_not_resolvable"),
    ):
        target_uri = workspace_session_inventory_uri(workspace_id, gateway_authority=gateway_id)
        rejected_key = f"source-child-{case}-{creation_kind}"
        rejected_keys.append(rejected_key)
        fork_target = {"gateway_id": gateway_id, "uri": target_uri, "fork_role": "target"}
        rejected = await hub.client.post("/api/gateway/federation/relay", json={
            "operation": "fork_target", "fork_target": fork_target,
            "body": {
                "source_gateway_id": hub.gateway_id, "fork_target": fork_target, "action": "create",
                "request": {**request, "idempotency_key": rejected_key, "creation_kind": "new_session_main", "target_container_uri": target_uri},
            },
        })
        assert rejected.status_code == 409, rejected.text
        assert rejected.json()["detail"]["code"] == expected_code, rejected.text
        rejections[case] = rejected.json()
    after_rejections = await target.client.get("/api/v1/session-catalog/export")
    assert after_rejections.status_code == 200, after_rejections.text
    before_catalog = before_rejections.json()["data"]
    after_catalog = after_rejections.json()["data"]
    # 每次读取都会更新权威确认时间。目录身份、revision、条目及其它同步字段仍应完全相同。
    for catalog in (before_catalog, after_catalog):
        catalog["sync"].pop("authoritative_confirmed_at")
    assert after_catalog == before_catalog
    for rejected_key in rejected_keys:
        rejected_operation = "fork-" + hashlib.sha256(rejected_key.encode()).hexdigest()
        assert _capture_record(source, rejected_operation) is None
        assert _capture_record(target, rejected_operation) is None
    (artifacts / "source-child-rejections.json").write_text(json.dumps(rejections, ensure_ascii=False, indent=2) + "\n")
    provider_requests_before_fork = _provider_call_count(model)
    key = "fork-" + hashlib.sha256(request["idempotency_key"].encode()).hexdigest()
    phase = "copy.target.prepared"
    activation = await hub.client.post(
        f"/api/gateway/workspaces/{source_projection['workspace_id']}/activate", headers=source_headers,
    )
    assert activation.status_code == 200, activation.text
    assert activation.json()["data"]["active_workspace"] == source_owner
    control.arm(key, phase)
    fork_call = asyncio.create_task(hub.client.post(
        f"/api/v1/sessions/{source_session_id}/fork-context", json=request,
        headers=source_headers,
    ))
    reached = asyncio.create_task(asyncio.to_thread(control.acknowledged, key, phase))
    deadline = _fork_deadline(target, request, fork_deadlines)
    try:
        done, _ = await deadline.wait(
            asyncio.wait((fork_call, reached), return_when=asyncio.FIRST_COMPLETED),
            "wait_for_phase_or_http_response",
        )
        if fork_call in done:
            early_response = await deadline.wait(fork_call, "http_response_before_phase")
            reached.cancel()
            pytest.fail(f"fork 在固定目标准备屏障前返回 HTTP {early_response.status_code}: {early_response.text}")
        await deadline.wait(reached, "phase_acknowledged")
        prepared = _creation_record(target, key, child_session_node)
        assert prepared["state"] == "preparing"
        switched = await hub.client.post(
            f"/api/gateway/workspaces/{hub_local['workspace_id']}/activate", headers=hub_headers,
        )
        assert switched.status_code == 200, switched.text
        assert switched.json()["data"]["active_workspace"] == hub_owner
        health = await hub.client.get("/api/gateway/health")
        assert health.status_code == 200, health.text
        assert health.json()["data"]["active_workspace"] == hub_owner
        (artifacts / "source-child-workspace-switch.json").write_text(json.dumps({
            "fixed_source_owner": source_owner, "activated_workspace": hub_owner,
            "prepared": prepared, "health": health.json(),
        }, ensure_ascii=False, indent=2) + "\n")
        deadline.set_stage("release_phase_barrier")
        control.release(key, phase)
        response = await deadline.wait(fork_call, "http_response_after_phase_release")
    finally:
        deadline.set_stage("cleanup_phase_barrier_and_client_task")
        control.release(key, phase)
        for task in (fork_call, reached):
            if not task.done():
                task.cancel()
        await asyncio.gather(fork_call, reached, return_exceptions=True)
    (artifacts / "source-child-fork-response.json").write_text(response.text)
    assert response.status_code == 200, response.text
    published = response.json()["data"]
    assert _provider_call_count(model) == provider_requests_before_fork
    assert published["export_release"] == {"state": "confirmed", "error": None}
    fork_deadlines.complete(deadline)
    assert published["source_uri"] == request["source_uri"]
    assert published["source_view_id"] == point["source_view_id"]
    assert published["source_view_revision"] == point["source_view_revision"]
    target_session_id, target_thread_id = published["session"]["session_id"], published["thread_id"]
    if target_parent is not None:
        assert target_session_id == target_parent
        assert target_thread_id not in {source_thread_id, target_container_thread}
    target_address = parse_resource_uri(published["thread_uri"])
    assert (target_address.gateway_authority, target_address.scope_id, target_address.tail_segments) == (
        target.gateway_id, target.workspace_id, (target_session_id, "threads", target_thread_id),
    )
    source_capture = _capture_record(source, key)
    target_capture = _capture_record(target, key)
    assert source_capture is not None and target_capture is not None
    assert source_capture["source_thread_id"] == target_capture["source_thread_id"] == source_thread_id
    assert source_capture["state"] == target_capture["state"] == "materialized"
    assert target_capture["target_thread_id"] == target_thread_id
    frozen = _creation_record(target, key, child_session_node)
    assert frozen["state"] == "published"
    assert (frozen["preimage_hash"], frozen["request_intent_json"]) == (prepared["preimage_hash"], prepared["request_intent_json"])
    claims = _attachment_claims(target, key)
    assert len(claims) == 1 and claims[0]["state"] == "committed"
    assert (claims[0]["target_session_id"], claims[0]["target_thread_id"]) == (target_session_id, target_thread_id)
    # 来源保留冻结导出事实；释放占用不删除 claim，也不能伪装成在来源发布了目标目录。
    source_claim, = _attachment_claims(source, key)
    assert (source_claim["state"], source_claim["export_released"]) == ("prepared", 1)
    assert claims[0]["export_released"] == 0
    immutable_claim_fields = (
        "claim_id", "copy_operation_id", "source_snapshot_id", "operation_preimage_hash", "preimage_hash",
        "source_attachment_id", "target_attachment_id", "target_session_id", "target_thread_id", "snapshot_json",
    )
    assert {name: source_claim[name] for name in immutable_claim_fields} == {
        name: claims[0][name] for name in immutable_claim_fields
    }
    assert (source_claim["source_snapshot_id"], source_claim["operation_preimage_hash"]) == (
        source_capture["snapshot_id"], source_capture["preimage_hash"],
    )
    assert source_claim["source_attachment_id"] != source_claim["target_attachment_id"]
    assert len(published["resources"]) == 1
    target_file_id = published["resources"][0]["target_uri"]
    target_file = parse_resource_uri(target_file_id)
    assert (target_file.scope_id, target_file.kind, target_file.tail_segments[1:]) == (target.workspace_id, "attachments", ("original", "content"))
    # 附件 URI 在每次跨端发布时重绑，先在发送端用原 scope 核对实收正文。
    source_profile = expected_replay_profile(
        source.workspace, gateway_id=source.gateway_id, workspace_id=source.workspace_id,
    ).identity()
    with (
        closing(AttachmentBlobStore(source.workspace)) as store,
        RolloutCheckpointSaver(source.workspace / ".bkyd/sessions", attachment_store=store) as saver,
    ):
        sent = read_retained_request_snapshots(saver._storage, source_session_id, source_thread_id)
        source_assemblies = {item.model_call_id: item.assembly_id for item in sent}
        source_frozen = {item.model_call_id: item.to_dict() for item in sent}
        assert len(source_assemblies) == 2
        assert_frozen_requests(
            saver, source_session_id, source_thread_id, assemblies=source_assemblies, frozen=source_frozen,
            captures={call: json.loads((model.artifacts / f"{call}.json").read_text()) for call in source_assemblies},
            provider_versions=dict.fromkeys(source_assemblies, source_profile),
        )
    lifecycle = {"source_offline": source.restart_backend("kill"), "target_cold_restart": target.restart_backend()}
    assert lifecycle["target_cold_restart"]["before_pid"] != lifecycle["target_cold_restart"]["after_pid"]
    (artifacts / "source-child-backend-lifecycle.json").write_text(json.dumps(lifecycle, ensure_ascii=False, indent=2) + "\n")
    bootstrap = await target.client.get(f"/api/v1/sessions/{target_session_id}/bootstrap")
    assert bootstrap.status_code == 200, bootstrap.text
    if target_parent is not None:
        history = await target.client.post(
            f"/api/v1/sessions/{target_session_id}/threads/{target_thread_id}/history", json={},
        )
    else:
        history = await target.client.get(f"/api/v1/sessions/{target_session_id}/messages")
    (artifacts / "source-child-cold-history.json").write_text(history.text)
    assert history.status_code == 200, history.text
    assert inherited in history.text and child_only in history.text and main_only not in history.text
    if target_parent is not None:
        assert history.json()["data"]["thread_id"] == target_thread_id
    attachment = await target.client.get(f"/api/v1/sessions/{target_session_id}/attachments/content", params={
        "file_id": target_file_id, "variant": "original",
    })
    assert attachment.status_code == 200, attachment.text
    assert attachment.content == attachment_body
    target_container = parse_resource_uri(request["target_container_uri"])
    alias_request = {**request, "target_container_uri": resource_display_uri(
        scope=target_container.scope, scope_id=target_container.scope_id,
        kind=target_container.kind, tail_segments=target_container.tail_segments,
    )}
    replay = await _post_fork(
        target, source_session_id, alias_request, _fork_deadline(target, alias_request, fork_deadlines),
        stage="completed_alias_idempotency_replay",
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"] == published
    assert _creation_record(target, key, child_session_node) == frozen
    assert _attachment_claims(target, key) == claims
    assert _provider_call_count(model) == provider_requests_before_fork
    await _send(target, target_session_id, successor, thread_id=target_thread_id, model=model, reply=reply_text)
    assert _provider_call_count(model) == provider_requests_before_fork + 1
    successor_wire = json.dumps(_provider_requests(model)[provider_requests_before_fork:], ensure_ascii=False)
    (artifacts / "source-child-successor-wire.json").write_text(successor_wire)
    assert inherited in successor_wire and child_only in successor_wire and successor in successor_wire
    assert main_only not in successor_wire
    assert target_file_id in successor_wire
    assert attachment_source["resource_uri"] not in successor_wire
    profile_by_session = {
        source_session_id: source_profile,
        target_session_id: expected_replay_profile(
            target.workspace, gateway_id=target.gateway_id, workspace_id=target.workspace_id,
        ).identity(),
    }

    # 真实执行取得目录关联后硬重启，由产品对账释放；来源保持离线，不手填待处理或恢复事实。
    resolver = get_session_path_resolver(target.workspace / ".bkyd/sessions")
    index = resolver.resolve_thread_node(target_session_id, target_thread_id) / "rollout/index.sqlite"
    with closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True)) as connection:
        assemblies = dict(connection.execute("SELECT model_call_id,assembly_id FROM model_calls"))
    assert source_assemblies.items() <= assemblies.items() and len(assemblies) == len(source_assemblies) + 1
    captures = {call: json.loads((model.artifacts / f"{call}.json").read_text()) for call in assemblies}
    # 已继承的调用沿用实际发送端；本轮续聊才应绑定目标工作区。
    provider_versions = {
        call: profile_by_session[capture["identity"]["session_id"]] for call, capture in captures.items()
    }
    target_attachment_id = target_file.tail_segments[0]
    assert claims[0]["target_attachment_id"] == target_attachment_id
    with closing(AttachmentBlobStore(target.workspace)) as store:
        saver = RolloutCheckpointSaver(target.workspace / ".bkyd/sessions", attachment_store=store)
        frozen_requests = {call: saver.get_context_assembly(
            target_session_id, target_thread_id, assembly_id=assembly,
        ).to_dict() for call, assembly in assemblies.items()}
        directory = store._catalog.get_directory(target_attachment_id)
        assert directory is not None and directory.availability == "available"
        working_copy = resolve_attachment_directory(store._attachments_root, directory.relative_locator)
        assert (working_copy / "original/content").read_bytes() == attachment_body
    rebuild_restart = target.restart_backend()
    assert source.backend.process.poll() is not None
    assert not working_copy.exists()
    with closing(AttachmentBlobStore(target.workspace)) as store:
        directory = store._catalog.get_directory(target_attachment_id)
        assert directory is not None and directory.availability == "released" and directory.release_pending == 0
        saver = RolloutCheckpointSaver(target.workspace / ".bkyd/sessions", attachment_store=store)
        assert_frozen_requests(saver, target_session_id, target_thread_id,
            assemblies=assemblies, frozen=frozen_requests, captures=captures, provider_versions=provider_versions,
            verified_imports=source_frozen)
    assert not working_copy.exists(), "重建冻结请求不能物化当前附件目录"
    rebuilt = await target.client.get("/api/v1/workspace/files/download", params={"path": target_file_id})
    assert rebuilt.status_code == 200 and rebuilt.content == attachment_body, rebuilt.text
    assert (working_copy / "original/content").read_bytes() == attachment_body
    assert _provider_call_count(model) == provider_requests_before_fork + 1
    (artifacts / "source-offline-target-working-copy-rebuild.json").write_text(json.dumps({
        "source_owner": source_owner, "target_uri": target_file_id, "restart": rebuild_restart,
        "request_hashes": {call: snapshot["request_hash"] for call, snapshot in frozen_requests.items()},
        "original_sha256": hashlib.sha256(attachment_body).hexdigest(),
    }, ensure_ascii=False, indent=2) + "\n")

    if creation_kind == "new_session_main":
        # 第二次跨端 fork 继承 C 已实际发送过本地 alias 的 assembly，不能只跳过第一代映射。
        next_point_response = await target.client.get(
            f"/api/v1/sessions/{target_session_id}/fork-source-point",
            params={"mode": "full_rollout_copy", "thread_id": target_thread_id},
        )
        assert next_point_response.status_code == 200, next_point_response.text
        next_point = next_point_response.json()["data"]
        hub.client.headers.update(hub_headers)
        next_request = {
            "idempotency_key": "second-cross-workspace-frozen-attachment",
            "source_uri": published["thread_uri"],
            "target_container_uri": workspace_session_inventory_uri(hub.workspace_id, gateway_authority=hub.gateway_id),
            "creation_kind": "new_session_main", "mode": "full_rollout_copy",
            "source_view_id": next_point["source_view_id"], "source_view_revision": next_point["source_view_revision"],
            "resources": [{"resource_uri": item["resource_uri"], "action": "copy_snapshot"} for item in next_point["resources"]],
        }
        next_response = await _post_fork(
            hub, target_session_id, next_request, _fork_deadline(hub, next_request, fork_deadlines),
            stage="second_cross_workspace_fork",
        )
        assert next_response.status_code == 200, next_response.text
        next_result = next_response.json()["data"]
        next_session, next_thread = next_result["session"]["session_id"], next_result["thread_id"]
        next_file_id = next_result["resources"][0]["target_uri"]
        assert next_file_id not in {target_file_id, attachment_source["resource_uri"]}
        target.restart_backend("kill")
        hub.restart_backend()
        assert source.backend.process.poll() is not None and target.backend.process.poll() is not None
        with RolloutCheckpointSaver(hub.workspace / ".bkyd/sessions") as saver:
            assert_frozen_requests(saver, next_session, next_thread,
                assemblies=assemblies, frozen=frozen_requests, captures=captures, provider_versions=provider_versions,
                verified_imports=frozen_requests)
        before_next = _provider_call_count(model)
        await _send(hub, next_session, "第二代目标继续使用本机附件。", thread_id=next_thread, model=model, reply=reply_text)
        assert _provider_call_count(model) == before_next + 1
        next_wire = json.dumps(_provider_requests(model)[before_next:], ensure_ascii=False)
        assert next_file_id in next_wire and target_file_id not in next_wire
        assert attachment_source["resource_uri"] not in next_wire
        next_original = await hub.client.get("/api/v1/workspace/files/download", params={"path": next_file_id})
        assert next_original.status_code == 200 and next_original.content == attachment_body
        (artifacts / "second-cross-workspace-frozen-attachment.json").write_text(json.dumps({
            "fork": next_result, "request_hashes": {call: value["request_hash"] for call, value in frozen_requests.items()},
            "successor_wire": json.loads(next_wire), "source_backends_offline": True,
        }, ensure_ascii=False, indent=2) + "\n")


def _creation_record(node: CommunicationNode, key: str, child_session_node: Path | None) -> dict[str, object]:
    if child_session_node is None:
        database = node.workspace / ".bkyd/navigation/session-catalog.sqlite"
        table, key_column = "session_creation_records", "session_creation_idempotency_key"
    else:
        database = child_session_node / "session-control.sqlite"
        table, key_column = "thread_creation_records", "thread_creation_idempotency_key"
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(f"SELECT * FROM {table} WHERE {key_column}=?", (key,)).fetchall()
    assert len(rows) == 1
    return dict(rows[0])


def _capture_record(node: CommunicationNode, key: str) -> dict[str, object] | None:
    database = node.workspace / ".bkyd/navigation/session-catalog.sqlite"
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute("SELECT * FROM fork_source_captures WHERE copy_operation_id=?", (key,)).fetchone()
    return dict(row) if row is not None else None


@pytest.mark.asyncio
@pytest.mark.parametrize(("creation_kind", "source_recovery"), [
    ("new_session_main", "incomplete"),
    ("new_child_thread", "incomplete"),
    ("new_session_main", "transport_unavailable"),
])
async def test_real_partial_source_capture_recovery_preserves_owner_error(
    transfer_triad, creation_kind: str, source_recovery: str,
):
    nodes, model, artifacts, control, fork_deadlines = transfer_triad
    source, target = nodes["b"], nodes["c"]
    reply_text = "来源已持久化，等待真实跨 Gateway fork"
    source_session_id = await create_session(source.client, "未完成来源 capture")
    await _send(source, source_session_id, "来源正文必须保持可读", attachments=_inline_attachment(b"partial-source"), model=model, reply=reply_text)
    point_response = await source.client.get(
        f"/api/v1/sessions/{source_session_id}/fork-source-point", params={"mode": "full_rollout_copy"},
    )
    assert point_response.status_code == 200, point_response.text
    point = point_response.json()["data"]
    source_address = parse_resource_uri(point["source_uri"])
    child_session_id = None
    child_session_node = None
    if creation_kind == "new_child_thread":
        child_session_id = await create_session(target.client, "保留既有目标 Session")
        child_session_node = await target.session_node(child_session_id)
    request = {
        "source_uri": resource_display_uri(
            scope=source_address.scope, scope_id=source_address.scope_id, kind=source_address.kind,
            tail_segments=source_address.tail_segments, gateway_authority=source.gateway_id,
        ),
        "target_container_uri": resource_display_uri(
            scope="workspace", scope_id=target.workspace_id, kind="session",
            tail_segments=(child_session_id,) if child_session_id is not None else (), gateway_authority=target.gateway_id,
        ),
        "creation_kind": creation_kind, "mode": "full_rollout_copy",
        "source_view_id": point["source_view_id"], "source_view_revision": point["source_view_revision"],
        "idempotency_key": f"partial-{creation_kind}-{source_recovery}",
        "resources": [{"resource_uri": item["resource_uri"], "action": "copy_snapshot"} for item in point["resources"]],
    }
    (artifacts / "fork-request.json").write_text(json.dumps(request, ensure_ascii=False, indent=2) + "\n")
    key = "fork-" + hashlib.sha256(request["idempotency_key"].encode()).hexdigest()
    first_request_id = f"req-partial-{creation_kind}-{source_recovery}"
    phase = "copy.source.partial"
    control.arm(key, phase)
    deadline = _fork_deadline(target, request, fork_deadlines)
    provider_requests = _provider_call_count(model)
    fork_call = asyncio.create_task(target.client.post(
        f"/api/v1/sessions/{source_session_id}/fork-context", json=request, headers={"X-Request-ID": first_request_id},
    ))
    reached = asyncio.create_task(asyncio.to_thread(control.acknowledged, key, phase))
    lifecycle = {}
    stderr_path = Path(target.backend.stderr_file.name)
    try:
        done, _ = await deadline.wait(
            asyncio.wait((fork_call, reached), return_when=asyncio.FIRST_COMPLETED), "wait_for_partial_source_capture",
        )
        if fork_call in done:
            response = await deadline.wait(fork_call, "unexpected_response_before_partial_capture")
            pytest.fail(f"fork 未到来源 partial 窗口即返回 HTTP {response.status_code}: {response.text}")
        await deadline.wait(reached, "partial_source_capture_acknowledged")
        frozen = _creation_record(target, key, child_session_node)
        target_before = _capture_record(target, key)
        source_before = _capture_record(source, key)
        assert frozen["state"] == "preparing" and frozen["fork_delivery_request_id"] == first_request_id
        assert target_before is not None and source_before is not None
        for capture in (source_before, target_before):
            assert capture["state"] == "preparing" and capture["snapshot_sha256"] is None and capture["marker_sha256"] is None
        assert target_before["export_release_state"] == "pending"
        source_root = source.workspace / ".bkyd/navigation" / source_before["snapshot_relative_locator"]
        target_root = target.workspace / ".bkyd/navigation" / target_before["snapshot_relative_locator"]
        assert (source_root / source_session_id / "rollout").is_dir()
        assert not (source_root / "captured.json").exists() and not target_root.exists()
        (artifacts / "frozen-before-interruption.json").write_text(json.dumps({
            "creation": frozen, "source": source_before, "target": target_before,
        }, ensure_ascii=False, indent=2) + "\n")

        # 两端只中断本 fixture 的真实 Popen；私有 artifact 保留原 owner preparing 事实。
        deadline.set_stage("interrupt_target_before_source_http_failure")
        lifecycle["target_kill"] = target.restart_backend("kill")
        deadline.set_stage("interrupt_source_before_captured_marker")
        lifecycle["source_kill"] = source.restart_backend("kill")
        control.release(key, phase)
        interrupted = await deadline.wait(fork_call, "interrupted_fork_http_response")
        (artifacts / "interrupted-response.json").write_text(interrupted.text)
        assert interrupted.status_code >= 400, interrupted.text
        assert _creation_record(target, key, child_session_node) == frozen

        if source_recovery == "incomplete":
            lifecycle["source_start"] = await deadline.wait(asyncio.to_thread(source.restart_backend, "start"), "restart_partial_source_owner")
        stderr_offset = stderr_path.stat().st_size
        if source_recovery == "transport_unavailable":
            with pytest.raises(RuntimeError, match="后端进程提前退出"):
                await deadline.wait(asyncio.to_thread(target.restart_backend, "start"), "reject_unknown_source_transport_during_startup")
            failed_startup = stderr_path.read_bytes()[stderr_offset:].decode()
            (artifacts / "unknown-transport-startup.stderr.log").write_text(failed_startup)
            assert "Gateway 上下文查询失败" in failed_startup and "path=/api/gateway/federation/relay" in failed_startup
            assert "fork startup 已中止未完成 capture" not in failed_startup
            aborted_pending = _capture_record(target, key)
            assert aborted_pending["state"] == "aborted" and aborted_pending["export_release_state"] == "pending"
            assert aborted_pending["export_release_error"]
            lifecycle["source_start"] = await deadline.wait(asyncio.to_thread(source.restart_backend, "start"), "restore_source_after_loud_transport_failure")
        lifecycle["target_start"] = await deadline.wait(asyncio.to_thread(target.restart_backend, "start"), "recover_target_through_real_gateway_relay")
        if source_recovery == "incomplete":
            startup_log = stderr_path.read_bytes()[stderr_offset:].decode()
            (artifacts / "incomplete-source-startup.stderr.log").write_text(startup_log)
            assert "fork startup 已中止未完成 capture" in startup_log
        else:
            # 原失败已明确中止 creation；重试只确认真实来源释放，不重新创建目标。
            replay = await deadline.wait(target.client.post(
                f"/api/v1/sessions/{source_session_id}/fork-context", json=request,
            ), "confirm_aborted_operation_export_release")
            (artifacts / "aborted-operation-replay.json").write_text(replay.text)
            assert replay.status_code == 500, replay.text

        aborted = _creation_record(target, key, child_session_node)
        target_after = _capture_record(target, key)
        source_after = _capture_record(source, key)
        assert aborted["state"] == "aborted"
        identity_fields = ("preimage_hash", "request_intent_json", "fork_delivery_request_id",
                           "main_thread_id" if child_session_node is None else "child_thread_id")
        assert {field: aborted[field] for field in identity_fields} == {field: frozen[field] for field in identity_fields}
        assert source_after["state"] == target_after["state"] == "aborted"
        assert target_after["export_release_state"] == "confirmed" and target_after["export_release_error"] is None
        receipt = json.loads(target_after["export_release_receipt_json"])
        assert receipt == {field: value for field, value in source_after.items() if not field.startswith("export_release_")}
        for before, after in ((source_before, source_after), (target_before, target_after)):
            assert {field: after[field] for field in ("copy_operation_id", "creation_key", "request_json", "preimage_hash", "snapshot_id", "snapshot_relative_locator")} == {
                field: before[field] for field in ("copy_operation_id", "creation_key", "request_json", "preimage_hash", "snapshot_id", "snapshot_relative_locator")
            }
            assert after["snapshot_sha256"] is None and after["marker_sha256"] is None
        assert not source_root.exists() and not target_root.exists()
        assert _attachment_claims(source, key) == _attachment_claims(target, key) == []
        if child_session_node is None:
            visible = await deadline.wait(target.client.get("/api/v1/session-catalog/export"), "verify_aborted_session_invisible")
            assert visible.status_code == 200, visible.text
            assert target_after["target_session_id"] not in {item["node_id"] for item in visible.json()["data"]["items"]}
        else:
            with sqlite3.connect((child_session_node / "session-control.sqlite").as_uri() + "?mode=ro", uri=True) as connection:
                assert connection.execute("SELECT thread_id FROM thread_catalog WHERE thread_id=?", (target_after["target_thread_id"],)).fetchall() == []

        lifecycle["source_offline"] = source.restart_backend("kill")
        lifecycle["target_second_start"] = await deadline.wait(asyncio.to_thread(target.restart_backend), "idempotent_aborted_startup_source_offline")
        assert _creation_record(target, key, child_session_node) == aborted
        assert _capture_record(target, key) == target_after and _capture_record(source, key) == source_after
        assert _provider_call_count(model) == provider_requests
        (artifacts / "terminal-owner-records.json").write_text(json.dumps({
            "creation": aborted, "source": source_after, "target": target_after,
        }, ensure_ascii=False, indent=2) + "\n")
        deadline.complete()
    finally:
        control.release(key, phase)
        for task in (fork_call, reached):
            if not task.done():
                task.cancel()
        await asyncio.gather(fork_call, reached, return_exceptions=True)
        (artifacts / "backend-lifecycle.json").write_text(json.dumps(lifecycle, ensure_ascii=False, indent=2) + "\n")


@pytest.mark.asyncio
@pytest.mark.parametrize("creation_kind", ["new_session_main", "new_child_thread"])
@pytest.mark.parametrize("failure_window", ["prepared_before_capture", "source_release_reply_lost", "attachment_staged_marker_lost"])
async def test_real_fork_delivery_trace_survives_owner_failure(
    transfer_triad, creation_kind: str, failure_window: str,
):
    nodes, model, artifacts, control, fork_deadlines = transfer_triad
    source, target = nodes["b"], nodes["c"]
    original = "来源 B 的真实输入：恢复后正文必须继续由 C 本地读取。"
    successor = "目标 C 的新输入：使用原分支 thread 的继承历史。"
    reply_text = "确定性恢复验收回应"
    source_session_id = await create_session(source.client, "故障验收来源 B")
    attachment_body = b"x" * FORK_TRANSFER_CHUNK_BYTES + b"y"
    await _send(source, source_session_id, original, attachments=_inline_attachment(attachment_body), model=model, reply=reply_text)
    point_response = await source.client.get(
        f"/api/v1/sessions/{source_session_id}/fork-source-point", params={"mode": "full_rollout_copy"},
    )
    assert point_response.status_code == 200, point_response.text
    (artifacts / "source-point.json").write_text(point_response.text)
    point = point_response.json()["data"]
    assert len(point["resources"]) == 1
    attachment_source = point["resources"][0]
    assert attachment_source["availability"] == "available" and attachment_source["required_for_context"]
    source_address = parse_resource_uri(point["source_uri"])
    child_session_id = None
    child_session_node = None
    if creation_kind == "new_child_thread":
        child_session_id = await create_session(target.client, "已有目标 C")
        child_session_node = await target.session_node(child_session_id)
    request = {
        "source_uri": resource_display_uri(
            scope=source_address.scope, scope_id=source_address.scope_id, kind=source_address.kind,
            tail_segments=source_address.tail_segments, gateway_authority=source.gateway_id,
        ),
        "target_container_uri": resource_display_uri(
            scope="workspace", scope_id=target.workspace_id,
            kind="session",
            tail_segments=(child_session_id,) if child_session_id is not None else (),
            gateway_authority=target.gateway_id,
        ),
        "creation_kind": creation_kind, "mode": "full_rollout_copy",
        "source_view_id": point["source_view_id"], "source_view_revision": point["source_view_revision"],
        "idempotency_key": f"trace-{failure_window}-{creation_kind}", "title": "冻结 Trace 的目标 C",
        "resources": [{"resource_uri": attachment_source["resource_uri"], "action": "copy_snapshot"}],
    }
    (artifacts / "fork-request.json").write_text(json.dumps(request, ensure_ascii=False, indent=2) + "\n")
    key = "fork-" + hashlib.sha256(request["idempotency_key"].encode()).hexdigest()
    first_request_id = f"req-first-{failure_window}-{creation_kind}"
    phase = {"prepared_before_capture": "copy.target.prepared",
             "source_release_reply_lost": "copy.source.released",
             "attachment_staged_marker_lost": "copy.attachments.import_staged"}[failure_window]
    control.arm(key, phase)
    deadline = _fork_deadline(target, request, fork_deadlines)
    provider_requests_before_fork = _provider_call_count(model)
    fork_call = asyncio.create_task(target.client.post(
        f"/api/v1/sessions/{source_session_id}/fork-context", json=request,
        headers={"X-Request-ID": first_request_id},
    ))
    reached = asyncio.create_task(asyncio.to_thread(control.acknowledged, key, phase))
    try:
        done, _ = await deadline.wait(
            asyncio.wait((fork_call, reached), return_when=asyncio.FIRST_COMPLETED),
            "wait_for_failure_phase_or_http_response",
        )
        if fork_call in done:
            early_response = await deadline.wait(fork_call, "http_response_before_failure_phase")
            (artifacts / "response-before-failure-window.json").write_text(early_response.text)
            pytest.fail(f"fork 在故障窗口前返回 HTTP {early_response.status_code}: {early_response.text}")
        await deadline.wait(reached, "failure_phase_acknowledged")
        frozen = _creation_record(target, key, child_session_node)
        (artifacts / "creation-before-failure.json").write_text(json.dumps(frozen, ensure_ascii=False, indent=2) + "\n")
        assert frozen["fork_delivery_request_id"] == first_request_id
        assert frozen["request_intent_json"] is not None
        lifecycle = {}
        if failure_window in {"prepared_before_capture", "attachment_staged_marker_lost"}:
            assert frozen["state"] == "preparing"
            if failure_window == "prepared_before_capture":
                assert _capture_record(target, key) is None
            else:
                target_capture = _capture_record(target, key)
                (staged_claim,) = _attachment_claims(target, key)
                assert staged_claim["state"] == "prepared"
                snapshot = json.loads(staged_claim["snapshot_json"])
                database = target.workspace / ".bkyd/attachments/catalog.sqlite"
                with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
                    (locator,) = connection.execute("SELECT relative_locator FROM attachment_directories WHERE attachment_id=?", (snapshot["target_attachment_id"],)).fetchone()
                staged = resolve_attachment_directory(target.workspace / ".bkyd/attachments", locator) / "original/content"
                assert staged.read_bytes() == attachment_body
                assert target_capture["snapshot_sha256"] is None and target_capture["marker_sha256"] is None
            deadline.set_stage("kill_target_backend_before_capture")
            lifecycle["target_kill"] = target.restart_backend("kill")
            deadline.set_stage("release_phase_barrier")
            control.release(key, phase)
            response = await deadline.wait(fork_call, "interrupted_http_response")
            assert response.status_code >= 400, response.text
            (artifacts / "interrupted-response.json").write_text(response.text)
            if failure_window == "attachment_staged_marker_lost":
                # 关键状态均由真实 POST 创建；只在进程终止后注入 marker 丢失故障。
                assert staged.read_bytes() == attachment_body
                marker = target.workspace / ".bkyd/navigation" / target_capture["snapshot_relative_locator"] / "captured.json"
                marker.unlink()
            deadline.set_stage("restart_target_backend_for_recovery")
            lifecycle["target_start"] = target.restart_backend("start")
            assert lifecycle["target_kill"]["before_pid"] != lifecycle["target_start"]["after_pid"]
        else:
            assert frozen["state"] == "published"
            released = _capture_record(source, key)
            assert released is not None
            assert released["state"] == "materialized"
            capture_root = source.workspace / ".bkyd/navigation" / released["snapshot_relative_locator"]
            assert not capture_root.exists() and not capture_root.is_symlink()
            (released_claim,) = _attachment_claims(source, key)
            assert (released_claim["state"], released_claim["export_released"]) == ("prepared", 1)
            (artifacts / "source-release-before-lost-reply.json").write_text(json.dumps(released, ensure_ascii=False, indent=2) + "\n")
            deadline.set_stage("kill_source_backend_after_release")
            lifecycle["source_kill_after_release"] = source.restart_backend("kill")
            deadline.set_stage("release_phase_barrier")
            control.release(key, phase)
            response = await deadline.wait(fork_call, "pending_release_http_response")
            (artifacts / "pending-release-response.json").write_text(response.text)
            assert response.status_code == 200, response.text
            assert response.json()["data"]["export_release"]["state"] == "pending"
            result = response.json()["data"]
            detail = result["export_release"]["error"]
            assert all(value in detail for value in (
                f"operation_id={key}", f"session_id={result['session']['session_id']}",
                f"thread_id={result['thread_id']}", "stage=source_export_release",
                "error=WorkspaceSessionContextAccessError",
            ))
            assert all(str(node.workspace) not in response.text for node in nodes.values())
            pending_capture = _capture_record(target, key)
            assert pending_capture["export_release_state"] == "pending"
            assert pending_capture["export_release_error"] == detail
            deadline.set_stage("restart_source_backend_for_release_recovery")
            lifecycle["source_start"] = source.restart_backend("start")
            deadline.set_stage("restart_target_backend_for_release_recovery")
            lifecycle["target_release_recovery"] = target.restart_backend()
            assert lifecycle["target_release_recovery"]["before_pid"] != lifecycle["target_release_recovery"]["after_pid"]
    finally:
        deadline.set_stage("cleanup_phase_barrier_and_client_task")
        control.release(key, phase)
        for task in (fork_call, reached):
            if not task.done():
                task.cancel()
        await asyncio.gather(fork_call, reached, return_exceptions=True)

    if failure_window == "attachment_staged_marker_lost":
        aborted = _creation_record(target, key, child_session_node)
        assert aborted["state"] == "aborted"
        thread_field = "child_thread_id" if child_session_id is not None else "main_thread_id"
        for field in ("preimage_hash", "request_intent_json", "fork_delivery_request_id", thread_field):
            assert aborted[field] == frozen[field]
        (settled_claim,) = _attachment_claims(target, key)
        assert settled_claim == {**staged_claim, "state": "aborted"}
        assert not staged.exists()
        assert _capture_record(target, key)["state"] == "aborted"
        assert _attachment_claims(source, key) == []
        assert _provider_call_count(model) == provider_requests_before_fork
        lifecycle["target_second_start"] = await deadline.wait(asyncio.to_thread(target.restart_backend), "retry_terminal_staging_cleanup")
        assert _creation_record(target, key, child_session_node) == aborted
        assert _attachment_claims(target, key) == [settled_claim] and not staged.exists()
        original_content = await deadline.wait(source.client.get(
            f"/api/v1/sessions/{source_session_id}/attachments/content",
            params={"file_id": attachment_source["resource_uri"], "variant": "original"},
        ), "source_attachment_survives_target_abort")
        assert original_content.status_code == 200 and original_content.content == attachment_body
        (artifacts / "aborted-import-staging.json").write_text(json.dumps({
            "creation": aborted, "claim": settled_claim, "staging": str(staged), "staging_exists": staged.exists(),
        }, ensure_ascii=False, indent=2) + "\n")
        (artifacts / "backend-lifecycle.json").write_text(json.dumps(lifecycle, ensure_ascii=False, indent=2) + "\n")
        deadline.complete()
        return

    retry = await _post_fork(
        target, source_session_id, request, deadline, stage="same_operation_recovery_retry",
        headers={"X-Request-ID": "req-new-http-delivery-after-recovery"},
    )
    (artifacts / "recovered-response.json").write_text(retry.text)
    assert retry.status_code == 200, retry.text
    published = retry.json()["data"]
    assert retry.headers["x-request-id"] == "req-new-http-delivery-after-recovery"
    assert published["session"]["workspace_id"] == target.workspace_id
    assert published["export_release"] == {"state": "confirmed", "error": None}
    deadline.last_stage = "operation_completed"
    target_session_id = published["session"]["session_id"]
    thread_field = "child_thread_id" if child_session_id is not None else "main_thread_id"
    assert published["thread_id"] == frozen[thread_field]
    assert target_session_id == (child_session_id if child_session_id is not None else frozen["session_id"])
    address = parse_resource_uri(published["thread_uri"])
    assert address.gateway_authority == target.gateway_id
    assert address.scope_id == target.workspace_id
    assert address.tail_segments == (target_session_id, "threads", published["thread_id"])
    identity_fields = ("preimage_hash", "request_intent_json", "fork_delivery_request_id", thread_field)
    recovered = _creation_record(target, key, child_session_node)
    assert recovered["state"] == "published"
    assert {name: recovered[name] for name in identity_fields} == {name: frozen[name] for name in identity_fields}
    assert _provider_call_count(model) == provider_requests_before_fork
    assert len(published["resources"]) == 1
    attachment_result = published["resources"][0]
    assert attachment_result["resource_uri"] == attachment_source["resource_uri"]
    assert attachment_result["action"] == "copy_snapshot" and attachment_result["availability"] == "available"
    target_file_id = attachment_result["target_uri"]
    target_file = parse_resource_uri(target_file_id)
    assert (target_file.scope_id, target_file.kind, target_file.tail_segments[1:]) == (target.workspace_id, "attachments", ("original", "content"))
    (source_claim,) = _attachment_claims(source, key)
    # 回执仍可用于幂等恢复，但来源端的这一笔导出不再保活附件。
    assert (source_claim["state"], source_claim["export_released"]) == ("prepared", 1)
    target_claims = _attachment_claims(target, key)
    assert len(target_claims) == 1 and target_claims[0]["state"] == "committed"
    frozen_claim_fields = source_claim.keys() - {"state", "export_released", "created_at", "updated_at"}
    assert {field: source_claim[field] for field in frozen_claim_fields} == {
        field: target_claims[0][field] for field in frozen_claim_fields
    }
    if failure_window == "source_release_reply_lost":
        assert source_claim == {**released_claim, "updated_at": source_claim["updated_at"]}
    assert (target_claims[0]["target_session_id"], target_claims[0]["target_thread_id"]) == (
        target_session_id, published["thread_id"],
    )

    lifecycle["source_offline"] = source.restart_backend("kill")
    lifecycle["target_cold_restart"] = target.restart_backend()
    assert lifecycle["target_cold_restart"]["before_pid"] != lifecycle["target_cold_restart"]["after_pid"]
    (artifacts / "backend-lifecycle.json").write_text(json.dumps(lifecycle, ensure_ascii=False, indent=2) + "\n")
    bootstrap = await target.client.get(f"/api/v1/sessions/{target_session_id}/bootstrap")
    (artifacts / "cold-bootstrap.json").write_text(bootstrap.text)
    assert bootstrap.status_code == 200, bootstrap.text
    if child_session_id is not None:
        messages = await target.client.post(
            f"/api/v1/sessions/{target_session_id}/threads/{published['thread_id']}/history", json={},
        )
    else:
        messages = await target.client.get(f"/api/v1/sessions/{target_session_id}/messages")
    (artifacts / "cold-history.json").write_text(messages.text)
    assert messages.status_code == 200, messages.text
    if child_session_id is not None:
        assert messages.json()["data"]["thread_id"] == published["thread_id"]
    assert original in messages.text
    attachment_response = await target.client.get(f"/api/v1/sessions/{target_session_id}/attachments/content", params={
        "file_id": target_file_id, "variant": "original",
    })
    assert attachment_response.status_code == 200, attachment_response.text
    assert attachment_response.content == attachment_body
    (artifacts / "cold-target-attachment.txt").write_bytes(attachment_response.content)
    offline_retry = await _post_fork(
        target, source_session_id, request, _fork_deadline(target, request, fork_deadlines),
        stage="completed_idempotency_replay_source_offline",
        headers={"X-Request-ID": "req-third-http-delivery-source-offline"},
    )
    (artifacts / "offline-retry.json").write_text(offline_retry.text)
    assert offline_retry.status_code == 200, offline_retry.text
    repeated = offline_retry.json()["data"]
    assert repeated["session"]["session_id"] == target_session_id
    assert repeated["thread_id"] == published["thread_id"]
    assert repeated["thread_uri"] == published["thread_uri"]
    assert repeated["export_release"] == published["export_release"]
    assert repeated["resources"] == published["resources"]
    assert _attachment_claims(target, key) == target_claims
    cold_record = _creation_record(target, key, child_session_node)
    assert {name: cold_record[name] for name in identity_fields} == {name: frozen[name] for name in identity_fields}
    assert _provider_call_count(model) == provider_requests_before_fork
    await _send(target, target_session_id, successor, thread_id=published["thread_id"], model=model, reply=reply_text)
    assert _provider_call_count(model) == provider_requests_before_fork + 1
    successor_wire = json.dumps(_provider_requests(model)[provider_requests_before_fork:], ensure_ascii=False)
    assert original in successor_wire
    assert successor in successor_wire
