"""真实插件切版及撤销。只在模型上游回放，无页面交互。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import zipfile
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from pathlib import Path

import commentjson
import httpx
import pytest

from app.core.path_utils import get_session_path_resolver
from app.core.text_diff import apply_source_unified_diff
from app.domain.itemized.epoch.source_protocol import parse_source_blocks
from app.gateway.runtime.service_plugins.runtime import plugin_runtime_lifespan
from app.gateway.runtime.skill_sources import GatewaySkillSourceOwner
from app.gateway.secrets.vault import SecretVault
from app.schemas.gateway.service_plugin import PluginBinding, RestartPluginRequest
from app.schemas.internal_v2.resource_navigation import ResourceNavigationRequest
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.skill_catalog import (
    skill_catalog_from_activation,
)
from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.harness.python.run_context import TestRunContext
from tests.integration.backend.sessions.test_session_activity import (
    _submit_message,
    _wait_for_job_terminal,
)
from tests.integration.clients.web.itemized_context.test_fork_prefix_recovery import (
    prefix_runtime as prefix_runtime,  # noqa: PLC0414 — 独立工作区、端口及模型捕获。
)
from tests.integration.clients.web.itemized_context.test_fork_prefix_recovery import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414 — 共用正式构建入口。
)
from tests.support.api_helpers import patch_main_thread_selection
from tests.support.api_waiters import wait_for_workspace_ready
from tests.support.model_stream.config import ModelStreamReplay
from tests.support.plugin_package import install_plugin_async, native_plugin_target
from tests.support.ports import integration_ports_for_file
from tests.support.sealed_request_audit import audit_sealed_requests
from tests.support.service_plugin_stream_probe import STREAM_PLUGIN_SOURCE

GUIDES = ("browser-control", "debugging")


def _archive(artifacts: Path, version: str, *, barrier: Path | None = None, workspace_scope: bool = False) -> Path:
    package = artifacts / f"guides-{version}.zip"
    manifest = {"manifest_version": 1, "package_id": "test.catalog.guides", "version": version,
        "target": native_plugin_target("python"), "name": "目录绑定", "extension_contract_version": 1,
        "plugins": [{"id": "guides", "name": "静态声明", "instance_scope": "workspace" if workspace_scope else "gateway", "runtime": "python",
            "entrypoint": ["server.py"], "management_protocol_version": 1,
            "requires": [{"extension_point": point, "version": 1} for point in ("services", "skills")],
            "contributes": {"services": [{"service_id": "events", "service_type": "terminal", "protocol": "http"}],
                "skills": [{"id": name, "path": f"skills/{name}"} for name in GUIDES]}}]}
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("plugin.jsonc", json.dumps(manifest))
        setup = ""
        if barrier:
            setup = f"""import os, time
from pathlib import Path
barrier = Path({str(barrier)!r})
with (barrier / 'starts').open('a') as log:
    print(os.getpid(), file=log)
if (barrier / 'fail').exists():
    raise RuntimeError("controlled startup failure")
while not (barrier / 'ready').exists():
    time.sleep(0.02)
"""
        archive.writestr("server.py", setup + STREAM_PLUGIN_SOURCE)
        for name in GUIDES:
            archive.writestr(f"skills/{name}/SKILL.md", f"---\nname: {name}\ndescription: {name} guide\n---\nGUIDE_BODY\n")
    return package


async def test_bound_catalog_changes_only_with_visible_content(
    request: pytest.FixtureRequest, prefix_runtime: tuple[str, Path, ModelStreamReplay, int, Path],
) -> None:
    base, workspace, replay, _, token = prefix_runtime
    path = Path(request.node.path)
    artifacts = TestRunContext.from_test_file(path).prepare().artifacts_dir
    headers = {"X-Local-Token": token.read_text().strip()}
    captures = {}
    async with httpx.AsyncClient(base_url=base, headers=headers, trust_env=False, timeout=60) as client:
        owner = (await client.get("/api/gateway/workspaces")).raise_for_status().json()["data"]["active_workspace"]
        gateway, target = owner["gateway_id"], owner["workspace_id"]
        client.headers.update({"X-Backyard-Target-Gateway-Id": gateway, "X-Backyard-Workspace-Id": target})
        await wait_for_workspace_ready(client, target)
        for version in ("1.0.0", "1.1.0"):
            package = _archive(artifacts, version, barrier=artifacts if version == "1.1.0" else None)
            await install_plugin_async(lambda url, body: client.post(url, json=body), gateway_id=gateway,
                path=str(package), expected_digest=hashlib.sha256(package.read_bytes()).hexdigest())

        async def bind(version: str, enabled: bool = True) -> None:
            source_path = "/api/gateway/config/sources/gateway_mutable_override"
            source = (await client.get(source_path)).raise_for_status().json()["data"]
            document = commentjson.loads(source["jsonc"])
            plugins = document.setdefault("settings", {}).setdefault("gateway", {}).setdefault("plugins", {})
            plugins["runtime"] = {"entries": [{"package_id": "test.catalog.guides", "plugin_id": "guides",
                "package_version": version, "enabled": enabled}]}
            response = await client.put(source_path, json={"gateway_id": gateway,
                "source_key": "gateway_mutable_override", "jsonc": json.dumps(document),
                "base_file_digest": source["file_digest"], "base_layer_revision": source["layer_revision"],
                "base_layer_digest": source["layer_digest"], "expected_active_revision": source["active_revision"],
                "expected_active_digest": source["active_digest"], "idempotency_key": f"guides-{time.monotonic_ns()}"})
            assert response.status_code == 200 and response.json()["data"]["edit"]["state"] == "active", response.text

        await bind("1.0.0")
        session = (await client.post("/api/v1/sessions", json={"title": "目录升级", "agent_id": "default"})).raise_for_status().json()["data"]
        sid, tid = session["session_id"], session["thread_id"]
        (await patch_main_thread_selection(client, sid, model_plan_id="default")).raise_for_status()
        model = "browser-chat-tool-loop-stub"

        async def turn(label: str) -> None:
            cassette = build_cassette(asset_id="catalog-binding", model=model,
                url=f"http://127.0.0.1:{integration_ports_for_file(path).port(10)}/v1/chat/completions",
                frames=chat_completion_frames(response_id=f"guides-{label}", model=model,
                    deltas=({"role": "assistant", "content": f"received {label}"},), finish_reason="stop"))
            call, = replay.control.plan_model_calls(sid, tid, cassette.raw["interactions"])
            job = await _wait_for_job_terminal(client, await _submit_message(client, sid, label))
            assert job["status"] in {"completed", "succeeded"}, job
            captures[call] = json.loads((replay.artifacts / f"{call}.json").read_text())

        await turn("original")
        root = workspace / ".bkyd/sessions"
        resolver = get_session_path_resolver(root)
        node = resolver.resolve_thread_node(sid, tid)
        log_dir = resolver.resolve_session_node(sid) / "logs/llm_requests"
        original_logs = set(log_dir.glob("*.json"))
        original, = audit_sealed_requests(node / "rollout/index.sqlite", original_logs, captures)["requests"]
        captures.clear()
        await turn("first")
        # 最新封存仍供续聊，首次目录采用的原请求明细则可退役。
        with RolloutCheckpointSaver(root) as saver:
            saver.retire_settled_request_replays(sid, tid, now=datetime.now(UTC))
            saver.retire_settled_resource_activations(sid, tid)
            saver.gc_context_plan_details(sid, tid, expired_before=datetime.max.replace(tzinfo=UTC))
            with pytest.raises(KeyError, match="context-request-expired"):
                saver.get_context_assembly(sid, tid, assembly_id=original["assembly_id"])
        registry = (await client.get("/api/gateway/workspaces")).raise_for_status().json()["data"]
        registered, = [item for item in registry["items"] if item["workspace_id"] == target]
        sources = (await client.get(
            f"/api/gateway/skill-sources/{gateway}/workspaces/{target}",
        )).raise_for_status().json()["data"]["entries"]
        guide = next(entry for entry in sources if entry["name"] == GUIDES[0])
        start = time.perf_counter()
        restarted = await client.post(f"/api/gateway/workspaces/{target}/runtime/restart-safe", json={
            "expected_backend_generation": registered["backend_generation"],
            "expected_workspace_ids": registered["affected_workspace_ids"],
        })
        assert restarted.status_code == 200, restarted.text
        assert restarted.json()["data"]["backend_generation"] != registered["backend_generation"]
        await wait_for_workspace_ready(client, target)
        startup_ms = (time.perf_counter() - start) * 1000
        reads = []
        for _ in range(21):
            start = time.perf_counter()
            opened = await client.post("/api/v1/resources/navigation", json={
                "uri": guide["display_uri"], "operation": "read",
            })
            elapsed = (time.perf_counter() - start) * 1000
            result = opened.raise_for_status().json()
            assert result["request_id"] == opened.headers["x-request-id"]
            assert result["data"]["content"] == guide["content"]
            reads.append({"request_id": result["request_id"], "elapsed_ms": elapsed, "bytes": len(opened.content)})
        warm = sorted(row["elapsed_ms"] for row in reads[1:])
        (artifacts / "binding-read.json").write_text(json.dumps({
            "startup_ms": startup_ms, "cold": reads[0], "warm": reads[1:], "p95_ms": warm[18], "max_ms": warm[-1],
        }, indent=2))
        assert reads[0]["elapsed_ms"] <= 3000 and warm[18] <= 500 and warm[-1] <= 1500, reads
        async with asyncio.TaskGroup() as group:
            group.create_task(bind("1.1.0"))
            try:
                async with asyncio.timeout(20):
                    while not (artifacts / "starts").exists():
                        await asyncio.sleep(0.02)
                await turn("new-version")
                assert len((artifacts / "starts").read_text().splitlines()) == 1
            finally:
                (artifacts / "ready").touch()
        await bind("1.1.0", False)
        await turn("disabled")
        await bind("1.1.0")
        await turn("restored")

    audit = audit_sealed_requests(node / "rollout/index.sqlite", set(log_dir.glob("*.json")) - original_logs, captures)
    reports = {entry["model_call_id"]: entry for entry in audit["requests"]}
    assert len(captures) == len(reports) == 4
    catalogs = []
    with RolloutCheckpointSaver(root) as cold:
        for call, count in zip(captures, (0, 0, 1, 2), strict=True):
            snapshot = cold.get_context_assembly(sid, tid, assembly_id=reports[call]["assembly_id"])
            seal = snapshot.seal_binding
            assert seal is not None and seal.root is not None
            initial, = [block for block in parse_source_blocks(seal.root.content)
                        if block.source_identity == "instruction:skill-catalog"]
            updates = [block for frame in seal.prefix.state.frames if frame.role == "user" and frame.source_protocol is not None
                       for block in parse_source_blocks(frame.content) if block.source_identity == initial.source_identity]
            assert len(updates) == count, updates
            body = initial.body
            assert isinstance(body, str)
            for update in updates:
                assert update.representation == "unified_diff"
                body = apply_source_unified_diff(body, update.body)
            activation = cold.read_context_assembly_history(sid, tid, snapshot.assembly_id).resource_activation
            assert activation is not None
            catalog = skill_catalog_from_activation(activation, lambda snapshot, binding:
                cold.read_resource_activation_payload(snapshot, binding, storage_owner=(sid, tid)))
            assert catalog is not None
            assert len(catalog.entries) == (11 if count == 1 else 13)
            assert [line.split("**")[1] for line in body.splitlines() if line.startswith("- **")] == list(catalog.entries)
            if count != 1:
                for guide in GUIDES:
                    source = catalog.entries[guide].plugin
                    assert source is not None and source.package_version == ("1.0.0" if not catalogs else "1.1.0")
            catalogs.append(body)
    assert catalogs[0] == catalogs[1] == catalogs[3]
    assert all(name in catalogs[0] and name not in catalogs[2] for name in GUIDES)
    (artifacts / "catalogs.json").write_text(json.dumps(catalogs, ensure_ascii=False, indent=2))

async def test_workspace_skill_availability_without_ready_process(tmp_path: Path) -> None:
    gateway = "gateway_" + "b" * 32
    target = "11111111-1111-4111-8111-111111111111"
    owner = GatewaySkillSourceOwner(gateway_id=gateway, skills_root=tmp_path / "home/skills")
    binding = PluginBinding(package_id="test.catalog.guides", package_version="1.0.0",
                            workspace_id=target, plugin_id="guides", enabled=True)
    settings = commentjson.loads(Path("configs/gateway_inline.jsonc").read_text())["settings"]["gateway"]
    starts = tmp_path / "starts"
    ready = tmp_path / "ready"
    failure = tmp_path / "fail"

    async def apply(active: bool):
        runtime.set_workspace_active(target, active)
        status, = await runtime.apply_scope([binding], revision="first", workspace_id=target)
        return status

    async with AsyncExitStack() as lifetime:
        await lifetime.enter_async_context(owner.lifespan())
        runtime = await lifetime.enter_async_context(plugin_runtime_lifespan(
            home=tmp_path / "home", gateway_id=gateway, payload=lambda: settings, revision=lambda: "1",
            preserve=lambda: "none", workspace_root=lambda _: tmp_path, skill_sources=owner,
            secret_vault=SecretVault(tmp_path / "secrets", gateway_id=gateway)))
        runtime.packages.install_zip(_archive(tmp_path, "1.0.0", barrier=tmp_path, workspace_scope=True))
        assert (await apply(False)).state == "sleeping"
        accepted = owner.snapshot(workspace_id=target)
        assert {entry.name for entry in accepted.entries} == set(GUIDES)
        assert not owner.snapshot(workspace_id="22222222-2222-4222-8222-222222222222").entries

        async def inspect():
            assert owner.snapshot(workspace_id=target) == accepted
            for entry in accepted.entries:
                response = await owner.navigate(ResourceNavigationRequest(uri=entry.display_uri, operation="read"),
                                                workspace_id=target)
                assert response.content == entry.content

        await inspect()
        assert not starts.exists()
        async with asyncio.TaskGroup() as group:
            waking = group.create_task(apply(True))
            try:
                async with asyncio.timeout(8):
                    while not starts.exists():
                        await asyncio.sleep(0.02)
                await asyncio.gather(inspect(), inspect())
                with pytest.raises(LookupError, match="尚未就绪"):
                    runtime.service_endpoint(binding, service_id="events", instance_id=None)
            finally:
                ready.touch()
        first = waking.result()
        assert first.state == "ready" and first.instance is not None, first
        assert starts.read_text().splitlines() == [str(first.instance.process_id)]
        assert (await apply(False)).state == "sleeping"
        failure.touch()
        failed = await apply(True)
        assert failed.state == "failed" and failed.attempt_id and failed.error
        await inspect()
        assert len(starts.read_text().splitlines()) == 2
        failure.unlink()
        restart = RestartPluginRequest(gateway_id=gateway, workspace_id=target,
            package_id=binding.package_id, plugin_id=binding.plugin_id, package_version=binding.package_version,
            revision="first", expected_attempt_id=failed.attempt_id, operation_id="restart-failed")
        restored = await runtime.apply_binding(binding, revision="first", restart=restart, parameters={})
        assert restored["state"] == "ready" and restored["binding_uri"] == first.binding_uri
        with pytest.raises(LookupError, match="已失效"):
            runtime.service_endpoint(binding, service_id="events", instance_id=first.instance.instance_id)
        await inspect()
        assert len(starts.read_text().splitlines()) == 3
