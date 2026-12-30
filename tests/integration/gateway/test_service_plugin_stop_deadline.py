"""真实插件持续发送 shutdown 正文，也不能延长关闭总期限。"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from uuid import uuid4
from zipfile import ZipFile

import commentjson
import httpx
import psutil
import pytest

from app.schemas.gateway.service_plugin import PluginSlotStatusDTO
from tests.harness.python.run_context import TestRunContext
from tests.support.plugin_package import (
    install_plugin,
    native_plugin_target,
    write_prepared_node_dependencies,
)
from tests.support.service_plugin_probe import NODE_PLUGIN, PYTHON_PLUGIN


@pytest.mark.parametrize("remove_binding", [False, True], ids=["disable", "unbind"])
def test_slow_shutdown_body_cannot_extend_stop_deadline(
    plugin_gateway: tuple[httpx.Client, TestRunContext], remove_binding: bool,
) -> None:
    client, context = plugin_gateway
    gateway_id = client.get("/api/gateway/health").raise_for_status().json()["data"]["gateway_id"]
    target = {"gateway_id": gateway_id}
    binding = {"package_id": "shutdown.deadline", "plugin_id": "probe", "package_version": "1.0.0", "enabled": True}
    archive_path = context.artifacts_dir / "shutdown-deadline.zip"
    source = PYTHON_PLUGIN.replace(
        "    return await call_next(request)",
        "    if request.url.path == '/internal/plugin/shutdown':\n"
        "        from fastapi.responses import StreamingResponse\n"
        "        async def drip():\n"
        "            for _ in range(120):\n"
        "                yield b' '\n"
        "                await asyncio.sleep(0.1)\n"
        "        return StreamingResponse(drip(), media_type='application/json')\n"
        "    return await call_next(request)",
    )
    assert source != PYTHON_PLUGIN
    with ZipFile(archive_path, "w") as archive:
        archive.writestr("plugin.jsonc", json.dumps({
            "package_id": binding["package_id"], "version": binding["package_version"], "name": "关闭期限探针",
            "target": native_plugin_target("python"),
            "plugins": [{"id": "probe", "name": "探针", "instance_scope": "gateway", "runtime": "python",
                "entrypoint": ["entry.py"], "management_protocol_version": 1,
                "requires": [{"extension_point": "services", "version": 1}],
                "contributes": {"services": [{"service_id": "echo", "service_type": "terminal", "protocol": "http"}]}}],
        }))
        archive.writestr("entry.py", source)
        archive.writestr("local_module.py", "VALUE = 1\n")
    install_plugin(lambda path, payload: client.post(path, json=payload), gateway_id=gateway_id,
        path=str(archive_path), expected_digest=hashlib.sha256(archive_path.read_bytes()).hexdigest())
    inventory = client.post("/api/gateway/service-plugins/inventory", json=target).raise_for_status().json()["data"]
    package_entry = next(item for item in inventory["packages"]
                         if item["manifest"]["package_id"] == binding["package_id"]
                         and item["manifest"]["version"] == "1.0.0")
    evidence: list[dict[str, object]] = []

    def save(entries: list[dict[str, object]]) -> None:
        path = "/api/gateway/config/sources/gateway_mutable_override"
        before = client.get(path).raise_for_status().json()["data"]
        config = commentjson.loads(before["jsonc"])
        config.setdefault("settings", {}).setdefault("gateway", {}).setdefault("plugins", {})["runtime"] = {"entries": entries}
        request_id = f"shutdown-deadline-{len(evidence)}"
        response = client.put(path, json={**target, "source_key": "gateway_mutable_override", "jsonc": json.dumps(config),
            "base_file_digest": before["file_digest"], "base_layer_revision": before["layer_revision"],
            "base_layer_digest": before["layer_digest"], "expected_active_revision": before["active_revision"],
            "expected_active_digest": before["active_digest"], "idempotency_key": request_id},
            headers={"X-Request-ID": request_id})
        payload = response.raise_for_status().json()
        assert payload["request_id"] == response.headers["X-Request-ID"] == request_id
        assert payload["data"]["edit"]["state"] == "active"
        evidence.append({"request_id": request_id, "response": payload})

    def status() -> list[PluginSlotStatusDTO]:
        data = client.post("/api/gateway/service-plugins/status", json=target).raise_for_status().json()["data"]
        return [PluginSlotStatusDTO.model_validate(item) for item in data["plugins"]]

    try:
        save([binding])
        original, = status()
        assert original.state == "ready" and original.instance is not None
        pinned = {**binding, "pinned": True}
        save([pinned])
        pinned_slot, = status()
        assert pinned_slot.binding.pinned and pinned_slot.instance == original.instance
        old_url = (f"/api/gateway/service-plugins/shutdown.deadline/probe/instances/"
            f"{original.instance.instance_id}/services/echo/value?package_version=1.0.0")
        assert client.get(old_url).raise_for_status().json()["instance_id"] == original.instance.instance_id
        started = time.monotonic()
        save([] if remove_binding else [{**pinned, "enabled": False}])
        elapsed = time.monotonic() - started
        stopped, = status()
        evidence.append({"elapsed_seconds": elapsed, "slot": stopped.model_dump(mode="json")})
        # 包含来源 CAS 和序列化的余量；12秒持续响应在旧实现中超过8秒总期限。
        assert elapsed < 10, evidence[-1]
        assert stopped.state == "failed"
        if not remove_binding:
            assert stopped.binding.enabled is False and stopped.binding.pinned
        assert stopped.instance == original.instance
        assert "shutdown" in (stopped.error or "") and "已核实退出" in (stopped.error or "")
        assert not psutil.pid_exists(original.instance.process_id)
        assert client.get(old_url).status_code == 409
        if not remove_binding:
            save([])
            assert status() == []
        response = client.post("/api/gateway/service-plugins/uninstall", json={**target,
            "package_id": "shutdown.deadline", "package_version": "1.0.0",
            "installation_id": package_entry["installation_id"], "operation_id": uuid4().hex})
        evidence.append({"uninstall_status": response.status_code, "response": response.json()})
        response.raise_for_status()
        assert status() == []
        if remove_binding:
            install_plugin(lambda path, payload: client.post(path, json=payload), gateway_id=gateway_id,
                path=str(archive_path), expected_digest=hashlib.sha256(archive_path.read_bytes()).hexdigest())
            save([binding])
            rebound, = status()
            evidence.append({"rebound": rebound.model_dump(mode="json")})
            assert rebound.state == "ready" and rebound.instance is not None
            assert rebound.instance.instance_id != original.instance.instance_id
            new_url = old_url.replace(original.instance.instance_id, rebound.instance.instance_id)
            assert client.get(new_url).raise_for_status().json()["instance_id"] == rebound.instance.instance_id
            assert client.get(old_url).status_code == 409
            save([])
            rebound_inventory = client.post("/api/gateway/service-plugins/inventory", json=target).raise_for_status().json()["data"]
            rebound_package = next(item for item in rebound_inventory["packages"]
                                   if item["manifest"]["package_id"] == binding["package_id"]
                                   and item["manifest"]["version"] == "1.0.0")
            client.post("/api/gateway/service-plugins/uninstall", json={**target,
                "package_id": "shutdown.deadline", "package_version": "1.0.0",
                "installation_id": rebound_package["installation_id"], "operation_id": uuid4().hex}).raise_for_status()
            assert status() == []
    finally:
        (context.artifacts_dir / "shutdown-deadline.json").write_text(
            json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def test_real_shutdown_batch_and_warm_status(
    plugin_gateway: tuple[httpx.Client, TestRunContext], prepared_developer_tools_package: Path,
) -> None:
    client, context = plugin_gateway
    target = {"gateway_id": client.get("/api/gateway/health").raise_for_status().json()["data"]["gateway_id"]}
    archive_path = context.artifacts_dir / "shutdown-batch.zip"
    package = "shutdown.batch"
    probes = ("python", "node", "reject", "mismatch", "hang")
    evidence = context.artifacts_dir / "shutdown-samples.json"
    manifest = {"package_id": package, "version": "1.0.0", "name": "关闭验收",
        "target": native_plugin_target("python", "node"),
        "plugins": [{"id": name, "name": name, "instance_scope": "gateway",
            "runtime": "node" if name == "node" else "python",
            "entrypoint": ["entry.mjs"] if name == "node" else ["entry.py", name],
            "management_protocol_version": 1, "requires": [{"extension_point": "services", "version": 1}],
            "contributes": {"services": [{"service_id": "echo", "service_type": "terminal", "protocol": "http"}]}}
            for name in probes]}
    with ZipFile(archive_path, "w") as archive:
        write_prepared_node_dependencies(archive, prepared_developer_tools_package)
        archive.writestr("plugin.jsonc", json.dumps(manifest))
        archive.writestr("local_module.py", "VALUE = 1\n")
        archive.writestr("entry.py", PYTHON_PLUGIN.replace(
            "async def shutdown(): server.should_exit = True",
            "async def shutdown():\n"
            "    import httpx\n"
            "    headers = {'X-Local-Token': os.environ['BACKYARD_RUNTIME_CONTROL_TOKEN']}\n"
            "    url = 'http://127.0.0.1:' + os.environ['BACKYARD_PLUGIN_PORT'] + '/internal/plugin/'\n"
            "    async with httpx.AsyncClient(trust_env=False, headers=headers) as client:\n"
            "        state = (await client.get(url + 'status')).raise_for_status().json()\n"
            "        assert state['status'] == 'stopping' and state['instance_id'] == identity['instance_id']\n"
            "        assert (await client.get(url + 'commands')).status_code == 503\n"
            "    await asyncio.sleep(80 if mode == 'hang' else 6)\n"
            "    server.should_exit = True",
        ).replace("mode == 'bad-shutdown'", "mode in ('reject', 'mismatch')")
         .replace("'accepted': True, 'process_id': os.getpid(), 'instance_id': 'wrong-instance'",
                  "'accepted': mode != 'reject', 'process_id': os.getpid(), "
                  "'instance_id': identity['instance_id'] if mode == 'reject' else 'wrong-instance'"))
        archive.writestr("entry.mjs", NODE_PLUGIN.replace("shutdown: () => new Promise", """shutdown: async () => {
            const base = 'http://127.0.0.1:' + management.port + '/internal/plugin/';
            const options = {headers:{'X-Local-Token':management.token}};
            const state = await (await fetch(base+'status', options)).json();
            if (state.status !== 'stopping' || state.instance_id !== identity.instance_id
                || (await fetch(base+'commands', options)).status !== 503) throw new Error('关闭后仍允许新业务');
            await new Promise(resolve => setTimeout(resolve, 6000));
            return new Promise""").replace("resolve())) });", "resolve())); } });"))
    install_plugin(lambda path, payload: client.post(path, json=payload), gateway_id=target["gateway_id"],
        path=str(archive_path), expected_digest=hashlib.sha256(archive_path.read_bytes()).hexdigest())

    def bind(enabled: bool) -> None:
        endpoint = "/api/gateway/config/sources/gateway_mutable_override"
        before = client.get(endpoint).raise_for_status().json()["data"]
        config = commentjson.loads(before["jsonc"])
        config.setdefault("settings", {}).setdefault("gateway", {}).setdefault("plugins", {})["runtime"] = {
            "entries": [{"package_id": package, "plugin_id": name, "package_version": "1.0.0", "enabled": enabled}
                        for name in probes]}
        request_id = f"batch-plugins-{enabled}"
        response = client.put(endpoint, json={**target, "source_key": "gateway_mutable_override", "jsonc": json.dumps(config),
            "base_file_digest": before["file_digest"], "base_layer_revision": before["layer_revision"],
            "base_layer_digest": before["layer_digest"], "expected_active_revision": before["active_revision"],
            "expected_active_digest": before["active_digest"], "idempotency_key": request_id},
            headers={"X-Request-ID": request_id}, timeout=55)
        assert response.raise_for_status().json()["data"]["edit"]["state"] == "active"

    samples = []

    def status(index: int) -> dict[str, PluginSlotStatusDTO]:
        request_id = f"shutdown-status-{index}"
        start = time.monotonic()
        reply = client.post("/api/gateway/service-plugins/status", json=target, headers={"X-Request-ID": request_id})
        payload = reply.raise_for_status().json()
        assert reply.headers["X-Request-ID"] == payload["request_id"] == request_id
        result = {item["binding"]["plugin_id"]: PluginSlotStatusDTO.model_validate(item) for item in payload["data"]["plugins"]}
        samples.append({"request_id": request_id, "elapsed_ms": (time.monotonic() - start) * 1000, "bytes": len(reply.content)})
        return result

    bind(True)
    original = status(0)
    assert set(original) == set(probes) and all(item.state == "ready" for item in original.values()), original
    for index in range(1, 21):
        assert status(index) == original
    times = sorted(item["elapsed_ms"] for item in samples[1:])
    start = time.monotonic()
    bind(False)
    elapsed = time.monotonic() - start
    stopped = status(21)
    evidence.write_text(json.dumps({"plugins": len(probes), "samples": samples, "p50": times[9],
        "p95": times[18], "max": max(times), "elapsed_seconds": elapsed,
        "results": {key: slot.model_dump(mode="json") for key, slot in stopped.items()}}, indent=2), encoding="utf-8")
    assert times[18] <= 500 and max(times) <= 1500
    assert 35 <= elapsed < 46, elapsed
    for name, item in original.items():
        assert item.instance and not psutil.pid_exists(item.instance.process_id)
        assert stopped[name].state == ("stopped" if name in ("python", "node") else "failed"), stopped
    assert "强制回收" in (stopped["hang"].error or "")
    for name in ("reject", "mismatch"):
        assert "shutdown" in (stopped[name].error or "")
