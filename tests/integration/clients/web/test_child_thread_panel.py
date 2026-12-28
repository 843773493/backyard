"""模型回放与真实 Gateway/Agent/task 工具的子 Thread 工作台集成。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import uuid
from collections import Counter
from datetime import datetime
from pathlib import Path
from time import perf_counter

import commentjson
import httpx
import pytest

from app.gateway.credentials import FederationCredentialStore
from app.testing.model_stream import load_model_stream_config
from configs.installer import install_bundled_plugins
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    source_workbench_assets,
)
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414 - 正式 Workbench 产物
)
from tests.support.e2e_control.harness import E2ETestControlHarness
from tests.support.model_stream.config import prepare_e2e_model_stream_config
from tests.support.paths import chromium_temporary_environment, output_root_for_test
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    reset_gateway_persistent_state,
    start_gateway_process,
)
from tests.support.processes.workspace import (
    close_backend_process,
    start_backend_process,
)
from tests.support.workspaces import prepare_test_workspace


@pytest.fixture(scope="module")
def integration_workspace_root_path(request: pytest.FixtureRequest) -> str:
    project_root = Path.cwd().resolve()
    output_root = output_root_for_test(
        Path(request.node.fspath),
        test_layer="integration",
        project_root=project_root,
    )
    workspace_root = output_root / "workspace"
    reset_gateway_persistent_state(workspace_root=workspace_root)
    workspace = prepare_test_workspace(
        workspace_root=workspace_root,
        template_root=(
            project_root
            / "tests"
            / "fixtures"
            / "workspaces"
            / "default_test_workspace"
        ),
        template_items=(".bkyd/workspace-identity.json",),
    )
    return str(workspace)


@pytest.fixture(scope="module")
def deletion_control(request: pytest.FixtureRequest):
    artifacts = TestRunContext.from_test_file(Path(request.node.path)).artifacts_dir
    control = E2ETestControlHarness(artifacts / "child-thread-phases")
    control.start()
    try:
        yield control
    finally:
        control.close()


@pytest.fixture(scope="module")
def integration_backend_process(
    request: pytest.FixtureRequest,
    integration_workspace_root_path: str,
    integration_workspace_config_path: str,
    integration_backend_port: int,
    deletion_control: E2ETestControlHarness,
):
    configuration_path = Path(integration_workspace_config_path)
    configuration = commentjson.loads(configuration_path.read_text(encoding="utf-8"))
    configuration["settings"]["workspace"]["logging"] = {"llm_requests": {"retention": {"max_records": 16}}}
    team_env = {}
    if request.param == "team-split":
        team_env["BACKYARD_RUNTIME_MANIFEST"] = str(request.getfixturevalue("team_runtime_manifest_path"))
        install_bundled_plugins(
            backyard_home=Path(integration_workspace_root_path).parent / "backyard-home",
            packages=[request.getfixturevalue("team_bundled_package")],
        )
        configuration["settings"]["workspace"]["plugins"] = {"runtime": {"entries": [
            {"package_id": "backyard.team", "package_version": "@bundled", "plugin_id": "team", "enabled": True},
        ]}}
    configuration_path.write_text(json.dumps(configuration, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    replay_config = prepare_e2e_model_stream_config(
        Path.cwd() / "configs/tests/model_stream/model_stream_web_child_thread_delegate.jsonc",
        runtime_root=context.runtime_root_for_node(request.node.nodeid),
        artifacts_dir=context.run_root / "artifacts",
    )
    gateway_port = integration_ports_for_file(Path(request.node.path)).port(22)
    trace = context.run_root / "artifacts/directory-opens.jsonl"
    directory = request.param == "directory"
    trace.parent.mkdir(parents=True, exist_ok=True)

    def launch(*, initial: bool):
        return start_backend_process(
            workspace_root=integration_workspace_root_path, port=integration_backend_port,
            log_name="child-thread-integration-backend", refresh_user_configuration=initial,
            asgi_app=("tests.integration.clients.web.directory_backend:app" if directory
                      else "tests.support.e2e_control.backend_app:app"),
            env_overrides={
                **team_env,
                **deletion_control.environment,
                "BACKYARD_DIRECTORY_TRACE": str(trace),
                "BACKYARD_GATEWAY_URL": f"http://127.0.0.1:{gateway_port}",
                "BACKYARD_TEST_MODEL_STREAM_CONFIG": str(replay_config),
                "BACKYARD_TEST_MODEL_STREAM_RECEIVER": "1",
                "TEST_REPLAY_API_KEY": "model-stream-replay-test-key",
            },
        )

    backend = launch(initial=True)

    def restart():
        nonlocal backend
        close_backend_process(backend)
        backend = launch(initial=False)

    try:
        yield team_env, trace, restart, load_model_stream_config(str(replay_config)).transport.artifact_root
    finally:
        close_backend_process(backend)


async def _verify_directory_restart(client, result, trace, restart, artifacts):
    def phase(name):
        with trace.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"phase": name}) + "\n")

    path = f"/api/v1/sessions/{result['sessionId']}"
    phase("unobserved-fork")
    mode = "full_rollout_copy"
    point = (await client.get(f"{path}/fork-source-point", params={"mode": mode})).raise_for_status().json()["data"]
    response = await client.post(f"{path}/fork-context", json={
        "idempotency_key": str(uuid.uuid4()), "mode": mode, "title": "无人观察时新增",
        "source_uri": point["source_uri"], "source_view_id": point["source_view_id"],
        "source_view_revision": point["source_view_revision"], "target_container_uri": point["child_container_uri"],
    })
    added = response.raise_for_status().json()["data"]["thread_id"]
    phase("restart")
    start = perf_counter()
    await asyncio.to_thread(restart)
    startup_ms = (perf_counter() - start) * 1000
    phase("after-restart")
    start = perf_counter()
    order, requests = [], []
    params = {}
    while True:
        page = (await client.get(f"{path}/child-threads", params=params)).raise_for_status()
        data = page.json()["data"]
        requests.append(page.headers["x-request-id"])
        order.extend((datetime.fromisoformat(row["sort_at"]), row["thread_id"]) for row in data["items"])
        assert len(order) <= result["directory"]["size"] + 2
        if not data["next_cursor"]:
            break
        params = {"cursor": data["next_cursor"]}
    read_ms = (perf_counter() - start) * 1000
    # 受控时钟下新成员可与原行同刻，按真实时间和 ID 双降序验证。
    assert order == sorted(order, reverse=True)
    assert [tid for _, tid in order if tid != added] == result["directory"]["ordered"]
    assert sum(tid == added for _, tid in order) == 1
    counts = Counter()
    recovery = Counter()
    current = "startup"
    for line in trace.read_text(encoding="utf-8").splitlines():
        entry = json.loads(line)
        if "phase" in entry:
            current = entry["phase"]
            if current == "setup":
                counts.clear()
                recovery.clear()
            counts[current] += 0
        else:
            counts[current] += 1
            if current == "restart":
                owners = ("execution_queue_snapshot", "recover_internal_interrupts", "pending_runtime_wakeups",
                          "recover_prepared_forks", "recover_directory")
                recovery[next((name for name in reversed(owners) if name in entry["calls"]), "other")] += 1
    (artifacts / "directory-restart.json").write_text(json.dumps({
        "opens": counts, "recovery": recovery, "startupMs": startup_ms, "readMs": read_ms, "requestIds": requests,
    }, indent=2), encoding="utf-8")
    assert counts["setup"] and counts["unobserved-fork"]
    assert recovery["recover_directory"] == 0
    for name in ("first", "warm", "closed", "reopen", "fresh", "after-restart"):
        assert name in counts and counts[name] == 0, counts


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "integration_backend_process"),
    [pytest.param(name, "directory" if name.startswith("directory-") else name, id=name)
     for name in ("delegate", "deletion", "directory-2", "directory-128", "team-split")],
    indirect=["integration_backend_process"],
)
async def test_child_thread_panel_through_real_web_surface(
    request: pytest.FixtureRequest,
    scenario: str,
    integration_workspace_root_path: str,
    integration_backend_process: tuple,
    integration_backend_port: int,
    deletion_control: E2ETestControlHarness,
) -> None:
    project_root = Path.cwd().resolve()
    workspace_root = Path(integration_workspace_root_path).resolve()
    web_assets = source_workbench_assets(request, os.getenv("BACKYARD_SOURCE_WEB_ASSETS"))
    chromium_path = (
        os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH")
        or shutil.which("chromium")
        or shutil.which("chromium-browser")
        or shutil.which("google-chrome")
    )
    if chromium_path is None:
        pytest.fail("子会话线程面板 Web Integration 需要 Chromium")

    ports = integration_ports_for_file(Path(request.node.fspath))
    port = ports.port(22)
    backend_url = f"http://127.0.0.1:{integration_backend_port}"
    home = workspace_root.parent / "backyard-home"
    peer = FederationCredentialStore(storage_path=home / "state/gateway/credentials/federation.json").issue(
        connection_id="thread-deletion-peer", peer_gateway_id="gateway_thread_deletion_peer", issued_via_ssh_pairing=True,
    ) if scenario == "deletion" else None
    team_env, trace, restart, model_artifacts = integration_backend_process
    gateway = start_gateway_process(
        workspace_root=workspace_root,
        default_backend_url=backend_url,
        port=port,
        backyard_home=home,
        extra_env={
            **team_env,
            "BACKYARD_WEB_ASSETS": str(web_assets),
        },
    )
    artifacts = TestRunContext.from_test_file(Path(__file__)).artifacts_dir
    artifacts.mkdir(parents=True, exist_ok=True)
    result_path = artifacts / "child-thread-panel-result.json"
    screenshot_path = artifacts / "child-thread-panel-failure.png"
    result_path.unlink(missing_ok=True)
    screenshot_path.unlink(missing_ok=True)
    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway.port}",
            headers=LOCAL_TOKEN_HEADERS,
            timeout=60,
        ) as client:
            workspaces = await client.get("/api/gateway/workspaces")
            assert workspaces.status_code == 200, workspaces.text
            owner = workspaces.json()["data"]["active_workspace"]
            workspace_id = owner["workspace_id"]
            gateway_id = owner["gateway_id"]

        environment = os.environ.copy()
        environment.update(deletion_control.environment)
        environment.update(
            {
                "BACKYARD_BROWSER_BASE_URL": f"http://127.0.0.1:{gateway.port}",
                "BACKYARD_BROWSER_WORKSPACE_ID": workspace_id,
                "BACKYARD_BROWSER_WORKSPACE_ROOT": str(workspace_root),
                "BACKYARD_BROWSER_GATEWAY_ID": gateway_id,
                "BACKYARD_BROWSER_RESULT_PATH": str(result_path),
                "BACKYARD_BROWSER_SCREENSHOT_PATH": str(screenshot_path),
                "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium_path,
                "BACKYARD_CHILD_THREAD_SCENARIO": scenario,
                "BACKYARD_MODEL_STREAM_ARTIFACT_ROOT": str(model_artifacts),
                "BACKYARD_DIRECTORY_TRACE": str(trace),
            }
        )
        if os.getenv("BACKYARD_CHILD_THREAD_CONTRAST") == "1":
            environment["BACKYARD_BROWSER_CONTRAST_PORT"] = str(ports.port(23))
        scope = TestRunContext.from_test_file(Path(request.node.path)).prepare()
        with chromium_temporary_environment(scope.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary_environment:
            browser_result = await asyncio.to_thread(
                subprocess.run,
                ["bun", "tests/integration/clients/web/child_thread_panel.mjs"],
                cwd=project_root,
                env={**environment, **temporary_environment},
                capture_output=True,
                text=True,
                timeout=300,
                check=False,
            )
        (artifacts / "browser-process.json").write_text(json.dumps({"exit_code": browser_result.returncode}) + "\n", encoding="utf-8")
        (artifacts / "browser.stdout.log").write_text(browser_result.stdout, encoding="utf-8")
        (artifacts / "browser.stderr.log").write_text(browser_result.stderr, encoding="utf-8")
        assert browser_result.returncode == 0, (
            "子会话线程面板 Web Integration 失败:\n"
            f"stdout:\n{browser_result.stdout}\n"
            f"stderr:\n{browser_result.stderr}\n"
            f"结果: {result_path}\n截图: {screenshot_path}"
        )
        result = json.loads(result_path.read_text(encoding="utf-8"))
        assert result["classification"] == "Integration"
        if scenario == "team-split":
            assert result["teamSplit"]["peerScroll"] > 0
            assert [len(order) for order in result["teamSplit"]["orders"]] == [2, 3]
            assert len(result["teamSplit"]["remaining"]) == 2
            return
        if scenario.startswith("directory-"):
            sample = result["directory"]
            assert len(sample["reads"]) == 20
            assert sample["firstMs"] <= 3000 and sample["p95"] <= 500 and sample["max"] <= 1500, sample
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{gateway.port}", timeout=60,
                headers={**LOCAL_TOKEN_HEADERS, "X-Backyard-Workspace-Id": workspace_id,
                         "X-Backyard-Target-Gateway-Id": gateway_id},
            ) as client:
                await _verify_directory_restart(client, result, trace, restart, artifacts)
            return
        if scenario == "deletion":
            deletion = result["deletion"]
            assert deletion["childThreadId"] and deletion["requestId"]
            assert deletion["committedRevision"] > 0 and deletion["replayed"]
            assert result["lostDeleteResponse"]["requestId"]
            for name, state in (("parentHandoff", "settled"), ("parentHandoffFailure", "repair_required")):
                handoff = result[name]
                assert handoff["terminalRevision"] > handoff["pendingRevision"]
                assert handoff["terminalState"] == state and handoff["requestId"]
                assert handoff["childWrites"] == 1
            queue = result["queueDeletion"]
            assert queue["before"] < queue["after"] < queue["latest"]
            assert queue["replayVersion"] < queue["siblingVersion"] and queue["requestId"]
            assert len(deletion["menuMs"]["samples"]) == 20
            assert deletion["openMs"]["max"] <= 2000, deletion["openMs"]
            rejected = result["lostRejectedDeleteResponse"]
            path = f"/api/v1/sessions/{result['sessionId']}/threads/{rejected['threadId']}/deletion"
            headers = {"X-Backyard-Workspace-Id": workspace_id, "X-Backyard-Gateway-Id": gateway_id}
            assert peer is not None
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", headers=headers) as client:
                params = {"operation_id": rejected["operationId"]}
                original = await client.get(path, params=params, headers=LOCAL_TOKEN_HEADERS)
                assert original.raise_for_status().json()["data"]["state"] == "rejected"
                different = await client.get(path, params=params, headers={
                    "X-Backyard-Federation-Token": peer.token, "X-Backyard-Navigation-Actor": "local",
                })
                assert different.raise_for_status().json()["data"] is None
            return
        assert result["navigation"]["reusedTabDebugVisible"] is True
        assert result["sessionId"], "浏览器脚本未创建会话"

        # parent 第一轮：纯文本确认回复。
        assert result["confirmTurn"]["job"] in {"completed", "succeeded"}
        assert result["confirmTurn"]["finalText"] == "收到，会话运行正常，我可以继续执行任务。"

        # parent 第二轮：task 工具真实委派 + 最终文本。
        assert result["delegateTurn"]["jobStatus"] in {"completed", "succeeded"}
        assert result["delegateTurn"]["finalText"] == "子代理任务已完成。"
        assert "已运行 task" in result["delegateTurn"]["toolText"]

        # 会话资源栏的独立 Thread 标签展示 child 项。
        child = result["childThread"]
        assert child["childThreadId"], "面板未提供 child thread_id"
        assert child["title"] == "Web 子会话线程委派流程-1"
        assert child["nextForkTitle"] == "Web 子会话线程委派流程-2"
        assert child["statusText"] == "已完成"
        assert "general-purpose" in child["metaText"]

        # 点击 child 项切换当前 Session 内的 Node Debug owner。
        navigation = result["navigation"]
        assert navigation["selectedThreadId"] == child["childThreadId"]
        assert navigation["debugOwnerVisible"] is True

        # 会话日志按 Job id 区分父会话请求与子线程请求。
        persisted = result["persisted"]
        assert persisted["sessionLlmRequestCount"] == 5
        assert persisted["parentLlmRequestCount"] == 3
        assert persisted["childLlmRequestCount"] == 1
        assert persisted["reportLlmRequestCount"] == 1
        assert persisted["childSeed"]["task"] == "完成示例任务并输出结果"
        assert persisted["report"]["childThreadId"] == child["childThreadId"]
        assert persisted["report"]["finalText"] == "已收到子线程执行结果。"
        role_prefix = ["system", "user", "user"]
        assert persisted["parentUpstreamMessageRoles"][0] == role_prefix
        assert persisted["parentUpstreamMessageRoles"][1] == role_prefix + [
            "assistant",
            "user",
        ]
        third_call_roles = persisted["parentUpstreamMessageRoles"][2]
        assert third_call_roles in (
            role_prefix + ["assistant", "user", "assistant", "tool"],
            role_prefix + ["assistant", "user", "assistant"],
        )
        assert len(persisted["childThreads"]) == 1
        assert persisted["childThreads"][0]["thread_id"] == child["childThreadId"]

    finally:
        close_gateway_process(gateway)
