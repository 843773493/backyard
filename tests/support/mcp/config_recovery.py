"""真实进程退出后的 MCP 配置和连接恢复装具。"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sqlite3
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

import pytest

from app.core.mounted_workspaces import MountedWorkspace
from app.core.workspace_identity import load_or_create_workspace_id
from tests.harness.python.run_context import TestRunContext
from tests.support.gateway_config import prepare_test_home
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    close_gateway_process,
    start_gateway_process,
)
from tests.support.processes.scope import register_test_process
from tests.support.processes.workspace import terminate_process
from tests.support.workspaces import prepare_default_test_workspace

_PROCESS = r'''
import asyncio, json, os, sys
from pathlib import Path
from app import main
from app.runtime.http_server import ManagedHTTPServer
import uvicorn

async def run():
    mode, identity, port, report_dir = sys.argv[1:]
    report_dir = Path(report_dir)
    server = ManagedHTTPServer(uvicorn.Config(main.app, host="127.0.0.1", port=int(port), log_level="warning"))
    task = asyncio.create_task(server.serve())
    try:
        while not server.started:
            if task.done():
                await task
                raise RuntimeError("Backend 尚未就绪即退出")
            await asyncio.sleep(0.02)
        await main.app.state.workspace_lifespan.wait_business_ready()
        container = main.app.state.workspace_container_registry.get(identity)
        service, owner = container.config_service, container.mcp_catalog_owner

        def report(name):
            status = service.get_reload_status()
            configuration = service.get_active_snapshot().to_dict()["mcp"]["servers"]["schema"]
            temporary = report_dir / (name + ".tmp")
            temporary.write_text(json.dumps({
                "pid": os.getpid(), "url": configuration.get("url"), "server": configuration,
                "connection_ref": owner._connection_ref(owner._runtimes["schema"]),
                "catalog_status": owner.publication_snapshot().status,
                "state": status.state, "healthy": status.healthy, "active_revision": status.active_revision,
            }), encoding="utf-8")
            temporary.replace(report_dir / name)

        if mode == "cleanup_failure":
            from app.services.infrastructure.events.channel_events import resource_state_channel_name

            def fail_release():
                raise RuntimeError("/private/transport/path token=must-never-leak")

            owner._runtimes["schema"].scope.register(fail_release, label="injected-transport-cleanup")
            channel = container.job_event_bus.event_channel_service.channel(resource_state_channel_name("mcp"))
            subscription = channel.subscribe(label="cleanup product evidence")

            async def record_cleanup_event():
                try:
                    delivery = await subscription.next()
                    event = delivery.event
                    (report_dir / "cleanup-event.json").write_text(json.dumps({
                        "owner_domain": event.owner_domain, "resource_id": event.resource_id,
                        "state": event.state,
                    }))
                finally:
                    channel.unsubscribe(subscription)

            asyncio.create_task(record_cleanup_event())
        elif mode != "recover":
            persist = service._persist_active_snapshot
            def exit_at_promotion(*args, **kwargs):
                if kwargs.get("apply_id") is None:
                    return persist(*args, **kwargs)
                if mode == "after_promotion":
                    persist(*args, **kwargs)
                report("fault.json")
                os._exit(81 if mode == "before_promotion" else 82)
            service._persist_active_snapshot = exit_at_promotion
        report("ready.json")
        await task
    finally:
        server.should_exit = True
        await task

asyncio.run(run())
'''


@dataclass(frozen=True)
class RecoveryCase:
    context: TestRunContext
    mount: MountedWorkspace
    environment: dict[str, str] = field(repr=False)

    @asynccontextmanager
    async def process(self, mode: str) -> AsyncIterator[tuple[subprocess.Popen[str], Path, str]]:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        reports = self.context.artifacts_dir / f"{mode}-{uuid4().hex}"
        reports.mkdir()
        with (reports / "process.raw").open("wb") as output:
            process = await asyncio.to_thread(subprocess.Popen,
                [sys.executable, "-c", _PROCESS, mode, self.mount.workspace_id, str(port), str(reports)],
                cwd=Path.cwd(), env=self.environment, stdout=output, stderr=subprocess.STDOUT, text=True,
            )
            register_test_process(process, lambda: terminate_process(process))
            try:
                yield process, reports, f"http://127.0.0.1:{port}"
            finally:
                await asyncio.to_thread(terminate_process, process)

    def facts(self) -> dict[str, list[dict[str, object]]]:
        path = self.mount.workspace_root / ".bkyd/state/workspace.sqlite"
        with sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True) as connection:
            connection.row_factory = sqlite3.Row
            return {
                table: [dict(row) for row in connection.execute(f"SELECT * FROM {table}")]
                for table in ("config_active_snapshot", "config_pending_candidate", "config_apply_journal", "config_apply_claim", "config_events")
            }


def prepare_recovery_workspace(request: pytest.FixtureRequest) -> tuple[TestRunContext, MountedWorkspace]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    root = prepare_default_test_workspace(
        workspace_root=context.workspace_root,
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
    )
    (root / ".bkyd/workspace-identity.json").unlink(missing_ok=True)
    return context, MountedWorkspace(load_or_create_workspace_id(root), root)


@pytest.fixture
def recovery_case(request: pytest.FixtureRequest) -> Iterator[RecoveryCase]:
    context, mount = prepare_recovery_workspace(request)
    root = mount.workspace_root
    home = context.backyard_home_for_node(request.node.nodeid)
    prepare_test_home(home, force=True)
    gateway = start_gateway_process(
        workspace_root=root, default_backend_url=None,
        port=integration_ports_for_file(Path(request.node.path)).port("mcp-gateway"),
        backyard_home=home, artifacts_dir=context.artifacts_dir / "gateway",
    )
    environment = {**os.environ, "BACKYARD_HOME": str(home), "PYTHONUNBUFFERED": "1",
                   "BACKYARD_MOUNTED_WORKSPACES": json.dumps([mount.to_payload()]),
                   "BACKYARD_BACKEND_GENERATION": f"test_backend_{uuid4().hex}",
                   "BACKYARD_GATEWAY_URL": f"http://127.0.0.1:{gateway.port}"}
    environment.pop("WORKSPACE_ROOT", None)
    try:
        yield RecoveryCase(context, mount, environment)
    finally:
        close_gateway_process(gateway)


async def ready(process: subprocess.Popen[str], reports: Path) -> dict[str, object]:
    async with asyncio.timeout(45):
        while not (reports / "ready.json").exists():
            assert process.poll() is None, (reports / "process.raw").read_text()
            await asyncio.sleep(0.05)
    return json.loads((reports / "ready.json").read_text())
