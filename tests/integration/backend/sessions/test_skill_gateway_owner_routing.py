"""共享唯一 Backend 的独立 Gateway Skill 来源、普通 Job 与冷恢复。"""

from __future__ import annotations

import asyncio
import base64
import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path

import pytest

from app.core.path_utils import get_session_path_resolver
from app.core.resource_uri import (
    parse_resource_uri,
    resource_display_uri,
    thread_resource_uri,
)
from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.harness.python.run_context import TestRunContext
from tests.integration.backend.agents.test_resource_navigation import _tracking_counts
from tests.support.api_helpers import (
    create_session,
    wait_for_opened_message,
    with_message_run_operation_id,
)
from tests.support.communication.cases import (
    _completed,
)
from tests.support.communication.federation import (
    CommunicationNode,
    open_communication_triad,
)
from tests.support.communication.workspace import prepare_communication_workspace
from tests.support.model_stream.config import ModelStreamReplay, model_stream_replay
from tests.support.ports import integration_ports_for_file
from tests.support.processes.workspace import server_pid, start_backend_process

SKILL_NAME = "owner-proof"
OBSERVATION_APP = "tests.support.skill_gateway_observations:app"


def _tool(name: str, arguments: dict[str, object], call_id: str) -> dict[str, object]:
    return {"tool_calls": [{"index": 0, "id": call_id, "type": "function", "function": {
        "name": name, "arguments": json.dumps(arguments, ensure_ascii=False),
    }}]}


async def _until(predicate: Callable[[], bool], seconds: float = 30) -> None:
    async with asyncio.timeout(seconds):
        while not predicate():
            await asyncio.sleep(0.02)


@dataclass
class SkillGatewayCase:
    nodes: dict[str, CommunicationNode]
    replay: ModelStreamReplay
    context: TestRunContext
    snapshots: dict[str, dict[str, object]]
    planned_owners: dict[str, dict[str, str]] = field(default_factory=dict)

    def record(self, name: str, data: object) -> None:
        (self.context.artifacts_dir / (name + ".json")).write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        )

    def observations(self) -> list[dict[str, object]]:
        return [json.loads(line)
                for path in sorted((self.context.artifacts_dir / "skill-request-identity").glob("*.jsonl"))
                for line in path.read_text().splitlines()]

    def source_responses(self, gateway: str) -> list[dict[str, object]]:
        node = self.nodes[gateway]
        path = f"/api/gateway/skill-source-connections/{node.gateway_id}/workspaces/{node.workspace_id}"
        return [row for row in self.observations()
                if row["event"] == "workspace_response" and row["path"] == path]

    def publication_responses(self, gateway: str) -> list[dict[str, object]]:
        node = self.nodes[gateway]
        path = f"/api/gateway/skill-source-connections/{node.gateway_id}/workspaces/{node.workspace_id}/publications/wait"
        return [row for row in self.observations()
                if row["event"] == "workspace_response" and row["path"] == path and row["status"] == 200]

    def assert_exchange(self, row: dict[str, object], gateway: str, request_id: str | None) -> None:
        node = self.nodes[gateway]
        assert row["sent_request_id"] == row["context_request_id"] == request_id
        transport_url = row["url"]
        assert isinstance(transport_url, str)
        assert transport_url.startswith(f"http://127.0.0.1:{self.nodes['a'].gateway.port}/")
        assert row["pid"] == server_pid(node.backend)
        returned_id = row["response_request_id"]
        assert isinstance(returned_id, str) and returned_id.strip()
        if request_id is not None:
            assert returned_id == request_id
        if row["status"] == 304:
            assert not row["has_body"] and row["envelope_request_id"] is None
            assert row["if_none_match"] == row["etag"]
        else:
            assert row["status"] == 200 and row["envelope_request_id"] == returned_id
        kind = "navigation" if row["method"] == "POST" else "snapshot"
        owner, = [receipt for receipt in self.observations()
                  if receipt["event"] == "owner_receipt" and receipt["request_id"] == returned_id
                  and receipt["owner_gateway_id"] == node.gateway_id and receipt["kind"] == kind]
        assert owner["request_gateway_id"] == owner["result_gateway_id"] == node.gateway_id
        assert owner["request_workspace_id"] == owner["result_workspace_id"] == node.workspace_id
        assert owner["result_request_id"] == returned_id and owner["status"] == row["status"]
        assert owner["pid"] == server_pid(node.gateway) and owner["if_none_match"] == row["if_none_match"]
        if kind == "snapshot":
            assert owner["etag"] == row["etag"]

    async def assert_first_snapshot(self, gateway: str, request_id: str, *, backend_pid: int | None = None) -> None:
        def matches() -> list[dict[str, object]]:
            return [row for row in self.source_responses(gateway)
                    if row["sent_request_id"] == request_id and row["status"] == 200
                    and (backend_pid is None or row["pid"] == backend_pid)]

        await _until(lambda: bool(matches()))
        row, = matches()
        self.assert_exchange(row, gateway, request_id)

    async def submit(self, gateway: str, session_id: str, content: str, request_id: str) -> dict[str, object]:
        response = await self.nodes[gateway].client.post(
            f"/api/v1/sessions/{session_id}/messages", headers={"X-Request-ID": request_id},
            json=with_message_run_operation_id({"message": {"content": content}, "run": {"mode": "single_agent", "agent_id": "default"}}),
        )
        assert response.status_code == 200, response.text
        assert response.headers["X-Request-ID"] == response.json()["request_id"] == request_id
        return response.json()["data"]

    async def send(self, gateway: str, session_id: str, content: str, request_id: str) -> dict:
        receipt = await self.submit(gateway, session_id, content, request_id)
        return await wait_for_opened_message(self.nodes[gateway].client, receipt)

    async def assert_created_owner(self, session_id: str, job_id: str, gateway: str, request_id: str) -> None:
        response = await self.nodes["a"].client.get(f"/api/v1/sessions/{session_id}/traces", params={"limit": 200})
        assert response.status_code == 200, response.text
        created, = [event["raw"]["payload"] for event in response.json()["data"]["items"]
                    if event["type"] == "job_created" and event["job_id"] == job_id]
        assert (created["gateway_id"], created["request_id"]) == (self.nodes[gateway].gateway_id, request_id)

    async def restart_backend(self) -> dict[str, int]:
        source, peer = self.nodes["a"], self.nodes["b"]
        previous = source.backend
        assert previous is peer.backend
        previous_pid = server_pid(previous)
        await asyncio.to_thread(source.restart_backend, "kill")
        backend = await asyncio.to_thread(
            start_backend_process, workspace_root=str(source.workspace), port=previous.port,
            log_name="skill-owner-cold-recovery", refresh_user_configuration=False,
            env_unset=("BACKYARD_TEST_COMMUNICATION_BARRIER_DIR", "BACKYARD_TEST_COMMUNICATION_BARRIER_STAGE"),
            env_overrides={
                **self.replay.environment,
                "LITELLM_LOCAL_MODEL_COST_MAP": "true",
                "BACKYARD_GATEWAY_URL": f"http://127.0.0.1:{source.gateway.port}",
                "BACKYARD_TEST_SKILL_OBSERVATION_DIR": str(self.context.artifacts_dir / "skill-request-identity"),
                "BACKYARD_TEST_SKILL_OBSERVATION_ROLE": "backend",
            }, asgi_app=OBSERVATION_APP,
        )
        source.backend = peer.backend = backend
        assert backend.process.pid != previous.process.pid
        return {"before_pid": previous_pid, "after_pid": server_pid(backend)}

    async def plan(self, gateway: str, session_id: str, responses: list[dict[str, object]]) -> list[str]:
        main = await self.nodes[gateway].client.get(f"/api/v1/sessions/{session_id}/main-thread")
        assert main.status_code == 200, main.text
        thread_id = main.json()["data"]["thread_id"]
        port = integration_ports_for_file(self.context.test_file).port(10)
        interactions = [build_cassette(
            asset_id="skill-gateway-owner", model="e2e-stub-model",
            url=f"http://127.0.0.1:{port}/v1/chat/completions",
            frames=chat_completion_frames(
                response_id=f"chatcmpl-skill-owner-{index}", model="e2e-stub-model",
                deltas=({"role": "assistant", **response},),
                finish_reason="tool_calls" if "tool_calls" in response else "stop",
            ),
        ).raw["interactions"][0] for index, response in enumerate(responses)]
        calls = self.replay.control.plan_model_calls(session_id, thread_id, interactions)
        self.planned_owners.update({call: {"session_id": session_id, "thread_id": thread_id, "model_call_id": call} for call in calls})
        return calls

    def request(self, call: str) -> dict[str, object]:
        artifact = json.loads((self.replay.artifacts / (call + ".json")).read_text())
        assert artifact["identity"] == self.planned_owners[call]
        assert artifact["request"]["stream"] is True
        return artifact["request"]

    def assert_skill_calls(self, gateway: str, calls: list[str], *, allow_history: bool = False) -> None:
        first, continuation = (self.request(call) for call in calls)
        other = "b" if gateway == "a" else "a"
        for payload in (first, continuation):
            wire = json.dumps(payload, ensure_ascii=False)
            assert f"skill-gateway-owner-{gateway}" in wire
            if not allow_history:
                assert f"skill-gateway-owner-{other}" not in wire
        results = [json.loads(message["content"])["result"] for message in continuation["messages"]
                   if message["role"] == "tool" and message.get("name") == "skill_load"]
        result, = results
        assert result["error"] is None, result
        assert result["display_uri"] == (
            f"backyard://gateway/{self.nodes[gateway].gateway_id}/resources/skills/{SKILL_NAME}/SKILL.md"
        )
        wire = json.dumps(continuation, ensure_ascii=False)
        assert f"private-skill-owner-{gateway}" in wire
        assert f"private-skill-owner-{other}" not in wire


@pytest.fixture
async def skill_gateways(request: pytest.FixtureRequest):
    base = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    run_node = base.runtime_root_for_node(request.node.nodeid).relative_to(base.output_root)
    context = replace(base, workspace_root=base.workspace_root / run_node).prepare()
    ports = integration_ports_for_file(context.test_file)
    barrier = getattr(request, "param", None)
    observation_environment = {"BACKYARD_TEST_SKILL_OBSERVATION_DIR": str(context.artifacts_dir / "skill-request-identity")}
    environment = {**observation_environment, "BACKYARD_TEST_SKILL_OBSERVATION_ROLE": "backend"}
    if barrier is not None:
        environment.update({"BACKYARD_TEST_COMMUNICATION_BARRIER_DIR": str(context.artifacts_dir),
                            "BACKYARD_TEST_COMMUNICATION_BARRIER_STAGE": barrier})
    with model_stream_replay(
        context.artifacts_dir, runtime_root=base.runtime_root_for_node(request.node.nodeid),
        business_assertion="gateway-skill-owner-routing-and-cold-recovery",
    ) as replay:
        environment.update({**replay.environment, "LITELLM_LOCAL_MODEL_COST_MAP": "true"})
        async with open_communication_triad(
            context, prepare_communication_workspace, ports=ports, same_backend_routes=True,
            backend_asgi_app=OBSERVATION_APP,
            backend_environment=environment,
            gateway_asgi_apps={"a": OBSERVATION_APP, "b": OBSERVATION_APP},
            gateway_environment={**observation_environment, "BACKYARD_TEST_SKILL_OBSERVATION_ROLE": "gateway"},
        ) as nodes:
            snapshots = {}
            for name, node in nodes.items():
                skill = node.gateway_home / "skills" / SKILL_NAME / "SKILL.md"
                skill.parent.mkdir(parents=True)
                skill.write_text(
                    f"---\nname: {SKILL_NAME}\ndescription: skill-gateway-owner-{name}\n---\nprivate-skill-owner-{name}\n",
                    encoding="utf-8", newline="\n",
                )
                async with asyncio.timeout(10):
                    while True:
                        response = await node.client.get(f"/api/gateway/skill-sources/{node.gateway_id}/workspaces/{node.workspace_id}")
                        assert response.status_code == 200, response.text
                        snapshot = response.json()["data"]
                        if snapshot["entries"]:
                            assert snapshot["entries"][0]["content"] == skill.read_bytes().decode("utf-8")
                            snapshots[name] = snapshot
                            break
                        await asyncio.sleep(0.02)
            case = SkillGatewayCase(nodes, replay, context, snapshots)
            try:
                yield case
                assert {path.stem for path in replay.artifacts.glob("*.json")} == set(case.planned_owners), "真实模型调用必须逐个匹配 owner 计划，不能漏调或额外调用"
            finally:
                case.record("provider-requests", [json.loads(path.read_text()) for path in sorted(replay.artifacts.glob("*.json"))])
                case.record("topology", {name: {
                    "gateway_id": node.gateway_id, "gateway_pid": server_pid(node.gateway),
                    "backend_pid": server_pid(node.backend), "workspace_id": node.workspace_id,
                    "gateway_home": str(node.gateway_home), "channels": node.channels(),
                } for name, node in nodes.items()})


async def test_shared_backend_routes_snapshot_navigation_and_concurrent_messages_to_true_owner(skill_gateways):
    case = skill_gateways
    source, target = case.nodes["a"], case.nodes["b"]
    own_path = f"/api/gateway/skill-sources/{target.gateway_id}/workspaces/{target.workspace_id}"
    rejected = await source.client.get(own_path)
    assert rejected.status_code == 409 and rejected.json()["detail"] == "Gateway Skill source owner mismatch"
    connected_path = own_path.replace("/skill-sources/", "/skill-source-connections/")
    connected = await source.client.get(connected_path, headers={"X-Request-ID": "req-skill-connected-B"})
    assert connected.status_code == 200, connected.text
    assert connected.json()["data"] == case.snapshots["b"]
    assert connected.headers["X-Request-ID"] == connected.json()["request_id"] == "req-skill-connected-B"
    conditional = await source.client.get(connected_path, headers={
        "If-None-Match": connected.headers["ETag"], "X-Request-ID": "req-skill-conditional-B",
    })
    assert conditional.status_code == 304 and conditional.headers["ETag"] == connected.headers["ETag"]
    assert conditional.headers["X-Request-ID"] == "req-skill-conditional-B" and not conditional.content
    uri = f"backyard://gateway/{target.gateway_id}/resources/skills/{SKILL_NAME}/SKILL.md"
    navigation = await source.client.post(connected_path + "/navigation", headers={"X-Request-ID": "req-skill-direct-navigation-B"},
                                          json={"uri": uri, "operation": "read"})
    assert navigation.status_code == 200, navigation.text
    assert navigation.headers["X-Request-ID"] == navigation.json()["request_id"] == "req-skill-direct-navigation-B"
    assert navigation.json()["data"]["node"]["uri"] == uri
    assert navigation.json()["data"]["content"] == case.snapshots["b"]["entries"][0]["content"]
    # 真实 Workspace 导航必须先由 B 请求绑定B；同一 Backend 的连接URL仍是A。
    product_path = f"/api/v1/workspaces/{target.workspace_id}/resources/navigation"
    product_navigation = await target.client.post(product_path, headers={"X-Request-ID": "req-skill-product-navigation-B"},
                                                  json={"uri": uri, "operation": "read"})
    assert product_navigation.status_code == 200, product_navigation.text
    assert product_navigation.headers["X-Request-ID"] == product_navigation.json()["request_id"] == "req-skill-product-navigation-B"
    assert product_navigation.json()["data"] == navigation.json()["data"]
    own_uri = uri.replace(target.gateway_id, source.gateway_id)
    own_navigation = await source.client.post(product_path, headers={"X-Request-ID": "req-skill-product-navigation-A"},
                                             json={"uri": own_uri, "operation": "read"})
    assert own_navigation.status_code == 200, own_navigation.text
    assert own_navigation.headers["X-Request-ID"] == own_navigation.json()["request_id"] == "req-skill-product-navigation-A"
    for name in case.nodes:
        request_id = "req-skill-product-navigation-" + name.upper()
        row, = [row for row in case.observations()
                if row["event"] == "workspace_response" and row["sent_request_id"] == request_id]
        case.assert_exchange(row, name, request_id)
    wrong_context = await source.client.post(product_path, json={"uri": uri, "operation": "read"})
    assert wrong_context.status_code == 403, wrong_context.text
    assert wrong_context.json()["detail"]["code"] == "scope_mismatch"
    outside = await source.client.get(connected_path.replace(target.workspace_id, "outside-workspace"))
    assert outside.status_code == 403
    unknown = await source.client.get(connected_path.replace(target.gateway_id, "gateway_" + "0" * 32))
    assert unknown.status_code == 409

    sessions = {name: await create_session(node.client, "独立 owner " + name) for name, node in case.nodes.items()}
    calls = {name: await case.plan(name, session, [
        _tool("skill_load", {"name": SKILL_NAME, "mode": "snapshot"}, "call_owner_" + name),
        {"content": "Skill owner " + name + " 已验证"},
    ]) for name, session in sessions.items()}
    opened = await asyncio.gather(*(case.send(name, sessions[name], "owner-run-" + name, "req-owner-run-" + name) for name in case.nodes))
    completed = await asyncio.gather(*(_completed(case.nodes[name].client, job["job_id"]) for name, job in zip(case.nodes, opened, strict=True)))
    assert len({job["job_id"] for job in completed}) == 2
    for name, job in zip(case.nodes, opened, strict=True):
        case.assert_skill_calls(name, calls[name])
        await case.assert_created_owner(sessions[name], job["job_id"], name, "req-owner-run-" + name)
        await case.assert_first_snapshot(name, "req-owner-run-" + name)

    # 默认以发布通知触发正文对账，不等周期性 304。先等两端在初始 cursor 上完成一次空闲等待。
    def independent_snapshots(name):
        return [row for row in case.source_responses(name) if row["sent_request_id"] is None]

    before = {}
    cursors = {}
    for name in case.nodes:
        await _until(lambda name=name: any(not row["publication"]["changed"]
                                           for row in case.publication_responses(name)))
        cursors[name] = case.publication_responses(name)[-1]["publication"]["cursor"]
        before[name] = len(independent_snapshots(name))
    for name, node in case.nodes.items():
        skill = node.gateway_home / "skills" / SKILL_NAME / "SKILL.md"
        skill.write_text(skill.read_text() + "独立观察新 revision " + name + "\n")
    observer_rows = []
    for name in case.nodes:
        await _until(lambda name=name: any(not row["publication"]["changed"] and
                                           row["publication"]["cursor"] != cursors[name]
                                           for row in case.publication_responses(name)))
        publications = [row for row in case.publication_responses(name)
                        if row["publication"]["cursor"] != cursors[name]]
        changed, idle = publications[:2]
        assert changed["publication"]["changed"] and not idle["publication"]["changed"]
        assert changed["publication"]["cursor"] == idle["publication"]["cursor"]
        for row in (changed, idle):
            assert row["sent_request_id"] is row["context_request_id"] is None
            assert row["response_request_id"] == row["envelope_request_id"]
            assert row["publication"]["gateway_id"] == case.nodes[name].gateway_id
            assert row["publication"]["workspace_id"] == case.nodes[name].workspace_id
        rows = independent_snapshots(name)[before[name]:]
        refreshed, = rows
        assert refreshed["status"] == 200 and refreshed["etag"] != refreshed["if_none_match"]
        for row in rows:
            assert row["task"] == "workspace-gateway-skill-sources:" + case.nodes[name].gateway_id
            case.assert_exchange(row, name, None)
        observer_rows.extend(rows)
    observer_ids = [row["response_request_id"] for row in observer_rows]
    assert len(set(observer_ids)) == len(observer_ids)
    assert not set(observer_ids) & {"req-owner-run-a", "req-owner-run-b"}
    case.record("request-identity-exchanges", case.observations())
    case.record("connected-owner-results", {"snapshot": connected.json(), "navigation": navigation.json(), "jobs": completed})


async def test_remote_skill_navigation_is_lightweight_encoded_and_fixed_to_owner(skill_gateways: SkillGatewayCase):
    case = skill_gateways
    source, target = case.nodes["a"], case.nodes["b"]
    for name, node in case.nodes.items():
        root = node.gateway_home / "skills" / SKILL_NAME
        (root / "references/deep").mkdir(parents=True)
        (root / ".notes").mkdir()
        (root / "scripts").mkdir()
        (root / "references/deep/中文 文档.v2.md").write_text(f"多层正文 owner-{name} Ω\n", encoding="utf-8", newline="\n")
        (root / ".notes/100%.txt").write_text(f"点号目录 owner-{name}\n", encoding="utf-8", newline="\n")
        (root / "%2e%2e.txt").write_text(f"字面百分号 owner-{name}\n", encoding="utf-8", newline="\n")
        (root / "scripts/non-text.bin").write_bytes(b"\xff")
        (root / "scripts/media %.PNG").write_bytes(b"\xff" + f"media-owner-{name}".encode() * 300)
        (root / "scripts/read-range.txt").write_bytes(b"\xef\xbb\xbfalpha\r\nbeta\r\ngamma\n")
        (root / "ignore-scope").mkdir()
        (root / "ignore-scope/.gitignore").write_text("hidden.txt\n" if name == "b" else "visible.txt\n")
        for filename in ("hidden.txt", "visible.txt"):
            (root / "ignore-scope" / filename).write_text(f"remoteignore owner-{name}\n")
        for index in range(257):
            (root / f"references/deep/bulk-needle-{index:03}.txt").write_text(f"未追踪 owner-{name}\n", encoding="utf-8", newline="\n")

    connected_path = f"/api/gateway/skill-source-connections/{target.gateway_id}/workspaces/{target.workspace_id}"
    product_path = f"/api/v1/workspaces/{target.workspace_id}/resources/navigation"
    root_uri = resource_display_uri(scope="gateway", scope_id=target.gateway_id, kind="skills", tail_segments=(SKILL_NAME,))
    receipts = []

    def persistent_facts() -> dict[str, object]:
        sessions = target.workspace / ".bkyd/sessions"
        return {
            "tracking": _tracking_counts(case.context.workspace_root),
            "session_files": {str(path.relative_to(sessions)): sha256(path.read_bytes()).hexdigest()
                              for path in sorted(sessions.rglob("*")) if path.is_file()},
        }

    before = persistent_facts()
    publication = await source.client.get(connected_path)
    assert publication.status_code == 200, publication.text
    assert publication.json()["data"] == case.snapshots["b"]

    async def navigate(uri: str, operation: str, *, route: str = "connection", status: int = 200, **extra: object) -> dict:
        request_id = f"req-remote-navigation-{len(receipts):03}"
        client, path = (source.client, connected_path + "/navigation") if route == "connection" else (target.client, product_path)
        response = await client.post(path, headers={"X-Request-ID": request_id}, json={"uri": uri, "operation": operation, **extra})
        body = response.json()
        receipts.append({"route": route, "uri": uri, "operation": operation, "status": response.status_code,
                         "header_request_id": response.headers["X-Request-ID"], "body": body})
        case.record("remote-navigation-receipts", receipts)
        assert response.status_code == status, response.text
        assert response.headers["X-Request-ID"] == request_id
        for private in (str(target.workspace), *(str(node.gateway_home) for node in case.nodes.values()), "local-dev-token"):
            assert private not in response.text
        if status != 422:
            assert body["request_id"] == request_id
            owner, = [row for row in case.observations()
                      if row["event"] == "owner_receipt" and row["request_id"] == request_id and row["kind"] == "navigation"]
            assert owner["pid"] == server_pid(target.gateway)
            assert owner["owner_gateway_id"] == owner["request_gateway_id"] == owner["result_gateway_id"] == target.gateway_id
            assert owner["request_workspace_id"] == owner["result_workspace_id"] == target.workspace_id
            assert owner["result_request_id"] == request_id and owner["status"] == status
        else:
            assert body["detail"][0]["loc"] == ["body", "operation"]
            assert "input" not in body["detail"][0]
            assert body["request_id"] == request_id
            assert not any(row["event"] == "owner_receipt" and row["request_id"] == request_id for row in case.observations())
        if status != 200:
            return body
        data = body["data"]
        assert set(data) == {"node", "entries", "content", "truncated", "next_cursor", "truncation_reason", "view",
                             "coverage", "counts", "skip_counts", "skip_examples", "effective_depth",
                             "content_encoding", "media_type", "mime_type", "line_offset", "matches", "contexts"}
        assert data["view"] == "live"
        assert data["node"]["uri"] == parse_resource_uri(uri, local_gateway_id=target.gateway_id).display_uri
        for node in (data["node"], *data["entries"]):
            assert set(node) == {"uri", "canonical_uri", "resource_shape", "operations", "child_path", "stat"}
            assert node["canonical_uri"] is None
            assert node["uri"].startswith(root_uri)
        if route == "workspace":
            row, = [row for row in case.observations()
                    if row["event"] == "workspace_response" and row["sent_request_id"] == request_id]
            case.assert_exchange(row, "b", request_id)
        return data

    for route in ("connection", "workspace"):
        root = await navigate(root_uri, "describe", route=route)
        assert root["node"]["stat"]["size"] >= 0
        assert set(root["node"]["stat"]) == {"size", "modified_at_ms", "changed_at_ms"}
        assert root["node"] == {"uri": root_uri, "canonical_uri": None, "resource_shape": "directory", "operations": ["describe", "list", "search"],
                                "child_path": "file_segments", "stat": root["node"]["stat"]}
        listed = await navigate(root_uri, "list", route=route)
        entries = {node["uri"].rsplit("/", 1)[1]: node for node in listed["entries"]}
        skill_uri = entries["SKILL.md"]["uri"]
        assert entries["SKILL.md"]["operations"] == ["describe", "read", "search"] and entries["SKILL.md"]["child_path"] is None
        searched = await navigate(skill_uri, "search", route=route, search_mode="content", query="private-skill-owner-b")
        assert searched["matches"] == [{
            "uri": skill_uri, "line": 5, "column": 1, "text": "private-skill-owner-b",
            "snippet_start_column": 1, "truncated": False,
            "end_line": 5, "end_column": 22, "utf16_column": 1, "utf16_end_column": 22, "snippet_start_utf16_column": 1,
        }]
        assert (await navigate(skill_uri, "read", route=route))["content"] == case.snapshots["b"]["entries"][0]["content"]
        explicit = resource_display_uri(scope="gateway", scope_id=target.gateway_id, kind="skills",
                                        tail_segments=(SKILL_NAME, "SKILL.md"), gateway_authority=target.gateway_id)
        assert (await navigate(explicit, "read", route=route))["node"]["uri"] == skill_uri
        references = await navigate(entries["references"]["uri"], "list", route=route)
        deep, = references["entries"]
        assert deep["resource_shape"] == "directory" and deep["uri"].endswith("/references/deep")
        found = await navigate(deep["uri"], "search", route=route, query="中文 文档")
        child, = found["entries"]
        assert child["uri"] == root_uri + "/references/deep/%E4%B8%AD%E6%96%87%20%E6%96%87%E6%A1%A3.v2.md"
        assert (await navigate(child["uri"], "read", route=route))["content"] == "多层正文 owner-b Ω\n"
        bounded = await navigate(child["uri"], "read", route=route, max_bytes=4)
        assert bounded["content"] == "多" and bounded["truncated"]
        dot = await navigate(entries[".notes"]["uri"], "list", route=route)
        literal_percent, = dot["entries"]
        assert literal_percent["uri"] == root_uri + "/.notes/100%25.txt"
        assert (await navigate(literal_percent["uri"], "read", route=route))["content"] == "点号目录 owner-b\n"
        assert entries["%252e%252e.txt"]["uri"] == root_uri + "/%252e%252e.txt"
        assert (await navigate(entries["%252e%252e.txt"]["uri"], "read", route=route))["content"] == "字面百分号 owner-b\n"
        media = await navigate(root_uri + "/scripts/media%20%25.PNG", "read", route=route, read_format="auto", max_bytes=8192, max_response_bytes=16384)
        assert media["content_encoding"] == "base64" and media["media_type"] == "image" and media["mime_type"] == "image/png"
        assert base64.b64decode(media["content"]) == b"\xff" + b"media-owner-b" * 300
        assert not media["truncated"]
        rejected = await navigate(root_uri + "/scripts/media%20%25.PNG", "read", route=route, status=400, read_format="auto", max_bytes=1)
        assert rejected["detail"]["owner"] == "resource_file_operations" and rejected["detail"]["reason"] == "file_byte_limit"
        ranged = await navigate(root_uri + "/scripts/read-range.txt", "read", route=route, line_offset=2, max_lines=1)
        assert ranged["content"] == "beta\r\n" and ranged["line_offset"] == 2
        assert ranged["truncated"] and ranged["truncation_reason"] == "line_limit"
        searched_context = await navigate(root_uri + "/scripts/read-range.txt", "search", route=route,
            search_mode="content", query="beta", search_options={"context_lines": 1})
        assert searched_context["matches"][0]["line"] == 2
        assert searched_context["contexts"] == [
            {"uri": root_uri + "/scripts/read-range.txt", "line": 1, "text": "\ufeffalpha", "truncated": False},
            {"uri": root_uri + "/scripts/read-range.txt", "line": 3, "text": "gamma", "truncated": False},
        ]
        # 中继 A 与目标 B 的同名规则相反，必须由 B 的原 owner 解释。
        ignored = await navigate(root_uri + "/ignore-scope", "search", route=route,
            search_mode="content", query="remoteignore", search_options={"ignore_mode": "respect"})
        assert [match["uri"] for match in ignored["matches"]] == [root_uri + "/ignore-scope/visible.txt"]
        assert ignored["matches"][0]["text"] == "remoteignore owner-b"
        unignored = await navigate(root_uri + "/ignore-scope", "search", route=route,
            search_mode="content", query="remoteignore", search_options={"ignore_mode": "none"})
        assert {match["uri"] for match in unignored["matches"]} == {
            root_uri + "/ignore-scope/hidden.txt", root_uri + "/ignore-scope/visible.txt",
        }
        bulk = await navigate(root_uri, "search", route=route, query="bulk-needle", limit=7)
        assert len(bulk["entries"]) == 7 and bulk["truncated"] and bulk["coverage"] == "partial"
        assert all(node["resource_shape"] == "file" for node in bulk["entries"])
        assert (await navigate(bulk["entries"][0]["uri"], "read", route=route))["content"] == "未追踪 owner-b\n"

    # 同名文件分别属于 A/B；固定 B 的路径不能读取 A，也不能把读能力提升为目录或写能力。
    for uri, operation, code in (
        (root_uri.replace(target.gateway_id, source.gateway_id), "list", "scope_mismatch"),
        (root_uri, "read", "capability_denied"),
        (root_uri + "/SKILL.md", "list", "capability_denied"),
        (root_uri + "/SKILL.md/child", "read", "capability_denied"),
    ):
        denied = await navigate(uri, operation, status=403)
        assert denied["detail"]["owner"] == "resource_uri_resolver" and denied["detail"]["code"] == code
    for suffix, code in (("/%2e%2e", "dot_segment"), ("/references%2Fdeep", "invalid_character")):
        denied = await navigate(root_uri + suffix, "read", status=400)
        assert denied["detail"]["owner"] == "resource_uri_grammar" and denied["detail"]["code"] == code
    await navigate(root_uri + "/SKILL.md", "write", status=422)
    invalid_content = await navigate(root_uri + "/scripts/non-text.bin", "read", status=400)
    assert invalid_content["detail"] == {"owner": "resource_file_operations", "code": "invalid_encoding",
                                         "reason": "utf8", "message": "文件内容不是有效的 UTF-8 文本"}
    outside = case.context.workspace_root / "remote-private-proof.txt"
    outside.write_text("私有根外正文\n")
    link = target.gateway_home / "skills" / SKILL_NAME / "references/escape"
    link.symlink_to(outside)
    denied = await navigate(root_uri + "/references/escape", "read", status=403)
    assert denied["detail"]["code"] == "capability_denied"
    link.unlink()

    after = persistent_facts()
    assert after == before
    current = await source.client.get(connected_path)
    assert current.status_code == 200 and current.json()["data"] == publication.json()["data"]
    assert current.headers["ETag"] == publication.headers["ETag"]
    assert not list(case.replay.artifacts.glob("*.json"))
    assert not case.source_responses("a") and not case.source_responses("b")
    case.record("remote-navigation-lightweight", {"before": before, "after": after, "publication": current.json(),
                                                  "backend_pid": server_pid(target.backend), "owner_pid": server_pid(target.gateway)})


async def test_model_glob_read_and_search_gateway_skill_children_without_activation(skill_gateways: SkillGatewayCase):
    case = skill_gateways
    target = case.nodes["b"]
    for name, node in case.nodes.items():
        directory = node.gateway_home / "skills" / SKILL_NAME / "references" / "scripts"
        directory.mkdir(parents=True)
        (directory / f"owner-{name}-中文 %.txt").write_text(f"read-body-owner-{name}\n")
        bulk = directory / "bulk"
        bulk.mkdir()
        for index in range(257):
            (bulk / f"bulk-{index:03}.txt").write_text(f"untracked-bulk-owner-{name}\n")
    root_uri = resource_display_uri(scope="gateway", scope_id=target.gateway_id,
                                    kind="skills", tail_segments=(SKILL_NAME,))
    session = await create_session(target.client, "模型目录导航")
    request_id = "req-model-glob-navigation"
    resolver = get_session_path_resolver(target.workspace / ".bkyd/sessions")

    def tracking_facts():
        counts = _tracking_counts(case.context.workspace_root)
        # 每次真实模型请求都会保存 assembly binding；核其仍指向原 activation，而非禁止正常装配记录。
        counts = {key: value for key, value in counts.items() if not key.endswith(":resource_activation_assembly_bindings")}
        database = resolver.resolve_thread_node(session, resolver.main_thread_id(session)) / "rollout/index.sqlite"
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
            owners = connection.execute("""SELECT DISTINCT activation_snapshot_id, bindings_hash,
                activation_provenance_hash FROM resource_activation_assembly_bindings
                JOIN resource_activation_snapshot_headers USING(session_id,thread_id,activation_snapshot_id)
                ORDER BY activation_snapshot_id, bindings_hash, activation_provenance_hash""").fetchall()
            control_states = connection.execute(
                "SELECT * FROM context_source_control_states ORDER BY session_id,thread_id,source_id",
            ).fetchall()
        assert owners
        return {"counts": counts, "assembly_owners": owners, "control_states": control_states}

    scripts_uri = root_uri + "/references/scripts"
    child_uri = scripts_uri + "/owner-b-%E4%B8%AD%E6%96%87%20%25.txt"
    calls = await case.plan("b", session, [
        _tool("glob", {"path": root_uri}, "call_model_overview_root"),
        _tool("read_file", {"path": root_uri + "/SKILL.md"}, "call_model_read_skill"),
        _tool("glob", {"path": root_uri + "/references"}, "call_model_overview_references"),
        _tool("glob", {"path": scripts_uri}, "call_model_overview_scripts"),
        _tool("glob", {"path": scripts_uri, "pattern": "owner-b-*.txt"}, "call_model_glob"),
        _tool("grep", {"path": child_uri, "pattern": "read-body-owner-b", "output_mode": "content"}, "call_model_grep"),
        _tool("read_file", {"path": child_uri}, "call_model_read_child"),
        {"content": "已验证目标 Gateway 的多层目录和实际文件正文"},
    ])
    phase = "model.response_ready"
    case.replay.control.arm(calls[0], phase)
    try:
        opened = await case.send("b", session, "浏览目标 Skill 目录", request_id)
        await asyncio.to_thread(case.replay.control.acknowledged, calls[0], phase)
        # 请求已封存、工具尚未执行；保留原测试对真实 preparation 后状态的观察点。
        before = tracking_facts()
    finally:
        case.replay.control.release(calls[0], phase)
    await _completed(target.client, opened["job_id"])
    for call in calls:
        case.request(call)
    payload = case.request(calls[-1])
    tools = {message["tool_call_id"]: message for message in payload["messages"] if message["role"] == "tool"}
    assert set(tools) == {
        "call_model_overview_root", "call_model_read_skill", "call_model_overview_references", "call_model_overview_scripts",
        "call_model_glob", "call_model_grep", "call_model_read_child",
    }
    listed = [json.loads(tools[name]["content"])["result"] for name in (
        "call_model_overview_root", "call_model_overview_references", "call_model_overview_scripts",
    )]
    assert [result["node"]["uri"] for result in listed] == [root_uri, root_uri + "/references", scripts_uri]
    for result in listed:
        assert not result["truncated"] and result["view"] == "live"
    assert root_uri + "/SKILL.md" in {entry["uri"] for entry in listed[0]["entries"]}
    assert root_uri + "/references" in {entry["uri"] for entry in listed[0]["entries"]}
    assert scripts_uri in {entry["uri"] for entry in listed[1]["entries"]}
    child, = [entry for entry in listed[-1]["entries"] if entry["resource_shape"] == "file"]
    assert child["uri"] == child_uri
    assert "5\tprivate-skill-owner-b" in tools["call_model_read_skill"]["content"]
    assert [entry["uri"] for entry in json.loads(tools["call_model_glob"]["content"])["entries"]] == [child_uri]
    assert child_uri in tools["call_model_grep"]["content"]
    assert "read-body-owner-b" in tools["call_model_grep"]["content"] and "read-body-owner-a" not in tools["call_model_grep"]["content"]
    assert "1\tread-body-owner-b" in tools["call_model_read_child"]["content"] and "read-body-owner-a" not in tools["call_model_read_child"]["content"]
    wire = json.dumps(payload, ensure_ascii=False)
    assert "owner-a-" not in wire and "private-skill-owner-a" not in wire
    rows = [row for row in case.observations() if row["event"] == "workspace_response"
            and row["method"] == "POST" and row["sent_request_id"] == request_id]
    assert len(rows) == 7
    for row in rows:
        assert row["sent_request_id"] == row["context_request_id"] == row["response_request_id"] == row["envelope_request_id"] == request_id
        assert row["status"] == 200 and row["pid"] == server_pid(target.backend)
    assert {row["uri"] for row in rows} == {result["node"]["uri"] for result in listed} | {
        root_uri + "/references/scripts/owner-b-%E4%B8%AD%E6%96%87%20%25.txt", root_uri + "/SKILL.md",
    }
    owners = [row for row in case.observations() if row["event"] == "owner_receipt"
              and row["request_id"] == request_id and row["kind"] == "navigation"]
    assert len(owners) == 7
    for row in owners:
        assert row["pid"] == server_pid(target.gateway)
        assert row["owner_gateway_id"] == row["request_gateway_id"] == row["result_gateway_id"] == target.gateway_id
        assert row["request_workspace_id"] == row["result_workspace_id"] == target.workspace_id
        assert row["result_request_id"] == request_id and row["status"] == 200
    after = tracking_facts()
    assert before == after
    case.record("model-glob-navigation", {"results": listed, "before": before, "after": after, "receipts": rows})


async def test_read_skill_does_not_replace_call_frozen_activation(skill_gateways: SkillGatewayCase):
    case = skill_gateways
    target = case.nodes["b"]
    original = case.snapshots["b"]["entries"][0]
    skill_file = target.gateway_home / "skills" / SKILL_NAME / "SKILL.md"
    body = original["content"].split("---\n", 2)[2]
    updated = original["content"].replace(body, "changed-after-read-owner-b Ω\n")
    skill_uri = resource_display_uri(scope="gateway", scope_id=target.gateway_id,
        kind="skills", tail_segments=(SKILL_NAME, "SKILL.md"))
    session = await create_session(target.client, "读取后冻结激活")
    calls = await case.plan("b", session, [
        _tool("read_file", {"path": skill_uri}, "call_frozen_skill_read"),
        _tool("skill_load", {"name": SKILL_NAME}, "call_frozen_skill_load"),
        {"content": "普通读取和冻结激活保持独立"},
    ])
    phase = "model.response_ready"
    case.replay.control.arm(calls[1], phase)
    try:
        opened = await case.send("b", session, "先读取再激活 Skill", "req-read-then-frozen-load")
        await asyncio.to_thread(case.replay.control.acknowledged, calls[1], phase)
        reached, = [event for event in case.replay.control.events if event["operation_id"] == calls[1] and event["phase"] == phase]
        async with asyncio.timeout_at(reached["at"] + 15):
            frozen_request = case.request(calls[1])
            read, = [message for message in frozen_request["messages"] if message["role"] == "tool"]
            assert "5\tprivate-skill-owner-b" in read["content"]
            # 发起 skill_load 的请求已封存；仍由真实 Gateway watcher 发布新版来源。
            skill_file.write_text(updated, encoding="utf-8", newline="\n")
            raw_path = f"/api/gateway/skill-sources/{target.gateway_id}/workspaces/{target.workspace_id}"
            async with asyncio.timeout(10):
                while True:
                    response = await target.client.get(raw_path)
                    assert response.status_code == 200, response.text
                    current = response.json()["data"]
                    if current["revision"] != case.snapshots["b"]["revision"]:
                        assert current["entries"][0]["content"] == updated
                        assert current["entries"][0]["entry_identity"] == original["entry_identity"]
                        break
                    await asyncio.sleep(0.02)
    finally:
        case.replay.control.release(calls[1], phase)
    await _completed(target.client, opened["job_id"])
    payload = case.request(calls[-1])
    receipts = [json.loads(message["content"])["result"] for message in payload["messages"]
                if message["role"] == "tool" and message.get("name") == "skill_load"]
    receipt, = receipts
    assert receipt["status"] == "loaded" and receipt["tracked"] is False, receipt
    assert receipt["display_uri"] == skill_uri
    assert receipt["content_hash"] == "sha256:" + sha256(body.encode()).hexdigest()
    assert "changed-after-read-owner-b" not in json.dumps(payload, ensure_ascii=False)
    assert skill_file.read_text() == updated and receipt["revision"] != current["entries"][0]["revision"]
    case.record("read-then-frozen-load", {"receipt": receipt, "original": original, "current": current})


async def test_queued_job_cold_restore_keeps_frozen_gateway_and_request_id(skill_gateways):
    case = skill_gateways
    session_id = await create_session(case.nodes["a"].client, "冷恢复 owner 队列")
    active, = await case.plan("a", session_id, [{"content": "原活跃执行结束"}])
    phase = "model.response_ready"
    case.replay.control.arm(active, phase)
    try:
        await case.send("a", session_id, "owner-active-hold", "req-owner-active-a")
        await asyncio.to_thread(case.replay.control.acknowledged, active, phase)
        reached, = [event for event in case.replay.control.events if event["operation_id"] == active and event["phase"] == phase]
        async with asyncio.timeout_at(reached["at"] + 45):
            case.request(active)
            calls = await case.plan("b", session_id, [
                _tool("skill_load", {"name": SKILL_NAME, "mode": "snapshot"}, "call_pending_owner_b"),
                {"content": "Skill owner b 已验证"},
            ])
            pending = await case.submit("b", session_id, "owner-pending-b", "req-owner-pending-b")
            queued = await case.nodes["a"].client.get(f"/api/v1/sessions/{session_id}/pending-requests")
            assert queued.status_code == 200, queued.text
            entry, = queued.json()["data"]["requests"]
            assert entry["message_id"] == pending["message_id"]
            assert entry["job_id"] is pending["job_id"] is None
            assert (entry["gateway_id"], entry["request_id"]) == (case.nodes["b"].gateway_id, "req-owner-pending-b")
            # 原 active 在后端停止后才解除；待处理输入仍由真实队列 owner 恢复。
            previous_pid = server_pid(case.nodes["a"].backend)
            await asyncio.to_thread(case.nodes["a"].restart_backend, "kill")
        case.replay.control.release(active, phase)
        previous = case.nodes["a"].backend
        backend = await asyncio.to_thread(case.nodes["a"].backend_start)
        case.nodes["a"].backend = case.nodes["b"].backend = backend
        assert backend.process.pid != previous.process.pid
        restored = await case.nodes["a"].client.get(f"/api/v1/sessions/{session_id}/pending-requests")
        assert restored.status_code == 200, restored.text
        opened = await wait_for_opened_message(case.nodes["a"].client, pending)
        job = await _completed(case.nodes["a"].client, opened["job_id"])
        case.assert_skill_calls("b", calls, allow_history=True)
        await case.assert_created_owner(session_id, opened["job_id"], "b", "req-owner-pending-b")
        await case.assert_first_snapshot("b", "req-owner-pending-b", backend_pid=server_pid(backend))
        case.record("pending-cold-owner", {"queued": queued.json(), "job": job, "old_pid": previous_pid, "new_pid": server_pid(backend)})
    finally:
        case.replay.control.release(active, phase)


@pytest.mark.parametrize("skill_gateways", ["after_input"], indirect=True)
async def test_collaboration_input_cold_restore_uses_frozen_owner_without_request_context(skill_gateways):
    case = skill_gateways
    source, target = case.nodes["a"], case.nodes["b"]
    source_session = await create_session(source.client, "来源 A")
    target_session = await create_session(target.client, "目标 B 冷恢复")

    target_thread = (await target.client.get(f"/api/v1/sessions/{target_session}/main-thread")).raise_for_status().json()["data"]["thread_id"]
    source_calls = await case.plan("a", source_session, [
        _tool("send_message_to_thread", {
            "target_thread_uri": thread_resource_uri(target.workspace_id, target_session, target_thread, gateway_authority=target.gateway_id),
            "delivery": "queue", "content": "owner-input-b",
        }, "call_owner_source_send"),
        {"content": "来源发送已接受"},
    ])
    target_calls = await case.plan("b", target_session, [
        _tool("skill_load", {"name": SKILL_NAME, "mode": "snapshot"}, "call_input_owner_b"),
        {"content": "Skill owner b 已验证"},
    ])
    request_id = "req-owner-input-source"
    source_job = await case.send("a", source_session, "owner-send-to-b", request_id)
    await _completed(source.client, source_job["job_id"])
    receipt, = [json.loads(message["content"])["result"] for message in case.request(source_calls[-1])["messages"]
                if message["role"] == "tool" and message.get("name") == "send_message_to_thread"]
    marker = case.context.artifacts_dir / "barrier-after_input.json"
    await _until(marker.exists)
    assert json.loads(marker.read_text())["communication_id"] == receipt["communication_id"]
    queued = await target.client.get(f"/api/v1/sessions/{target_session}/pending-requests")
    frozen, = queued.raise_for_status().json()["data"]["requests"]
    assert frozen["operation_id"] == receipt["admission_id"]
    assert (frozen["gateway_id"], frozen["request_id"]) == (target.gateway_id, request_id)
    assert frozen["job_id"] is frozen["execution_binding"] is None

    restart = await case.restart_backend()
    activity = (await source.client.post("/api/gateway/federation/relay", json={
        "operation": "thread_activity", "target": receipt["target"],
        "body": {"source": receipt["source"], "target": receipt["target"], "communication_id": receipt["communication_id"]},
    })).raise_for_status().json()["data"]
    completed = await _completed(source.client, activity["job_id"])
    case.assert_skill_calls("b", target_calls)
    await case.assert_created_owner(target_session, activity["job_id"], "b", request_id)
    await case.assert_first_snapshot("b", request_id, backend_pid=restart["after_pid"])
    database = get_session_path_resolver(target.workspace / ".bkyd/sessions").resolve_thread_node(
        target_session, target_thread,
    ) / "rollout/index.sqlite"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        assert connection.execute(
            "SELECT job_id, execution_id, phase FROM execution_queue WHERE composer_operation_id=?",
            (receipt["admission_id"],),
        ).fetchall() == [(activity["job_id"], activity["execution_id"], "terminal")]
        assert connection.execute("SELECT COUNT(*) FROM runtime_execution_wakeups").fetchone() == (0,)
    case.record("collaboration-input-cold-owner", {"frozen": frozen, "activity": activity, "restart": restart, "job": completed})
