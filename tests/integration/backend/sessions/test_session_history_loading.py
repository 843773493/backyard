from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import commentjson
import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.core.checkpoint_config import build_checkpoint_config
from app.core.execution_admission_context import execution_admission_scope
from app.core.path_utils import get_session_path_resolver
from app.core.resource_uri import session_artifact_uri
from app.core.session_thread_context import session_thread_owner_scope
from app.core.workspace_identity import read_workspace_id
from app.domain.itemized.execution_admission import InternalExecutionIntent
from app.domain.itemized.identity.item_projection import (
    ItemProjectionIdentity,
)
from app.domain.itemized.records import CanonicalItemRecord, user_input_payload
from app.prompting import PromptSection, internal_message_factory
from app.schemas.internal_v2.turn import TurnHistoryLoadRequest
from app.services.infrastructure.rollout_context.checkpoint.codec.metadata import (
    message_annotations,
)
from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
    LangChainMessageCodec,
)
from app.services.infrastructure.rollout_context.checkpoint.reader import (
    RolloutContextReader,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.store import RolloutContextStore
from app.services.infrastructure.rollout_history.reader import RolloutHistoryReader
from tests.support.api_helpers import (
    checkpoint_fixture,
    create_session,
    wait_for_opened_message,
    with_message_run_operation_id,
)
from tests.support.communication.cases import (
    FederatedCommunicationCase,
    _completed,
)
from tests.support.communication.cases import (
    communication_triad as communication_triad,  # noqa: PLC0414
)
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import LOCAL_TOKEN_HEADERS
from tests.support.rollout.fixture_output import commit_fixture_output
from tests.support.rollout.view_mutations import mutate_view_members
from tests.support.workspaces import install_test_workspace_config


@pytest.fixture(scope="module")
def integration_backend_port(request: pytest.FixtureRequest) -> int:
    return integration_ports_for_file(Path(request.node.fspath)).port(37)


def _turn_messages(
    turn_index: int,
    *,
    tool_result_size: int = 0,
    tool_count: int = 1,
    tool_argument_size: int = 0,
) -> list[object]:
    turn_id = f"job-{turn_index:04d}"
    created_at = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=turn_index)
    stamp = created_at.isoformat()
    user = HumanMessage(
        id=f"user-{turn_index:04d}",
        content=f"用户问题 {turn_index}",
        response_metadata={
            "message_id": f"user-{turn_index:04d}",
            "created_at": stamp,
            "updated_at": stamp,
            "message_metadata": {"turn_id": turn_id, "job_id": f"history-job:{turn_id}"},
        },
    )
    call = AIMessage(
        id=f"assistant-tool-{turn_index:04d}",
        content=[
            {
                "type": "text",
                "text": f"我先检查第 {turn_index} 轮 fixture",
            }
        ],
        tool_calls=[
            {
                "name": "read_fixture",
                "args": {
                    "path": "文" * tool_argument_size if tool_argument_size else f"fixture/{turn_index:04d}"
                    f"{'-' + str(index) if tool_count > 1 else ''}.json"
                },
                "id": f"call-{turn_index:04d}"
                f"{'-' + str(index) if tool_count > 1 else ''}",
            }
            for index in range(tool_count)
        ],
        response_metadata={"model_call_id": f"model-call-{turn_index:04d}"},
    )
    results = []
    for index in range(tool_count):
        result_content = json.dumps(
            {"turn": turn_index, "tool": index, "result": "fixture result"},
            ensure_ascii=False,
        )
        if tool_result_size:
            result_content = "x" * tool_result_size
        results.append(
            ToolMessage(
                id=f"tool-result-{turn_index:04d}"
                f"{'-' + str(index) if tool_count > 1 else ''}",
                content=result_content,
                name="read_fixture",
                response_metadata={"model_call_id": f"model-call-{turn_index:04d}"},
                tool_call_id=f"call-{turn_index:04d}"
                f"{'-' + str(index) if tool_count > 1 else ''}",
            )
        )
    final = AIMessage(
        id=f"assistant-final-{turn_index:04d}",
        content=[
            {
                "type": "reasoning",
                "content": [
                    {
                        "type": "reasoning_text",
                        "text": f"检查问题 {turn_index}",
                    }
                ],
                **(
                    {
                        "encrypted_content": f"encrypted-{turn_index:04d}"
                    }
                    if turn_index % 5 == 0
                    else {}
                ),
            },
            {
                "type": "reasoning",
                "summary": [
                    {
                        "type": "summary_text",
                        "text": f"Provider 摘要 {turn_index}",
                    }
                ],
            },
            {
                "type": "text",
                "text": f"模型最终响应 {turn_index}",
            },
        ],
        response_metadata={
            "created_at": stamp,
            "updated_at": stamp,
            "phase": "final_answer",
        },
    )
    return [user, call, *results, final]


@contextmanager
def _history_user_execution(
    prepare_execution,
    saver: RolloutCheckpointSaver,
    session_id: str,
    user: HumanMessage,
    turn_id: str,
    *,
    execution_id: str | None = None,
) -> Iterator[None]:
    """经真实用户准入绑定历史 fixture 的 checkpoint writer。"""
    owner = saver.forks.source.resolve_main_thread_owner(session_id)
    payload = user_input_payload(user.content, user.response_metadata.get("attachments"))
    if execution_id is None:
        execution_id = f"history-execution:{turn_id}"
    saver.accept_turn(
        session_id,
        thread_id=owner.thread_id,
        accepted_ingress_id=user.id,
        acceptance_idempotency_key=f"history-acceptance:{user.id}",
        job_id=f"history-job:{turn_id}",
        admission_idempotency_key=f"history-admission:{turn_id}",
        turn_id=turn_id,
        root_item_id=f"item-{user.id}",
        payload=payload,
        payload_kind="text" if isinstance(payload, str) else "structured_content",
        initial_execution_id=execution_id,
        extensions=message_annotations(user.response_metadata),
    )
    admission = saver.execution_admission(
        session_id, thread_id=owner.thread_id, execution_id=execution_id
    )
    with (
        session_thread_owner_scope(owner, langgraph_thread_id=owner.thread_id),
        execution_admission_scope(admission, langgraph_thread_id=owner.thread_id),
    ):
        prepare_execution(saver, key=f"history-create:{execution_id}")
        yield


def _seed_rollout(
    prepare_execution,
    workspace_root: Path,
    session_id: str,
    *,
    count: int,
    tool_result_size: int = 0,
    tool_count: int = 1,
    tool_argument_size: int = 0,
) -> Path:
    sessions_dir = workspace_root / ".bkyd" / "sessions"
    saver = RolloutCheckpointSaver(sessions_dir)
    thread_id = saver._storage.storage.main_thread_id(session_id)
    config = build_checkpoint_config(thread_id)
    all_messages: list[object] = []
    for turn_index in range(1, count + 1):
        messages = _turn_messages(
            turn_index, tool_result_size=tool_result_size, tool_count=tool_count,
            tool_argument_size=tool_argument_size,
        )
        turn_id = f"job-{turn_index:04d}"
        all_messages.extend(messages)
        with _history_user_execution(
            prepare_execution, saver, session_id, messages[0], turn_id,
            execution_id=f"execution-{turn_index:04d}",
        ):
            commit_fixture_output(saver, messages=all_messages)
            checkpoint = checkpoint_fixture(
                f"checkpoint-{turn_index:04d}", all_messages,
                channel_version=turn_index,
            )
            config = saver.put(
                config,
                checkpoint,
                {"source": "deterministic-rollout-stub", "turn": turn_index},
                checkpoint["channel_versions"],
            )
    resolver = get_session_path_resolver(sessions_dir)
    return resolver.resolve_thread_node(session_id, resolver.main_thread_id(session_id)) / "rollout"

async def _load_history(
    client: httpx.AsyncClient,
    session_id: str,
    payload: dict[str, object],
) -> dict[str, object]:
    response = await client.post(
        f"/api/v1/sessions/{session_id}/history",
        json=payload,
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert isinstance(data, dict)
    return data


async def test_workspace_history_policy_applies_to_all_routes_and_freezes_anchor_windows(
    communication_triad: FederatedCommunicationCase,
    frozen_provider_prepare,
) -> None:
    entry, origin = (communication_triad.nodes[name] for name in ("a", "c"))
    header = {"X-Backyard-History-Loading": "invalid policy from caller"}
    remote_headers = {
        **header,
        "X-Backyard-Target-Gateway-Id": origin.gateway_id,
        "X-Backyard-Workspace-Id": origin.workspace_id,
        "X-Backyard-Gateway-Connection-Id": "rgw_c3_c",
    }
    config_path = origin.workspace / ".bkyd/workspace.jsonc"
    document = commentjson.loads(config_path.read_text(encoding="utf-8"))
    workspace_settings = document["settings"].setdefault("workspace", {})

    async def apply_policy(policy: dict) -> None:
        endpoint = "/api/v1/config/reload-status"
        previous = (await origin.client.get(endpoint)).raise_for_status().json()["data"]["active_revision"]
        workspace_settings["session_history"] = {"loading": policy}
        config_path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        async with asyncio.timeout(15):
            while True:
                state = (await origin.client.get(endpoint)).raise_for_status().json()["data"]
                assert state["last_error"] is None, state
                if state["active_revision"] != previous:
                    return
                await asyncio.sleep(0.05)

    await apply_policy({
        "initial": {"turns": 2, "include": ["user"]},
        "anchor": {"before_turns": 1, "after_turns": 2, "include": ["final_response"]},
    })
    session_id = await create_session(origin.client, "Workspace 历史归属")
    await communication_triad.plan(origin, session_id, [{"content": f"答复 {n}"} for n in range(1, 9)])
    for n in range(1, 9):
        response = await origin.client.post(f"/api/v1/sessions/{session_id}/messages", json=with_message_run_operation_id({
            "message": {"content": f"问题 {n}"}, "run": {"mode": "single_agent", "agent_id": "default"},
        }))
        accepted = response.raise_for_status().json()["data"]
        if not accepted.get("job_id"):
            accepted = await wait_for_opened_message(origin.client, accepted)
        await _completed(origin.client, accepted["job_id"])

    base = f"/api/v1/sessions/{session_id}"
    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{origin.backend.port}",
        headers={**LOCAL_TOKEN_HEADERS, "X-Backyard-Workspace-Id": origin.workspace_id,
                 "X-Backyard-Gateway-Id": origin.gateway_id},
        trust_env=False, timeout=15,
    ) as backend_client:
        routes = [(backend_client, header), (origin.client, header), (entry.client, remote_headers)]
        windows = []
        for client, headers in routes:
            bootstrap_response = await client.get(f"{base}/bootstrap", headers=headers)
            assert bootstrap_response.is_success, bootstrap_response.text
            bootstrap = bootstrap_response.json()["data"]
            assert bootstrap["latest_turn"]["ordinal"] == 8
            tail = (await client.post(f"{base}/history", json={}, headers=headers)).raise_for_status().json()["data"]
            assert [item["ordinal"] for item in tail["items"]] == [7, 8]
            assert all(item["user_messages"] and item["final_response"] == "" for item in tail["items"]), tail["items"]
            head = (await client.post(f"{base}/history", headers=headers,
                json={"direction": "head", "turns": 4, "include": ["user"]})).raise_for_status().json()["data"]
            around = (await client.post(
                f"{base}/threads/{bootstrap['thread_id']}/history",
                headers=headers, json={"direction": "around", "anchor_turn_id": head["items"][-1]["turn_id"]},
            )).raise_for_status().json()["data"]
            assert [item["ordinal"] for item in around["items"]] == [3, 4, 5, 6]
            assert all(item["final_response"] and not item["user_messages"] for item in around["items"])
            windows.append(around)
        assert windows[0] == windows[1] == windows[2]

        await apply_policy({
            "initial": {"turns": 3, "include": ["user", "final_response"]},
            "anchor": {"before_turns": 2, "after_turns": 1, "include": ["user"]},
        })
        before = await _load_history(origin.client, session_id, {"direction": "before", "cursor": windows[0]["before_cursor"]})
        after = (await entry.client.post(f"{base}/history", headers=remote_headers,
            json={"direction": "after", "cursor": windows[0]["after_cursor"]})).raise_for_status().json()["data"]
        assert [item["ordinal"] for item in before["items"]] == [2]
        assert [item["ordinal"] for item in after["items"]] == [7, 8]
        assert all(item["final_response"] and not item["user_messages"] for page in (before, after) for item in page["items"])
        current = await _load_history(origin.client, session_id, {})
        assert [item["ordinal"] for item in current["items"]] == [6, 7, 8]

    sibling_root = origin.workspace.parent / "history-policy-sibling"
    sibling_root.mkdir(exist_ok=True)
    project_root = Path.cwd()
    install_test_workspace_config(
        workspace_root=sibling_root,
        config_path=project_root / "configs/tests/workspace/default.jsonc",
        schema_path=project_root / "configs/workspace_schema.jsonc",
    )
    response = await origin.client.post("/api/gateway/managed-workspaces", json={"root_path": str(sibling_root)})
    response.raise_for_status()
    sibling_id = read_workspace_id(sibling_root)
    async with httpx.AsyncClient(base_url=origin.client.base_url, timeout=30, trust_env=False,
        headers={**LOCAL_TOKEN_HEADERS, "X-Backyard-Workspace-Id": sibling_id}) as sibling:
        sibling_session = await create_session(sibling, "另一个 Workspace 历史")
        _seed_rollout(frozen_provider_prepare, sibling_root, sibling_session, count=6)
        defaults = await _load_history(sibling, sibling_session, {})
        assert [item["ordinal"] for item in defaults["items"]] == [2, 3, 4, 5, 6]
        assert all(item["final_response"] and item["user_messages"] for item in defaults["items"])


@pytest.mark.asyncio
async def test_history_loads_rollout_summary_and_tool_details(
    integration_client: httpx.AsyncClient,
    integration_workspace_root_path: str,
    frozen_provider_prepare,
) -> None:
    session_id = await create_session(integration_client, "rollout 历史投影")
    rollout_root = _seed_rollout(frozen_provider_prepare,
        Path(integration_workspace_root_path),
        session_id,
        count=24,
    )
    assert (rollout_root / "index.sqlite").is_file()
    assert (rollout_root / "rollout.jsonl").is_file()
    assert not list(rollout_root.glob("segment-*.jsonl"))

    bootstrap_response = await integration_client.get(
        f"/api/v1/sessions/{session_id}/bootstrap"
    )
    assert bootstrap_response.status_code == 200, bootstrap_response.text
    bootstrap = bootstrap_response.json()["data"]
    assert bootstrap["latest_turn"]["ordinal"] == 24
    assert bootstrap["latest_turn"]["turn_id"] == "job-0024"
    assert bootstrap["latest_turn"]["job_id"] == "history-job:job-0024"
    assert bootstrap["older_cursor"]

    summary = await _load_history(
        integration_client,
        session_id,
        {"direction": "tail", "turns": 1,
         "include": ["user", "tool_summary", "final_response"]},
    )
    assert [item["ordinal"] for item in summary["items"]] == [24]
    assert [item["ordinal"] for item in summary["summaries"]] == [24]
    authoritative_summary = summary["summaries"][0]
    assert authoritative_summary["items_view"] == "summary"
    # 独立的过程文本、调用、回执和两个不同来源的reasoning各计一次；final不计。
    assert authoritative_summary["item_count"] == 5
    assert all(
        part.get("arguments") is None and part.get("result") is None
        for part in authoritative_summary["response_items"]
        if part["kind"] in {"tool_call", "tool_result"}
    )
    latest = summary["items"][0]
    assert latest["job_id"] == "history-job:job-0024"
    assert authoritative_summary["job_id"] == latest["job_id"]
    assert latest["user_messages"][0]["content"] == "用户问题 24"
    assert latest["user_messages"][0]["metadata"] == {}
    assert latest["final_response"] == "模型最终响应 24"
    assert isinstance(latest["thinking_blocks"], list)
    assert latest["tool_summary"]
    assert [part["kind"] for part in latest["response_items"]] == [
        "text",
        "tool_call",
        "tool_result",
        "final_text",
    ]
    assert latest["response_items"][1]["source"]["call_index"] == 0
    assert [
        part["source"]["item_sequence"] for part in latest["response_items"]
    ] == sorted(
        part["source"]["item_sequence"] for part in latest["response_items"]
    )
    assert all(
        part["source"]["item_id"] for part in latest["response_items"]
    )
    assert len(latest["items"]) == 2
    assert all(item["job_id"] == latest["job_id"] for item in latest["items"])
    assert all(item["raw"] == {} for item in latest["items"])
    assert "encrypted-0024" not in json.dumps(latest, ensure_ascii=False)

    # 重启恢复通过 Saver 注入 message codec；storage 不装配 LangChain 投影。
    saver = RolloutCheckpointSaver(
        Path(integration_workspace_root_path) / ".bkyd" / "sessions"
    )
    owner = saver.forks.source.resolve_main_thread_owner(session_id)
    with session_thread_owner_scope(owner, langgraph_thread_id=owner.thread_id):
        checkpoint = await saver.aget_tuple(
            build_checkpoint_config(owner.thread_id)
        )
    assert checkpoint is not None
    restored_messages = checkpoint.checkpoint["channel_values"]["messages"]
    restored_tool_message = next(
        message
        for message in restored_messages
        if getattr(message, "id", None) == "assistant-tool-0024"
    )
    assert isinstance(restored_tool_message, AIMessage)
    assert restored_tool_message.tool_calls[0]["name"] == "read_fixture"
    assert restored_tool_message.content == [
        {
            "type": "text",
            "text": "我先检查第 24 轮 fixture",
        }
    ]

    details = await _load_history(
        integration_client,
        session_id,
        {
            "turn_ids": [latest["turn_id"]],
            "include": ["user", "tool_call", "tool_result", "final_response"],
        },
    )
    detailed = details["items"][0]
    assert details["summaries"] == [authoritative_summary]
    assert detailed["items"][0]["raw"]["payload"]["args"]["path"] == "fixture/0024.json"
    assert detailed["items"][1]["raw"]["payload"]["result"]
    assert detailed["final_response"] == "模型最终响应 24"
    assert [part["kind"] for part in detailed["response_items"]] == [
        "text",
        "tool_call",
        "tool_result",
        "final_text",
    ]

    reasoning = await _load_history(
        integration_client,
        session_id,
        {
            "turn_ids": [latest["turn_id"]],
            "include": ["user", "thinking", "tool_summary", "final_response"],
        },
    )
    assert reasoning["items"][0]["thinking_blocks"]
    assert reasoning["items"][0]["thinking_blocks"][0] == {
        "kind": "reasoning",
        "text": "检查问题 24",
    }
    assert [
        part["kind"] for part in reasoning["items"][0]["response_items"]
    ] == ["text", "tool_call", "tool_result", "reasoning", "reasoning_summary", "final_text"]
    assert all(
        part.get("arguments") is None and part.get("result") is None
        for part in reasoning["items"][0]["response_items"]
        if part["kind"] in {"tool_call", "tool_result"}
    )
    assert "encrypted-0024" not in json.dumps(reasoning, ensure_ascii=False)

    metadata = await _load_history(
        integration_client,
        session_id,
        {
            "turn_ids": [latest["turn_id"]],
            "include": ["user", "metadata"],
        },
    )
    assert (
        metadata["items"][0]["user_messages"][0]["metadata"]["message_id"]
        == "user-0024"
    )

    reloaded_details = await _load_history(
        integration_client,
        session_id,
        {
            "turn_ids": [latest["turn_id"]],
            "include": ["user", "tool_call", "tool_result", "final_response"],
        },
    )
    assert reloaded_details == details


@pytest.mark.asyncio
async def test_history_user_projection_keeps_canonical_preview_out_of_display_content(
    integration_client: httpx.AsyncClient,
    integration_workspace_root_path: str,
    frozen_provider_prepare,
) -> None:
    session_id = await create_session(integration_client, "用户附件 canonical 投影")
    timestamp = "2026-01-01T00:01:00+00:00"
    file_id = session_artifact_uri(read_workspace_id(Path(integration_workspace_root_path)), session_id, "attachments", "att_0123456789abcdef0123456789abcdef")
    user = HumanMessage(
        id="user-attachment-projection",
        content=[
            {"type": "text", "text": "请检查图片"},
            {
                "type": "text",
                "text": f'<attachment id="{file_id}" path="{file_id}">',
                "metadata": {
                    "origin": "generated",
                    "kind": "attachment_manifest",
                    "schema_version": 1,
                    "file_id": file_id,
                    "path": file_id,
                },
            },
            {
                "type": "image_url",
                "image_url": {
                    "url": "data:image/webp;base64,history-preview-only"
                },
                "metadata": {
                    "origin": "generated",
                    "kind": "attachment_preview",
                    "schema_version": 1,
                    "file_id": file_id,
                    "path": file_id,
                },
            },
        ],
        response_metadata={
            "message_id": "user-attachment-projection",
            "created_at": timestamp,
            "updated_at": timestamp,
            "message_metadata": {
                "turn_id": "job-attachment-projection",
                "job_id": "history-job:job-attachment-projection",
            },
            "attachments": [
                {
                    "file_id": file_id,
                    "name": "preview.png",
                    "content_type": "image/png",
                    "data_url": "data:image/png;base64,metadata-must-not-display",
                }
            ],
        },
    )
    final = AIMessage(
        id="assistant-attachment-projection",
        content="图片已收到",
        response_metadata={
            "created_at": timestamp,
            "updated_at": timestamp,
            "phase": "final_answer",
        },
    )
    sessions_dir = Path(integration_workspace_root_path) / ".bkyd" / "sessions"
    saver = RolloutCheckpointSaver(sessions_dir)
    owner = saver.forks.source.resolve_main_thread_owner(session_id)
    with _history_user_execution(frozen_provider_prepare, saver, session_id, user, "job-attachment-projection"):
        completed_messages = [user, final]
        commit_fixture_output(saver, messages=completed_messages)
        checkpoint = checkpoint_fixture(
            "checkpoint-attachment-projection",
            completed_messages,
            channel_version=1,
        )
        saver.put(
            build_checkpoint_config(owner.thread_id),
            checkpoint,
            {"source": "attachment-projection-test"},
            checkpoint["channel_versions"],
        )

    page = await _load_history(
        integration_client,
        session_id,
        {"direction": "tail", "turns": 1},
    )
    user_payload = page["items"][0]["user_messages"][0]
    serialized = json.dumps(user_payload, ensure_ascii=False)
    assert user_payload["content"] == "请检查图片"
    assert user_payload["attachments"] == [
        {
            "file_id": file_id,
            "name": "preview.png",
            "content_type": "image/png",
            "availability": "unavailable",
            "directory_uri": None,
        }
    ]
    assert "attachments" not in user_payload["metadata"]
    assert "image_url" not in serialized
    assert "data:image" not in serialized
    assert "history-preview-only" not in serialized

    preview = await _load_history(
        integration_client, session_id, {"include": ["input_preview"], "turns": 1},
    )
    assert preview["items"] == []
    outline = preview["summaries"][0]
    assert outline["user_messages"] == []
    assert outline["input_summary"]["source"] == "user"
    assert outline["input_summary"]["preview"] == "请检查图片"
    assert outline["input_summary"]["attachment_count"] == 1
    assert "data:image" not in json.dumps(outline)
    copied = await integration_client.post(
        f"/api/v1/sessions/{session_id}/threads/{owner.thread_id}/items/inspect",
        json={"operation": "input_text", "item_id": outline["root_input_item_id"]},
    )
    assert copied.status_code == 200, copied.text
    assert copied.json()["data"]["contents"][0]["content"] == "请检查图片"
    assert "data:image" not in copied.text
    assert preview["summaries"][0]["response_preview"] == ""
    assert preview["summaries"][0]["response_items"] == []

    with session_thread_owner_scope(owner, langgraph_thread_id=owner.thread_id):
        checkpoint = await saver.aget_tuple(
            build_checkpoint_config(owner.thread_id)
        )
    assert checkpoint is not None
    restored = checkpoint.checkpoint["channel_values"]["messages"]
    restored_user = restored[0]
    assert isinstance(restored_user, HumanMessage)
    assert restored_user.content[2]["image_url"]["url"].endswith(
        "history-preview-only"
    )


@pytest.mark.asyncio
async def test_history_tool_selector_only_materializes_requested_tool(
    integration_client: httpx.AsyncClient,
    integration_workspace_root_path: str,
    monkeypatch: pytest.MonkeyPatch,
    frozen_provider_prepare,
) -> None:
    session_id = await create_session(integration_client, "定点工具详情")
    _seed_rollout(frozen_provider_prepare,
        Path(integration_workspace_root_path),
        session_id,
        count=1,
        tool_count=2,
    )
    storage = RolloutContextStore(
        Path(integration_workspace_root_path) / ".bkyd" / "sessions",
        message_codec=LangChainMessageCodec(),
    )
    reader = RolloutHistoryReader(RolloutContextReader(storage))
    thread_id = storage.storage.main_thread_id(session_id)
    read_sequences: list[list[int]] = []
    original_read = storage.checkpoints._read_record_envelopes
    read_items = storage.storage._read_catalog_items
    other_result, = [
        item.item_id for item in storage.storage.read_items(session_id, thread_id)
        if item.semantic_kind == "tool_result" and item.payload["tool_call_id"] == "call-0001-0"
    ]

    def reject_other_result(*args, **options):
        options["item_ids"] = tuple(options["item_ids"])
        assert other_result not in options["item_ids"], "定点补读不能打开其它并行调用的结果"
        return read_items(*args, **options)

    def capture_read(
        session_id: str,
        thread_id: str,
        checkpoint_ns: str,
        rows: Iterable[tuple[int, str, int, int]],
        **options,
    ) -> list[dict[str, object]]:
        indexed_rows = list(rows)
        read_sequences.append([int(row[0]) for row in indexed_rows])
        return original_read(
            session_id, thread_id, checkpoint_ns, indexed_rows, **options
        )

    monkeypatch.setattr(storage.storage, "_read_catalog_items", reject_other_result)
    monkeypatch.setattr(storage.checkpoints, "_read_record_envelopes", capture_read)
    reader.load(
        session_id,
        thread_id,
        TurnHistoryLoadRequest(
            turn_ids=["job-0001"],
            tool_call_ids=["call-0001-1"],
            include=["tool_call", "tool_result"],
        ),
    )
    assert read_sequences == [[2, 4]]

    page = await _load_history(
        integration_client,
        session_id,
        {
            "turn_ids": ["job-0001"],
            "tool_call_ids": ["call-0001-1"],
            "include": ["tool_call", "tool_result"],
        },
    )
    detail = page["items"][0]
    assert [part["kind"] for part in detail["response_items"]] == [
        "tool_call",
        "tool_result",
    ]
    assert {
        part["tool_call_id"] for part in detail["response_items"]
    } == {"call-0001-1"}
    assert len(detail["items"]) == 2
    assert all(
        item["part_id"] == "model-call-0001:tool-call:call-0001-1"
        for item in detail["items"]
    )
    assert detail["items"][0]["raw"]["payload"]["id"] == "call-0001-1"
    assert detail["items"][1]["raw"]["payload"]["tool_call_id"] == "call-0001-1"
    assert detail["items"][0]["raw"]["payload"]["args"]["path"] == (
        "fixture/0001-1.json"
    )
    assert "fixture result" in detail["items"][1]["raw"]["payload"]["result"]
    assert "call-0001-0" not in json.dumps(detail, ensure_ascii=False)


@pytest.mark.asyncio
async def test_history_tool_selector_accepts_model_call_scoped_tool_call_id(
    integration_client: httpx.AsyncClient,
    integration_workspace_root_path: str,
    frozen_provider_prepare,
) -> None:
    """定点详情携带 model-call scoped ID 时也必须命中 SQLite 原始 call 行。

    前端从 canonical projection 拿到的是 ``<model-call>:tool-call:<raw-id>``，
    而 SQLite ``tool_calls`` 表按 provider 原始 ``<raw-id>`` 保存。若不归一化，
    定点请求会查不到任何记录，工具参数/结果在历史上静默为空。
    """
    session_id = await create_session(integration_client, "scoped 工具详情")
    _seed_rollout(frozen_provider_prepare,
        Path(integration_workspace_root_path), session_id, count=1, tool_count=2
    )

    raw_page = await _load_history(
        integration_client,
        session_id,
        {
            "turn_ids": ["job-0001"],
            "tool_call_ids": ["call-0001-1"],
            "include": ["tool_call", "tool_result"],
        },
    )
    scoped_page = await _load_history(
        integration_client,
        session_id,
        {
            "turn_ids": ["job-0001"],
            "tool_call_ids": ["model-call-0001:tool-call:call-0001-1"],
            "include": ["tool_call", "tool_result"],
        },
    )

    raw_parts = raw_page["items"][0]["response_items"]
    scoped_parts = scoped_page["items"][0]["response_items"]
    assert [part["kind"] for part in scoped_parts] == ["tool_call", "tool_result"]
    assert [part["kind"] for part in raw_parts] == ["tool_call", "tool_result"]
    assert scoped_parts[0]["arguments"] == raw_parts[0]["arguments"]
    assert scoped_parts[0]["arguments"] is not None
    assert scoped_parts[1]["result"] == raw_parts[1]["result"]
    assert scoped_parts[1]["result"] is not None


@pytest.mark.asyncio
async def test_history_deduplicates_final_checkpoint_reasoning_by_part_ref(
    integration_client: httpx.AsyncClient,
    integration_workspace_root_path: str,
    frozen_provider_prepare,
) -> None:
    session_id = await create_session(
        integration_client,
        "最终 checkpoint reasoning part 引用去重",
    )
    turn_id = "job-shared-reasoning-part"
    model_call_id = "model-call-shared-reasoning"
    stamp = datetime(2026, 1, 1, tzinfo=UTC).isoformat()
    reasoning_block = {
        "type": "reasoning",
        "id": "part-shared-reasoning",
        "index": 0,
        "content": [
            {
                "type": "reasoning_text",
                "text": "同一条持久 reasoning",
            }
        ],
    }
    messages: list[object] = [
        HumanMessage(
            id="user-shared-reasoning",
            content="测试 reasoning part identity",
            response_metadata={
                "message_id": "user-shared-reasoning",
                "created_at": stamp,
                "updated_at": stamp,
                "message_metadata": {"turn_id": turn_id, "job_id": f"history-job:{turn_id}"},
            },
        ),
        AIMessage(
            id="assistant-tool-shared-reasoning",
            content="",
            response_metadata={"model_call_id": model_call_id},
            tool_calls=[
                {
                    "name": "read_fixture",
                    "args": {"path": "fixture/shared.json"},
                    "id": "call-shared-reasoning",
                }
            ],
        ),
        ToolMessage(
            id="tool-result-shared-reasoning",
            content="fixture result",
            name="read_fixture",
            tool_call_id="call-shared-reasoning",
            response_metadata={"model_call_id": model_call_id},
        ),
        AIMessage(
            id="assistant-final-shared-reasoning",
            content=[
                reasoning_block,
                {
                    "type": "text",
                    "id": "part-final-text",
                    "index": 1,
                    "text": "最终响应",
                },
            ],
            response_metadata={
                "created_at": stamp,
                "updated_at": stamp,
                "phase": "final_answer",
                "model_call_id": model_call_id,
                "content_part_refs": [
                    {
                        "id": "part-shared-reasoning",
                        "index": 0,
                        "type": "reasoning",
                    },
                    {"id": "part-final-text", "index": 1, "type": "text"},
                ],
            },
        ),
    ]
    sessions_dir = (
        Path(integration_workspace_root_path) / ".bkyd" / "sessions"
    )
    saver = RolloutCheckpointSaver(sessions_dir)
    thread_id = saver.forks.source.resolve_main_thread_owner(session_id).thread_id
    with _history_user_execution(frozen_provider_prepare, saver, session_id, messages[0], turn_id):
        # 流式原件与 final 引用分别通过写入入口提交，索引身份和 JSONL 必须一致。
        saver.append_items(session_id, (CanonicalItemRecord.create(
            item_sequence=1, item_id="stream-shared-reasoning", semantic_kind="reasoning",
            payload_kind="text", status="completed", payload="同一条持久 reasoning",
            producer_ref={"producer_kind": "provider", "producer_id": model_call_id},
            turn_id=turn_id, turn_scope="turn_member",
            projection_identity=ItemProjectionIdentity(
                model_call_id=model_call_id, block_id=f"{model_call_id}:block:part-shared-reasoning", block_index=0,
            ),
        ),), thread_id=thread_id)
        commit_fixture_output(saver, messages=messages)
        checkpoint = checkpoint_fixture("checkpoint-shared-reasoning", messages, channel_version=1)
        config = saver.put(
            build_checkpoint_config(thread_id),
            checkpoint,
            {"source": "deterministic-rollout-stub"},
            checkpoint["channel_versions"],
        )
    assert config["configurable"]["checkpoint_id"] == "checkpoint-shared-reasoning"

    storage = RolloutContextStore(sessions_dir, message_codec=LangChainMessageCodec())
    with storage.storage.open_read_snapshot(session_id, thread_id) as snapshot:
        view_id = storage.storage._active_context_view_id(snapshot.connection, snapshot.checkpoint_ns)
        assert view_id is not None
        projection = storage.storage.read_turn_projections(snapshot, view_id, [turn_id])[turn_id]

    assert [item["kind"] for item in projection["activity_items"]] == [
        "reasoning",
        "tool_call",
        "tool_result",
    ]
    assert [
        item["text"]
        for item in projection["activity_items"]
        if item["kind"] == "reasoning"
    ] == ["同一条持久 reasoning"]
    assert projection["activity_stats"]["item_count"] == 3
    assert projection["activity_stats"]["counts"] == {"tool_count": 1, "reasoning_count": 1, "subcall_count": 0}


@pytest.mark.asyncio
async def test_rollout_history_cursor_windows_are_complete_and_unique(
    integration_client: httpx.AsyncClient,
    integration_workspace_root_path: str,
    frozen_provider_prepare,
) -> None:
    session_id = await create_session(integration_client, "rollout 游标")
    _seed_rollout(frozen_provider_prepare, Path(integration_workspace_root_path), session_id, count=24)

    tail = await _load_history(
        integration_client,
        session_id,
        {"direction": "tail", "turns": 1},
    )
    tail_cursor = tail["next_cursor"]
    assert isinstance(tail_cursor, str)

    before_without_cursor = await _load_history(
        integration_client,
        session_id,
        {"direction": "before", "turns": 1},
    )
    assert [item["ordinal"] for item in before_without_cursor["items"]] == [24]

    before_one = await _load_history(
        integration_client,
        session_id,
        {"direction": "before", "cursor": tail_cursor, "turns": 1},
    )
    assert [item["ordinal"] for item in before_one["items"]] == [23]
    middle_cursor = before_one["next_cursor"]
    assert isinstance(middle_cursor, str)

    before_five = await _load_history(
        integration_client,
        session_id,
        {"direction": "before", "cursor": tail_cursor, "turns": 5},
    )
    assert [item["ordinal"] for item in before_five["items"]] == [19, 20, 21, 22, 23]
    # continuation 沿用 tail 冻结的 tool_summary，只返回轻量项而非工具正文。
    assert all(
        len(item["items"]) == 2
        and all(record["raw"] == {} for record in item["items"])
        and all(
            part["projection"] == "summary"
            and part["arguments"] is None
            and part["result"] is None
            for part in item["response_items"]
            if part["kind"] in {"tool_call", "tool_result"}
        )
        for item in before_five["items"]
    )

    mode_conflict = await integration_client.post(
        f"/api/v1/sessions/{session_id}/history",
        json={
            "direction": "around",
            "cursor": middle_cursor,
            "before_turns": 1,
            "after_turns": 1,
        },
    )
    assert mode_conflict.status_code == 400, mode_conflict.text
    assert "query_mode" in mode_conflict.json()["detail"]

    around = await _load_history(
        integration_client,
        session_id,
        {
            "direction": "around",
            "anchor_turn_id": before_one["items"][0]["turn_id"],
            "before_turns": 1,
            "after_turns": 1,
        },
    )
    assert [item["ordinal"] for item in around["items"]] == [22, 23, 24]
    assert len({item["turn_id"] for item in around["items"]}) == 3

    head = await _load_history(
        integration_client,
        session_id,
        {"direction": "head", "turns": 4},
    )
    assert [item["ordinal"] for item in head["items"]] == [1, 2, 3, 4]
    after = await _load_history(
        integration_client,
        session_id,
        {"direction": "after", "cursor": head["next_cursor"], "turns": 4},
    )
    assert [item["ordinal"] for item in after["items"]] == [5, 6, 7, 8]

    outline = await _load_history(
        integration_client, session_id, {"turns": 20, "include": ["input_preview"]},
    )
    assert [item["ordinal"] for item in outline["summaries"]] == list(range(5, 25))
    assert outline["items"] == []
    older_outline = await _load_history(
        integration_client, session_id, {"direction": "before", "cursor": outline["before_cursor"], "turns": 20},
    )
    assert [item["ordinal"] for item in older_outline["summaries"]] == [1, 2, 3, 4]
    assert older_outline["items"] == []
    assert not older_outline["has_before"]
    for request_body, expected in (
        ({"include": ["input_preview", "user"]}, 422),
        ({"direction": "before", "cursor": outline["before_cursor"], "include": ["user"]}, 400),
    ):
        response = await integration_client.post(f"/api/v1/sessions/{session_id}/history", json=request_body)
        assert response.status_code == expected, response.text


@pytest.mark.asyncio
async def test_rollout_history_around_anchor_returns_bidirectional_cursors(
    integration_client: httpx.AsyncClient,
    integration_workspace_root_path: str,
    frozen_provider_prepare,
) -> None:
    session_id = await create_session(integration_client, "around 锚点双向窗口")
    _seed_rollout(frozen_provider_prepare, Path(integration_workspace_root_path), session_id, count=32)

    around = await _load_history(
        integration_client,
        session_id,
        {
            "direction": "around",
            "anchor_turn_id": "job-0020",
        },
    )

    assert [item["ordinal"] for item in around["items"]] == list(range(17, 24))
    assert isinstance(around["before_cursor"], str)
    assert isinstance(around["after_cursor"], str)
    assert around["has_before"] is True
    assert around["has_after"] is True
    activity_stats = around["items"][3]["activity_stats"]
    assert isinstance(activity_stats, dict)
    # 静态历史装具经准入后直接提交终态，没有经过队列启动。
    assert activity_stats["duration_ms"] is None
    # user/final 输出不计入活动；独立文本和两个不同来源的思考各自计数，
    # 再加一次工具声明、一次回执，共五个语义 Item。
    assert activity_stats["item_count"] == 5
    assert activity_stats["first_item_sequence"] <= activity_stats["last_item_sequence"]
    assert activity_stats["counts"] == {"tool_count": 1, "reasoning_count": 2, "subcall_count": 0}
    assert sum(group["tool_count"] for group in activity_stats["groups"].values()) == 1
    assert sum(group["reasoning_count"] for group in activity_stats["groups"].values()) == 2
    assert all(item["items"] == [] for item in around["items"])

    details = await _load_history(integration_client, session_id, {
        "turn_ids": ["job-0020"],
        "include": ["assistant_text", "thinking", "tool_summary", "final_response"],
    })
    activity = [item for item in details["items"][0]["response_items"] if item["kind"] != "final_text"]
    assert [item["kind"] for item in activity] == [
        "text", "tool_call", "tool_result", "reasoning", "reasoning_summary",
    ]
    assert len({item["id"] for item in activity}) == activity_stats["item_count"]

    before = await _load_history(
        integration_client,
        session_id,
        {"direction": "before", "cursor": around["before_cursor"]},
    )
    after = await _load_history(
        integration_client,
        session_id,
        {"direction": "after", "cursor": around["after_cursor"]},
    )
    assert [item["ordinal"] for item in before["items"]] == [14, 15, 16]
    assert [item["ordinal"] for item in after["items"]] == [24, 25, 26]

    anchor_only = await _load_history(
        integration_client,
        session_id,
        {
            "direction": "around",
            "anchor_turn_id": "job-0020",
            "before_turns": 0,
            "after_turns": 0,
        },
    )
    assert [item["ordinal"] for item in anchor_only["items"]] == [20]
    assert anchor_only["has_before"] is True
    assert anchor_only["has_after"] is True


@pytest.mark.asyncio
async def test_default_history_window_loads_five_turns_and_three_turn_anchor_sides(
    integration_client: httpx.AsyncClient,
    integration_workspace_root_path: str,
    frozen_provider_prepare,
) -> None:
    session_id = await create_session(integration_client, "默认历史窗口")
    _seed_rollout(frozen_provider_prepare, Path(integration_workspace_root_path), session_id, count=24)

    tail = await _load_history(
        integration_client,
        session_id,
        {"direction": "tail"},
    )
    assert [item["ordinal"] for item in tail["items"]] == [20, 21, 22, 23, 24]
    assert tail["has_before"] is True
    assert isinstance(tail["before_cursor"], str)

    around = await _load_history(
        integration_client,
        session_id,
        {
            "direction": "around",
            "anchor_turn_id": "job-0012",
        },
    )
    assert [item["ordinal"] for item in around["items"]] == [9, 10, 11, 12, 13, 14, 15]


@pytest.mark.asyncio
async def test_history_does_not_fallback_to_old_trace_projection(
    integration_client: httpx.AsyncClient,
    integration_workspace_root_path: str,
) -> None:
    session_id = await create_session(integration_client, "不回退旧投影")
    old_trace_root = (
        Path(integration_workspace_root_path)
        / ".bkyd"
        / "sessions"
        / session_id
        / "logs"
        / "traces"
    )
    old_trace_root.mkdir(parents=True, exist_ok=True)
    (old_trace_root / "events.jsonl").write_text(
        '{"type":"job_created","job_id":"old-job"}\n',
        encoding="utf-8",
    )

    page = await _load_history(
        integration_client,
        session_id,
        {"direction": "tail"},
    )
    assert page["items"] == []
    assert not (
        Path(integration_workspace_root_path)
        / ".bkyd"
        / "sessions"
        / session_id
        / "turn_history"
    ).exists()


@pytest.mark.asyncio
async def test_turn_finalize_pointer_wins_over_heuristic_final_response(
    integration_workspace_root_path: str,
    integration_client: httpx.AsyncClient,
    frozen_provider_prepare,
) -> None:
    session_id = await create_session(integration_client, "finalization 指针优先")
    sessions_dir = Path(integration_workspace_root_path) / ".bkyd" / "sessions"
    saver = RolloutCheckpointSaver(sessions_dir)
    thread_id = saver.forks.source.resolve_main_thread_owner(session_id).thread_id
    config = build_checkpoint_config(thread_id)
    user = HumanMessage(
        id="user-finalization",
        content="检查最终响应指针",
        response_metadata={
            "message_metadata": {
                "turn_id": "job-finalization",
                "job_id": "history-job:job-finalization",
            }
        },
    )
    marked_final = AIMessage(id="assistant-marked-final", content="标记的最终响应")
    later_unmarked = AIMessage(
        id="assistant-later-unmarked", content="后写的未标记消息"
    )
    with _history_user_execution(frozen_provider_prepare, saver, session_id, user, "job-finalization"):
        items = tuple(
            item
            for message in (marked_final, later_unmarked)
            for item in LangChainMessageCodec().items_for_message(
                message, item_sequence=1, message_id=message.id,
                turn_id="job-finalization", execution_id="history-execution:job-finalization",
                timestamp=datetime.now(UTC).isoformat(),
            )
        )
        saver.converge_execution(
            session_id, thread_id=thread_id, turn_id="job-finalization",
            execution_id="history-execution:job-finalization", outcome="completed",
            turn_status="completed", items=items, final_item_id=items[0].item_id,
        )
        checkpoint = checkpoint_fixture(
            "checkpoint-finalization",
            [user, marked_final, later_unmarked],
            channel_version=1,
        )
        saver.put(
            config,
            checkpoint,
            {"source": "deterministic-finalization-stub"},
            checkpoint["channel_versions"],
        )

    reader = RolloutHistoryReader(
        RolloutContextReader(
            RolloutContextStore(sessions_dir, message_codec=LangChainMessageCodec())
        )
    )
    page = reader.load(
        session_id, thread_id, TurnHistoryLoadRequest(direction="tail")
    )
    assert page.items[0].final_response == "标记的最终响应"


@pytest.mark.asyncio
async def test_finalization_window_keeps_unfinalized_history_readable(
    integration_workspace_root_path: str,
    integration_client: httpx.AsyncClient,
    frozen_provider_prepare,
) -> None:
    session_id = await create_session(integration_client, "finalization 崩溃窗口")
    sessions_dir = Path(integration_workspace_root_path) / ".bkyd" / "sessions"
    saver = RolloutCheckpointSaver(sessions_dir)
    owner = saver.forks.source.resolve_main_thread_owner(session_id)
    config = build_checkpoint_config(owner.thread_id)
    turn_id = "job-finalization-window"
    user = HumanMessage(
        id="user-finalization-window",
        content="模拟 finalization 提交前崩溃",
        response_metadata={"message_metadata": {"turn_id": turn_id, "job_id": f"history-job:{turn_id}"}},
    )
    final = AIMessage(id="assistant-finalization-window", content="仍可恢复的最终响应")
    with _history_user_execution(frozen_provider_prepare, saver, session_id, user, turn_id):
        checkpoint = checkpoint_fixture(
            "checkpoint-finalization-window",
            [user, final],
            channel_version=1,
        )
        saver.put(
            config,
            checkpoint,
            {"source": "deterministic-finalization-window-stub"},
            checkpoint["channel_versions"],
        )
    # 普通 assistant item 已提交仍不代表成功终态；不得事后补 metadata-only final。
    page = RolloutHistoryReader(
        RolloutContextReader(
            RolloutContextStore(sessions_dir, message_codec=LangChainMessageCodec())
        )
    ).load(
        session_id,
        owner.thread_id,
        TurnHistoryLoadRequest(direction="tail"),
    )
    # 已提交正文不等于已收敛的 final pointer；不能从最后一个 AIMessage 猜 final。
    assert page.items[0].final_response == ""
    with session_thread_owner_scope(owner, langgraph_thread_id=owner.thread_id):
        restored = await saver.aget_tuple(config)
    assert restored is not None
    restored_final = next(
        message
        for message in restored.checkpoint["channel_values"]["messages"]
        if isinstance(message, AIMessage) and message.id == final.id
    )
    assert restored_final.content == "仍可恢复的最终响应"

    with _history_user_execution(frozen_provider_prepare, saver, session_id, user, turn_id):
        completed_final = final.model_copy(update={"id": "assistant-atomic-finalization"})
        commit_fixture_output(saver, messages=[user, final, completed_final])
    finalized = saver.load_history(
        session_id, owner.thread_id, TurnHistoryLoadRequest(direction="tail")
    )
    assert finalized.items[0].final_response == "仍可恢复的最终响应"


@pytest.mark.asyncio
async def test_bounded_history_uses_sqlite_turn_spans_without_materializing_all_messages(
    integration_workspace_root_path: str,
    integration_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    frozen_provider_prepare,
) -> None:
    """普通 append-only rollout 的有界加载不能重放完整消息列表。"""
    session_id = await create_session(
        integration_client,
        "索引历史性能回归",
    )
    _seed_rollout(frozen_provider_prepare, Path(integration_workspace_root_path), session_id, count=128)

    storage = RolloutContextStore(
        Path(integration_workspace_root_path) / ".bkyd" / "sessions",
        message_codec=LangChainMessageCodec(),
    )
    reader = RolloutHistoryReader(RolloutContextReader(storage))

    def fail_if_materialized(*args: object, **kwargs: object) -> list[object]:
        raise AssertionError("有 SQLite Turn 索引时不应 materialize 全量消息")

    monkeypatch.setattr(storage.checkpoints, "materialize_messages", fail_if_materialized)
    decoded_types: list[str] = []
    decode_indexed_message = storage.checkpoints.decode_indexed_message

    def record_decoded_message(*args: object, **kwargs: object) -> object:
        value = args[2] if len(args) > 2 else kwargs.get("value")
        if isinstance(value, dict) and isinstance(value.get("type"), str):
            decoded_types.append(value["type"])
        return decode_indexed_message(*args, **kwargs)

    monkeypatch.setattr(storage.checkpoints, "decode_indexed_message", record_decoded_message)

    thread_id = storage.storage.main_thread_id(session_id)
    latest, older_cursor, _ = reader.bootstrap(session_id, thread_id)
    assert latest is not None
    assert latest.ordinal == 128
    assert older_cursor is not None

    tail = reader.load(
        session_id,
        thread_id,
        TurnHistoryLoadRequest(direction="tail", turns=1),
    )
    assert [item.ordinal for item in tail.items] == [128]
    assert tail.items[0].final_response == "模型最终响应 128"

    older = reader.load(
        session_id,
        thread_id,
        TurnHistoryLoadRequest(
            direction="before",
            cursor=tail.next_cursor,
            turns=4,
        ),
    )
    assert [item.ordinal for item in older.items] == [124, 125, 126, 127]
    assert "tool" not in decoded_types


@pytest.mark.asyncio
async def test_internal_leading_messages_do_not_create_empty_indexed_turn(
    integration_workspace_root_path: str,
    integration_client: httpx.AsyncClient,
    frozen_provider_prepare,
) -> None:
    session_id = await create_session(
        integration_client,
        "内部消息不创建空 Turn",
    )
    saver = RolloutCheckpointSaver(
        Path(integration_workspace_root_path) / ".bkyd" / "sessions"
    )
    owner = saver.forks.source.resolve_main_thread_owner(session_id)
    config = build_checkpoint_config(owner.thread_id)
    internal = AIMessage(
        content="内部委派已开始",
        id="internal-start",
        response_metadata={"message_metadata": {"internal": True}},
    )
    intent = InternalExecutionIntent(
        message_id="internal-leading-notice",
        execution_id="internal-leading-execution",
        admission_idempotency_key="internal-leading-admission",
    )
    prepared = internal_message_factory.build(
        kind="generated_session_result",
        control="继续处理父会话工作。",
        sections=(
            PromptSection("control_context", {"source": "history_loading_test"}),
            PromptSection("generated_session_result", "内部委派已开始"),
        ),
        display_content="内部委派已开始",
    )
    notice = HumanMessage(
        id=intent.message_id,
        content=prepared.content,
        response_metadata={
            "message_id": intent.message_id,
            "created_at": datetime(2026, 1, 1, tzinfo=UTC).isoformat(),
            "message_metadata": prepared.metadata,
        },
    )
    admission = saver.admit_internal_execution(
        session_id,
        thread_id=owner.thread_id,
        job_id="internal-leading-job",
        intent=intent,
        message=notice,
    )
    with (
        session_thread_owner_scope(owner, langgraph_thread_id=owner.thread_id),
        execution_admission_scope(admission, langgraph_thread_id=owner.thread_id),
    ):
        checkpoint = checkpoint_fixture(
            "internal-leading-admission-checkpoint",
            [notice, internal],
            channel_version=1,
        )
        config = saver.put(
            config,
            checkpoint,
            {"source": "deterministic-rollout-stub"},
            checkpoint["channel_versions"],
        )
        internal_stamp = saver._storage.storage.read_items(session_id, owner.thread_id)[-1].created_at
        internal_items = tuple(CanonicalItemRecord.create(
            item_sequence=1, item_id=f"internal-long-{index}", semantic_kind="reasoning",
            payload_kind="text", status="completed", payload=f"内部步骤 {index}",
            producer_ref={"producer_kind":"provider", "producer_id":"internal-long-model"},
            projection_identity=ItemProjectionIdentity(model_call_id="internal-long-model",
                block_id=f"internal-long-block-{index}", block_index=index),
            created_at=internal_stamp,
        ) for index in range(300))
        saver.append_items(session_id, internal_items, thread_id=owner.thread_id)
    zero_turn = await _load_history(integration_client, session_id, {"direction":"tail", "include":["metadata", "internal"]})
    assert zero_turn["items"] == []
    assert all(entry["terminal_commit_id"] is None for entry in zero_turn["internal_executions"])
    binding = {key:zero_turn[key] for key in ("source_view_id", "source_view_revision")}
    internal_outline = await _load_history(integration_client, session_id, {
        "execution_id":admission.execution_id, "include":["internal", "activity_outline", "assistant_text"], **binding,
    })
    assert internal_outline["before_cursor"]
    internal_entry, = internal_outline["internal_executions"]
    group_id = internal_entry["response_items"][-1]["source"]["activity_group_item_id"]
    assert internal_entry["groups"][group_id] == {"tool_count": 0, "reasoning_count": 300, "subcall_count": 0}
    tail_ids = {part["source"]["item_id"] for entry in internal_outline["internal_executions"] for part in entry["response_items"]}
    assert internal_items[0].item_id not in tail_ids
    assert len(tail_ids) <= 100
    seen_ids = set(tail_ids)
    page = internal_outline
    # 独立执行的输入及加入消息也沿同一游标交付。
    for _ in range(4):
        if not page["before_cursor"]:
            break
        page = await _load_history(integration_client, session_id, {"direction":"before", "cursor":page["before_cursor"]})
        page_ids = {part["source"]["item_id"] for entry in page["internal_executions"] for part in entry["response_items"]}
        assert len(page_ids) <= 100
        # 最前面的内部输入可能只用于模型上下文，没有可展示的 response part。
        assert page_ids or page["before_cursor"] is None
        assert not page_ids & seen_ids
        seen_ids.update(page_ids)
    assert page["before_cursor"] is None
    assert {item.item_id for item in internal_items} <= seen_ids
    around_item = await _load_history(integration_client, session_id, {
        "direction":"around", "anchor_item_id":internal_items[1].item_id, "include":["metadata", "internal"],
    })
    assert around_item["items"] == []
    assert around_item["located_item"]["item_id"] == internal_items[1].item_id
    assert around_item["located_item"]["turn_id"] is None
    selected_items = [item.item_id for item in internal_items[:4]]
    selected_bodies = await _load_history(integration_client, session_id, {
        "execution_id":admission.execution_id, "item_ids":selected_items, "include":["internal", "reasoning_detail"], **binding,
    })
    body_parts = [part for entry in selected_bodies["internal_executions"] for part in entry["response_items"]]
    assert {part["source"]["item_id"] for part in body_parts} == set(selected_items)
    assert all(part["text"].startswith("内部步骤 ") for part in body_parts)
    assert selected_bodies["before_cursor"] is None
    user_messages = _turn_messages(1)
    messages = [notice, internal, *user_messages]
    with _history_user_execution(frozen_provider_prepare, saver, session_id, user_messages[0], "job-0001"):
        checkpoint = checkpoint_fixture(
            "internal-leading-checkpoint",
            messages,
            channel_version=2,
        )
        saver.put(
            config,
            checkpoint,
            {"source": "deterministic-rollout-stub"},
            checkpoint["channel_versions"],
        )

    reader = RolloutHistoryReader(
        RolloutContextReader(
            RolloutContextStore(
                Path(integration_workspace_root_path) / ".bkyd" / "sessions",
                message_codec=LangChainMessageCodec(),
            )
        )
    )
    page = reader.load(
        session_id,
        owner.thread_id,
        TurnHistoryLoadRequest(direction="tail"),
    )
    assert [item.ordinal for item in page.items] == [1]
    assert page.items[0].user_messages[0].content == "用户问题 1"

    commit = saver.converge_execution(session_id,thread_id=owner.thread_id,turn_id=None,
        execution_id=admission.execution_id,outcome="interrupted",turn_status=None,items=())
    committed = await _load_history(integration_client,session_id,{"direction":"tail","include":["metadata","internal"]})
    assert {entry["terminal_commit_id"] for entry in committed["internal_executions"]} == {commit}


@pytest.mark.asyncio
async def test_history_detail_enforces_per_item_budget(
    integration_client: httpx.AsyncClient,
    integration_workspace_root_path: str,
    frozen_provider_prepare,
) -> None:
    session_id = await create_session(integration_client, "详情预算")
    _seed_rollout(frozen_provider_prepare,
        Path(integration_workspace_root_path),
        session_id,
        count=1,
        tool_result_size=100_000,
    )

    storage = RolloutContextStore(
        Path(integration_workspace_root_path) / ".bkyd" / "sessions",
        message_codec=LangChainMessageCodec(),
    )
    reader = RolloutHistoryReader(RolloutContextReader(storage))

    summary = reader.load(
        session_id,
        storage.storage.main_thread_id(session_id),
        TurnHistoryLoadRequest(direction="tail"),
    )
    assert summary.items[0].items[1].raw == {}

    page = await _load_history(
        integration_client,
        session_id,
        {
            "turn_ids": ["job-0001"],
            "include": ["user", "tool_call", "tool_result", "final_response"],
        },
    )
    item = page["items"][0]
    assert item["detail_truncated"] is True
    assert len(item["items"]) == 1


@pytest.mark.asyncio
async def test_large_tool_arguments_remain_readable_by_item_id(
    integration_client: httpx.AsyncClient,
    integration_workspace_root_path: str,
    frozen_provider_prepare,
) -> None:
    session_id = await create_session(integration_client, "大参数逐项读取")
    _seed_rollout(frozen_provider_prepare, Path(integration_workspace_root_path), session_id,
        count=1, tool_argument_size=70000)
    tail = await _load_history(integration_client, session_id, {"direction": "tail"})
    binding = {name: tail[name] for name in ("source_view_id", "source_view_revision")}
    outline = await _load_history(integration_client, session_id, {
        "turn_ids": ["job-0001"], "include": ["activity_outline"], **binding,
    })
    call, = (part for part in outline["items"][0]["response_items"] if part["kind"] == "tool_call")
    assert call["arguments"] is None and call["projection"] == "summary"
    assert {name: outline[name] for name in binding} == binding
    mixed = await _load_history(integration_client, session_id, {
        "turn_ids": ["job-0001"], "include": ["assistant_text", "tool_summary"], **binding,
    })
    tool_items = [part for part in mixed["items"][0]["response_items"]
        if part["kind"] in {"tool_call", "tool_result"}]
    assert tool_items and all(part["projection"] == "summary" for part in tool_items)
    assert all(part["arguments"] is None and part["result"] is None and part["text"] == ""
        for part in tool_items)
    response = await integration_client.post(f"/api/v1/sessions/{session_id}/history", json={
        "turn_ids": ["job-0001"], "item_ids": [call["id"]], "include": ["tool_call"], **binding,
    })
    assert response.status_code == 200, response.text
    assert response.headers["X-Request-ID"] == response.json()["request_id"]
    detail = response.json()["data"]
    part, = detail["items"][0]["response_items"]
    assert part["id"] == part["source"]["item_id"] == call["id"]
    assert part["tool_call_id"] == call["tool_call_id"]
    assert part["arguments"] and len(part["arguments"]) <= 65536
    assert json.dumps({"path": "文" * 70000}, ensure_ascii=False).startswith(part["arguments"])
    assert part["truncated"] and detail["items"][0]["detail_truncated"]
    assert {name: detail[name] for name in binding} == binding


@pytest.mark.asyncio
async def test_history_tool_summary_truncates_long_turn_without_response_400(
    integration_client: httpx.AsyncClient,
    integration_workspace_root_path: str,
    frozen_provider_prepare,
) -> None:
    session_id = await create_session(integration_client, "长工具摘要")
    _seed_rollout(frozen_provider_prepare,
        Path(integration_workspace_root_path),
        session_id,
        count=1,
        tool_count=60,
    )

    summary = await _load_history(
        integration_client,
        session_id,
        {"direction": "tail", "turns": 1},
    )
    summary_item = summary["items"][0]
    assert len(summary_item["tool_summary"]) == 64
    assert summary_item["tool_summary_truncated"] is True

    detail = await _load_history(
        integration_client,
        session_id,
        {
            "turn_ids": ["job-0001"],
            "include": ["user", "tool_summary", "tool_call", "tool_result", "final_response"],
        },
    )
    detail_item = detail["items"][0]
    assert len(detail_item["tool_summary"]) == 64
    assert detail_item["tool_summary_truncated"] is True
    assert detail_item["detail_truncated"] is True
    assert len(detail_item["items"]) == 120

    outline_request = {
        "turn_ids": ["job-0001"],
        "include": ["activity_outline", "assistant_text"],
        "source_view_id": summary["source_view_id"],
        "source_view_revision": summary["source_view_revision"],
    }

    def ordinals(page: dict) -> set[int]:
        parts = page["items"][0]["response_items"]
        assert len(json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()) <= 512 * 1024
        positions = {part["source"]["logical_item_ordinal"] for part in parts}
        assert len(positions) <= 100
        return positions

    tail = await _load_history(integration_client, session_id, outline_request)
    assert tail["before_cursor"] and tail["after_cursor"] is None
    older = await _load_history(integration_client, session_id, {
        **outline_request, "direction": "before", "cursor": tail["before_cursor"],
    })
    assert older["before_cursor"] is None and older["after_cursor"]
    assert max(ordinals(older)) < min(ordinals(tail))
    newer = await _load_history(integration_client, session_id, {
        **outline_request, "direction": "after", "cursor": older["after_cursor"],
    })
    assert ordinals(newer) == ordinals(tail)
    anchor = tail["items"][0]["response_items"][40]
    around = await _load_history(integration_client, session_id, {
        **outline_request, "direction": "around", "anchor_item_id": anchor["source"]["item_id"],
    })
    assert anchor["source"]["logical_item_ordinal"] in ordinals(around)
    assert around["before_cursor"] and around["after_cursor"]


@pytest.mark.asyncio
async def test_history_final_summary_never_reads_final_jsonl_body(
    integration_client: httpx.AsyncClient,
    integration_workspace_root_path: str,
    monkeypatch: pytest.MonkeyPatch,
    frozen_provider_prepare,
) -> None:
    session_id = await create_session(integration_client, "final 有界读取")
    sessions_dir = Path(integration_workspace_root_path) / ".bkyd" / "sessions"
    saver = RolloutCheckpointSaver(sessions_dir)
    messages = _turn_messages(1)
    final_text = "最终正文" * 30_000
    messages[-1] = messages[-1].model_copy(update={"content": final_text})
    owner = saver.forks.source.resolve_main_thread_owner(session_id)
    with _history_user_execution(frozen_provider_prepare, saver, session_id, messages[0], "job-0001"):
        commit_fixture_output(saver, messages=messages)
        checkpoint = checkpoint_fixture("bounded-final", messages, channel_version=1)
        saver.put(
            build_checkpoint_config(owner.thread_id),
            checkpoint,
            {"source": "bounded-final-test"},
            checkpoint["channel_versions"],
        )
    storage = RolloutContextStore(sessions_dir, message_codec=LangChainMessageCodec())
    jsonl_path = storage.storage.jsonl_path(session_id, thread_id=owner.thread_id)
    committed_bytes = jsonl_path.read_bytes()
    original_read = storage.checkpoints._read_record_envelopes
    read_sequences: list[int] = []

    def bounded_read(session_id, thread_id, checkpoint_ns, rows, **options):
        rows = list(rows)
        sequences = [row[0] for row in rows]
        assert all(sequence == 1 for sequence in sequences)
        read_sequences.extend(sequences)
        return original_read(
            session_id, thread_id, checkpoint_ns, rows, **options
        )

    monkeypatch.setattr(storage.checkpoints, "_read_record_envelopes", bounded_read)
    reader = RolloutHistoryReader(RolloutContextReader(storage))
    page = reader.load(
        session_id,
        owner.thread_id,
        TurnHistoryLoadRequest(turn_ids=["job-0001"], include=["final_response"]),
    )
    assert read_sequences == []
    detail = page.items[0]
    assert detail.final_response
    assert final_text.startswith(detail.final_response)
    assert len(detail.final_response) < len(final_text)
    assert detail.detail_truncated is True
    assert [(part.kind, part.final) for part in detail.response_items] == [
        ("text", False),
        ("final_text", True),
    ]
    latest, _, _ = reader.bootstrap(session_id, owner.thread_id)
    assert latest is not None
    assert latest.ordinal == 1
    assert read_sequences == [1]
    assert jsonl_path.read_bytes() == committed_bytes


@pytest.fixture
def history_catalog_copy():
    """仅在内存副本注入索引差异，不改写正式 fixture 的已提交数据。"""
    connection = sqlite3.connect(":memory:")
    try:
        yield connection
    finally:
        connection.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation,expected", [
    ("UPDATE messages SET role = 'assistant'", 1),
    ("UPDATE context_view_items SET visible = 0", 0),
    ("UPDATE context_turn_page_coordinates SET root_item_sequence = NULL", 0),
])
async def test_history_turn_visibility_uses_canonical_root_membership(
    integration_client: httpx.AsyncClient,
    integration_workspace_root_path: str,
    history_catalog_copy,
    mutation: str,
    expected: int,
    frozen_provider_prepare,
) -> None:
    session_id = await create_session(integration_client, "canonical root 可见性")
    _seed_rollout(frozen_provider_prepare, Path(integration_workspace_root_path), session_id, count=1)
    storage = RolloutContextStore(
        Path(integration_workspace_root_path) / ".bkyd" / "sessions",
        message_codec=LangChainMessageCodec(),
    )
    with storage.storage.open_read_snapshot(
        session_id, storage.storage.main_thread_id(session_id)
    ) as snapshot:
        snapshot.connection.backup(history_catalog_copy)
        mutate_view_members(history_catalog_copy, mutation)
        copied = replace(snapshot, _connection=history_catalog_copy)
        view_id = history_catalog_copy.execute(
            "SELECT head_view_id FROM branches WHERE status = 'active'"
        ).fetchone()[0]
        bounds = storage.storage.read_history_snapshot_bounds(copied, view_id)
        rows, has_more = storage.storage.read_context_turn_page(
            copied,
            view_id,
            direction="tail",
            anchor_ordinal=None,
            upper_ordinal=bounds.upper_turn_ordinal,
            limit=1,
        )
        assert len(rows) == expected
        assert has_more is False
        assert len(storage.storage.read_context_turn_ids(copied, view_id, ["job-0001"])) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("defect", ["pointer", "membership"])
async def test_history_bounded_final_rejects_mismatched_canonical_pointer(
    integration_client: httpx.AsyncClient,
    integration_workspace_root_path: str,
    history_catalog_copy,
    defect: str,
    frozen_provider_prepare,
) -> None:
    session_id = await create_session(integration_client, "final pointer 必须一致")
    _seed_rollout(frozen_provider_prepare, Path(integration_workspace_root_path), session_id, count=1)
    storage = RolloutContextStore(
        Path(integration_workspace_root_path) / ".bkyd" / "sessions",
        message_codec=LangChainMessageCodec(),
    )
    thread_id = storage.storage.main_thread_id(session_id)
    jsonl_bytes = storage.storage.jsonl_path(session_id, thread_id=thread_id).read_bytes()
    with storage.storage.open_read_snapshot(session_id, thread_id) as snapshot:
        snapshot.connection.backup(history_catalog_copy)
        copied = replace(snapshot, _connection=history_catalog_copy)
        view_id = storage.storage._active_context_view_id(copied.connection, copied.checkpoint_ns)
        assert view_id is not None
        if defect == "pointer":
            history_catalog_copy.execute(
                "UPDATE turns SET final_message_sequence = 2, final_message_id = 'assistant-tool-0001'"
            )
            error = "final projection 与 canonical Turn/item 指针不一致"
        else:
            mutate_view_members(history_catalog_copy,
                "DELETE FROM context_view_items WHERE view_id=? AND item_id IN (SELECT final_item_id FROM turn_records)",
                (view_id,),
            )
            error = "canonical final item 缺少可见 view membership"
        with pytest.raises(RuntimeError, match=error):
            storage.storage.read_turn_projections(copied, view_id, ["job-0001"])
    assert (
        storage.storage.jsonl_path(session_id, thread_id=thread_id).read_bytes()
        == jsonl_bytes
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation,error", [
    ("UPDATE turn_records SET last_execution_id='missing-execution'", "Turn 与 last execution owner/identity 不一致"),
    ("UPDATE turn_records SET session_id='foreign-session'", "Turn 与 last execution owner/identity 不一致"),
    ("UPDATE turn_records SET thread_id='foreign-thread'", "Turn 与 last execution owner/identity 不一致"),
    ("UPDATE executions SET session_id='foreign-session'", "Turn 与 last execution owner/identity 不一致"),
    ("UPDATE executions SET thread_id='foreign-thread'", "Turn 与 last execution owner/identity 不一致"),
    ("UPDATE executions SET turn_id='foreign-turn'", "Turn 与 last execution owner/identity 不一致"),
    ("UPDATE executions SET job_id=turn_id", "Turn 与 last execution Job 身份不得别名"),
])
async def test_history_job_identity_requires_canonical_last_execution(
    integration_client: httpx.AsyncClient,
    integration_workspace_root_path: str,
    history_catalog_copy,
    mutation: str,
    error: str,
    frozen_provider_prepare,
) -> None:
    session_id = await create_session(integration_client, "真实 Job 归属必须一致")
    _seed_rollout(frozen_provider_prepare, Path(integration_workspace_root_path), session_id, count=1)
    storage = RolloutContextStore(
        Path(integration_workspace_root_path) / ".bkyd" / "sessions",
        message_codec=LangChainMessageCodec(),
    )
    thread_id = storage.storage.main_thread_id(session_id)
    jsonl_path = storage.storage.jsonl_path(session_id, thread_id=thread_id)
    jsonl_bytes = jsonl_path.read_bytes()
    with storage.storage.open_read_snapshot(session_id, thread_id) as snapshot:
        snapshot.connection.backup(history_catalog_copy)
        copied = replace(snapshot, _connection=history_catalog_copy)
        view_id = storage.storage._active_context_view_id(copied.connection, copied.checkpoint_ns)
        assert view_id is not None
        assert storage.storage.read_turn_projections(copied, view_id, ["job-0001"])["job-0001"]["job_id"] == "history-job:job-0001"
        mutate_view_members(history_catalog_copy, mutation)
        # 验证纯坐标读取的归属校验；完整正文另受更早的 canonical 读取边界约束。
        with pytest.raises(RuntimeError, match=error):
            storage.storage.read_turn_projections(copied, view_id, ["job-0001"], include=frozenset({"metadata"}), outline=True)
        if "SET session_id=" in mutation or "SET thread_id=" in mutation:
            with pytest.raises(ValueError, match="canonical item 的 Turn/execution 历史 owner 不一致"):
                storage.storage.read_turn_projections(copied, view_id, ["job-0001"])
        else:
            with pytest.raises(RuntimeError, match=error):
                storage.storage.read_turn_projections(copied, view_id, ["job-0001"])
    assert jsonl_path.read_bytes() == jsonl_bytes


@pytest.mark.asyncio
async def test_item_navigation_and_process_details_share_http_snapshot(
    integration_client: httpx.AsyncClient,
    integration_workspace_root_path: str,
    frozen_provider_prepare,
) -> None:
    """通过正式路由核 Item around、四项补读和轻轮廓的冻结来源。"""
    session_id = await create_session(integration_client, "节点定位与逐层读取")
    _seed_rollout(frozen_provider_prepare, Path(integration_workspace_root_path), session_id, count=8, tool_count=2)
    path = f"/api/v1/sessions/{session_id}/history"
    tail = await _load_history(integration_client, session_id, {"direction": "tail"})
    binding = {name: tail[name] for name in ("source_view_id", "source_view_revision")}
    outline_response = await integration_client.post(path, json={
        "turn_ids": ["job-0008"], "include": ["activity_outline", "assistant_text"], **binding,
    })
    assert outline_response.status_code == 200, outline_response.text
    assert outline_response.json()["request_id"] == outline_response.headers["x-request-id"]
    outline = outline_response.json()["data"]
    assert {name: outline[name] for name in binding} == binding
    parts = outline["items"][0]["response_items"]
    assert parts
    assert all(part["projection"] == "summary" for part in parts if not part.get("final"))
    final, = (part for part in parts if part.get("final"))
    assert final["projection"] == "detail" and final["text"] and not final.get("truncated")
    assert all(not (part.get("text") or part.get("arguments") or part.get("result"))
               for part in parts if part["kind"] in {"reasoning", "tool_call", "tool_result"})
    ids = list(dict.fromkeys(part["source"]["item_id"] for part in parts))
    assert len(ids) >= 5
    selected = ids[:4]
    point = await _load_history(integration_client, session_id, {
        "turn_ids": ["job-0008"], "item_ids": selected,
        "include": ["text", "reasoning_detail", "tool_call", "tool_result"], **binding,
    })
    assert {part["source"]["item_id"] for part in point["items"][0]["response_items"]} == set(selected)
    assert point["next_cursor"] is None and point["before_cursor"] is None and point["after_cursor"] is None
    exact = {"turn_ids": ["job-0008"], "item_ids": selected,
             "include": ["text", "reasoning_detail", "tool_call", "tool_result"]}
    committed = await _load_history(integration_client, session_id, {
        **exact, "committed_item_revision": binding["source_view_revision"],
    })
    assert committed["items"][0]["response_items"] == point["items"][0]["response_items"]
    future_commit = await integration_client.post(path, json={
        **exact, "committed_item_revision": binding["source_view_revision"] + 1,
    })
    assert future_commit.status_code == 409, future_commit.text
    for invalid in (exact, {**exact, **binding, "committed_item_revision": binding["source_view_revision"]}):
        invalid_response = await integration_client.post(path, json=invalid)
        assert invalid_response.status_code == 422, invalid_response.text
    around = await _load_history(integration_client, session_id, {
        "direction": "around", "anchor_item_id": ids[0], "before_turns": 0, "after_turns": 0,
        "include": ["user", "metadata", "final_response", "internal"],
    })
    assert around["located_item"]["item_id"] == ids[0]
    assert around["located_item"]["turn_id"] == "job-0008"
    assert [item["ordinal"] for item in around["items"]] == [8]
    assert around["has_before"] and not around["has_after"]
    missing = await integration_client.post(path, json={"direction":"around", "anchor_item_id":"missing-item"})
    assert missing.status_code == 404, missing.text
    assert missing.json()["request_id"] == missing.headers["x-request-id"]
    missing_context = json.loads(missing.headers["x-backyard-error-context"])
    assert missing_context["stage"] == "history_locate"
    assert missing_context["error_type"] == "HistoryItemUnavailableError"
    assert missing_context["target"] == {"session_id":session_id, "thread_id":tail["thread_id"], "item_id":"missing-item"}
    too_many = await integration_client.post(path, json={
        "turn_ids": ["job-0008"], "item_ids": ids[:5], **binding,
    })
    assert too_many.status_code == 422, too_many.text
    wrong_owner = await integration_client.post(path, json={
        "turn_ids": ["job-0007"], "item_ids": [ids[0]], **binding,
    })
    assert wrong_owner.status_code == 400, wrong_owner.text
    stale = await integration_client.post(path, json={
        "turn_ids": ["job-0008"], "item_ids": [ids[0]],
        "source_view_id": binding["source_view_id"],
        "source_view_revision": binding["source_view_revision"] + 1,
    })
    assert stale.status_code == 409, stale.text
    assert stale.json()["request_id"] == stale.headers["x-request-id"]
    # 详情请求没有推进或重写主窗口的 cursor。
    before = await _load_history(integration_client, session_id, {"direction": "before", "cursor": tail["before_cursor"]})
    assert [item["ordinal"] for item in before["items"]] == [1, 2, 3]
