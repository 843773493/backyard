"""双 Workbench 五面板。真实 Gateway/Workspace，模型 HTTP 精确回放，SSH 配对命令和隧道走本机。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

import commentjson
import httpx
import pytest
from backyard_process_runtime import bounded_command_args

from app.core.workspace_identity import read_workspace_id
from tests.harness.performance.resources import run as sample_resources
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_backend as chat_backend,  # noqa: PLC0414
)
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_backend_backyard_home as chat_backend_backyard_home,  # noqa: PLC0414
)
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_loop_web_assets as chat_loop_web_assets,  # noqa: PLC0414
)
from tests.support.developer_tools import (
    enable_developer_tools_plugins,
    seed_developer_tools_package,
)
from tests.support.e2e_control.tool_timing import measure_tool_batch, summarize_batches
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.processes.workspace import (
    close_backend_process,
    start_backend_process,
)
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_default_test_workspace,
)

MODEL = "browser-chat-tool-loop-stub"
FILENAME = "continuation-0.txt"
CONTENT = "continuation-0:" + "x" * 497
PANELS = ("browser", "persistentTasks", "mcp", "transfers", "channels")
RELOADS = {
    "settings-display": {"turns": 4}, "watcher-display": {"turns": 5},
    "settings-model": {"top_p": 0.73}, "watcher-model": {"top_p": 0.31},
}
GROUPS = ["hidden", *(f"{panel}-{state}" for panel in PANELS for state in ("single", "both", "remaining", "closed")),
          "blocked", "recovered", "remote-first", "remote-second", *RELOADS]
BACKEND = "tests.integration.clients.web.tool_continuation_panels_backend:app"


@pytest.fixture(scope="module", autouse=True)
def panel_configuration(request, integration_workspace_config_path):
    # 由 chat_backend 的显式 ASGI 入口安装观测器。保留普通工具目录和各项实际权限。
    run = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    path = Path(integration_workspace_config_path)
    config = commentjson.loads(path.read_text())
    config["settings"]["workspace"]["agents"]["default"]["tools"].pop("custom", None)
    config["profiles"]["provider.primary"]["settings"]["model_options"]["api_mode"]["model_info"]["max_input_tokens"] = 1_000_000
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2))
    with pytest.MonkeyPatch.context() as environment:
        environment.setenv("BACKYARD_PANEL_ARTIFACTS", str(run.artifacts_dir))
        yield run.artifacts_dir


def _peer(stack, run, runtime, workspace, ports):
    peer = prepare_default_test_workspace(
        workspace_root=run.output_root / "peer/workspace",
        template_root=run.project_root / "tests/fixtures/workspaces/default_test_workspace",
        fresh_identity=True,
    )
    install_test_workspace_config(workspace_root=peer, config_path=workspace / ".bkyd/workspace.jsonc",
                                  schema_path=workspace / ".bkyd/workspace_schema.jsonc")
    home = runtime / "peer-home"
    backend = start_backend_process(
        workspace_root=str(peer), port=ports.port("peer-backend"), log_name="panels-peer", backyard_home=home,
        artifacts_dir=run.artifacts_dir / "peer", env_unset=("BACKYARD_GATEWAY_ROOT",),
        env_overrides={"BACKYARD_GATEWAY_URL": f"http://127.0.0.1:{ports.port('peer-gateway')}",
                       "BACKYARD_TEST_MODEL_API_KEY": "e2e-local-model-key"},
    )
    stack.callback(close_backend_process, backend)
    gateway = start_gateway_process(
        workspace_root=peer, default_backend_url=f"http://127.0.0.1:{backend.port}", port=ports.port("peer-gateway"),
        backyard_home=home, artifacts_dir=run.artifacts_dir / "peer",
        asgi_app="tests.support.target_gateway_network:create_gateway_app",
        extra_env={"BACKYARD_TEST_TARGET_HTTP_LOG": str(run.artifacts_dir / "peer-http.jsonl")},
    )
    stack.callback(close_gateway_process, gateway)
    key = runtime / "peer-key"
    shutil.copyfile(run.project_root / "asset/gateway_ssh/backyard_gateway_e2e_ed25519", key)
    key.chmod(0o600)
    return {"remote_gateway_port": gateway.port, "private_key_path": str(key), "host": "127.0.0.1", "port": 22}


def _measure(case, events, replay, catalog):
    calls = case["calls"]
    assert len(calls) == len(set(calls)) == 22
    events = [e for e in events if e["operation_id"].split(":tool-call:")[0] in calls]
    samples = []
    previous = []
    for index, call in enumerate(calls):
        record = json.loads((replay.artifacts / f"{call}.json").read_text())
        assert record["identity"] == {**case["target"], "model_call_id": call}
        payload = record["request"]
        assert payload["model"] == MODEL and payload["stream"]
        change = RELOADS.get(case["name"], {})
        if "top_p" in change:
            assert payload["top_p"] == change["top_p"]
        else:
            assert "top_p" not in payload
        if not catalog:
            catalog.extend(payload["tools"])
            assert any(tool["function"]["name"] == "read_file" for tool in catalog)
        assert payload["tools"] == catalog
        messages = payload["messages"]
        if not index:
            assert messages[-1] == {"role": "user", "content": "请读取指定文件。"}
        else:
            assert messages[:-2] == previous
            emitter, result = messages[-2:]
            declared, = emitter["tool_calls"]
            tool_id = f"read_{index - 1}"
            assert declared["id"] == result["tool_call_id"] == tool_id
            assert declared["function"]["name"] == "read_file"
            assert json.loads(declared["function"]["arguments"]) == {"path": FILENAME}
            assert emitter["role"] == "assistant" and result["role"] == "tool" and CONTENT in result["content"]
            sample = measure_tool_batch(events, calls[index - 1], call, [tool_id])
            tool, = sample["tools"]
            assert tool["job_id"] == case["job"] and all(tool[k] == v for k, v in case["target"].items())
            samples.append(sample)
        previous = messages
    assert len({s["tools"][0]["execution_id"] for s in samples}) == 1
    return {"first": samples[0], "warm": samples[1:], "summary": summarize_batches(samples[1:])}


def _difference(after, before):
    def totals(receipt):
        total = Counter()
        for function, *_, count in receipt["calls"]:
            total[function] += count
        return total

    return dict(totals(after) - totals(before))


def _assert_browser_transports(evidence):
    # 两端共享浏览器业务观察，画面连接仍须各自取得同一资源的授权。
    path = f"/api/v1/resources/{evidence['browserId']}/transport-grant"
    requests = set()
    for label in ("A", "B"):
        client = evidence["clients"][label]
        grant, = (row for row in client["http"] if row["path"] == path)
        assert grant["phase"] == f"browser-open-{label}"
        assert grant["gateway"] == evidence["owner"]["gateway_id"]
        assert grant["workspace"] == evidence["owner"]["workspace_id"]
        assert grant["method"] == "POST" and grant["status"] == 200 and grant["requestId"]
        requests.add(grant["requestId"])
        assert any(key.endswith("/services/socket/browser") and size > 0
                   for key, size in client["transport"].items()), label
    assert len(requests) == 2


@pytest.mark.parametrize("chat_backend", [BACKEND], indirect=True)
@pytest.mark.parametrize("groups", [{
    None: pytest.param(GROUPS, id="budget"),
    "blocked": pytest.param(["blocked"], id="blocked-probe"),
    "config": pytest.param(["hidden", *RELOADS], id="config-budget"),
}[os.getenv("BACKYARD_PANEL_PROBE")]])
def test_panel_tool_loop_replay(request, groups, chat_backend, chat_backend_backyard_home, chat_loop_web_assets,
                                prepared_developer_tools_package, panel_configuration):
    backend, workspace, replay = chat_backend
    run = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    runtime = run.runtime_root_for_node(request.node.nodeid)
    runtime.mkdir(parents=True, exist_ok=True)
    out = run.artifacts_dir
    ports = integration_ports_for_file(run.test_file)
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium
    assert (workspace / FILENAME).write_bytes(CONTENT.encode()) == 512
    seed_developer_tools_package(prepared_developer_tools_package, chat_backend_backyard_home)
    with ExitStack() as stack:
        peer = _peer(stack, run, runtime, workspace, ports)
        gateway = start_gateway_process(
            workspace_root=workspace, default_backend_url=backend, port=ports.port(20),
            backyard_home=chat_backend_backyard_home, artifacts_dir=out / "gateway",
            asgi_app="tests.support.target_gateway_network:create_gateway_app",
            extra_env={"BACKYARD_WEB_ASSETS": str(chat_loop_web_assets), "BACKYARD_TEST_TARGET_LOOPBACK_SSH": "1",
                       "BACKYARD_TEST_TARGET_HTTP_LOG": str(out / "entry-http.jsonl")},
        )
        stack.callback(close_gateway_process, gateway)
        base = f"http://127.0.0.1:{gateway.port}"

        async def enable_browser():
            async with httpx.AsyncClient(base_url=base, headers=LOCAL_TOKEN_HEADERS, timeout=60) as client:
                owner = (await client.get("/api/gateway/workspaces")).raise_for_status().json()["data"]["active_workspace"]
                assert owner["workspace_id"] == read_workspace_id(workspace)
                await enable_developer_tools_plugins(
                    client, **owner, plugin_ids=("browser",), package_version=prepared_developer_tools_package.name,
                )
                return owner

        owner = asyncio.run(enable_browser())
        command = [*bounded_command_args(run.project_root), "--memory-limit-kb", "4194304", "--timeout-seconds", "3600",
                   "--", "bun", "tests/integration/clients/web/tool_continuation_panels.mjs"]
        temporary = stack.enter_context(chromium_temporary_environment(runtime / "chromium-tmp"))
        pool = stack.enter_context(ThreadPoolExecutor(1))
        sampling = pool.submit(sample_resources, os.getpid(), out, 0.25, 128 * 1024 * 1024, 3620)
        try:
            process = subprocess.run(command, timeout=3615, capture_output=True, check=False, env={
                **os.environ, **temporary, **replay.environment, "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
                "BACKYARD_BROWSER_MODEL_ENDPOINT": f"http://127.0.0.1:{ports.port(10)}/v1/chat/completions",
                "BACKYARD_PANEL_PLAN": json.dumps({"base": base, "owner": owner, "peer": peer, "model": MODEL,
                                                    "file": FILENAME, "panels": PANELS, "groups": groups,
                                                    "reloads": RELOADS, "config": str(workspace / ".bkyd/workspace.jsonc")}),
            })
        finally:
            (out / "stop-sampling").touch()
            sampling.result()
            (out / "phases.json").write_text(json.dumps(replay.control.events))
        (out / "browser.stdout.raw").write_bytes(process.stdout)
        (out / "browser.stderr.raw").write_bytes(process.stderr)
        (out / "browser-process.json").write_text(json.dumps({
            "command": command, "exitCode": process.returncode,
            "build": json.loads((chat_loop_web_assets / "build-receipt.json").read_text()),
        }, indent=2))
        assert process.returncode == 0, process.stderr.decode()
    evidence = json.loads((out / "browser-result.json").read_text())
    assert {case["name"] for case in evidence["cases"]} == set(groups)
    assert len(evidence["cases"]) == len(groups)
    events = replay.control.events
    calls = [key for case in evidence["cases"] for key in case["calls"]]
    assert {p.stem for p in replay.artifacts.glob("*.json")} == set(calls)
    assert [e["operation_id"] for e in events if e["phase"] == "model.request_received"] == calls
    assert [e["operation_id"] for e in events if e["phase"] == "test.tool.business"] == [
        f"{call}:tool-call:read_{index}" for case in evidence["cases"] for index, call in enumerate(case["calls"][:-1])
    ]
    catalog = []
    measurements = {}
    resources = [json.loads(line) for line in (out / "resources.jsonl").read_text().splitlines()]
    receipts = [json.loads(line) for line in (panel_configuration / "owners.jsonl").read_text().splitlines()]
    previous = None
    for case in evidence["cases"]:
        data = measurements[case["name"]] = _measure(case, events, replay, catalog)
        start, end = data["first"]["firstFrame"], data["warm"][-1]["received"]
        data["testTreePeakRss"] = max(
            row["rss_sum_bytes"] for row in resources if start <= row["monotonic_ns"] / 1e9 <= end
        )
        after = next(row for row in reversed(receipts) if row["path"] == f"/api/v1/jobs/{case['job']}")
        before = next(row for row in reversed(receipts) if row["path"] == "/api/v1/sessions" and row["at"] < start)
        assert before["pid"] == after["pid"]
        data["workspaceSql"] = dict(Counter(after["sql"]) - Counter(before["sql"]))
        data["workspaceCalls"] = _difference(after, before)
        if previous:
            data["betweenGroups"] = _difference(before, previous)
        previous = after
    (out / "measurements.json").write_text(json.dumps(measurements, indent=2))
    remote_reads = [json.loads(line) for line in (out / "peer-http.jsonl").read_text().splitlines()]
    revoked = evidence["revoked"]
    assert revoked["status"] == 409 and revoked["responseId"] == revoked["requestId"] == revoked["bodyId"], revoked
    assert all(row["request_id"] != revoked["requestId"] for row in remote_reads)
    assert any(row["path"] == "/api/gateway/channels/events" and row["status"] == 200 for row in remote_reads)
    assert any(row["path"] == "/api/gateway/channels/snapshot" and row["status"] == 200 for row in remote_reads)
    assert evidence["idleMs"] >= 60_000 and not evidence["idleRequests"], evidence["idleRequests"]
    _assert_browser_transports(evidence)
    if groups == GROUPS:
        for panel, collection in (("browser", "BrowserResourceOwner._watch_runtime"),
                                  ("browser", "BrowserPluginClient.changes"),
                                  ("mcp", "McpConnectionService._subscribe_catalog")):
            first = measurements[panel + "-single"]
            assert first["betweenGroups"].get(collection) == 1, first["betweenGroups"]
            assert collection not in first["workspaceCalls"], collection
            for state in ("both", "remaining"):
                group = measurements[f"{panel}-{state}"]
                assert collection not in group["betweenGroups"] and collection not in group["workspaceCalls"], collection
    failures = {k: v["summary"] for k, v in measurements.items() if not v["summary"]["firstStageMet"]}
    assert not failures, failures
