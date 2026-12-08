"""真实 Gateway 的测试进程装配：managed Backend 使用同一显式测试 ASGI。"""

import json
import os
from functools import partial

from app.core.phase_observer import bind_phase_observer
from app.gateway.control.catalog_search import GatewaySessionCatalogSearchService
from app.gateway.runtime import local_workspace
from app.gateway.runtime.workspace_process import start_local_backend_process
from tests.support.e2e_control.runtime_ports import ControlledPhases

if address := os.getenv("BOXTEAM_E2E_TEST_CONTROL"):
    phases = ControlledPhases(json.loads(address))
    bind_phase_observer(phases)
    if os.getenv("BOXTEAM_E2E_CATALOG_MIRROR_PHASE"):
        save_catalog_mirror = GatewaySessionCatalogSearchService._save_snapshot

        def save_catalog_mirror_at_barrier(service, snapshot):
            phases.reached_sync(snapshot.owner.workspace_id, "catalog.mirror.before_save",
                                details={"catalog_revision": snapshot.catalog_revision})
            save_catalog_mirror(service, snapshot)

        GatewaySessionCatalogSearchService._save_snapshot = save_catalog_mirror_at_barrier

local_workspace.start_local_backend_process = partial(
    start_local_backend_process,
    asgi_app="tests.support.e2e_control.backend_app:app",
)

from app.gateway.main import app  # noqa: F401
