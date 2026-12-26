"""两个独立 Workbench 通过真实 Gateway 观察计量，模型上游由本机 HTTP 服务控制。"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import commentjson
import httpx
import pytest

from app.core.identifier import create_prefixed_id
from app.services.infrastructure.provider_usage.models import UsageAttempt
from app.services.infrastructure.provider_usage.store import UsageStore
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.integration.backend.config.test_llm_discovery import Catalog
from tests.integration.backend.config.test_llm_discovery import (
    catalog as catalog,  # noqa: PLC0414
)
from tests.integration.clients.web.test_model_connection_probe import (
    probe_web_assets as probe_web_assets,  # noqa: PLC0414
)
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.workspaces import prepare_default_test_workspace


async def _historical_source(client: httpx.AsyncClient, root: Path, gateway_id: str) -> tuple[str, str]:
    prepare_default_test_workspace(workspace_root=root, template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace")
    (root / ".bkyd/workspace-identity.json").unlink(missing_ok=True)
    added = (await client.post("/api/gateway/workspaces/local", json={
        "root_path": str(root), "name": "Historical",
    })).raise_for_status().json()["data"]
    wid = next(item["workspace_id"] for item in added["items"] if item["name"] == "Historical")
    headers = {"X-Backyard-Workspace-Id": wid, "X-Backyard-Target-Gateway-Id": gateway_id}
    async with asyncio.timeout(35):
        while (await client.get("/api/v1/health", headers=headers)).status_code != 200:
            await asyncio.sleep(0.2)
    session = (await client.post("/api/v1/sessions", headers=headers, json={
        "title": "历史统计", "agent_id": "default",
    })).raise_for_status().json()["data"]["session_id"]
    runtime = f"/api/gateway/workspaces/{wid}/runtime"
    (await client.post(runtime + "/stop")).raise_for_status()
    # 只在隔离工作区停机期间写入一个无首输出时间的历史样本，再经原同步和删除入口验证。
    store = UsageStore(root, wid, gateway_id)
    try:
        store.commit([UsageAttempt(
            provider_id="primary", provider_source="workspace_local_mutable_override", model="past-model",
            model_id="historical", purpose="agent", attempt_id="historical", status="succeeded",
            started_at=datetime.now(UTC).isoformat(), elapsed_ms=300, upstream={"USD": "6"}, session_id=session,
        )])
    finally:
        store.close()
    (await client.post(runtime + "/start")).raise_for_status()
    catalog = "/api/v1/session-catalog"
    revision = (await client.get(catalog + "/snapshot", headers=headers)).raise_for_status().json()["data"]["catalog_revision"]
    operation = create_prefixed_id("op")
    (await client.post(catalog + "/operations:enqueue", headers=headers, json={"intents": [{
        "client_operation_id": operation, "client_sequence": 1, "base_catalog_revision": revision,
        "kind": "delete_session", "target_node_id": session,
    }]})).raise_for_status()
    async with asyncio.timeout(30):
        while True:
            response = await client.get(catalog + "/operations", headers=headers, params={"operation_id": operation})
            receipts = response.raise_for_status().json()["data"]["items"]
            if receipts and receipts[0]["state"] == "committed" and receipts[0]["settlement"] in (None, "settled"):
                break
            await asyncio.sleep(0.1)
    return wid, session


async def test_provider_usage_in_two_windows(
    request: pytest.FixtureRequest, catalog: Catalog, probe_web_assets: Path,
    integration_workspace_root_path: str, integration_workspace_config_path: str,
) -> None:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    ports = integration_ports_for_file(Path(request.node.path))
    base = f"http://127.0.0.1:{ports.port(20)}"
    source = Path(integration_workspace_config_path)
    config = commentjson.loads(source.read_text(encoding="utf-8"))
    config["extends"] = "user:workspace_local"
    primary = config["profiles"]["provider.primary"]["settings"]
    primary["model_options"].update(endpoint=catalog.endpoint, api_key="${BACKYARD_TEST_MODEL_API_KEY}")
    primary["network"] = {"proxy": {"mode": "direct"}}
    settings = config["settings"]["workspace"]
    settings["llm"]["providers"]["primary"]["models"]["default"]["model"] = "upstream-main"
    settings.setdefault("runtime", {}).setdefault("gateway", {}).setdefault("connection", {})["url"] = base
    source.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
    executable = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert executable
    gateway = await asyncio.to_thread(
        start_gateway_process, workspace_root=Path(integration_workspace_root_path), default_backend_url=None,
        port=ports.port(20), backyard_home=context.backyard_home_for_node(request.node.nodeid),
        artifacts_dir=context.artifacts_dir / "gateway", extra_env={
            "BACKYARD_DEFAULT_BACKEND_PORT": str(ports.port(0)), "BACKYARD_WEB_ASSETS": str(probe_web_assets),
            "BACKYARD_TEST_MODEL_API_KEY": "fixture-model-key",
        },
    )
    try:
        async with httpx.AsyncClient(base_url=base, headers=LOCAL_TOKEN_HEADERS, timeout=60, trust_env=False) as client:
            owner = (await client.get("/api/gateway/workspaces")).raise_for_status().json()["data"]["active_workspace"]
            historical, deleted = await _historical_source(
                client, context.runtime_root_for_node("historical") / "workspace", owner["gateway_id"],
            )
        command = ["bun", "tests/integration/clients/web/provider_usage.mjs"]
        with chromium_temporary_environment(context.runtime_root_for_node("browser") / "chromium-tmp") as temporary:
            result = await asyncio.to_thread(
                subprocess.run, command, cwd=Path.cwd(), capture_output=True, text=True, check=False, timeout=220,
                env=os.environ | temporary | {"PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": executable,
                    "BACKYARD_BROWSER_FIXTURE": json.dumps({
                        **owner, "historical": historical, "deleted": deleted, "base": base, "artifacts": str(context.artifacts_dir), "cdp": ports.port("usage-cdp"),
                    })},
            )
        (context.artifacts_dir / "browser.stderr.raw").write_text(result.stderr, encoding="utf-8")
        (context.artifacts_dir / "browser-process.json").write_text(json.dumps({
            "command": command, "exit_code": result.returncode, "model_requests": len(catalog.model_requests),
        }), encoding="utf-8")
        assert result.returncode == 0, f"{result.stderr}\n{context.artifacts_dir}"
        assert len(catalog.model_requests) == 6
    finally:
        await asyncio.to_thread(close_gateway_process, gateway)
