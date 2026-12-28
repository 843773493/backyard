"""真实 Workbench MCP 授权和错误场景的浏览器驱动。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess

import pytest

from app.core.path_utils import get_session_path_resolver
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from tests.support.api_helpers import create_session
from tests.support.api_waiters import wait_for_job_done
from tests.support.paths import chromium_temporary_environment
from tests.support.rollout.request_snapshots import read_retained_request_snapshots
from tests.support.sealed_request_audit import (
    assert_captured_inputs,
    sealed_request_inputs,
)


@pytest.fixture
def mcp_browser_runner():
    executable = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert executable, "MCP Web 产品验收需要 Chromium"

    async def run(case, *, base_url, session_title, session_id, thread_id, mode):
        artifacts = case.context.artifacts_dir / f"browser-{mode}"
        artifacts.mkdir()
        command = ["bun", "tests/support/mcp/web_authorization.mjs"]
        fixture = {
            "baseUrl": base_url,
            "sessionTitle": session_title,
            "mode": mode,
            "workspaceId": case.mount.workspace_id,
            "sessionId": session_id,
            "threadId": thread_id,
        }
        runtime = case.context.runtime_root_for_node(f"mcp-browser:{mode}")
        with chromium_temporary_environment(runtime / "chromium-tmp") as temporary_environment:
            result = await asyncio.to_thread(
                subprocess.run,
                command,
                cwd=case.context.project_root,
                timeout=400 if mode == "errors" else 130,
                check=False,
                capture_output=True,
                text=True,
                env={
                    **os.environ,
                    **temporary_environment,
                    "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": executable,
                    "BACKYARD_BROWSER_ARTIFACTS": str(artifacts),
                    "BACKYARD_BROWSER_FIXTURE": json.dumps(fixture),
                },
            )
        (artifacts / "browser.raw").write_text(result.stdout + result.stderr, encoding="utf-8")
        (artifacts / "receipt.json").write_text(json.dumps({"command": command, "exit_code": result.returncode}))
        assert result.returncode == 0, (artifacts / "browser.raw").read_text()
        filename = {
            "authorize": "authorization-result.json",
            "execute": "execution-result.json",
            "registration": "registration-result.json",
            "expired": "expired-result.json",
            "errors": "connection-errors-result.json",
        }[mode]
        return json.loads((artifacts / filename).read_text())

    return run


async def verify_web_authorization(
    product_case, oauth_endpoint_factory, http_schema_endpoint_factory, discovery_plan, mcp_browser_runner, web_workbench_assets,
):
    async with (
        oauth_endpoint_factory() as secure, http_schema_endpoint_factory("sibling") as sibling,
        product_case(secure, sibling, web=True, gateway_environment={"BACKYARD_WEB_ASSETS": str(web_workbench_assets)}) as (client, replay, case),
    ):
        title = "Web 首次 MCP 授权与真实执行"
        session = await create_session(client, title)
        response = await client.get(f"/api/v1/sessions/{session}/main-thread")
        assert response.status_code == 200, response.text
        thread = response.json()["data"]["thread_id"]
        first = discovery_plan(replay, session, thread, [
            ("search_tools", {"tool_ids": ["connections.manage", "mcp__secure__probe"]}),
            ("invoke_extension_tool", {"tool_name": "connections.manage", "arguments": {"request": {"operation": "connect", "server_id": "secure"}}}),
        ], key="web-before-authorization")
        authorized = await mcp_browser_runner(case, base_url=str(client.base_url), session_title=title, session_id=session, thread_id=thread, mode="authorize")
        await wait_for_job_done(client, authorized["jobId"], max_attempts=60)
        assert authorized["backendReady"] and authorized["bottomTabPersisted"] and authorized["privateReferrerAbsent"]
        assert authorized["originalWorkbenchManagement"] and authorized["originalListCommand"]
        assert authorized["initialCatalogFailures"] >= 1
        assert authorized["owner"]["workspace_id"] == case.mount.workspace_id
        assert secure.registrations == secure.exchanges == len(secure.authorizations) == 1
        second = discovery_plan(replay, session, thread, [
            ("search_tools", {"tool_ids": ["mcp__secure__probe"]}),
            ("invoke_extension_tool", {"tool_name": "mcp__secure__probe", "arguments": {"proof": "actual-web-oauth-owner"}}),
        ], key="web-after-authorization")
        executed = await mcp_browser_runner(case, base_url=str(client.base_url), session_title=title, session_id=session, thread_id=thread, mode="execute")
        await wait_for_job_done(client, executed["jobId"], max_attempts=60)
        assert [json.loads(line) for line in secure.receipts.read_text().splitlines()] == [
            {"name": "probe", "arguments": {"proof": "actual-web-oauth-owner"}},
        ]
        records = [json.loads((replay.artifacts / f"{identity}.json").read_text())["request"] for identity in first + second]
        found = [message for message in records[-1]["messages"] if message["role"] == "tool"]
        discovered = json.loads(found[-2]["content"])["results"][0]
        assert discovered["schema_state"] == "inline_complete" and discovered["execution_ready"] is True
        secrets = [secure.authorizations[0]["code"], secure.authorizations[0]["state"], secure.access_token, secure.refresh_token]
        assert all(secret not in json.dumps(records) for secret in secrets)
        resolver = get_session_path_resolver(case.mount.workspace_root / ".bkyd/sessions")
        with RolloutCheckpointSaver(resolver.sessions_root) as saver:
            assemblies = read_retained_request_snapshots(saver._storage, session, thread)
            assert len(assemblies) == len(records) == 6
            for call, assembly, record in zip(first + second, assemblies, records, strict=True):
                assert (assembly.session_id, assembly.thread_id, assembly.model_call_id) == (session, thread, call)
                assert_captured_inputs(assembly, sealed_request_inputs(saver, session, thread, assembly), record)
            canonical = saver._storage.storage.read_items(session, thread)
            assert all(secret not in json.dumps([item.to_dict() for item in canonical]) for secret in secrets)
        # 私有凭据仅在专用凭据 owner；服务日志不保存原回调 query。
        for log_root in (case.context.artifacts_dir / "gateway", case.mount.workspace_root / ".bkyd/logs"):
            for path in log_root.rglob("*.log"):
                assert all(secret not in path.read_text(errors="replace") for secret in secrets), path.name
