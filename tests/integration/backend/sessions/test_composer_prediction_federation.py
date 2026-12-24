"""通过真实联邦 Gateway 验证输入预测请求的独立取消和交付授权。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import commentjson
import httpx
import pytest

from tests.harness.python.run_context import TestRunContext
from tests.support.api_helpers import with_message_run_operation_id
from tests.support.communication.cases import FederatedCommunicationCase, _completed
from tests.support.communication.cases import (
    communication_triad as communication_triad,  # noqa: PLC0414
)
from tests.support.communication.federation import CommunicationNode
from tests.support.communication.workspace import prepare_communication_workspace


def _prediction_workspace(context: TestRunContext, model_port: int, gateway_port: int) -> Path:
    workspace = prepare_communication_workspace(context, model_port, gateway_port)
    path = workspace / ".bkyd/workspace.jsonc"
    config = commentjson.loads(path.read_text(encoding="utf-8"))
    agent = config["settings"]["workspace"]["agents"]["default"]
    agent.setdefault("derived_tasks", {})["composer_predictions"] = {"enabled": True}
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return workspace


@pytest.mark.parametrize("communication_triad", [{"prepare_workspace": _prediction_workspace}], indirect=True)
async def test_federated_prediction_disconnect_and_revocation(communication_triad: FederatedCommunicationCase) -> None:
    case = communication_triad
    entry, owner = (case.nodes[name] for name in ("a", "b"))
    created = (await owner.client.post("/api/v1/sessions", json={"title": "联邦预测验收"})).raise_for_status().json()["data"]
    session, thread = created["session_id"], created["thread_id"]
    source_headers = {"X-Backyard-Target-Gateway-Id": owner.gateway_id, "X-Backyard-Workspace-Id": owner.workspace_id}
    thread_url = f"/api/v1/workspaces/{owner.workspace_id}/sessions/{session}/threads/{thread}"
    prediction_url = f"{thread_url}/composer-predictions"
    control = case.replay.control
    ready_phase = "model.response_ready"
    attached_phase = "composer_prediction.observer_attached"
    closed_phase = "composer_prediction.request_closed"
    call_ids = []
    recorded = {}

    async with owner.client.stream("GET", f"{thread_url}/transcript/events", headers=source_headers) as stream:
        records = stream.raise_for_status().aiter_lines()
        await anext(records)

        async def finish_turn(marker: str) -> dict[str, str]:
            main_call, = await case.plan(owner, session, [{"content": f"已核对{marker}。"}], thread_id=thread)
            call_ids.append(main_call)
            accepted = (await owner.client.post(f"{thread_url}/messages", headers=source_headers,
                json=with_message_run_operation_id({
                    "message": {"content": f"请核对{marker}。"}, "run": {"mode": "single_agent", "agent_id": "default"},
                }))).raise_for_status().json()["data"]
            await _completed(owner.client, accepted["job_id"])
            async with asyncio.timeout(10):
                async for line in records:
                    frame = json.loads(line)
                    if frame.get("event") == "transcript.settled" and frame["data"]["job_id"] == accepted["job_id"]:
                        return {"event_id": frame["data"]["prediction_event_id"], "request_key": uuid4().hex, "draft": ""}
            raise AssertionError("已收敛的 Thread 未交付实时预测机会")

        def observe(node: CommunicationNode, payload: dict[str, str], request_id: str) -> asyncio.Task[httpx.Response]:
            return asyncio.create_task(node.client.post(
                prediction_url, json=payload, headers={**source_headers, "X-Request-ID": request_id},
            ))

        first_event = await finish_turn("共享读取")
        first_prediction, = await case.plan(owner, session, [{"content": "请给出下一步。"}], thread_id=thread)
        call_ids.append(first_prediction)
        before_phase = "composer_prediction.before_observe"
        control.arm(first_prediction, ready_phase)
        control.arm("prediction-second-observer", attached_phase)
        control.arm("prediction-before-observe", before_phase)
        control.arm("prediction-before-observe", closed_phase)
        control.arm("prediction-first-observer", closed_phase)
        extra_observers = [f"prediction-extra-observer-{index}" for index in range(6)]
        for operation in extra_observers:
            control.arm(operation, attached_phase)
        tasks = []
        try:
            before = observe(entry, first_event, "prediction-before-observe")
            tasks.append(before)
            await asyncio.to_thread(control.acknowledged, "prediction-before-observe", before_phase, 12)
            before.cancel()
            await asyncio.gather(before, return_exceptions=True)
            await asyncio.to_thread(control.acknowledged, "prediction-before-observe", closed_phase, 3)
            control.release("prediction-before-observe", closed_phase)

            remote = observe(entry, first_event, "prediction-first-observer")
            tasks.append(remote)
            await asyncio.to_thread(control.acknowledged, first_prediction, ready_phase, 12)
            local = observe(owner, first_event, "prediction-second-observer")
            tasks.append(local)
            await asyncio.to_thread(control.acknowledged, "prediction-second-observer", attached_phase, 3)
            extras = [observe(owner, first_event, operation) for operation in extra_observers]
            tasks.extend(extras)
            await asyncio.gather(*(asyncio.to_thread(control.acknowledged, operation, attached_phase, 3)
                                   for operation in extra_observers))
            excess = await observe(entry, first_event, "prediction-excess-observer")
            recorded["observer_capacity"] = excess.raise_for_status().json()
            assert excess.json()["data"] == {"status": "busy"}
            blocked_draft = {**first_event, "request_key": uuid4().hex, "draft": "自己的草稿"}
            blocked_attempt = await observe(entry, blocked_draft, "prediction-other-composer-busy")
            assert blocked_attempt.raise_for_status().json()["data"] == {"status": "busy"}
            remote.cancel()
            await asyncio.gather(remote, return_exceptions=True)
            await asyncio.to_thread(control.acknowledged, "prediction-first-observer", closed_phase, 3)
            control.release("prediction-first-observer", closed_phase)
            control.release("prediction-second-observer", attached_phase)
            for operation in extra_observers:
                control.release(operation, attached_phase)
            control.release(first_prediction, ready_phase)
            received = (await local).raise_for_status()
            recorded["remaining_observer"] = received.json()
            assert received.headers["x-request-id"] == "prediction-second-observer"
            assert received.json()["data"] == {"status": "ready", "suggestion": "请给出下一步。"}
            for response in await asyncio.gather(*extras):
                assert response.raise_for_status().json()["data"] == received.json()["data"]
        finally:
            for operation, phase in (
                ("prediction-before-observe", before_phase), ("prediction-before-observe", closed_phase),
                (first_prediction, ready_phase), ("prediction-second-observer", attached_phase),
                ("prediction-first-observer", closed_phase),
            ):
                control.release(operation, phase)
            for operation in extra_observers:
                control.release(operation, attached_phase)
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        continuation, = await case.plan(owner, session, [{"content": " 的后半句。"}], thread_id=thread)
        call_ids.append(continuation)
        separate = {**first_event, "request_key": uuid4().hex, "draft": "自己的草稿"}
        continued = (await observe(entry, separate, "prediction-own-continuation")).raise_for_status()
        recorded["own_continuation"] = continued.json()
        assert continued.json()["data"] == {"status": "ready", "suggestion": " 的后半句。"}

        second_event = await finish_turn("最后一个观察者")
        cancelled_prediction, = await case.plan(owner, session, [{"content": "取消后这句话必须不可见。"}], thread_id=thread)
        call_ids.append(cancelled_prediction)
        control.arm(cancelled_prediction, ready_phase)
        control.arm("prediction-last-observer", closed_phase)
        abandoned = observe(entry, second_event, "prediction-last-observer")
        try:
            await asyncio.to_thread(control.acknowledged, cancelled_prediction, ready_phase, 12)
            abandoned.cancel()
            await asyncio.gather(abandoned, return_exceptions=True)
            await asyncio.to_thread(control.acknowledged, "prediction-last-observer", closed_phase, 3)
            control.release("prediction-last-observer", closed_phase)
            # 在上游仍卡住时再次请求同一机会，验证最后一个观察者离开后已结束。
            async with asyncio.timeout(2):
                result = await observe(owner, second_event, "prediction-no-retry")
            recorded["cancelled"] = result.raise_for_status().json()
            assert result.json()["data"] == {"status": "stale"}
        finally:
            control.release(cancelled_prediction, ready_phase)
            control.release("prediction-last-observer", closed_phase)
            if not abandoned.done():
                abandoned.cancel()
            await asyncio.gather(abandoned, return_exceptions=True)

        third_event = await finish_turn("交付撤权")
        revoked_prediction, = await case.plan(owner, session, [{"content": "撤权后这句话必须不可见。"}], thread_id=thread)
        call_ids.append(revoked_prediction)
        control.arm(revoked_prediction, ready_phase)
        pending = observe(entry, third_event, "prediction-revoked-observer")
        try:
            await asyncio.to_thread(control.acknowledged, revoked_prediction, ready_phase, 12)
            assert owner.gateway_home is not None
            config_path = owner.gateway_home / "config/gateway.jsonc"
            config = commentjson.loads(config_path.read_text(encoding="utf-8"))
            config.setdefault("settings", {}).setdefault("gateway", {}).setdefault("permissions", {}).setdefault(
                "federation", {},
            )["rules"] = [{"capability": "send", "effect": "deny"}]
            config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            async with asyncio.timeout(3):
                while True:
                    probe = await observe(entry, {"event_id": "0" * 32, "request_key": uuid4().hex, "draft": ""}, "prediction-policy-probe")
                    if probe.status_code == 403:
                        break
                    assert probe.raise_for_status().json()["data"] == {"status": "stale"}
                    await asyncio.sleep(0.05)
            control.release(revoked_prediction, ready_phase)
            denied = await pending
            recorded["revoked"] = {"status": denied.status_code, "body": denied.json(), "request_id": denied.headers["x-request-id"]}
            assert denied.status_code == 403
            assert "撤权后这句话" not in denied.text
        finally:
            control.release(revoked_prediction, ready_phase)
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
    assert len(case.requests()) == len(call_ids) == 7
    (case.artifacts / "prediction-federation.json").write_text(json.dumps(recorded, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
