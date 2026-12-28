"""真实 Gateway 的测试进程装配：managed Backend 使用同一显式测试 ASGI。"""

import json
import os
from functools import partial
from pathlib import Path

from app.core.phase_observer import bind_phase_observer
from app.gateway.control.catalog_search import GatewaySessionCatalogSearchService
from app.gateway.runtime import local_workspace
from app.gateway.runtime.workspace_process import start_local_backend_process
from tests.support.e2e_control.runtime_ports import ControlledPhases

if address := os.getenv("BACKYARD_E2E_TEST_CONTROL"):
    phases = ControlledPhases(json.loads(address))
    bind_phase_observer(phases)
    if os.getenv("BACKYARD_E2E_WORKSPACE_STARTUP_PHASE"):
        verify_managed_backend_group = local_workspace.verify_managed_backend_group

        async def verify_at_barrier(contract, *args, **kwargs):
            for workspace_id in contract.workspace_ids:
                await phases.reached(workspace_id, "gateway.workspace.before_startup_proof",
                    details={"backend_generation": contract.generation})
            return await verify_managed_backend_group(contract, *args, **kwargs)

        local_workspace.verify_managed_backend_group = verify_at_barrier
    if os.getenv("BACKYARD_E2E_CATALOG_MIRROR_PHASE"):
        save_catalog_mirror = GatewaySessionCatalogSearchService._save_snapshot

        def save_catalog_mirror_at_barrier(service, snapshot):
            phases.reached_sync(snapshot.owner.workspace_id, "catalog.mirror.before_save",
                                details={"catalog_revision": snapshot.catalog_revision})
            save_catalog_mirror(service, snapshot)

        GatewaySessionCatalogSearchService._save_snapshot = save_catalog_mirror_at_barrier

local_workspace.start_local_backend_process = partial(
    start_local_backend_process,
    asgi_app=("tests.support.e2e_control.voice_backend_app:app" if "BACKYARD_TEST_VOICE_EXCHANGE" in os.environ
              else "tests.support.e2e_control.backend_app:app"),
)

from app.gateway.main import app

if marker_path := os.getenv("BACKYARD_TEST_DROP_PLUGIN_CANDIDATE_RESPONSE"):
    marker = Path(marker_path)

    class DropPluginCandidateResponse:
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            if (scope["type"] != "http" or scope["method"] != "POST"
                    or not scope["path"].startswith("/api/internal/service-plugins/workspaces/")
                    or not scope["path"].endswith("/apply-candidate") or not marker.is_file()):
                await self.app(scope, receive, send)
                return
            drop = False

            async def drop_body(message):
                nonlocal drop
                if message["type"] == "http.response.start" and message["status"] == 200:
                    marker.unlink()
                    drop = True
                if drop and message["type"] == "http.response.body":
                    # 保留原 Content-Length，让真实 HTTP 客户端收到正文传输中断。
                    raise ConnectionResetError("测试丢弃已提交插件候选的响应正文")
                await send(message)

            await self.app(scope, receive, drop_body)

    app.add_middleware(DropPluginCandidateResponse)
