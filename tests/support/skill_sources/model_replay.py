"""Gateway／Workspace Skill 来源用例共用的模型回放和真实 Job 观察。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import commentjson
import httpx
import pytest

from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.harness.python.run_context import TestRunContext
from tests.support.api_helpers import with_message_run_operation_id
from tests.support.e2e_control.harness import E2ETestControlHarness
from tests.support.model_stream.config import model_stream_replay

SKILL_NAME = "gateway-frozen-proof"
FRONTMATTER = f"---\r\nname: {SKILL_NAME}\r\ndescription: Gateway raw snapshot proof\r\n---\r\n"


MODEL = "gateway-skill-test-model"
ENDPOINT = "https://opencode.ai/zen/v1"


@dataclass
class ModelState:
    control: E2ETestControlHarness
    config_path: Path
    artifacts: Path
    call_ids: list[str] = field(default_factory=list)

    @property
    def requests(self) -> list[dict]:
        return [json.loads(path.read_text())["request"] for call_id in self.call_ids
                if (path := self.artifacts / f"{call_id}.json").is_file()]

    @property
    def environment(self) -> dict[str, str]:
        return {**self.control.environment, "BACKYARD_TEST_MODEL_STREAM_CONFIG": str(self.config_path)}

    def plan(self, session_id: str, thread_id: str, *replies: tuple[dict, str]) -> list[str]:
        interactions = [build_cassette(
            asset_id="gateway-skill-response", model=MODEL,
            url=f"{ENDPOINT}/chat/completions",
            frames=chat_completion_frames(response_id="chatcmpl-gateway-skill", model=MODEL,
                                          deltas=(delta,), finish_reason=reason),
        ).raw["interactions"][0] for delta, reason in replies]
        calls = self.control.plan_model_calls(session_id, thread_id, interactions)
        self.call_ids.extend(calls)
        return calls


def _skill_reply(call_id: str, *, tracked: bool = False) -> tuple[dict, str]:
    arguments = {"name": SKILL_NAME, **({"mode": "tracked"} if tracked else {})}
    return {"role": "assistant", "tool_calls": [{
        "index": 0, "id": call_id, "type": "function",
        "function": {"name": "skill_load", "arguments": json.dumps(arguments)},
    }]}, "tool_calls"


def _text_reply(text: str) -> tuple[dict, str]:
    return {"role": "assistant", "content": text}, "stop"


@pytest.fixture
def scripted_model(request: pytest.FixtureRequest) -> Iterator[ModelState]:
    context = TestRunContext.from_test_file(Path(request.node.path))
    with model_stream_replay(
        context.artifacts_dir, runtime_root=context.runtime_root_for_node(request.node.nodeid),
        business_assertion="gateway-skill-source-flow",
    ) as replay:
        yield ModelState(replay.control, replay.config_path, replay.artifacts)


async def _job(client: httpx.AsyncClient, session_id: str) -> dict:
    response = await client.post(f"/api/v1/sessions/{session_id}/messages", json=with_message_run_operation_id({
        "message": {"content": "继续验证已登记的 Skill 来源"},
        "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    assert response.status_code == 200, response.text
    job_id = response.json()["data"]["job_id"]
    return await _wait_job(client, job_id)


async def _wait_job(client: httpx.AsyncClient, job_id: str) -> dict:
    async with asyncio.timeout(30):
        while True:
            response = await client.get(f"/api/v1/jobs/{job_id}")
            assert response.status_code == 200, response.text
            job = response.json()["data"]
            if job["status"] in {"completed", "succeeded", "failed", "cancelled", "timed_out"}:
                return job
            await asyncio.sleep(0.05)


def _configure_model(config_path: Path, endpoint: str) -> None:
    config = commentjson.loads(config_path.read_text())
    workspace_settings = config["settings"]["workspace"]
    workspace_settings["llm"]["providers"] = {
        "gateway-skill-test": {
            "config_ref": "#/profiles/provider.gateway-skill-test",
            "models": {"default": {"model": "gateway-skill-test-model", "config_ref": "context:provider/gateway-skill-test"}},
        }
    }
    config["profiles"]["provider.gateway-skill-test"] = {
        "extends": "context:workspace",
        "settings": {"model_options": {
                "endpoint": endpoint,
                "api_key": "",
                "custom_llm_provider": "openai",
                "api_mode": {
                    "protocol": "chat_completions",
                    "model_info": {
                        "supports_function_calling": True,
                        "supports_reasoning": False,
                    },
                    "supports_reasoning": {"reasoning_content": False},
                },
            },
        }}
    workspace_settings["llm"]["model_plans"] = {"default": {
        "name": "默认方案", "primary": {"provider_id": "gateway-skill-test", "model_id": "default"}, "fallbacks": [],
    }}
    for agent in workspace_settings["agents"].values():
        # 只保留内置工具，移除与来源闭包无关的外部 Provider 引用。
        agent["tools"]["custom"] = []
    workspace_settings.setdefault("runtime", {}).setdefault("gateway", {})["connection"] = {"timeout_seconds": 2}
    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n")
