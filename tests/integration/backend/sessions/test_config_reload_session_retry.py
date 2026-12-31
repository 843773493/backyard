from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path

import commentjson
import httpx
import pytest

from app.core.path_utils import get_session_path_resolver
from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.harness.python.run_context import TestRunContext
from tests.support.api_helpers import (
    wait_for_opened_message,
    with_message_run_operation_id,
)
from tests.support.api_waiters import wait_for_job_done
from tests.support.model_stream.config import ModelStreamReplay, model_stream_replay
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.processes.workspace import (
    close_backend_process,
    start_backend_process,
)


@pytest.fixture
def retry_model(request: pytest.FixtureRequest) -> Iterator[ModelStreamReplay]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    with model_stream_replay(
        context.artifacts_dir,
        runtime_root=context.runtime_root_for_node(request.node.nodeid),
        business_assertion="failed-session-retry-after-model-configuration-reload",
    ) as replay:
        yield replay


async def _wait_for_failed_job(
    client: httpx.AsyncClient,
    job_id: str,
) -> dict[str, object]:
    for _ in range(60):
        response = await client.get(f"/api/v1/jobs/{job_id}")
        assert response.status_code == 200, response.text
        job = response.json()["data"]
        if job["status"] in {"failed", "timed_out"}:
            return job
        if job["status"] in {"completed", "succeeded", "cancelled"}:
            pytest.fail(f"预期 Job 失败，实际状态: {job['status']}")
        await asyncio.sleep(0.1)
    pytest.fail(f"等待失败 Job 超时: {job_id}")


@pytest.mark.asyncio
@pytest.mark.parametrize("before_turn", [True, False], ids=["queue-preparation", "provider-rejection"])
async def test_persisted_failed_session_retries_after_model_configuration_reload(
    request: pytest.FixtureRequest,
    integration_workspace_root_path: str,
    integration_workspace_config_path: str,
    retry_model: ModelStreamReplay,
    before_turn: bool,
) -> None:
    port_block = integration_ports_for_file(Path(request.node.fspath))
    workspace_root = Path(integration_workspace_root_path).resolve()
    config_path = Path(integration_workspace_config_path).resolve()
    config = commentjson.loads(config_path.read_text(encoding="utf-8"))
    workspace = config["settings"]["workspace"]
    primary_provider = workspace["llm"]["providers"]["primary"]
    provider_options = config["profiles"]["provider.primary"]["settings"]["model_options"]
    provider_options.update({
        "endpoint": f"http://127.0.0.1:{port_block.port(10)}/v1",
        "api_key": "secret:sec_" + "1" * 32 if before_turn else "", "custom_llm_provider": "openai",
    })
    primary_provider["models"]["default"]["model"] = "e2e-stub-model"
    workspace["llm"]["model_plans"]["default"]["fallbacks"] = []
    config_path.write_text(
        json.dumps(config, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    def start_backend(log_name: str):
        return start_backend_process(
            workspace_root=str(workspace_root),
            port=port_block.port(0),
            log_name=log_name,
            asgi_app="tests.support.e2e_control.backend_app:app",
            env_overrides={
                **retry_model.environment,
                "BACKYARD_GATEWAY_URL": f"http://127.0.0.1:{port_block.port(1)}",
                "LITELLM_LOCAL_MODEL_COST_MAP": "true",
            },
        )

    backend = start_backend("config-reload-session-retry")
    gateway = None
    try:
        gateway = await asyncio.to_thread(
            start_gateway_process, workspace_root=workspace_root, port=port_block.port(1),
            default_backend_url=f"http://127.0.0.1:{backend.port}",
        )
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway.port}",
            headers={**LOCAL_TOKEN_HEADERS, "X-Workspace-ID": backend.workspace_id},
            timeout=30,
        ) as client:
            session_response = await client.post(
                "/api/v1/sessions",
                json={"title": "Config Reload Retry Integration"},
            )
            assert session_response.status_code == 200, session_response.text
            session_id = session_response.json()["data"]["session_id"]
            main = await client.get(f"/api/v1/sessions/{session_id}/main-thread")
            assert main.status_code == 200, main.text
            thread_id = main.json()["data"]["thread_id"]
            # 缺少凭据时上游只会看到修复后的首次请求；上游拒绝则保留已完成的失败轮次。
            interactions = [build_cassette(
                asset_id="config-reload-retry", model=model_name,
                url=f"http://127.0.0.1:{port_block.port(10)}/v1/chat/completions",
                status=status,
                frames=chat_completion_frames(
                    response_id=f"chatcmpl-reload-{status}", model=model_name,
                    deltas=({"role": "assistant", "content": text},), finish_reason="stop",
                ),
            ).raw["interactions"][0] for status, model_name, text in (
                (400, "e2e-stub-model", "config-reload-initial-rejection"),
                (200, "e2e-retry-model", "CONFIG_RELOAD_RETRY_OK"),
            )]
            if before_turn:
                interactions.pop(0)
            call_ids = retry_model.control.plan_model_calls(session_id, thread_id, interactions)
            message_response = await client.post(
                f"/api/v1/sessions/{session_id}/messages",
                json=with_message_run_operation_id({
                    "message": {"content": "请回复 CONFIG_RELOAD_RETRY_OK"},
                    "run": {"mode": "single_agent", "agent_id": "default"},
                }),
            )
            assert message_response.status_code == 200, message_response.text
            accepted = message_response.json()["data"]
            message_id = accepted["message_id"]
            controls = f"/api/v1/jobs/control?session_id={session_id}&thread_id={thread_id}"

            async def assert_held() -> str:
                state = (await client.get(controls)).raise_for_status().json()["data"]
                assert state["state"] == "paused" and state["execution_id"] is None
                queue = await client.get(f"/api/v1/sessions/{session_id}/pending-requests", params={"thread_id": thread_id})
                row, = queue.raise_for_status().json()["data"]["requests"]
                assert row["message_id"] == message_id and row["operation_id"] == accepted["operation_id"]
                assert row["waiting_reason"] and row["editable"] and row["withdrawable"]
                history = await client.get(f"/api/v1/sessions/{session_id}/messages")
                assert history.raise_for_status().json()["data"]["items"] == []
                return state["pause_id"]

            if before_turn:
                assert accepted["disposition"] == "queued"
                assert accepted["job_id"] is accepted["turn_id"] is accepted["execution_id"] is None
                pause_id = await assert_held()
            else:
                failed = await _wait_for_failed_job(client, accepted["job_id"])
                assert failed["status"] == "failed"
                assert failed["error_message"].startswith("模型执行失败: stage=execution-provider, error=")

            config = commentjson.loads(config_path.read_text(encoding="utf-8"))
            config["profiles"]["provider.primary"]["settings"]["model_options"]["api_key"] = ""
            config["settings"]["workspace"]["llm"]["providers"]["primary"]["models"]["default"]["model"] = "e2e-retry-model"
            config_path.write_text(
                json.dumps(config, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            for _ in range(100):
                current = await client.get(f"/api/v1/workspaces/{backend.workspace_id}/model-plans")
                assert current.status_code == 200, current.text
                plan = next(item for item in current.json()["data"]["plans"] if item["model_plan_id"] == "default")
                if plan["primary"]["model"] == "e2e-retry-model":
                    break
                await asyncio.sleep(0.05)
            else:
                pytest.fail("等待当前格式模型配置生效超时")

            prior_pid = backend.process.pid
            await asyncio.to_thread(close_backend_process, backend)
            resolver = get_session_path_resolver(workspace_root / ".bkyd" / "sessions")
            trace = resolver.resolve_session_node(session_id) / "logs" / "traces" / "trace.sqlite"
            # 缺失诊断记录时，重启后的重试仍应依据原已提交终态。
            if not before_turn:
                assert trace.is_file()
                trace.rename(retry_model.artifacts / "trace-before-retry.sqlite")
            backend = await asyncio.to_thread(start_backend, "config-reload-session-retry-cold")
            assert backend.process.pid != prior_pid

            if before_turn:
                assert await assert_held() == pause_id
                resumed = await client.post(controls, json={
                    "action": "resume", "expected_pause_id": pause_id, "expected_execution_id": None,
                })
                resumed.raise_for_status()
                replayed = await wait_for_opened_message(client, accepted)
            else:
                replay_response = await client.post(
                    f"/api/v1/sessions/{session_id}/messages/{message_id}/replay",
                    json={"action": "retry_failed", "acknowledge_context_only": True},
                )
                assert replay_response.status_code == 200, replay_response.text
                replayed = replay_response.json()["data"]
            assert replayed["job_id"] != accepted["job_id"]
            completed = await wait_for_job_done(client, replayed["job_id"])
            assert completed["status"] in {"completed", "succeeded"}
            history = await client.get(f"/api/v1/sessions/{session_id}/messages")
            assert history.status_code == 200, history.text
            assert any(message["role"] == "assistant" and message["content"] == "CONFIG_RELOAD_RETRY_OK"
                       for message in history.json()["data"]["items"])
            assert sum(message["role"] == "user" for message in history.json()["data"]["items"]) == 1
            expected_models = ("e2e-retry-model",) if before_turn else ("e2e-stub-model", "e2e-retry-model")
            for call_id, model_name in zip(call_ids, expected_models, strict=True):
                record = json.loads((retry_model.artifacts / f"{call_id}.json").read_text(encoding="utf-8"))
                assert record["identity"] == {
                    "session_id": session_id, "thread_id": thread_id, "model_call_id": call_id,
                }
                assert record["request"]["stream"] is True
                assert record["request"]["model"] == model_name
            with retry_model.control._condition:
                assert sum(count for namespace, count in retry_model.control._counters.items()
                           if namespace.startswith("model_call/")) == len(expected_models)
    finally:
        if gateway is not None:
            close_gateway_process(gateway)
        close_backend_process(backend)

    saved = commentjson.loads(config_path.read_text(encoding="utf-8"))
    assert saved["config_version"] == config["config_version"]
    assert saved["settings"]["workspace"]["llm"]["providers"]["primary"]["models"]["default"]["model"] == "e2e-retry-model"
