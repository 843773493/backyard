from __future__ import annotations

import json
import shutil
from pathlib import Path

import httpx
import pytest

from app.core.resource_uri import resource_display_uri
from tests.support.api_helpers import with_message_run_operation_id
from tests.support.api_waiters import wait_for_job_done
from tests.support.messages import last_assistant_message
from tests.support.model_stream.config import ModelStreamReplay
from tests.support.model_stream.config import (
    fixed_provider as fixed_provider,  # noqa: PLC0414
)


@pytest.fixture(scope="module")
def e2e_workspace_config_path(e2e_workspace_config_path: str) -> str:
    """图片和视频均走本次模板的 Responses 方案。"""
    path = Path(e2e_workspace_config_path)
    config = json.loads(path.read_text(encoding="utf-8"))
    workspace = config["settings"]["workspace"]
    workspace["agents"]["default"] = {
        "name": "Vision Test Assistant",
        "instructions": {"system_prompt": "你是一个图片识别测试助手。回答必须简短、直接，并准确描述用户提供图片中的可见几何图形和颜色。"},
        "model_plan_id": "backup-3",
        "tools": {"denylist": [], "confirmation_required": []},
    }
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return str(path)


def _assert_input_media(
    client: httpx.AsyncClient, record: dict, filename: str, *, capture: Path | None, minimum: int,
) -> None:
    assert record["role"] == "user"
    attachment = record["response_metadata"]["attachments"][0]
    assert attachment["file_id"] == resource_display_uri(
        scope="workspace", scope_id=client.headers["X-Backyard-Workspace-Id"],
        kind="files", tail_segments=("root", "assets", filename),
    )
    assert isinstance(record["content"], list)
    images = [block["image_url"]["url"] for block in record["content"] if block["type"] == "image_url"]
    assert len(set(images)) >= minimum
    if capture:
        request = json.loads(capture.read_text(encoding="utf-8"))["request"]
        sent = [
            block["image_url"] for message in request["input"] if message["role"] == "user"
            for block in message["content"] if block["type"] == "input_image"
        ]
        assert sent == images
        assert all(image.startswith("data:image/") for image in sent)


def _assert_vision_answer_mentions_shapes(text: str) -> None:
    normalized = text.lower()
    assert ("红" in normalized or "red" in normalized) and (
        "圆" in normalized or "circle" in normalized
    ), f"回复未识别红色圆形: {text}"
    assert ("蓝" in normalized or "blue" in normalized) and (
        "三角" in normalized or "triangle" in normalized
    ), f"回复未识别蓝色三角形: {text}"
    assert ("绿" in normalized or "green" in normalized) and (
        "方" in normalized or "square" in normalized
    ), f"回复未识别绿色方块: {text}"


def _assert_video_answer_mentions_timeline(text: str) -> None:
    normalized = text.lower()
    assert ("红" in normalized or "red" in normalized) and (
        "red start" in normalized
    ), f"回复未识别红色开头: {text}"
    assert ("绿" in normalized or "green" in normalized) and (
        "green middle" in normalized
    ), f"回复未识别绿色中段: {text}"
    assert ("蓝" in normalized or "blue" in normalized) and (
        "blue end" in normalized
    ), f"回复未识别蓝色结尾: {text}"


@pytest.mark.asyncio
@pytest.mark.upstream("model")
async def test_vision_model_receives_image_attachment(
    client: httpx.AsyncClient,
    is_debug: bool,
    fixed_provider: ModelStreamReplay | None,
) -> None:
    create_session_response = await client.post(
        "/api/v1/sessions",
        json={"title": "Vision Attachment Test"},
    )
    assert create_session_response.status_code == 200
    session = create_session_response.json()["data"]
    session_id = session["session_id"]
    capture = None
    if fixed_provider:
        call, = fixed_provider.plan_responses(session_id, session["thread_id"], ["红色圆形、蓝色三角形和绿色方块。"])
        capture = fixed_provider.artifacts / f"{call}.json"

    message_response = await client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json=with_message_run_operation_id({
            "message": {
                "content": (
                    "请判断图片中是否有红色圆形、蓝色三角形、绿色方块。"
                    "请分别说明每个图形是否存在。"
                ),
                "attachments": [
                    {
                        "file_id": "assets/test.jpg",
                        "name": "test.jpg",
                        "content_type": "image/jpeg",
                    }
                ],
            },
            "run": {
                "mode": "single_agent",
                "agent_id": "default",
            },
        }),
    )
    assert message_response.status_code == 200, message_response.text
    job_id = message_response.json()["data"]["job_id"]

    await wait_for_job_done(
        client,
        job_id,
        max_attempts=100000 if is_debug else 120,
    )

    messages_response = await client.get(f"/api/v1/sessions/{session_id}/messages")
    assert messages_response.status_code == 200
    result = last_assistant_message(messages_response.json()["data"]["items"])
    _assert_vision_answer_mentions_shapes(result)

    state_response = await client.get(f"/api/v1/sessions/{session_id}/agent-state/messages")
    assert state_response.status_code == 200
    jsonl = state_response.json()["data"]["jsonl"]
    records = [json.loads(line) for line in jsonl.splitlines() if line.strip()]
    _assert_input_media(client, records[0], "test.jpg", capture=capture, minimum=1)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="视频附件抽帧需要 ffmpeg")
@pytest.mark.asyncio
@pytest.mark.upstream("model")
async def test_video_attachment_input_is_sampled_to_frames(
    client: httpx.AsyncClient,
    is_debug: bool,
    fixed_provider: ModelStreamReplay | None,
) -> None:
    create_session_response = await client.post(
        "/api/v1/sessions",
        json={"title": "Video Attachment Test"},
    )
    assert create_session_response.status_code == 200
    session = create_session_response.json()["data"]
    session_id = session["session_id"]
    capture = None
    if fixed_provider:
        call, = fixed_provider.plan_responses(session_id, session["thread_id"], ["红色 RED START，绿色 GREEN MIDDLE，蓝色 BLUE END。"])
        capture = fixed_provider.artifacts / f"{call}.json"

    message_response = await client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json=with_message_run_operation_id({
            "message": {
                "content": "请按时间顺序说明视频里的颜色和英文文字。",
                "attachments": [
                    {
                        "file_id": "assets/multimodal-test.mp4",
                        "name": "multimodal-test.mp4",
                        "content_type": "video/mp4",
                    }
                ],
            },
            "run": {
                "mode": "single_agent",
                "agent_id": "default",
            },
        }),
    )
    assert message_response.status_code == 200, message_response.text
    job_id = message_response.json()["data"]["job_id"]

    await wait_for_job_done(
        client,
        job_id,
        max_attempts=100000 if is_debug else 120,
    )

    messages_response = await client.get(f"/api/v1/sessions/{session_id}/messages")
    assert messages_response.status_code == 200
    result = last_assistant_message(messages_response.json()["data"]["items"])
    _assert_video_answer_mentions_timeline(result)

    state_response = await client.get(f"/api/v1/sessions/{session_id}/agent-state/messages")
    assert state_response.status_code == 200
    jsonl = state_response.json()["data"]["jsonl"]
    records = [json.loads(line) for line in jsonl.splitlines() if line.strip()]
    _assert_input_media(client, records[0], "multimodal-test.mp4", capture=capture, minimum=3)
    assert records[0]["response_metadata"]["attachments"][0]["content_type"] == "video/mp4"
