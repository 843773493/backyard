"""真实 Gateway 插件进程管理与批次调度。仅替换受理传输和注入贡献故障。"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from app.gateway.plugins.packages import PluginPackageStore
from app.gateway.runtime.process_lifecycle import ManagedProcess, ProcessCloseDeadline
from app.gateway.runtime.service_plugins.runtime import GatewayPluginRuntime, PluginSlot
from app.gateway.runtime.skill_sources import GatewaySkillSourceOwner
from app.gateway.secrets.vault import SecretVault
from app.schemas.gateway.service_plugin import PluginBinding, PluginInstanceStatus
from tests.harness.python.run_context import TestRunContext


@pytest.mark.skipif(sys.platform != "linux", reason="以独立 POSIX 进程组记录并行退出时间")
async def test_parallel_workspace_stop_real_processes(tmp_path: Path) -> None:
    gateway_id = "gateway_" + "a" * 32
    owner = GatewayPluginRuntime(
        home=tmp_path, gateway_id=gateway_id, packages=PluginPackageStore(tmp_path / "packages"),
        settings=dict, workspace_root=lambda workspace: tmp_path / workspace,
        skill_sources=GatewaySkillSourceOwner(gateway_id=gateway_id, skills_root=tmp_path / "skills"),
        secret_vault=SecretVault(tmp_path / "secrets", gateway_id=gateway_id),
    )
    context = TestRunContext.from_test_file(Path(__file__))
    context.artifacts_dir.mkdir(parents=True, exist_ok=True)
    children = {}
    events = {}
    start = time.monotonic()

    class TimedProcess(ManagedProcess):
        def close(self, *, timeout_seconds: float = 8, budget: ProcessCloseDeadline | None = None) -> None:
            super().close(timeout_seconds=timeout_seconds, budget=budget)
            name = next(key for key, child in children.items() if child.pid == self.pid)
            events[name]["exited"] = time.monotonic() - start

    def accept(request: httpx.Request) -> httpx.Response:
        name = request.url.host
        child = children[name]
        events[name] = {"accepted": time.monotonic() - start, "pid": child.pid}
        child.stdin.close()
        return httpx.Response(200, json={"accepted": True, "instance_id": name, "process_id": child.pid})

    async def deactivate(view):
        if view.instance_id == "broken":
            raise RuntimeError("测试撤贡献失败")

    await owner.client.aclose()
    owner.client = httpx.AsyncClient(transport=httpx.MockTransport(accept))
    owner.contribution_hooks = Mock(deactivate=deactivate)
    try:
        for index, name in enumerate(("slow1", "slow2", "fast", "broken")):
            workspace = f"00000000-0000-4000-8000-{index % 2 + 1:012d}"
            item = PluginBinding(package_id="stop.probe", workspace_id=workspace, plugin_id=name,
                                 package_version="1.0.0", enabled=True)
            stamp = context.artifacts_dir / f"{name}.exit"
            child = await asyncio.to_thread(subprocess.Popen, [sys.executable, "-I", "-c",
                ("import sys,time,pathlib;sys.stdin.read();time.sleep(float(sys.argv[1]));"
                 "pathlib.Path(sys.argv[2]).write_text(str(time.monotonic()))"),
                "20" if index < 2 else "0.1", str(stamp)], stdin=subprocess.PIPE, start_new_session=True, text=True)
            children[name] = child
            receipt = PluginInstanceStatus(
                gateway_id=gateway_id, **item.model_dump(exclude={"enabled"}), instance_scope="workspace",
                process_id=child.pid, instance_id=name, status="ready",
                management_protocol_version=1, extension_contract_version=1,
            )
            owner.slots[owner.key(item)] = PluginSlot(
                item, "v1", None, gateway_id, package_digest=None, receipt=receipt, state="ready",
                process=TimedProcess(child, None), base_url=f"http://{name}",
            )
        with pytest.raises(ExceptionGroup) as failed:
            await owner.close()
        elapsed = time.monotonic() - start
        assert len(failed.value.exceptions) == 1 and "测试撤贡献失败" in str(failed.value.exceptions[0])
        for name, child in children.items():
            assert child.poll() == 0
            events[name]["saved"] = float((context.artifacts_dir / f"{name}.exit").read_text()) - start
        (context.artifacts_dir / "workspace-stops.json").write_text(json.dumps({"elapsed": elapsed, "events": events}))
        assert 20 <= elapsed < 26
        assert all(event["accepted"] <= event["saved"] <= event["exited"] <= elapsed for event in events.values())
        assert max(events[name]["exited"] for name in ("fast", "broken")) < 4
        assert max(event["accepted"] for event in events.values()) < 4
    finally:
        await owner.client.aclose()
        for child in children.values():
            if child.poll() is None:
                child.kill()
                child.wait(timeout=3)
